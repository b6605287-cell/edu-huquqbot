"""🎯 Imtihon natijalari va Yangi yil mocki (extras17).

• Shanba mock: test tugagach javoblar yig'iladi (extras6 → on_weekly_done). Admin javob kalitini matn bilan kiritadi,
  bot har bir foydalanuvchini baholaydi; admin tekshiradi, tuzatadi, tasdiqlaydi va e'lon qiladi.
• Shanba testi 22:00 gacha boshlanmasa, bekor qilinadi (adminga va ro'yxatdagilarga xabar).
• Yangi yil mocki: 1-yanvar 09:00 da har bir foydalanuvchiga ismi bilan tabrik + fayl yuboriladi, javoblar 22:00 gacha
  qabul qilinadi. Har 2 soatda tugallamagan foydalanuvchilarga eslatma. 22:00 da yakunlanadi.
• Adminga har 3 soatda eslatma: kalit kutilayotgan yoki e'lon qilinmagan natijalar bo'lsa.
• E'lon qilingan natija «📊 Natijalarim» va 🏆 reytingga mock sifatida tushadi.
Admin buyrug'i: /imtihon
"""
import asyncio, datetime, json, logging, time

import pgshim as aiosqlite
from aiogram import F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import BaseFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import extras6

G = {}
_tasks = set()

HOLI_DATE = datetime.date(2027, 1, 1)
HOLI_SEND_H, HOLI_END_H = 9, 22
HOLI_KEY = "holi-" + HOLI_DATE.isoformat()
HOLI_REMIND_S = 2 * 3600
ADMIN_REMIND_S = 3 * 3600
SAT_MIN = 90
HOLI_MIN = (HOLI_END_H - HOLI_SEND_H) * 60
DOC_EXT = (".pdf", ".docx", ".doc")

KEY_HELP = ("Javob kalitini matn ko'rinishida yuboring, masalan:\n1-A 2-B 3-C\n36-12.5\n"
            "Bir necha xabar qilib yuborsangiz ham bo'ladi. Yozma javob «raqam-javob» ko'rinishida bo'lsin.")

STATUS = {"pending": "⏳ test tugashini kutmoqda", "scheduled": "🕘 yuborilishini kutmoqda",
          "run": "🟡 javoblar yig'ilmoqda", "done": "⌛ yakunlandi", "wait_key": "🔑 kalit kutilmoqda",
          "review": "📋 tekshiruv kutilmoqda", "published": "✅ e'lon qilingan", "cancelled": "❌ bekor qilingan"}
