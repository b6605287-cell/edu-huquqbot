"""🤖 AI admin yordamchi (claude/AI_ADMIN.md ga binoan).

• Nofaol foydalanuvchilarga avtomat xabar: 2+ kun test yechmagan, bloklanmagan, Premium emas,
  admin emas, to'lov kutmayotgan. Haftada 1 martadan ko'p emas, oyiga 3 tadan ko'p emas.
  Yuborish 10:00–21:00 (Toshkent), soatiga 30 ta, kuniga 100 ta. Har xabar ostida opt-out tugmasi.
• Matnni AI har kuni segmentga 3 ta variant qilib tayyorlaydi (kuniga 3 ta chaqiruv). Ism va mavzu
  har foydalanuvchiga bot tomonidan qo'yiladi; AI ga shaxsiy ma'lumot yuborilmaydi.
  AI xato bersa, shablon ishlatiladi. 3 kun ketma-ket AI xato bersa, avtomat yuborish to'xtaydi.
• Stop-loss: bugun yuborilganlarning 5% dan ko'pi bloklansa yoki xato bersa, avtomat yuborish
  to'xtaydi va adminlarga xabar boriladi.
• Kechki hisobot: har kuni 21:00. Raqamlarni kod hisoblaydi, AI faqat xulosa yozadi.

Rejimlar (/aiyuborish): off — o'chiq (standart) · dry — navbat yaratilmaydi, adminga namuna keladi ·
on — haqiqiy yuborish · paused — stop-loss yoki AI xatosi sababli to'xtagan (qayta yoqish: on).
"""
import asyncio, json, logging, random, re, time

import pgshim as aiosqlite
from aiogram import F
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import aiclient

G = {}
TZ_SEC = 5 * 3600                       # Asia/Tashkent, DST yo'q
PLAN_MIN, END_MIN, REPORT_MIN = 10 * 60, 21 * 60, 21 * 60
INACTIVE_DAYS = 2
WEEK_CAP, MONTH_CAP = 1, 3
HOUR_CAP, DAY_CAP = 30, 100
STOP_RATE, MIN_FOR_RATE = 0.05, 20
AI_FAIL_LIMIT = 3

TIERS = (("2-6 kun", 2, 6), ("7-29 kun", 7, 29), ("30+ kun", 30, 10 ** 9))

FALLBACK = {
    "2-6 kun": [
        "{ism}, sizni sog'indik 🙂\nBugun bir nechta savol tayyor: «{mavzu}» bo'yicha bilimingizni tekshirib ko'ring.",
        "{ism}, huquq fanidan mashg'ulotni davom ettiramizmi? 📚\n«{mavzu}» mavzusida yangi savollar kutmoqda.",
        "{ism}, bugun bir oz bilim oshiramizmi? ✨\n«{mavzu}» bo'yicha bitta mini-test kifoya.",
    ],
    "7-29 kun": [
        "{ism}, uzoq ko'rinmadingiz 👀\nSizni kutayotgan savollar bor. «{mavzu}» dan boshlasangiz bo'ladi.",
        "{ism}, imtihon sari qadam tashlaymizmi? 🎯\nHar kuni bitta test ham natijani sezilarli oshiradi. «{mavzu}» bilan boshlang.",
        "{ism}, eslaysizmi, qolgan mavzular ko'p edi 😉\nBugun «{mavzu}» dan bir test yeching, farqini o'zingiz ko'rasiz.",
    ],
    "30+ kun": [
        "{ism}, sizni sog'indik! 💙\nBot sizni kutmoqda. Qaytib kelib, «{mavzu}» bo'yicha birinchi testni yeching.",
        "{ism}, bir oy o'tibdi, ammo bilim hech qachon eskirmaydi 📖\nQaytib keling: «{mavzu}» bilan boshlang.",
        "{ism}, qaytish uchun yengil yo'l: bitta test, 10 daqiqa ⏱\n«{mavzu}» mavzusidan boshlang.",
    ],
}

