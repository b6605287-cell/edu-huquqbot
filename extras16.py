"""📑 Shanba mock: javob kaliti, hisoblash va admin tasdiqlagandan keyin e'lon.

• Admin /shanba_kalit: oxirgi shanba mock uchun javob kalitini yuboradi (imtihondan oldin ham, keyin ham bo'ladi).
• Imtihon tugagach (holat «done») va kalit bor bo'lsa, bot har bir ishtirokchining javoblarini (weekly_ans) o'qiydi,
  kalit bo'yicha tekshiradi va adminlarga reyting hisobotini yuboradi. Tugmalar:
  ✅ E'lon qilish · ✏️ Ball tuzatish · 🔄 Qayta hisoblash.
• E'londan keyin har bir ishtirokchiga shaxsiy natija va top-10 yuboriladi. Faqat bir marta e'lon qilinadi.
• /shanba_hisob: oxirgi hisobotni qayta ko'rsatadi.
Jadvallar (init() yaratadi): weekly_key, weekly_hisob, weekly_adj.
Kerak: extras6 (weekly, weekly_reg, weekly_ans) va bot_buttons ichidagi parse_ans, grade_file.
"""
import asyncio, datetime, json, logging, time

import pgshim as aiosqlite
from aiogram import F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}
TOP_N = 10
TICK = 30  # soniya: hisobot tekshiruvi
_task = None
SCHEMA = """
CREATE TABLE IF NOT EXISTS weekly_key(week TEXT PRIMARY KEY, akey TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS weekly_hisob(week TEXT PRIMARY KEY, status TEXT DEFAULT 'pending', res TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS weekly_adj(week TEXT, tg_id INTEGER, score INTEGER, PRIMARY KEY(week, tg_id));
"""
# weekly_hisob.status: pending (hisoblanmoqda) → sent (admin tasdig'ini kutadi) → publishing → published


class HS(StatesGroup):
    key = State()
    adj = State()


def Q(*a, **k):
    return G["q"](*a, **k)


def dmy_of(week):
    return (datetime.date.fromisoformat(week) + datetime.timedelta(days=5)).strftime("%d.%m.%Y")


def nums(lst):
    return ", ".join(map(str, lst)) if lst else "yo'q"


def chunks(text, limit=3800):
    out, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out or [""]


async def send(chat_id, text, kb=None):
    try:
        await G["bot"].send_message(chat_id, text, reply_markup=kb)
        return True
    except Exception:
        logging.exception("shanba hisob: yuborilmadi %s", chat_id)
        return False


async def init():
    global _task
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        await db.commit()
    if _task is None:
        _task = asyncio.create_task(scheduler())


# ——— Hisoblash ———
async def latest_week():
    return await Q("SELECT * FROM weekly ORDER BY week DESC LIMIT 1", one=True)


async def build(week):
    """Hisobot ma'lumoti. Kalit bo'lmasa None."""
    k = await Q("SELECT akey FROM weekly_key WHERE week=?", (week,), one=True)
    if not k:
        return None
    key = json.loads(k["akey"])
    total = len(key)
    regs = await Q("SELECT r.tg_id, COALESCE(u.first_name,'') AS fn, COALESCE(u.last_name,'') AS ln "
                   "FROM weekly_reg r LEFT JOIN users u ON u.tg_id=r.tg_id "
                   "WHERE r.week=? AND r.status='ok'", (week,))
    adj = {r["tg_id"]: r["score"] for r in await Q("SELECT tg_id, score FROM weekly_adj WHERE week=?", (week,))}
    # Har bir xabar alohida o'qiladi; keyingi xabar oldingisining raqamlarini yangilaydi (tahrir ham shu yerda)
    given, last = {}, {}
    for a in await Q("SELECT tg_id, text, ts FROM weekly_ans WHERE week=? ORDER BY id", (week,)):
        d = given.setdefault(a["tg_id"], {})
        for n, v in G["parse_ans"](a["text"]).items():
            d[str(n)] = v
        last[a["tg_id"]] = a["ts"]
    rows = []
    for r in regs:
        g = given.get(r["tg_id"], {})
        score, wrong, blank = G["grade_file"](key, g)
        manual = r["tg_id"] in adj
        if manual:
            score = adj[r["tg_id"]]
        rows.append({
            "tg_id": r["tg_id"],
            "name": f"{r['fn']} {r['ln']}".strip() or str(r["tg_id"]),
            "score": score, "wrong": wrong, "blank": blank,
            "read": sum(1 for n in key if str(g.get(n, "")).strip()),
            "answered": bool(g), "last": last.get(r["tg_id"]), "manual": manual,
        })
    # Avval javob yuborganlar; ballda teng bo'lsa avval topshirgan yuqori turadi
    rows.sort(key=lambda x: (-x["score"], x["last"] is None, x["last"] or 0, x["name"]))
    place, prev = 0, None
    for i, x in enumerate(rows, 1):
        if x["score"] != prev:
            place, prev = i, x["score"]
        x["place"] = place
    return {"week": week, "total": total, "rows": rows}


