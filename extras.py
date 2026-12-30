import asyncio, datetime, json, logging, os, re, time
import extras5

import pgshim as aiosqlite
from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, FSInputFile, Message
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS daily(tg_id INTEGER, day TEXT, qid INTEGER, ok INTEGER, PRIMARY KEY(tg_id, day));
CREATE TABLE IF NOT EXISTS streaks(tg_id INTEGER PRIMARY KEY, cur INTEGER DEFAULT 0, best INTEGER DEFAULT 0, last_day TEXT);
CREATE TABLE IF NOT EXISTS notif(tg_id INTEGER, kind TEXT, PRIMARY KEY(tg_id, kind));
CREATE INDEX IF NOT EXISTS ix_res_user ON results(tg_id, qid);
"""

MISTAKES_WHERE = ("x.id IN (SELECT r.qid FROM results r WHERE r.tg_id=? AND r.ok=0 AND "
                  "r.id=(SELECT MAX(id) FROM results WHERE tg_id=r.tg_id AND qid=r.qid))")

IDLE_DEFAULT = "19:00"   # kunlik streak/mashq eslatmasi vaqti (admin /streakvaqt bilan o'zgartiradi)
IDLE_WINDOW = 120        # bot o'chib turgan bo'lsa, belgilangan vaqtdan keyin shuncha daqiqagacha yuboriladi


def today():
    return time.strftime("%Y-%m-%d")


def yesterday():
    return time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))


def parse_hm(s):
    """«19:30», «19.30» yoki «19» ni kun boshidan o'tgan daqiqalarga (0..1439) o'giradi; noto'g'ri bo'lsa None."""
    m = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?", (s or "").strip())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    return h * 60 + mi if h < 24 and mi < 60 else None


def fmt_hm(mins):
    return f"{mins // 60:02d}:{mins % 60:02d}"


async def idle_time():
    """Eslatma vaqti: «HH:MM» yoki «off» (o'chirilgan)."""
    v = str(await G["get_setting"]("idle_time", IDLE_DEFAULT)).strip().lower()
    mins = parse_hm(v)
    if v == "off":
        return v
    return fmt_hm(mins) if mins is not None else IDLE_DEFAULT


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        await db.commit()


async def record_results(att):
    """Mock tugaganda har bir javobni results jadvaliga yozadi (fayl-testlar o'tkazib yuboriladi)."""
    try:
        ans = json.loads(att["answers"] or "[]")
        qids = json.loads(att["qids"] or "[]")
        if not isinstance(ans, list) or not qids:
            return
        rows = {r["id"]: r for r in await G["q"](
            f"SELECT id, subject, correct FROM questions WHERE id IN ({','.join('?' * len(qids))})", qids)}
        ts = int(time.time())
        data = [(att["tg_id"], qid, rows[qid]["subject"], int(rows[qid]["correct"] == a), ts)
                for qid, a in zip(qids, ans) if a >= 0 and qid in rows]
        async with aiosqlite.connect(G["DB"]) as db:
            await db.executemany("INSERT INTO results(tg_id,qid,subject,ok,ts) VALUES(?,?,?,?,?)", data)
            await db.commit()
    except Exception:
        logging.exception("record_results")


def qtext(x, head):
    return f"{head}\n\n{x['text']}\n\nA) {x['a']}\nB) {x['b']}\nC) {x['c']}\nD) {x['d']}"


def opts_kb(prefix, qid, x=None):
    b = InlineKeyboardBuilder()
    for i, L in enumerate("ABCD"):
        b.button(text=L, callback_data=f"{prefix}:{qid}:{i}")
    if x and x.get("photo"):
        b.button(text="🖼 Rasmni ko'rish", callback_data=f"qi:{qid}")
    b.adjust(4, 1)
    return b


def verdict(x, i):
    head = "✅ To'g'ri!" if x["correct"] == i else f"❌ Noto'g'ri. Siz: {'ABCD'[i]}"
    t = f"{head}\n\n{x['text']}\n\nTo'g'ri javob: {'ABCD'[x['correct']]}) {x['abcd'[x['correct']]]}"
    if x.get("explanation"):
        t += f"\n💡 {x['explanation']}"
    return t