SYSTEM = (
    "Sen Huquq fanidan DTM va Milliy sertifikat tayyorlov Telegram botining xabar yozuvchisisan. "
    "Yozuv o'zbek tilida (lotin). Vazifa: bir muddat botdan foydalanmagan talabaga qisqa, qiziqarli, "
    "do'stona Telegram xabari yozish. Qoidalar: 3–5 qator; savol yoki qiziqtiruvchi jumla bilan boshla; "
    "1–2 emoji ishlat; matnda aynan {ism} yozuvi bo'lsin (u talaba ismi bilan almashtiriladi); "
    "mavzu nomi kerak bo'lsa {mavzu} yozuvidan foydalan. Soxta shoshilinch, chegirma, narx, "
    "statistika, havola, telefon yoki uzun raqamlar yozma. Huquqiy maslahat berma. "
    "Faqat JSON massiv qaytar: [\"matn1\", \"matn2\", \"matn3\"]. Har bir matn boshqacha uslubda bo'lsin."
)
BAD = re.compile(r"https?://|t\.me|@|\d{5,}|\+\d|so'm|chegirma|faqat bugun|kafolat", re.I)
PH = re.compile(r"\{ism\}|\{mavzu\}")

LABELS = [
    ("foydalanuvchilar_jami", "Foydalanuvchilar (jami)"),
    ("bugun_yangi", "Bugun yangi"),
    ("bugun_test_yechganlar", "Bugun test yechganlar"),
    ("bugun_urinishlar", "Bugungi urinishlar"),
    ("premium_faol", "Premium (faol)"),
    ("bugun_tolovlar_soni", "Bugungi to'lovlar (soni)"),
    ("bugun_tolovlar_summa", "Bugungi to'lovlar (so'm)"),
    ("kutayotgan_cheklar", "Tasdiq kutayotgan to'lovlar"),
    ("avtomat_xabar_mumkin", "Avtomat xabar oladigan nofaollar"),
    ("ai_yuborildi_bugun", "AI xabar: yuborildi (bugun)"),
    ("ai_bloklagan_bugun", "AI xabar: bloklangan/xato (bugun)"),
    ("ai_optout_jami", "Xabarlarni o'chirganlar (jami)"),
    ("avtomat_rejim", "Avtomat rejim"),
]


# ───────── yordamchilar ─────────
def tash_parts(ts=None):
    """(kun YYYY-MM-DD, kun boshidan daqiqalar) — Toshkent vaqti bilan."""
    t = int(time.time() if ts is None else ts) + TZ_SEC
    return time.strftime("%Y-%m-%d", time.gmtime(t)), t % 86400 // 60


def day_start(ts=None):
    t = int(time.time() if ts is None else ts) + TZ_SEC
    return t // 86400 * 86400 - TZ_SEC


async def Q(sql, args=()):
    return await G["q"](sql, args)


async def one(sql, args=()):
    r = await G["q"](sql, args, one=True)
    return list(r.values())[0] if r else 0


async def qrc(sql, args=()):
    return await G["qrc"](sql, args)


async def getv(k, d):
    return await G["get_setting"](k, d)


async def setv(k, v):
    await G["set_setting"](k, v)


async def notify(text):
    for aid in await G["all_admins"]():
        try:
            await G["bot"].send_message(aid, text[:4000])
        except Exception:
            pass


def clean_name(n):
    return " ".join((n or "").split())[:30]


def tier_of(days):
    for label, lo, hi in TIERS:
        if lo <= days <= hi:
            return label
    return TIERS[-1][0]


def render(text, tg):
    return text.replace("{ism}", tg["name"] or "Assalomu alaykum").replace("{mavzu}", tg["topic"])


def opt_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Testni boshlash", callback_data="aigo")],
        [InlineKeyboardButton(text="🔕 Bunday xabarlarni o'chirish", callback_data="aiopt")],
    ])