def report_text(d, published=False):
    total, rows = d["total"], d["rows"]
    sub = [x for x in rows if x["answered"]]
    t = (f"📊 Shanba mock natijalari — {dmy_of(d['week'])}\n"
         f"❓ Savollar: {total} · 👥 Ro'yxatdan o'tgan: {len(rows)} · ✍️ Javob yuborgan: {len(sub)}\n\n")
    for x in sub:
        pct = round(x["score"] / total * 100) if total else 0
        flag = (" ⚠️" if x["read"] < total / 2 else "") + (" ✏️" if x["manual"] else "")
        t += f"{x['place']}. {x['name']} — {x['score']}/{total} ({pct}%) · xato: {nums(x['wrong'])}{flag}\n"
    silent = [x["name"] for x in rows if not x["answered"]]
    if silent:
        t += "\n➖ Javob yubormagan: " + ", ".join(silent) + "\n"
    if not published:
        t += ("\n⚠️ — javoblarning yarmidan kami o'qildi, tekshiring\n"
              "✏️ — ball qo'lda tuzatilgan\nTeng ballda avval topshirgan yuqorida turadi.")
    return t


def admin_kb(week):
    b = InlineKeyboardBuilder()
    b.button(text="✅ E'lon qilish", callback_data=f"hs:pub:{week}")
    b.button(text="✏️ Ball tuzatish", callback_data=f"hs:adj:{week}")
    b.button(text="🔄 Qayta hisoblash", callback_data=f"hs:rec:{week}")
    b.adjust(1)
    return b.as_markup()


async def is_published(week):
    r = await Q("SELECT status FROM weekly_hisob WHERE week=?", (week,), one=True)
    return bool(r and r["status"] in ("publishing", "published"))


async def send_report(week):
    """Hisobotni hisoblaydi, saqlaydi va adminlarga yuboradi (qayta hisoblashda ham shu)."""
    d = await build(week)
    admins = await G["all_admins"]()
    if d is None:
        for a in admins:
            await send(a, "🔑 Shanba mock javob kaliti hali kiritilmagan. «/shanba_kalit» orqali yuboring.")
        return False
    published = await is_published(week)
    await Q("INSERT INTO weekly_hisob(week,status,res,ts) VALUES(?,'sent',?,?) "
            "ON CONFLICT(week) DO UPDATE SET res=excluded.res, ts=excluded.ts, "
            "status=CASE WHEN weekly_hisob.status='pending' THEN 'sent' ELSE weekly_hisob.status END "
            "WHERE weekly_hisob.status IN ('sent','pending')",
            (week, json.dumps(d, ensure_ascii=False), int(time.time())), write=True)
    parts = chunks(report_text(d, published))
    for a in admins:
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            await send(a, part, None if published or not last else admin_kb(week))
            await asyncio.sleep(0.05)
    return True


