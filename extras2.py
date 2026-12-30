import json, logging, time
import extras5

import pgshim as aiosqlite
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}
FREE_PRACTICE = 10   # bepul foydalanuvchi uchun kunlik mashq savollari soni (cheksiz qilish uchun 9999)
MIN_N = 3            # tahlilda mavzu ko'rsatilishi uchun minimal javoblar soni
LIVE = ("FROM questions x JOIN mocks m ON m.id=x.mock_id "
        "WHERE m.status='live' AND (m.akey IS NULL OR m.akey='')")

SCHEMA = """
CREATE TABLE IF NOT EXISTS pr_log(tg_id INTEGER, day TEXT, n INTEGER DEFAULT 0, PRIMARY KEY(tg_id, day));
CREATE TABLE IF NOT EXISTS qreports(tg_id INTEGER, qid INTEGER, ts INTEGER, PRIMARY KEY(tg_id, qid));
"""


class T(StatesGroup):
    topic = State()


def Q(*a, **k):
    return G["q"](*a, **k)


def today():
    return time.strftime("%Y-%m-%d")


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        cur = await db.execute("PRAGMA table_info(questions)")
        cols = [r[1] for r in await cur.fetchall()]
        if "topic" not in cols:
            await db.execute("ALTER TABLE questions ADD COLUMN topic TEXT DEFAULT ''")
        await db.commit()


def verdict(x, k):
    head = "✅ To'g'ri!" if x["correct"] == k else f"❌ Noto'g'ri. Siz: {'ABCD'[k]}"
    t = f"{head}\n\n{x['text']}\n\nTo'g'ri javob: {'ABCD'[x['correct']]}) {x['abcd'[x['correct']]]}"
    if x.get("explanation"):
        t += f"\n💡 {x['explanation']}"
    return t


async def percentile_line(mock_id, uid, score):
    """Mock natijasiga «ishtirokchilarning N% idan yuqorisiz» qatorini qo'shadi."""
    try:
        rows = await Q("SELECT tg_id, MAX(score) AS s FROM attempts WHERE mock_id=? AND status='done' "
                       "AND tg_id<>? GROUP BY tg_id", (mock_id, uid))
        n = len(rows)
        if n < 5:
            return ""
        pct = round(sum(1 for r in rows if r["s"] < score) / n * 100)
        return f"\n\n📊 Siz bu mockni yechgan {n} ta ishtirokchining {pct}% idan yuqorisiz."
    except Exception:
        logging.exception("percentile_line")
        return ""


async def topics_of(subject):
    return await Q("SELECT x.topic AS t, COUNT(*) AS n " + LIVE +
                   " AND x.subject=? AND COALESCE(x.topic,'')<>'' GROUP BY x.topic ORDER BY x.topic", (subject,))


async def count_of(subject):
    return (await Q("SELECT COUNT(*) AS c " + LIVE + " AND x.subject=?", (subject,), one=True))["c"]


async def pr_used(uid):
    r = await Q("SELECT n FROM pr_log WHERE tg_id=? AND day=?", (uid, today()), one=True)
    return r["n"] if r else 0


async def pick_q(uid, subject, topic):
    sql = "SELECT x.* " + LIVE + " AND x.subject=?"
    args = [subject]
    if topic:
        sql += " AND x.topic=?"
        args.append(topic)
    sql += " ORDER BY (x.id IN (SELECT qid FROM results WHERE tg_id=?)), RANDOM() LIMIT 1"
    args.append(uid)
    return await Q(sql, tuple(args), one=True)


async def subj_markup():
    b = InlineKeyboardBuilder()
    for i, s in enumerate(await G["subjects"]()):
        b.button(text=s, callback_data=f"pr:{i}")
    b.adjust(1)
    return b.as_markup()


def back_kb():
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ Fanlar", callback_data="ps:0")
    return b.as_markup()


async def practice_q(uid, u, i, j):
    subs = await G["subjects"]()
    if i >= len(subs):
        return "Fan topilmadi.", back_kb()
    subject, topic = subs[i], ""
    if j > 0:
        tl = await topics_of(subject)
        if j - 1 >= len(tl):
            return "Mavzu topilmadi. Qaytadan tanlang.", back_kb()
        topic = tl[j - 1]["t"]
    prem = G["is_prem"](u)
    used = await pr_used(uid)
    if not prem and used >= FREE_PRACTICE:
        return (f"🔒 Bepul rejada kuniga {FREE_PRACTICE} ta mashq savoli beriladi. Bugungi limit tugadi.\n\n"
                "💎 Premium'da mashq cheksiz.\n📅 Kunlik savol va ❌ Xatolarim esa limitsiz."), await G["buy_kb"]()
    x = await pick_q(uid, subject, topic)
    if not x:
        return "Bu bo'limda savol yo'q.", back_kb()
    x, _ = extras5.shuf(x, f"p{uid}:{x['id']}:{await extras5.nres(uid, x['id'])}")
    head = f"🎯 Mashq · {subject}" + (f" · {topic}" if topic else "")
    if not prem:
        head += f"\nBugungi limit: {used}/{FREE_PRACTICE}"
    text = f"{head}\n\n{x['text']}\n\nA) {x['a']}\nB) {x['b']}\nC) {x['c']}\nD) {x['d']}"
    b = InlineKeyboardBuilder()
    for k, L in enumerate("ABCD"):
        b.button(text=L, callback_data=f"pa:{x['id']}:{k}:{i}:{j}")
    b.button(text="⬅️ Fanlar", callback_data="ps:0")
    if x.get("photo"):
        b.button(text="🖼 Rasmni ko'rish", callback_data=f"qi:{x['id']}")
    b.adjust(4, 1, 1)
    return text, b.as_markup()