# ───────── jadvallar ─────────
async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS ai_outbox(
          id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, seg TEXT, text TEXT,
          status TEXT DEFAULT 'queued', ts INTEGER DEFAULT 0, plan_day TEXT, err TEXT DEFAULT '');
        CREATE INDEX IF NOT EXISTS ai_outbox_tg ON ai_outbox(tg_id, status, ts);
        CREATE TABLE IF NOT EXISTS ai_optout(tg_id INTEGER PRIMARY KEY, ts INTEGER);
        CREATE TABLE IF NOT EXISTS ai_blocked(tg_id INTEGER PRIMARY KEY, ts INTEGER);
        """)
        await db.commit()
    G["_ai_task"] = asyncio.create_task(scheduler())


# ───────── segment ─────────
async def excluded_ids():
    """To'lov kutayotganlar — ularga avtomat xabar bormaydi."""
    ids = set()
    for sql in ("SELECT tg_id FROM orders WHERE status IN ('new','wait')",
                "SELECT tg_id FROM ol_access WHERE status IN ('new','wait')",
                "SELECT tg_id FROM weekly_reg WHERE status IN ('new','wait')"):
        try:
            ids |= {r["tg_id"] for r in await Q(sql)}
        except Exception:
            pass   # jadval hali yaratilmagan
    return ids


async def topic_map(now):
    """Har bir foydalanuvchining oxirgi 30 kundagi eng zaif mavzusi (questions.topic bo'lsa)."""
    cols = [r["name"] for r in await Q("PRAGMA table_info(questions)")]
    if "topic" not in cols:
        return {}
    rows = await Q("SELECT r.tg_id, qs.topic AS t, SUM(1 - r.ok) AS wrong, COUNT(*) AS n "
                   "FROM results r JOIN questions qs ON qs.id = r.qid "
                   "WHERE r.ts >= ? AND COALESCE(qs.topic, '') <> '' GROUP BY r.tg_id, qs.topic",
                   (now - 30 * 86400,))
    best = {}
    for r in rows:
        n = r["n"] or 1
        key = ((r["wrong"] or 0) / n, n)
        cur = best.get(r["tg_id"])
        if cur is None or key > cur[0]:
            best[r["tg_id"]] = (key, r["t"])
    return {k: v[1] for k, v in best.items()}