async def ensure_report(week):
    """Imtihon tugagan va kalit bor bo'lsa, hisobotni faqat bir marta yuboradi."""
    if not await Q("SELECT 1 FROM weekly_key WHERE week=?", (week,), one=True):
        return
    n = await G["qrc"]("INSERT OR IGNORE INTO weekly_hisob(week,status,ts) VALUES(?,'pending',?)",
                       (week, int(time.time())))
    if n:
        await send_report(week)


# ——— E'lon ———
async def publish(week):
    if not await G["qrc"]("UPDATE weekly_hisob SET status='publishing' WHERE week=? AND status='sent'", (week,)):
        return "Bu hisobot allaqachon e'lon qilingan yoki hali tayyor emas."
    row = await Q("SELECT res FROM weekly_hisob WHERE week=?", (week,), one=True)
    d = json.loads(row["res"])
    total, rows = d["total"], d["rows"]
    medals = ["🥇", "🥈", "🥉"]
    board = "\n".join(
        f"{medals[x['place'] - 1] if x['place'] <= 3 else str(x['place']) + '.'} {x['name']} — {x['score']}/{total}"
        for x in rows[:TOP_N] if x["answered"])
    sent = 0
    for x in rows:
        head = f"🏁 Shanba mock natijangiz — {dmy_of(week)}\n\n"
        if x["answered"]:
            pct = round(x["score"] / total * 100) if total else 0
            t = (head + f"🏅 O'rin: {x['place']} / {len(rows)}\n"
                 f"✅ To'g'ri: {x['score']}/{total} ({pct}%)\n❌ Xato yoki javobsiz: {nums(x['wrong'])}")
        else:
            t = head + f"❌ Siz javob yubormadingiz — 0/{total}."
        if board:
            t += "\n\n🏆 Top-10:\n" + board
        if x["answered"] and x["place"] > TOP_N:
            t += f"\n\nSizning o'rningiz: {x['place']}"
        if await send(x["tg_id"], t):
            sent += 1
        await asyncio.sleep(0.05)
    await G["qrc"]("UPDATE weekly_hisob SET status='published' WHERE week=?", (week,))
    return f"✅ E'lon qilindi. Natija {sent} ta ishtirokchiga yuborildi."


# ——— Avtomatik tekshiruv ———
async def tick():
    for w in await Q("SELECT week FROM weekly WHERE status='done'"):
        await ensure_report(w["week"])


async def scheduler():
    while True:
        try:
            await tick()
        except Exception:
            logging.exception("shanba hisob scheduler")
        await asyncio.sleep(TICK)