ST_RES = {"draft": "✍️ tekshirilmagan", "ok": "✅ tasdiqlangan", "published": "📢 e'lon qilingan"}
WEEK_ST = {"reg": "⚪️ ro'yxat ochiq", "run": "🟡 davom etmoqda", "done": "✅ yakunlangan",
           "cancelled": "❌ bekor qilingan"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS ex_exam(
  key TEXT PRIMARY KEY, kind TEXT, title TEXT, status TEXT DEFAULT 'pending',
  akey TEXT, file_id TEXT, file_name TEXT, sent_at INTEGER DEFAULT 0, deadline INTEGER DEFAULT 0,
  last_remind INTEGER DEFAULT 0, last_hremind INTEGER DEFAULT 0, mock_id INTEGER, created INTEGER);
CREATE TABLE IF NOT EXISTS ex_res(
  key TEXT, tg_id INTEGER, raw TEXT DEFAULT '', parsed TEXT DEFAULT '{}', unread TEXT DEFAULT '[]',
  score INTEGER DEFAULT 0, total INTEGER DEFAULT 0, wrong TEXT DEFAULT '[]', status TEXT DEFAULT 'draft',
  edits INTEGER DEFAULT 0, PRIMARY KEY(key, tg_id));
CREATE TABLE IF NOT EXISTS ex_fin(key TEXT, tg_id INTEGER, ts INTEGER, PRIMARY KEY(key, tg_id));
"""
# ex_exam.status: pending → (run/done) → wait_key | review → published; holi: scheduled → run → done → …; cancelled
# ex_res.status: draft (tekshirilmagan) → ok (tasdiqlangan) → published (e'lon qilingan)
# Kalit (key) — shanba uchun hafta sanasi (2026-12-28), yangi yil uchun «holi-2027-01-01».


class EX(StatesGroup):
    key = State()
    hfile = State()
    hkey = State()
    fix = State()


class InHoli(BaseFilter):
    async def __call__(self, event):
        ex = await q("SELECT * FROM ex_exam WHERE kind='holi' AND status='run' AND deadline>? LIMIT 1",
                     (int(time.time()),), one=True)
        return {"hx": ex} if ex else False


# ───────────── Yordamchilar ─────────────
async def q(sql, args=(), one=False, write=False):
    return await G["q"](sql, args, one=one, write=write)


async def qrc(sql, args=()):
    return await G["qrc"](sql, args)


def is_holi(key):
    return key.startswith("holi-")


def sat_of(week):
    return datetime.date.fromisoformat(week) + datetime.timedelta(days=5)


def dmy(d):
    return d.strftime("%d.%m.%Y")


def title_of(key):
    if is_holi(key):
        return f"Yangi yil mocki {HOLI_DATE.year}"
    return f"Shanba mock {dmy(sat_of(key))}"


def ts_at(d, h):
    return int(time.mktime((d.year, d.month, d.day, h, 0, 0, 0, 0, -1)))


def pct(s, t):
    return round(s / t * 100) if t else 0


def first_name(u):
    return (u.get("first_name") or "").strip() or "do'stim"


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        await db.commit()


async def ex_get(key):
    return await q("SELECT * FROM ex_exam WHERE key=?", (key,), one=True)


async def ensure_ex(key, status):
    await q("INSERT OR IGNORE INTO ex_exam(key,kind,title,status,created) VALUES(?,?,?,?,?)",
            (key, "holi" if is_holi(key) else "sat", title_of(key), status, int(time.time())), write=True)
    return await ex_get(key)


async def say(uid, text, kb=None):
    try:
        await G["bot"].send_message(uid, text, reply_markup=kb)
    except Exception:
        logging.warning("xabar yuborilmadi: %s", uid)


async def notify_admins(text, kb=None):
    for aid in await G["all_admins"]():
        await say(aid, text, kb)


async def send_doc(uid, file_id, caption, kb=None):
    for _ in range(2):
        try:
            await G["bot"].send_document(uid, file_id, caption=caption, reply_markup=kb)
            return True
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except Exception:
            return False
    return False


def hf_kb(key):
    b = InlineKeyboardBuilder()
    b.button(text="🏁 Topshirdim", callback_data=f"hf:{key}")
    b.adjust(1)
    return b.as_markup()


# ───────────── Baholash va tekshiruv ─────────────
async def regrade(key):
    ex = await ex_get(key)
    akey = json.loads(ex["akey"]) if ex and ex.get("akey") else None
    for r in await q("SELECT tg_id, parsed FROM ex_res WHERE key=?", (key,)):
        parsed = json.loads(r["parsed"] or "{}")
        if akey:
            score, wrong, _ = G["grade_file"](akey, parsed)
            total = len(akey)
        else:
            score, wrong, total = 0, [], 0
        await q("UPDATE ex_res SET score=?, total=?, wrong=? WHERE key=? AND tg_id=?",
                (score, total, json.dumps(wrong), key, r["tg_id"]), write=True)


async def build_review(key):
    """Javoblarni foydalanuvchilar bo'yicha o'qiydi va natija qatorlarini yaratadi. Holatni qaytaradi."""
    by = {}
    for r in await q("SELECT tg_id, text FROM weekly_ans WHERE week=? ORDER BY id", (key,)):
        by.setdefault(r["tg_id"], []).append(r["text"] or "")
    for uid, texts in by.items():
        parsed, unread = {}, []
        for t in texts:
            for n, a in G["parse_ans"](t).items():
                parsed[str(n)] = a
            for line in t.splitlines():
                if line.strip() and not G["parse_ans"](line):
                    unread.append(line.strip()[:120])
        await q("INSERT OR IGNORE INTO ex_res(key,tg_id,raw,parsed,unread) VALUES(?,?,?,?,?)",
                (key, uid, "\n".join(texts), json.dumps(parsed, ensure_ascii=False),
                 json.dumps(unread, ensure_ascii=False)), write=True)
    await regrade(key)
    ex = await ex_get(key)
    if ex["status"] == "published":
        return "published"
    st = "review" if ex.get("akey") else "wait_key"
    await q("UPDATE ex_exam SET status=?, last_remind=? WHERE key=?", (st, int(time.time()), key), write=True)
    return st


async def set_key(key, akey):
    ex = await ensure_ex(key, "pending")
    if ex["status"] == "published":
        return "published"
    await q("UPDATE ex_exam SET akey=? WHERE key=?", (json.dumps(akey, ensure_ascii=False), key), write=True)
    ex = await ex_get(key)
    if ex["status"] == "wait_key":
        await build_review(key)
    elif ex["status"] == "review":
        await regrade(key)
    return None


async def on_weekly_done(week):
    """extras6 shanba testi tugaganda chaqiradi."""
    await ensure_ex(week, "pending")
    st = await build_review(week)
    n = (await q("SELECT COUNT(*) AS c FROM ex_res WHERE key=?", (week,), one=True))["c"]
    tail = ("Tekshiruv tayyor. /imtihon → 📋 Natijalar" if st == "review"
            else "Javob kaliti hali yo'q. /imtihon → 🔑 Kalit")
    await notify_admins(f"📋 {title_of(week)}: test tugadi, {n} ta javob yig'ildi. {tail}")


async def card(key, uid):
    ex = await ex_get(key)
    r = await q("SELECT r.*, COALESCE(u.first_name,'') AS fn, COALESCE(u.last_name,'') AS ln "
                "FROM ex_res r LEFT JOIN users u ON u.tg_id=r.tg_id WHERE r.key=? AND r.tg_id=?",
                (key, uid), one=True)
    if not ex or not r:
        return "Topilmadi.", None
    parsed = json.loads(r["parsed"] or "{}")
    akey = json.loads(ex["akey"]) if ex.get("akey") else {}
    shown = ", ".join(f"{n}-{parsed[n]}" for n in sorted(parsed, key=int))
    missing = [str(n) for n in sorted(akey, key=int) if str(n) not in parsed]
    unread = json.loads(r["unread"] or "[]")
    name = f"{r['fn']} {r['ln']}".strip() or str(uid)
    text = (f"👤 {name} (ID: {uid})\n"
            f"📊 Ball: {r['score']}/{r['total']} · {ST_RES.get(r['status'], r['status'])}\n\n"
            f"✅ Tushunilgan ({len(parsed)}): {shown[:900] or '—'}\n"
            f"❓ Javobsiz: {', '.join(missing) or '—'}\n"
            f"⚠️ O'qilmagan qatorlar: {len(unread)}"
            + ("\n" + "\n".join(unread[:5]) if unread else "")
            + f"\n\n📝 Asl matn:\n{(r['raw'] or '')[:1500]}")
    b = InlineKeyboardBuilder()
    if r["status"] == "draft":
        b.button(text="✅ Tasdiqlash", callback_data=f"ro:{key}:{uid}")
    b.button(text="✏️ Tuzatish", callback_data=f"rf:{key}:{uid}")
    b.button(text="⬅️ Natijalar", callback_data=f"rv:{key}")
    b.adjust(1)
    return text, b.as_markup()


async def results_view(key):
    ex = await ex_get(key)
    rows = await q("SELECT r.tg_id, r.score, r.total, r.status, r.unread, COALESCE(u.first_name,'') AS fn, "
                   "COALESCE(u.last_name,'') AS ln FROM ex_res r LEFT JOIN users u ON u.tg_id=r.tg_id "
                   "WHERE r.key=? ORDER BY r.tg_id LIMIT 80", (key,))
    b = InlineKeyboardBuilder()
    for r in rows:
        mark = {"draft": "✍️", "ok": "✅", "published": "📢"}.get(r["status"], "•")
        if json.loads(r["unread"] or "[]"):
            mark += "⚠️"
        name = f"{r['fn']} {r['ln']}".strip() or str(r["tg_id"])
        b.button(text=f"{mark} {name} · {r['score']}/{r['total']}", callback_data=f"rc:{key}:{r['tg_id']}")
    b.button(text="📣 E'lon qilish", callback_data=f"rp:{key}")
    b.adjust(1)
    text = (f"📋 {ex['title']} — natijalar ({len(rows)} ta)\n"
            "✍️ tekshirilmagan · ✅ tasdiqlangan · 📢 e'lon qilingan · ⚠️ noaniq qator bor\n"
            "Birini tanlang:")
    return text, b.as_markup()


async def publish(key):
    ex = await ex_get(key)
    if not ex or not ex.get("akey"):
        return "⚠️ Avval javob kalitini kiriting."
    rows = await q("SELECT * FROM ex_res WHERE key=? AND status!='published'", (key,))
    if not rows:
        return "Yuboriladigan yangi natija yo'q."
    now = int(time.time())
    mid = ex.get("mock_id")
    if not mid:
        # Maxsus fan nomi: bepul rejadagi fan limitiga va fan bo'yicha mocklarga ta'sir qilmaydi
        mid = await q("INSERT INTO mocks(subject,title,kind,minutes,status,created,akey) VALUES(?,?,?,?,?,?,?)",
                      ("Imtihonlar", ex["title"], "ms", HOLI_MIN if is_holi(key) else SAT_MIN,
                       "draft", now, ex["akey"]), write=True)
        await q("UPDATE ex_exam SET mock_id=? WHERE key=?", (mid, key), write=True)
    n = 0
    for r in rows:
        score, total = r["score"] or 0, r["total"] or 0
        # started=0 — kunlik limit hisobiga kirmaydi; dur reytingda faqat tenglik hal qilishda ishlatiladi
        await q("INSERT INTO attempts(tg_id,mock_id,started,deadline,finished,status,qids,answers,cur,score,total) "
                "VALUES(?,?,0,?,?,'done','[]',?,0,?,?)",
                (r["tg_id"], mid, now, now, r["parsed"], score, total), write=True)
        await q("UPDATE ex_res SET status='published' WHERE key=? AND tg_id=?", (key, r["tg_id"]), write=True)
        await say(r["tg_id"], f"📊 {ex['title']} natijangiz e'lon qilindi!\n"
                              f"✅ To'g'ri: {score}/{total} ({pct(score, total)}%)\n"
                              "📊 Natijalarim bo'limida batafsil ko'rishingiz mumkin.")
        n += 1
        await asyncio.sleep(0.05)
    if not await q("SELECT 1 FROM ex_res WHERE key=? AND status!='published' LIMIT 1", (key,), one=True):
        await q("UPDATE ex_exam SET status='published' WHERE key=?", (key,), write=True)
    return f"✅ {n} ta natija e'lon qilindi."


# ───────────── Yangi yil mocki ─────────────
async def send_holi(ex):
    key = ex["key"]
    if not await qrc("UPDATE ex_exam SET status='run', last_hremind=? WHERE key=? AND status='scheduled'",
                     (int(time.time()), key)):
        return
    ok = fail = 0
    for u in await q("SELECT tg_id, first_name FROM users WHERE banned=0"):
        text = (f"🎄🎉 Yangi yil bilan, {first_name(u)}!\n\n"
                "Sizga Yangi yil bayrami mocki yuborilmoqda 📝\n"
                "Testni yeching va javoblarni shu yerga yozing (bitta yoki bir nechta xabarda), masalan: 1-A 2-B 3-C\n"
                f"⏱ Muddat: bugun soat {HOLI_END_H:02d}:00 gacha.\n"
                "Bugun a+ natijaga intiling! 💪")
        if await send_doc(u["tg_id"], ex["file_id"], text, hf_kb(key)):
            ok += 1
        else:
            fail += 1
        await asyncio.sleep(0.05)
    await notify_admins(f"🎄 Yangi yil mocki yuborildi: {ok} ta foydalanuvchiga"
                        + (f", yetib bormadi: {fail}" if fail else "")
                        + f". Javoblar {HOLI_END_H:02d}:00 gacha qabul qilinadi.")


async def remind_holi(ex):
    key = ex["key"]
    await qrc("UPDATE ex_exam SET last_hremind=? WHERE key=?", (int(time.time()), key))
    rows = await q("SELECT tg_id, first_name FROM users WHERE banned=0 "
                   "AND tg_id NOT IN (SELECT tg_id FROM ex_fin WHERE key=?)", (key,))
    for u in rows:
        await say(u["tg_id"], f"⏰ {first_name(u)}, Yangi yil mocki hali tugallanmadi.\n"
                              f"Javoblaringizni yuboring — muddat bugun {HOLI_END_H:02d}:00 gacha. "
                              "Tugagach 🏁 Topshirdim ni bosing.", hf_kb(key))
        await asyncio.sleep(0.05)


async def finish_holi(ex):
    if not await qrc("UPDATE ex_exam SET status='done' WHERE key=? AND status='run'", (ex["key"],)):
        return
    st = await build_review(ex["key"])
    n = (await q("SELECT COUNT(*) AS c FROM ex_res WHERE key=?", (ex["key"],), one=True))["c"]
    tail = ("Tekshiruv tayyor. /imtihon → 📋 Natijalar" if st == "review"
            else "Kalit yo'q. /imtihon → 🔑 Kalit")
    await notify_admins(f"📋 {ex['title']}: muddat tugadi. {n} ta javob yig'ildi. {tail}")


# ───────────── Shanba testi bekor qilinishi ─────────────
async def cancel_week(week):
    sat = dmy(sat_of(week))
    await notify_admins(f"❌ Shanba mock ({sat}) {extras6.CLOSE_H:02d}:00 gacha boshlanmadi — test bekor qilindi. "
                        "Ro'yxatdagilarning to'lovi bo'lsa, qaytarib bering.")
    for r in await q("SELECT tg_id FROM weekly_reg WHERE week=? AND status='ok'", (week,)):
        await say(r["tg_id"], f"Shanba mock ({sat}) bugun boshlanmadi va bekor qilindi. Uzr! "
                              "Yangi test haqida xabar beramiz.")
        await asyncio.sleep(0.05)


# ───────────── Fon vazifasi ─────────────
async def remind_admins(ex):
    await qrc("UPDATE ex_exam SET last_remind=? WHERE key=?", (int(time.time()), ex["key"]))
    if ex["status"] == "wait_key":
        text = f"⏰ {ex['title']}: javoblar yig'ilgan, lekin javob kaliti yo'q. /imtihon → 🔑 Kalit"
    else:
        n = (await q("SELECT COUNT(*) AS c FROM ex_res WHERE key=? AND status!='published'",
                     (ex["key"],), one=True))["c"]
        text = f"⏰ {ex['title']}: {n} ta natija hali e'lon qilinmagan. /imtihon → 📋 Natijalar"
    await notify_admins(text)


async def tick():
    now = int(time.time())
    await extras6.get_week(extras6.window()[0].isoformat(), create=True)
    for w in await q("SELECT * FROM weekly WHERE status='reg'"):
        end = ts_at(sat_of(w["week"]), extras6.CLOSE_H)
        # faqat so'nggi 2 kun ichida o'tgan haftalar (eski yozuvlar uchun xabar yubormaslik)
        if 0 <= now - end < 2 * 86400:
            if await qrc("UPDATE weekly SET status='cancelled' WHERE week=? AND status='reg'", (w["week"],)):
                await cancel_week(w["week"])
    for ex in await q("SELECT * FROM ex_exam WHERE kind='holi' AND status='scheduled' AND sent_at<=?", (now,)):
        await send_holi(ex)
    for ex in await q("SELECT * FROM ex_exam WHERE kind='holi' AND status='run' AND deadline<=?", (now,)):
        await finish_holi(ex)
    for ex in await q("SELECT * FROM ex_exam WHERE kind='holi' AND status='run' AND ? - last_hremind >= ?",
                      (now, HOLI_REMIND_S)):
        await remind_holi(ex)
    for ex in await q("SELECT * FROM ex_exam WHERE status IN ('wait_key','review') AND ? - last_remind >= ?",
                      (now, ADMIN_REMIND_S)):
        await remind_admins(ex)


async def scheduler():
    while True:
        try:
            await tick()
        except Exception:
            logging.exception("imtihon scheduler")
        await asyncio.sleep(60)


def start_tasks():
    return asyncio.create_task(scheduler())


# ───────────── Admin paneli ─────────────
async def panel():
    w = await extras6.get_week(extras6.window()[0].isoformat(), create=True)
    lines = ["🎯 Imtihonlar paneli",
             f"🗓 Shanba mock ({dmy(sat_of(w['week']))}) — {WEEK_ST.get(w['status'], w['status'])}"]
    b = InlineKeyboardBuilder()
    for ex in await q("SELECT * FROM ex_exam WHERE status!='cancelled' ORDER BY created DESC LIMIT 5"):
        c = await q("SELECT COUNT(*) AS n, COALESCE(SUM(status='published'),0) AS p FROM ex_res WHERE key=?",
                    (ex["key"],), one=True)
        lines.append(f"\n{ex['title']}: {STATUS.get(ex['status'], ex['status'])}\n"
                     f"   javoblar: {c['n']} · e'lon qilingan: {c['p']}")
        short = "Shanba" if not is_holi(ex["key"]) else "Yangi yil"
        if ex["status"] == "scheduled":
            b.button(text=f"▶️ Hozir yuborish: {short}", callback_data=f"hx:{ex['key']}")
        if is_holi(ex["key"]) and ex["status"] not in ("published", "cancelled"):
            b.button(text=f"🔑 Kalit: {short}", callback_data=f"ik:{ex['key']}")
        if ex["status"] not in ("pending", "scheduled"):
            b.button(text=f"📋 Natijalar: {short}", callback_data=f"rv:{ex['key']}")
    b.button(text="🔑 Shanba javob kaliti", callback_data="sk")
    holi = await ex_get(HOLI_KEY)
    if not holi or holi["status"] == "cancelled":
        b.button(text="🎄 Yangi yil mocki sozlash", callback_data="hn")
    b.adjust(1)
    return "\n".join(lines), b.as_markup()


# ───────────── Ulash ─────────────
def setup(router, g):
    G.update(g)
    extras6.G["on_weekly_done"] = on_weekly_done
    IsAdmin, MENU = g["IsAdmin"], g["MENU"]

    @router.message(Command("imtihon"), IsAdmin())
    async def ex_panel(m: Message, state: FSMContext):
        await state.clear()
        t, k = await panel()
        await m.answer(t, reply_markup=k)

    async def ask_key(c, state, key, title):
        await c.answer()
        await state.set_state(EX.key)
        await state.update_data(key=key)
        await c.message.answer(f"🔑 {title}\n" + KEY_HELP)

    @router.callback_query(F.data == "sk", IsAdmin())
    async def ex_sat_key(c: CallbackQuery, state: FSMContext):
        w = await q("SELECT week FROM weekly WHERE status IN ('reg','run','done') ORDER BY week DESC LIMIT 1", one=True)
        if not w:
            return await c.answer("Shanba testi hali yo'q", show_alert=True)
        ex = await ensure_ex(w["week"], "pending")
        if ex["status"] == "published":
            return await c.answer("Bu test natijalari allaqachon e'lon qilingan", show_alert=True)
        await ask_key(c, state, w["week"], title_of(w["week"]))

    @router.callback_query(F.data.startswith("ik:"), IsAdmin())
    async def ex_key_ask(c: CallbackQuery, state: FSMContext):
        key = c.data[3:]
        ex = await ex_get(key)
        if not ex or ex["status"] == "published":
            return await c.answer("Topilmadi yoki e'lon qilingan", show_alert=True)
        await ask_key(c, state, key, ex["title"])

    @router.message(EX.key, F.text, ~F.text.in_(MENU), IsAdmin())
    async def ex_key_set(m: Message, state: FSMContext):
        key = (await state.get_data()).get("key")
        parsed = G["parse_ans"](m.text)
        if not parsed:
            return await m.answer("Kalitni o'qib bo'lmadi. Masalan:\n1-A 2-B 3-C\n36-12.5")
        akey = {str(n): a for n, a in sorted(parsed.items())}
        await state.clear()
        if await set_key(key, akey) == "published":
            return await m.answer("Bu test natijalari allaqachon e'lon qilingan.")
        nums = sorted(int(k) for k in akey)
        gaps = sorted(set(range(1, nums[-1] + 1)) - set(nums))
        ex = await ex_get(key)
        t = f"✅ Kalit saqlandi: {len(akey)} ta javob. Holat: {STATUS.get(ex['status'], ex['status'])}"
        if gaps:
            t += f"\n⚠️ Kalitda raqamlar tushib qolgan: {', '.join(map(str, gaps[:20]))}"
        await m.answer(t)

    # — Yangi yil mocki sozlash
    @router.callback_query(F.data == "hn", IsAdmin())
    async def ex_holi_new(c: CallbackQuery, state: FSMContext):
        ex = await ex_get(HOLI_KEY)
        if ex and ex["status"] != "cancelled":
            return await c.answer("Yangi yil mocki allaqachon sozlangan", show_alert=True)
        await c.answer()
        await state.set_state(EX.hfile)
        await c.message.answer(
            f"🎄 Yangi yil mocki ({HOLI_DATE.year}). Test faylini (PDF yoki Word) hujjat (document) sifatida yuboring.\n"
            f"Avtomatik yuboriladi: {dmy(HOLI_DATE)} {HOLI_SEND_H:02d}:00, javoblar {HOLI_END_H:02d}:00 gacha.")

    @router.message(EX.hfile, F.document, IsAdmin())
    async def ex_holi_file(m: Message, state: FSMContext):
        name = m.document.file_name or "test"
        if not name.lower().endswith(DOC_EXT):
            return await m.answer("Faqat PDF yoki Word (.pdf, .docx) fayl yuboring.")
        await state.update_data(file_id=m.document.file_id, file_name=name)
        await state.set_state(EX.hkey)
        await m.answer("✅ Fayl qabul qilindi.\n\n" + KEY_HELP)

    @router.message(EX.hfile, IsAdmin())
    async def ex_holi_file_bad(m: Message):
        await m.answer("Faylni hujjat (document) sifatida yuboring: 📎 → Fayl.")

    @router.message(EX.hkey, F.text, ~F.text.in_(MENU), IsAdmin())
    async def ex_holi_key(m: Message, state: FSMContext):
        parsed = G["parse_ans"](m.text)
        if not parsed:
            return await m.answer("Kalitni o'qib bo'lmadi. Masalan:\n1-A 2-B 3-C\n36-12.5")
        d = await state.get_data()
        await state.clear()
        akey = {str(n): a for n, a in sorted(parsed.items())}
        await q("INSERT OR REPLACE INTO ex_exam(key,kind,title,status,akey,file_id,file_name,sent_at,deadline,"
                "last_remind,last_hremind,created) VALUES(?,?,?,?,?,?,?,?,?,0,0,?)",
                (HOLI_KEY, "holi", title_of(HOLI_KEY), "scheduled", json.dumps(akey, ensure_ascii=False),
                 d["file_id"], d["file_name"], ts_at(HOLI_DATE, HOLI_SEND_H), ts_at(HOLI_DATE, HOLI_END_H),
                 int(time.time())), write=True)
        b = InlineKeyboardBuilder()
        b.button(text="▶️ Hozir yuborish", callback_data=f"hx:{HOLI_KEY}")
        b.adjust(1)
        await m.answer(f"✅ {title_of(HOLI_KEY)} sozlandi: {len(akey)} ta javob.\n"
                       f"🕘 Yuborilish: {dmy(HOLI_DATE)} {HOLI_SEND_H:02d}:00\n"
                       f"⏱ Javoblar: {HOLI_END_H:02d}:00 gacha\n"
                       "Har bir foydalanuvchiga ismi bilan tabrik + fayl ketadi.", reply_markup=b.as_markup())

    @router.callback_query(F.data.startswith("hx:"), IsAdmin())
    async def ex_holi_now(c: CallbackQuery):
        ex = await ex_get(c.data[3:])
        if not ex or ex["status"] != "scheduled":
            return await c.answer("Bu holatda yuborib bo'lmaydi", show_alert=True)
        await c.answer("Yuborilmoqda…")
        t = asyncio.create_task(send_holi(ex))
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)

    @router.callback_query(F.data.startswith("hf:"))
    async def holi_done(c: CallbackQuery):
        key = c.data[3:]
        ex = await ex_get(key)
        if not ex or ex["status"] != "run" or int(time.time()) >= ex["deadline"]:
            return await c.answer("Muddat tugagan", show_alert=True)
        await q("INSERT OR REPLACE INTO ex_fin(key,tg_id,ts) VALUES(?,?,?)",
                (key, c.from_user.id, int(time.time())), write=True)
        await c.answer("Rahmat! Omad tilaymiz 🎄")

    # — Yangi yil mocki javoblari (foydalanuvchi)
    @router.message(F.text, ~F.text.startswith("/"), ~F.text.in_(MENU), InHoli())
    async def holi_text(m: Message, hx):
        now = int(time.time())
        if now >= hx["deadline"]:
            return
        await q("INSERT INTO weekly_ans(week,tg_id,msg_id,text,ts) VALUES(?,?,?,?,?)",
                (hx["key"], m.from_user.id, m.message_id, m.text, now), write=True)
        new = G["parse_ans"](m.text)
        shown = ", ".join(f"{k}-{v}" for k, v in sorted(new.items()))
        line = f"🔍 Tushunildi: {shown}" if new else "⚠️ Bu xabardan javob o'qilmadi. Format: 1-A 2-B 3-C (yozma: 36-12.5)"
        left = hx["deadline"] - now
        await m.reply(f"✅ Qabul qilindi.\n{line}\n⏳ Qoldi: {left // 3600} soat {left % 3600 // 60} daq",
                      reply_markup=hf_kb(hx["key"]))

    @router.edited_message(F.text, InHoli())
    async def holi_edit(m: Message, hx):
        if int(time.time()) >= hx["deadline"]:
            return
        await qrc("UPDATE weekly_ans SET text=? WHERE week=? AND tg_id=? AND msg_id=?",
                  (m.text, hx["key"], m.from_user.id, m.message_id))
        await m.reply("✏️ Javob yangilandi.")

    # — Natijalar (admin)
    @router.callback_query(F.data.startswith("rv:"), IsAdmin())
    async def ex_results(c: CallbackQuery):
        key = c.data[3:]
        await c.answer()
        if not await ex_get(key):
            return await c.message.answer("Topilmadi.")
        t, k = await results_view(key)
        await c.message.answer(t, reply_markup=k)

    @router.callback_query(F.data.startswith("rc:"), IsAdmin())
    async def ex_card(c: CallbackQuery):
        _, key, uid = c.data.split(":")
        await c.answer()
        t, k = await card(key, int(uid))
        await c.message.answer(t, reply_markup=k)

    @router.callback_query(F.data.startswith("rf:"), IsAdmin())
    async def ex_fix_ask(c: CallbackQuery, state: FSMContext):
        _, key, uid = c.data.split(":")
        await c.answer()
        await state.set_state(EX.fix)
        await state.update_data(key=key, uid=int(uid))
        await c.message.answer("✏️ To'g'ri javoblarni yozing, har qatorga bittasi:\n12-B\n36-12.5\n"
                               "(bekor qilish uchun menyudan boshqa bo'lim tanlang)")

    @router.message(EX.fix, F.text, ~F.text.in_(MENU), IsAdmin())
    async def ex_fix_set(m: Message, state: FSMContext):
        d = await state.get_data()
        await state.clear()
        key, uid = d["key"], d["uid"]
        r = await q("SELECT parsed, status FROM ex_res WHERE key=? AND tg_id=?", (key, uid), one=True)
        if not r or r["status"] == "published":
            return await m.answer("Bu natija allaqachon e'lon qilingan yoki topilmadi.")
        new = G["parse_ans"](m.text)
        if not new:
            return await m.answer("O'qib bo'lmadi. Masalan: 12-B yoki 36-12.5 (har qatorga bittadan)")
        parsed = json.loads(r["parsed"] or "{}")
        for n, a in new.items():
            parsed[str(n)] = a
        await q("UPDATE ex_res SET parsed=?, status='draft', edits=edits+1 WHERE key=? AND tg_id=?",
                (json.dumps(parsed, ensure_ascii=False), key, uid), write=True)
        await regrade(key)
        t, k = await card(key, uid)
        await m.answer("✏️ Tuzatildi.\n\n" + t, reply_markup=k)

    @router.callback_query(F.data.startswith("ro:"), IsAdmin())
    async def ex_confirm(c: CallbackQuery):
        _, key, uid = c.data.split(":")
        n = await qrc("UPDATE ex_res SET status='ok' WHERE key=? AND tg_id=? AND status='draft'", (key, int(uid)))
        await c.answer("Tasdiqlandi" if n else "Holat o'zgarmadi")
        t, k = await card(key, int(uid))
        await G["safe_edit"](c.message, t, k)

    @router.callback_query(F.data.startswith("rp:"), IsAdmin())
    async def ex_pub_ask(c: CallbackQuery):
        key = c.data[3:]
        await c.answer()
        n = (await q("SELECT COUNT(*) AS c FROM ex_res WHERE key=? AND status='draft'", (key,), one=True))["c"]
        b = InlineKeyboardBuilder()
        b.button(text="✅ Ha, e'lon qilish", callback_data=f"rpy:{key}")
        b.button(text="⬅️ Orqaga", callback_data=f"rv:{key}")
        b.adjust(1)
        await c.message.answer(f"📣 E'lon qilish\nTasdiqlanmagan natijalar: {n} ta.\n"
                               "E'lon qilinganda har bir foydalanuvchi natijasini darhol ko'radi. Davom etasizmi?",
                               reply_markup=b.as_markup())

    @router.callback_query(F.data.startswith("rpy:"), IsAdmin())
    async def ex_pub_go(c: CallbackQuery):
        key = c.data[4:]
        await c.answer("E'lon qilinmoqda…")
        await c.message.answer(await publish(key))