async def targets(now=None):
    now = int(time.time() if now is None else now)
    d = now - INACTIVE_DAYS * 86400
    rows = await Q("SELECT u.tg_id, u.first_name, u.created, "
                   "(SELECT MAX(a.started) FROM attempts a WHERE a.tg_id = u.tg_id) AS last_act "
                   "FROM users u WHERE u.banned = 0 AND COALESCE(u.premium_until, 0) <= ? AND u.created <= ? "
                   "AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.tg_id = u.tg_id AND a.started >= ?)",
                   (now, d, d))
    skip = await excluded_ids()
    skip |= set(await G["all_admins"]())
    skip |= {r["tg_id"] for r in await Q("SELECT tg_id FROM ai_optout")}
    skip |= {r["tg_id"] for r in await Q("SELECT tg_id FROM ai_blocked")}
    sent_week = {r["tg_id"] for r in await Q(
        "SELECT DISTINCT tg_id FROM ai_outbox WHERE status = 'sent' AND ts >= ?", (now - 7 * 86400,))}
    sent_month = {r["tg_id"]: r["c"] for r in await Q(
        "SELECT tg_id, COUNT(*) AS c FROM ai_outbox WHERE status = 'sent' AND ts >= ? GROUP BY tg_id",
        (now - 30 * 86400,))}
    topics = await topic_map(now)
    out = []
    for r in rows:
        uid = r["tg_id"]
        if uid in skip or uid in sent_week or sent_month.get(uid, 0) >= MONTH_CAP:
            continue
        last = max(r["last_act"] or 0, r["created"] or 0)
        out.append({"tg_id": uid, "name": clean_name(r["first_name"]),
                    "days": max(0, (now - last) // 86400), "topic": topics.get(uid, "Huquq")})
    return out


# ───────── AI matn ─────────
def valid(v):
    if not isinstance(v, str) or not 40 <= len(v) <= 600 or BAD.search(v):
        return False
    return "{" not in PH.sub("", v) and "}" not in PH.sub("", v)


def fix(v):
    v = v.strip()
    if "{ism}" not in v:
        v = "{ism}, " + v
    return v


async def ai_variants(label):
    if not aiclient.has_key():
        raise RuntimeError("AI kalitlari yo'q")
    msgs = [{"role": "user", "content": f"Nofaol muddat: {label}. 3 ta variant yoz. Faqat JSON massiv."}]
    text, _prov = await aiclient.chat(SYSTEM, msgs, max_tokens=700, get_setting=G["get_setting"])
    a, b = text.find("["), text.rfind("]")
    arr = json.loads(text[a:b + 1])
    good = [c for c in (fix(x) for x in arr if isinstance(x, str)) if valid(c)]
    if len(good) < 2:
        raise RuntimeError("AI javobi yaroqsiz")
    return good[:3]


async def variants_for(label):
    try:
        v = await ai_variants(label)
        await setv("ai_fail_streak", 0)
        return v, "AI"
    except Exception as e:
        logging.warning("AI xabar (%s): %s", label, e)
        if aiclient.has_key():
            await setv("ai_fail_streak", int(await getv("ai_fail_streak", 0)) + 1)
        return FALLBACK[label], "shablon"


async def ai_summary(stats):
    if not aiclient.has_key():
        return ""
    try:
        text, _prov = await aiclient.chat(
            "Sen Huquq fani Telegram botining admin yordamchisisan. Faqat berilgan raqamlarga tayanib, "
            "o'zbek tilida 3 qisqa xulosa va 1 ta amaliy tavsiya yoz. Raqamlarni o'zing o'ylab topma. "
            "Shaxsiy ma'lumot (ism, telefon) yozma.",
            [{"role": "user", "content": json.dumps(stats, ensure_ascii=False)}],
            max_tokens=300, get_setting=G["get_setting"])
        return text.strip()[:1200]
    except Exception as e:
        logging.warning("AI hisobot: %s", e)
        return ""


# ───────── reja, yuborish, stop-loss ─────────
async def pause(reason):
    await setv("ai_mode", "paused")
    await setv("ai_pause_reason", reason)
    await notify(f"⛔ Avtomat AI xabarlar to'xtatildi: {reason}.\nQayta yoqish: /aiyuborish on")


async def plan(now):
    day, _ = tash_parts(now)
    mode = await getv("ai_mode", "off")
    await qrc("UPDATE ai_outbox SET status = 'expired' WHERE status = 'queued'")
    tg = await targets(now)
    total = len(tg)
    random.shuffle(tg)
    tg = tg[:DAY_CAP]
    if not tg:
        return
    by_tier = {}
    for t in tg:
        by_tier.setdefault(tier_of(t["days"]), []).append(t)
    variants, src = {}, {}
    for label, _lo, _hi in TIERS:
        if label in by_tier:
            variants[label], src[label] = await variants_for(label)
    streak = int(await getv("ai_fail_streak", 0))
    if streak >= AI_FAIL_LIMIT:
        await pause(f"AI {streak} marta ketma-ket xato berdi")
        return
    if mode == "dry":
        lines = [f"🧪 Quruq sinov (hech kimga yuborilmadi): {len(tg)} ta nofaol (jami topildi: {total})."]
        for label, items in by_tier.items():
            lines.append(f"• {label}: {len(items)} ta ({src[label]})")
        for t in tg[:3]:
            vs = variants[tier_of(t["days"])]
            lines.append("\n— Namuna —\n" + render(vs[t["tg_id"] % len(vs)], t))
        await notify("\n".join(lines))
        return
    for t in tg:
        label = tier_of(t["days"])
        vs = variants[label]
        await qrc("INSERT INTO ai_outbox(tg_id, seg, text, status, plan_day) VALUES(?,?,?,?,?)",
                  (t["tg_id"], label, render(vs[t["tg_id"] % len(vs)], t), "queued", day))
    srcs = ", ".join(f"{k}: {v}" for k, v in src.items())
    await notify(f"🤖 Bugungi navbat: {len(tg)} ta xabar (jami nofaol: {total}). Manba — {srcs}.\n"
                 "Yuborish 10:00–21:00 oralig'ida, soatiga 30 ta.")


async def stop_loss(now):
    start = day_start(now)
    tot = await one("SELECT COUNT(*) AS c FROM ai_outbox WHERE status IN ('sent','blocked','failed') AND ts >= ?",
                    (start,))
    bad = await one("SELECT COUNT(*) AS c FROM ai_outbox WHERE status IN ('blocked','failed') AND ts >= ?", (start,))
    if tot >= MIN_FOR_RATE and bad / tot > STOP_RATE:
        await pause(f"bugun {tot} tadan {bad} tasi bloklandi yoki xato berdi")


async def send_batch(now):
    day, mins = tash_parts(now)
    if not PLAN_MIN <= mins < END_MIN:
        return
    done_today = await one("SELECT COUNT(*) AS c FROM ai_outbox WHERE status IN ('sent','blocked','failed') AND ts >= ?",
                           (day_start(now),))
    last_hour = await one("SELECT COUNT(*) AS c FROM ai_outbox WHERE status = 'sent' AND ts >= ?", (now - 3600,))
    room = min(HOUR_CAP - last_hour, DAY_CAP - done_today)
    if room <= 0:
        return
    optout = {r["tg_id"] for r in await Q("SELECT tg_id FROM ai_optout")}
    rows = await Q("SELECT id, tg_id, text FROM ai_outbox WHERE status = 'queued' AND plan_day = ? "
                   "ORDER BY id LIMIT ?", (day, room))
    for r in rows:
        if r["tg_id"] in optout:
            await qrc("UPDATE ai_outbox SET status = 'expired' WHERE id = ?", (r["id"],))
            continue
        status, err = "sent", ""
        try:
            await G["bot"].send_message(r["tg_id"], r["text"], reply_markup=opt_kb())
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            break
        except TelegramForbiddenError as e:
            status, err = "blocked", str(e)[:150]
            # botni bloklaganlarga qayta yozilmaydi (keyingi rejalarda ham chiqariladi)
            await qrc("INSERT OR REPLACE INTO ai_blocked(tg_id, ts) VALUES(?, ?)", (r["tg_id"], int(time.time())))
        except Exception as e:
            status, err = "failed", str(e)[:150]
        await qrc("UPDATE ai_outbox SET status = ?, ts = ?, err = ? WHERE id = ?",
                  (status, int(time.time()), err, r["id"]))
        await asyncio.sleep(0.1)
    await stop_loss(int(time.time()))


# ───────── kechki hisobot ─────────
async def report(now):
    day, _ = tash_parts(now)
    start = day_start(now)
    s = {
        "foydalanuvchilar_jami": await one("SELECT COUNT(*) AS c FROM users"),
        "bugun_yangi": await one("SELECT COUNT(*) AS c FROM users WHERE created >= ?", (start,)),
        "bugun_test_yechganlar": await one("SELECT COUNT(DISTINCT tg_id) AS c FROM attempts WHERE started >= ?", (start,)),
        "bugun_urinishlar": await one("SELECT COUNT(*) AS c FROM attempts WHERE started >= ?", (start,)),
        "premium_faol": await one("SELECT COUNT(*) AS c FROM users WHERE premium_until > ?", (now,)),
        "bugun_tolovlar_soni": await one("SELECT COUNT(*) AS c FROM pays WHERE ts >= ?", (start,)),
        "bugun_tolovlar_summa": await one("SELECT COALESCE(SUM(amount), 0) AS c FROM pays WHERE ts >= ?", (start,)),
    }
    pending = 0
    for sql in ("SELECT COUNT(*) AS c FROM orders WHERE status = 'wait'",
                "SELECT COUNT(*) AS c FROM ol_access WHERE status = 'wait'",
                "SELECT COUNT(*) AS c FROM weekly_reg WHERE status = 'wait'"):
        try:
            pending += await one(sql)
        except Exception:
            pass
    s["kutayotgan_cheklar"] = pending
    s["avtomat_xabar_mumkin"] = len(await targets(now))
    s["ai_yuborildi_bugun"] = await one("SELECT COUNT(*) AS c FROM ai_outbox WHERE status = 'sent' AND ts >= ?", (start,))
    s["ai_bloklagan_bugun"] = await one(
        "SELECT COUNT(*) AS c FROM ai_outbox WHERE status IN ('blocked','failed') AND ts >= ?", (start,))
    s["ai_optout_jami"] = await one("SELECT COUNT(*) AS c FROM ai_optout")
    s["avtomat_rejim"] = await getv("ai_mode", "off")

    lines = [f"📊 Kechki hisobot — {day}", ""]
    for key, label in LABELS:
        v = s[key]
        if isinstance(v, int) and key != "avtomat_rejim":
            v = f"{v:,}".replace(",", " ")
        lines.append(f"{label}: {v}")
    summary = await ai_summary(s)
    if summary:
        lines += ["", "🤖 Xulosa:", summary]
    await notify("\n".join(lines))


# ───────── fon vazifasi ─────────
async def tick(now=None):
    now = int(time.time() if now is None else now)
    day, mins = tash_parts(now)
    if mins >= REPORT_MIN and await getv("ai_last_report", "") != day:
        await setv("ai_last_report", day)
        await report(now)
    mode = await getv("ai_mode", "off")
    if mode in ("on", "dry") and PLAN_MIN <= mins < END_MIN and await getv("ai_last_plan", "") != day:
        await setv("ai_last_plan", day)
        await plan(now)
    if mode == "on":
        await send_batch(now)


async def scheduler():
    while True:
        try:
            await tick()
        except Exception:
            logging.exception("AI admin")
        await asyncio.sleep(60)


# ───────── ulanish ─────────
def setup(router, g):
    G.update(g)
    IsAdmin = g["IsAdmin"]

    @router.message(Command("aiyuborish"), IsAdmin())
    async def cmd_mode(m: Message, command: CommandObject):
        a = (command.args or "").strip().lower()
        if not a:
            cur = await getv("ai_mode", "off")
            reason = await getv("ai_pause_reason", "")
            return await m.answer(
                f"🤖 Avtomat AI xabarlar: {cur}\n" + (f"Sabab: {reason}\n" if reason else "") +
                "\n/aiyuborish off — o'chirish\n/aiyuborish dry — faqat adminga namuna\n"
                "/aiyuborish on — haqiqiy yuborish")
        if a not in ("off", "dry", "on"):
            return await m.answer("Format: /aiyuborish off | dry | on")
        await setv("ai_mode", a)
        await setv("ai_fail_streak", 0)
        await setv("ai_pause_reason", "")
        note = {
            "off": "🔴 O'chirildi.",
            "dry": "🧪 Quruq sinov yoqildi. Bugun 10:00 dan keyin adminga namuna keladi, hech kimga yuborilmaydi.",
            "on": "🟢 Yoqildi: nofaol foydalanuvchilarga 10:00–21:00 oralig'ida yuboriladi.",
        }[a]
        await m.answer(note)

    @router.message(Command("aihisobot"), IsAdmin())
    async def cmd_report(m: Message):
        await m.answer("📊 Hisobot tayyorlanmoqda…")
        await report(int(time.time()))

    @router.message(Command("aiholat"), IsAdmin())
    async def cmd_status(m: Message):
        now = int(time.time())
        queued = await one("SELECT COUNT(*) AS c FROM ai_outbox WHERE status = 'queued'")
        tg_count = len(await targets(now))
        await m.answer(
            f"🤖 Rejim: {await getv('ai_mode', 'off')}\n"
            f"Sabab: {await getv('ai_pause_reason', '') or '—'}\n"
            f"Navbatda: {queued} ta\n"
            f"Hozir avtomat xabar oladigan nofaollar: {tg_count} ta\n"
            f"AI ketma-ket xato: {await getv('ai_fail_streak', 0)}")

    @router.callback_query(F.data == "aiopt")
    async def opt_out(c: CallbackQuery):
        await qrc("INSERT OR REPLACE INTO ai_optout(tg_id, ts) VALUES(?, ?)", (c.from_user.id, int(time.time())))
        await c.answer("O'chirildi")
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await c.message.answer("🔕 Bo'ldi, bunday avtomat xabarlar endi kelmaydi. Test yechish uchun menyudan foydalanishingiz mumkin.")

    @router.callback_query(F.data == "aigo")
    async def go_test(c: CallbackQuery):
        await c.answer()
        await c.message.answer("📚 Fanni tanlang:", reply_markup=await G["subjects_markup"]())