async def streak_info(uid):
    s = await G["q"]("SELECT * FROM streaks WHERE tg_id=?", (uid,), one=True)
    cur = s["cur"] if s and s["last_day"] in (today(), yesterday()) else 0
    return cur, (s["best"] if s else 0)


async def bump_streak(uid):
    q = G["q"]
    t = today()
    s = await q("SELECT * FROM streaks WHERE tg_id=?", (uid,), one=True)
    if not s:
        cur = best = 1
    elif s["last_day"] == t:
        return s["cur"], s["best"]
    else:
        cur = s["cur"] + 1 if s["last_day"] == yesterday() else 1
        best = max(s["best"], cur)
    await q("INSERT INTO streaks(tg_id,cur,best,last_day) VALUES(?,?,?,?) ON CONFLICT(tg_id) DO UPDATE SET "
            "cur=excluded.cur,best=excluded.best,last_day=excluded.last_day", (uid, cur, best, t), write=True)
    return cur, best


async def daily_qid():
    key = "dq_" + today()
    qid = await G["get_setting"](key, None)
    if qid:
        return qid
    rows = await G["q"]("SELECT x.id FROM questions x JOIN mocks m ON m.id=x.mock_id "
                        "WHERE m.status='live' AND (m.akey IS NULL OR m.akey='') ORDER BY x.id")
    if not rows:
        return None
    qid = rows[datetime.date.today().toordinal() % len(rows)]["id"]
    await G["set_setting"](key, qid)
    return qid


async def backup_once():
    path = "backup_tmp.db"
    if os.path.exists(path):
        os.remove(path)
    async with aiosqlite.connect(G["DB"]) as db:
        await db.execute("VACUUM INTO ?", (path,))
    name = time.strftime("bot_%Y-%m-%d_%H%M.db")
    for aid in sorted(G["SUPER_ADMINS"]):
        try:
            await G["bot"].send_document(aid, FSInputFile(path, filename=name), caption="💾 Baza zaxirasi")
        except Exception as e:
            logging.warning("zaxira yuborilmadi %s: %s", aid, e)
    os.remove(path)


async def premium_expiry():
    q, bot = G["q"], G["bot"]
    now = int(time.time())
    rows = await q("SELECT tg_id, premium_until FROM users WHERE banned=0 AND premium_until>? AND premium_until<=?",
                   (now, now + 3 * 86400))
    for r in rows:
        if not await G["qrc"]("INSERT OR IGNORE INTO notif(tg_id,kind) VALUES(?,?)",
                              (r["tg_id"], f"exp{r['premium_until']}")):
            continue
        days = max(1, round((r["premium_until"] - now) / 86400))
        try:
            await bot.send_message(r["tg_id"], f"⏳ Premium obunangiz {days} kundan keyin ({G['fmt'](r['premium_until'])}) tugaydi.\n"
                                   "Uzilishsiz foydalanish uchun hozir uzaytiring 👇", reply_markup=await G["buy_kb"]())
        except Exception:
            pass
        await asyncio.sleep(0.05)


async def idle_reminder():
    q, bot = G["q"], G["bot"]
    now = int(time.time())
    ds, t = G["day_start"](), today()
    d14 = now - 14 * 86400
    d14day = time.strftime("%Y-%m-%d", time.localtime(d14))
    rows = await q(
        """SELECT u.tg_id FROM users u WHERE u.banned=0
        AND (EXISTS(SELECT 1 FROM attempts a WHERE a.tg_id=u.tg_id AND a.started>=?)
          OR EXISTS(SELECT 1 FROM daily d WHERE d.tg_id=u.tg_id AND d.day>=?)
          OR EXISTS(SELECT 1 FROM results r WHERE r.tg_id=u.tg_id AND r.ts>=?))
        AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.tg_id=u.tg_id AND a.started>=?)
        AND NOT EXISTS(SELECT 1 FROM daily d WHERE d.tg_id=u.tg_id AND d.day=?)
        AND NOT EXISTS(SELECT 1 FROM results r WHERE r.tg_id=u.tg_id AND r.ts>=?)""",
        (d14, d14day, d14, ds, t, ds))
    for r in rows:
        if not await G["qrc"]("INSERT OR IGNORE INTO notif(tg_id,kind) VALUES(?,?)", (r["tg_id"], f"idle{t}")):
            continue
        cur, _ = await streak_info(r["tg_id"])
        text = (f"🔥 {cur} kunlik streakingiz bor! Bugun kunlik savolga javob bering, uzilib qolmasin."
                if cur else "📚 Bugun hali mashq qilmadingiz. 5 daqiqa yetadi: «📅 Kunlik savol» yoki «❌ Xatolarim» 👇")
        try:
            await bot.send_message(r["tg_id"], text)
        except Exception:
            pass
        await asyncio.sleep(0.05)