def setup(router, g):
    G.update(g)
    IsAdmin, MENU = g["IsAdmin"], g["MENU"]

    @router.message(Command("shanba_kalit"), IsAdmin())
    async def cmd_kalit(m: Message, state: FSMContext):
        w = await latest_week()
        if not w:
            return await m.answer("Hali shanba mock yo'q.")
        if await is_published(w["week"]):
            return await m.answer("Bu hafta natijalari allaqachon e'lon qilingan.")
        await state.set_state(HS.key)
        await state.update_data(week=w["week"])
        old = await Q("SELECT 1 FROM weekly_key WHERE week=?", (w["week"],), one=True)
        await m.answer(f"🔑 {dmy_of(w['week'])} shanba mock — javob kalitini yuboring.\n"
                       "Masalan:\n1-A 2-B 3-C\n36-12.5\n"
                       "• Yopiq: raqam-harf. Yozma: raqam-javob (variantlar | bilan).\n"
                       + ("Eski kalit almashtiriladi." if old else ""))

    @router.message(StateFilter(HS.key), F.text, ~F.text.in_(MENU), IsAdmin())
    async def key_set(m: Message, state: FSMContext):
        week = (await state.get_data()).get("week")
        await state.clear()
        if not week:
            return await m.answer("Jarayon eskirgan. /shanba_kalit ni qayta yuboring.")
        key = G["parse_ans"](m.text)
        if not key:
            return await m.answer("Kalitni o'qib bo'lmadi. Masalan:\n1-A 2-B 3-C\n36-12.5")
        if await is_published(week):
            return await m.answer("Bu hafta natijalari allaqachon e'lon qilingan. Kalit o'zgartirilmadi.")
        await Q("INSERT OR REPLACE INTO weekly_key(week,akey,ts) VALUES(?,?,?)",
                (week, json.dumps({str(n): key[n] for n in sorted(key)}, ensure_ascii=False), int(time.time())),
                write=True)
        gaps = sorted(set(range(1, max(key) + 1)) - set(key))
        t = f"✅ Kalit saqlandi: {len(key)} ta javob."
        if gaps:
            t += f"\n⚠️ Kalitda raqamlar tushib qolgan: {', '.join(map(str, gaps[:20]))}"
        await m.answer(t)
        w = await Q("SELECT status FROM weekly WHERE week=?", (week,), one=True)
        if not w or w["status"] != "done":
            return await m.answer("Imtihon tugagach hisobot avtomatik yuboriladi.")
        if await Q("SELECT 1 FROM weekly_hisob WHERE week=?", (week,), one=True):
            await send_report(week)      # kalit o'zgardi: qayta hisoblash
        else:
            await ensure_report(week)

    @router.message(Command("shanba_hisob"), IsAdmin())
    async def cmd_hisob(m: Message):
        w = await latest_week()
        if not w:
            return await m.answer("Hali shanba mock yo'q.")
        if not await send_report(w["week"]):
            return

    @router.message(StateFilter(HS.adj), F.text, ~F.text.in_(MENU), IsAdmin())
    async def adj_set(m: Message, state: FSMContext):
        week = (await state.get_data()).get("week")
        await state.clear()
        parts = m.text.split()
        if len(parts) != 2 or not all(p.lstrip("-").isdigit() for p in parts):
            return await m.answer("Format: ID ball, masalan: 123456789 30\n"
                                  "Qo'lda tuzatishni o'chirish uchun ball o'rniga -1 yozing.")
        if not week or await is_published(week):
            return await m.answer("Bu hisobot allaqachon e'lon qilingan yoki eskirgan.")
        tg, score = int(parts[0]), int(parts[1])
        k = await Q("SELECT akey FROM weekly_key WHERE week=?", (week,), one=True)
        total = len(json.loads(k["akey"])) if k else 0
        if score == -1:
            await Q("DELETE FROM weekly_adj WHERE week=? AND tg_id=?", (week, tg), write=True)
        elif not 0 <= score <= total:
            return await m.answer(f"Ball 0 dan {total} gacha bo'lsin.")
        else:
            await Q("INSERT OR REPLACE INTO weekly_adj(week,tg_id,score) VALUES(?,?,?)", (week, tg, score),
                    write=True)
        await m.answer("✅ Ball yangilandi. Hisobot qayta chiqarilmoqda.")
        await send_report(week)

    @router.callback_query(F.data.startswith("hs:"), IsAdmin())
    async def hs_cb(c: CallbackQuery, state: FSMContext):
        _, act, week = c.data.split(":", 2)
        if act == "adj":
            await c.answer()
            if await is_published(week):
                return await c.message.answer("Bu hisobot allaqachon e'lon qilingan.")
            await state.set_state(HS.adj)
            await state.update_data(week=week)
            return await c.message.answer("Ball tuzatish: «ID ball» yozing, masalan: 123456789 30\n"
                                          "Qo'lda tuzatishni o'chirish uchun ball o'rniga -1 yozing.")
        if act == "rec":
            await c.answer("Qayta hisoblanmoqda…")
            if await is_published(week):
                return await c.message.answer("Bu hisobot allaqachon e'lon qilingan.")
            return await send_report(week)
        if act == "pub":
            await c.answer("E'lon qilinmoqda…")
            try:
                await c.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            return await c.message.answer(await publish(week))