def setup(router, g):
    G.update(g)
    safe_edit, IsAdmin, MENU = g["safe_edit"], g["IsAdmin"], g["MENU"]

    # ——— Admin: savol statistikasi ———
    @router.message(F.text == "📉 Savol statistikasi", IsAdmin())
    async def a_qstats(m: Message, state: FSMContext):
        await state.clear()
        rows = await Q("SELECT a.qids, a.answers FROM attempts a JOIN mocks mk ON mk.id=a.mock_id "
                       "WHERE a.status='done' AND (mk.akey IS NULL OR mk.akey='')")
        stat = {}
        for r in rows:
            try:
                qs, an = json.loads(r["qids"]), json.loads(r["answers"])
            except Exception:
                continue
            if not isinstance(qs, list) or not isinstance(an, list):
                continue
            for qid, a in zip(qs, an):
                if isinstance(a, int) and 0 <= a <= 3:
                    stat.setdefault(qid, [0, 0, 0, 0])[a] += 1
        qmap = {r["id"]: r for r in await Q("SELECT id, text, correct FROM questions")}
        out = []
        for qid, cnt in stat.items():
            x, n = qmap.get(qid), sum(cnt)
            if not x or n < 5:
                continue
            wn, wk = max((cnt[k], k) for k in range(4) if k != x["correct"])
            out.append((cnt[x["correct"]] / n, qid, n, x, wn, wk, cnt))
        if not out:
            return await m.answer("Statistika uchun kamida 5 ta javob berilgan savollar hali yo'q.")
        out.sort(key=lambda t: (t[0], t[1]))
        lines = ["📉 Eng qiyin savollar (kamida 5 ta javob)\n"]
        for p, qid, n, x, wn, wk, cnt in out[:15]:
            s = f"#{qid} · {round(p * 100)}% to'g'ri ({n} ta javob) · kalit: {'ABCD'[x['correct']]}\n{x['text'][:80]}"
            if wn > cnt[x["correct"]] and wn / n >= 0.4:
                s += f"\n⚠️ {'ABCD'[wk]} variantini {round(wn / n * 100)}% tanlagan. Kalit xato bo'lishi mumkin!"
            lines.append(s + "\n")
        await G["send_long"](m, "\n".join(lines))

    # ——— Admin: mockdagi savollarga mavzu belgilash ———
    @router.callback_query(F.data.startswith("amm:"), IsAdmin())
    async def a_topic_ask(c: CallbackQuery, state: FSMContext):
        mid = int(c.data[4:])
        await c.answer()
        n = (await Q("SELECT COUNT(*) AS c FROM questions WHERE mock_id=? AND COALESCE(topic,'')=''",
                     (mid,), one=True))["c"]
        await state.set_state(T.topic)
        await state.update_data(mock_id=mid)
        await c.message.answer(f"🏷 Mavzu nomini yozing (masalan: Konstitutsiyaviy huquq).\n"
                               f"Mavzusi yo'q {n} ta savolga qo'llanadi.\n\n"
                               "Mockdagi barcha savollarga (mavjud mavzularni ham almashtirib) qo'llash uchun "
                               "nom oldiga ! qo'ying: !Konstitutsiyaviy huquq")

    @router.message(T.topic, F.text, ~F.text.in_(MENU), IsAdmin())
    async def a_topic_set(m: Message, state: FSMContext):
        mid = (await state.get_data()).get("mock_id")
        t = m.text.strip()
        force = t.startswith("!")
        t = t.lstrip("!").strip()
        if not 2 <= len(t) <= 60:
            return await m.answer("Mavzu nomi 2-60 belgidan iborat bo'lsin.")
        sql = "UPDATE questions SET topic=? WHERE mock_id=?" + ("" if force else " AND COALESCE(topic,'')=''")
        n = await G["qrc"](sql, (t, mid))
        await state.clear()
        await m.answer(f"✅ {n} ta savolga «{t}» mavzusi belgilandi.")