async def scheduler():
    while True:
        try:
            t = time.localtime()
            h, mins = t.tm_hour, t.tm_hour * 60 + t.tm_min
            if h == 3 and await G["get_setting"]("last_backup", "") != today():
                await G["set_setting"]("last_backup", today())
                await backup_once()
            if h == 12 and await G["get_setting"]("last_expiry", "") != today():
                await G["set_setting"]("last_expiry", today())
                await premium_expiry()
            iv = await idle_time()   # admin belgilagan vaqt (/streakvaqt), default 19:00
            if iv != "off":
                target = parse_hm(iv)
                if target <= mins < target + IDLE_WINDOW and await G["get_setting"]("last_idle", "") != today():
                    await G["set_setting"]("last_idle", today())
                    await idle_reminder()
        except Exception:
            logging.exception("scheduler")
        await asyncio.sleep(60)


def start_tasks():
    return asyncio.create_task(scheduler())


def setup(router, g):
    G.update(g)
    q, qrc, safe_edit = g["q"], g["qrc"], g["safe_edit"]

    @router.message(F.text == "📅 Kunlik savol")
    async def daily(m: Message, state: FSMContext):
        await state.clear()
        uid = m.from_user.id
        cur, best = await streak_info(uid)
        if await q("SELECT 1 FROM daily WHERE tg_id=? AND day=?", (uid, today()), one=True):
            return await m.answer(f"✅ Bugungi savolga javob berdingiz.\n🔥 Streak: {cur} kun (rekord: {best})\n"
                                  "Ertaga yangi savol sizni kutadi!")
        qid = await daily_qid()
        x = await q("SELECT * FROM questions WHERE id=?", (qid,), one=True) if qid else None
        if not x:
            return await m.answer("Hozircha kunlik savol yo'q. Tez orada qo'shiladi.")
        x, _ = extras5.shuf(x, f"d{uid}:{qid}")
        await m.answer(qtext(x, f"📅 Kunlik savol\n🔥 Streak: {cur} kun"), reply_markup=opts_kb("dq", qid, x).as_markup())

    @router.callback_query(F.data.startswith("dq:"))
    async def daily_ans(c: CallbackQuery):
        _, qid, i = c.data.split(":")
        qid, i = int(qid), int(i)
        if qid != await daily_qid():
            return await c.answer("Bu savol eskirgan. «📅 Kunlik savol» ni qayta bosing.", show_alert=True)
        x = await q("SELECT * FROM questions WHERE id=?", (qid,), one=True)
        if not x:
            return await c.answer("Savol topilmadi", show_alert=True)
        uid = c.from_user.id
        x, _ = extras5.shuf(x, f"d{uid}:{qid}")
        if not await qrc("INSERT OR IGNORE INTO daily(tg_id,day,qid,ok) VALUES(?,?,?,?)",
                         (uid, today(), qid, int(x["correct"] == i))):
            return await c.answer("Bugun javob bergansiz", show_alert=True)
        await q("INSERT INTO results(tg_id,qid,subject,ok,ts) VALUES(?,?,?,?,?)",
                (uid, qid, x["subject"], int(x["correct"] == i), int(time.time())), write=True)
        cur, best = await bump_streak(uid)
        await c.answer()
        await safe_edit(c.message, verdict(x, i) + f"\n\n🔥 Streak: {cur} kun (rekord: {best})\nErtaga yangi savol!")

    async def mistakes_view(uid):
        n = (await q(f"SELECT COUNT(*) c FROM questions x WHERE {MISTAKES_WHERE}", (uid,), one=True))["c"]
        if not n:
            return ("🎉 Hozircha xatolaringiz yo'q.\n\nMock yechganingizda xato qilingan savollar shu yerga tushadi. "
                    "Ularni qayta yechib, bilimingizni mustahkamlang."), None
        x = await q(f"SELECT x.* FROM questions x WHERE {MISTAKES_WHERE} ORDER BY RANDOM() LIMIT 1", (uid,), one=True)
        x, _ = extras5.shuf(x, f"w{uid}:{x['id']}:{await extras5.nres(uid, x['id'])}")
        return qtext(x, f"❌ Xatolar ustida ishlash\nQolgan xatolar: {n}"), opts_kb("wk", x["id"], x).as_markup()

    @router.message(F.text == "❌ Xatolarim")
    async def mistakes_menu(m: Message, state: FSMContext):
        await state.clear()
        text, k = await mistakes_view(m.from_user.id)
        await m.answer(text, reply_markup=k)

    @router.callback_query(F.data == "wn")
    async def mistakes_next(c: CallbackQuery):
        await c.answer()
        text, k = await mistakes_view(c.from_user.id)
        await safe_edit(c.message, text, k)

    @router.callback_query(F.data.startswith("wk:"))
    async def mistakes_ans(c: CallbackQuery):
        _, qid, i = c.data.split(":")
        qid, i = int(qid), int(i)
        x = await q("SELECT * FROM questions WHERE id=?", (qid,), one=True)
        if not x:
            return await c.answer("Savol topilmadi", show_alert=True)
        uid = c.from_user.id
        x, _ = extras5.shuf(x, f"w{uid}:{qid}:{await extras5.nres(uid, qid)}")
        await q("INSERT INTO results(tg_id,qid,subject,ok,ts) VALUES(?,?,?,?,?)",
                (uid, qid, x["subject"], int(x["correct"] == i), int(time.time())), write=True)
        left = (await q(f"SELECT COUNT(*) c FROM questions x WHERE {MISTAKES_WHERE}", (uid,), one=True))["c"]
        b = InlineKeyboardBuilder()
        b.button(text="➡️ Keyingisi", callback_data="wn")
        await c.answer()
        await safe_edit(c.message, verdict(x, i) + f"\n\nQolgan xatolar: {left}", b.as_markup())

    @router.message(Command("backup"), g["IsAdmin"]())
    async def cmd_backup(m: Message):
        await backup_once()
        await m.answer("💾 Zaxira yuborildi (asosiy adminlarga).")

    @router.message(Command("streakvaqt"), g["IsAdmin"]())
    async def cmd_idle_time(m: Message, command: CommandObject):
        a = (command.args or "").strip().lower()
        cur = await idle_time()
        state = "o'chirilgan 🔴" if cur == "off" else f"har kuni soat {cur} da 🟢"
        if not a:
            return await m.answer(f"🔥 Streak eslatmasi: {state}\n\nVaqtni o'zgartirish: /streakvaqt 21:30\n"
                                  "O'chirish: /streakvaqt off")
        if a == "off":
            await G["set_setting"]("idle_time", "off")
            return await m.answer("🔴 Streak eslatmasi o'chirildi. Qayta yoqish: /streakvaqt 19:00")
        mins = parse_hm(a)
        if mins is None:
            return await m.answer("Vaqtni shunday yozing: /streakvaqt 21:30 (soat 0–23, daqiqa 00–59)")
        await G["set_setting"]("idle_time", fmt_hm(mins))
        t = time.localtime()
        extra = ""
        if mins > t.tm_hour * 60 + t.tm_min:
            await G["set_setting"]("last_idle", "")   # yangi vaqt hali kelmagan: bugun ham ishlaydi (takror yuborilmaydi)
            extra = "\nBugun shu vaqtda yuboriladi."
        else:
            await G["set_setting"]("last_idle", today())   # bugungi vaqt o'tgan: darhol yuborib yubormaslik uchun
            extra = "\nBugungi vaqt o'tib bo'lgan, yangi vaqt ertadan ishlaydi."
        await m.answer(f"✅ Streak eslatmasi: har kuni soat {fmt_hm(mins)} da (Toshkent vaqti).{extra}")
