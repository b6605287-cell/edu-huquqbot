import asyncio, json, logging, os, re, time
from urllib.parse import quote

import pgshim as aiosqlite
import edu
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery, KeyboardButton, LabeledPrice, MenuButtonDefault, Message,
    PreCheckoutQuery, ReplyKeyboardMarkup, ReplyKeyboardRemove,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
import extras
import extras2
import extras3
import extras4
import extras5

try:
    from dotenv import load_dotenv; load_dotenv()
except ImportError:
    pass

os.environ.setdefault("TZ", "Asia/Tashkent")
if hasattr(time, "tzset"): time.tzset()

BOT_TOKEN = os.environ["BOT_TOKEN"]
SUPER_ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
PAYMENT_TOKEN = os.getenv("PAYMENT_TOKEN", "")  # Click/Payme tokeni (ixtiyoriy)
DB = "bot.db"
KINDS = {"dtm": "DTM", "ms": "Milliy sertifikat"}
REF_NEED = 5   # nechta do'st = 1 ta bonus mock
# mockdagi savollar soni: fayl-testda javob kalitidagi raqamlar soni, aks holda botdagi savollar
NSQL = ("CASE WHEN m.akey IS NOT NULL AND m.akey<>'' THEN (SELECT COUNT(*) FROM json_each(m.akey)) "
        "ELSE (SELECT COUNT(*) FROM questions WHERE mock_id=m.id) END")
DEFAULT_PLANS = [
    {"title": "1 hafta", "days": 7, "price": 19000},
    {"title": "1 oy", "days": 30, "price": 69000},
    {"title": "3 oy", "days": 90, "price": 199000},
    {"title": "6 oy", "days": 180, "price": 399000},
    {"title": "1 yil", "days": 365, "price": 799000},
]
DEFAULT_SUBJECTS = "Tarix, Ona tili va adabiyot, Huquq asoslari"

# Premium muddatiga qarab qo'llanma bonusi: (minimal kun, bonus). "all" = hamma qo'llanma
GUIDE_TIERS = [(180, "all"), (90, 4), (30, 1)]

def guide_bonus(days):
    for need, val in GUIDE_TIERS:
        if days >= need: return val
    return 0

def bonus_text(days):
    b = guide_bonus(days)
    if b == "all": return "🎁 Premium davomida barcha qo'llanmalar bepul!"
    if b: return f"🎁 {b} ta qo'llanmani bepul olishingiz mumkin (📖 Qo'llanmalar bo'limida)."
    return ""

def tiers_text():
    out = []
    for need, val in sorted(GUIDE_TIERS):
        out.append(f"• {need} kun va undan ko'p: " + ("barcha qo'llanmalar" if val == "all" else f"{val} ta qo'llanma") + " bepul")
    return "\n".join(out)

bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)

# ───────────── DB ─────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  tg_id INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT, phone TEXT,
  username TEXT, premium_until INTEGER DEFAULT 0, banned INTEGER DEFAULT 0, created INTEGER,
  ref_by INTEGER, bonus_used INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS mocks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT, title TEXT, kind TEXT DEFAULT 'dtm',
  minutes INTEGER DEFAULT 0, status TEXT DEFAULT 'draft', created INTEGER,
  file_id TEXT, file_name TEXT, akey TEXT);
CREATE TABLE IF NOT EXISTS questions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT, mock_id INTEGER, text TEXT,
  a TEXT, b TEXT, c TEXT, d TEXT, correct INTEGER, explanation TEXT DEFAULT '', premium INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS attempts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, mock_id INTEGER, started INTEGER, deadline INTEGER,
  finished INTEGER, status TEXT DEFAULT 'run', qids TEXT, answers TEXT, cur INTEGER DEFAULT 0,
  score INTEGER DEFAULT 0, total INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS results(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, qid INTEGER, subject TEXT, ok INTEGER, ts INTEGER);
CREATE TABLE IF NOT EXISTS pays(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, plan TEXT, amount INTEGER, method TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, title TEXT, days INTEGER, price INTEGER,
  status TEXT DEFAULT 'new', ts INTEGER, guide_id INTEGER);
CREATE TABLE IF NOT EXISTS admins(tg_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS guides(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, descr TEXT DEFAULT '', price INTEGER DEFAULT 0,
  file_id TEXT, file_name TEXT, active INTEGER DEFAULT 1, created INTEGER);
CREATE TABLE IF NOT EXISTS user_guides(tg_id INTEGER, guide_id INTEGER, ts INTEGER, PRIMARY KEY(tg_id, guide_id));
"""

async def init_db():
    async with aiosqlite.connect(DB) as db:
        await db.executescript(SCHEMA)
        cur = await db.execute("PRAGMA table_info(questions)")
        cols = [r[1] for r in await cur.fetchall()]
        if "mock_id" not in cols:   # eski bazadan o'tish
            await db.execute("ALTER TABLE questions ADD COLUMN mock_id INTEGER")
        cur = await db.execute("PRAGMA table_info(users)")
        ucols = [r[1] for r in await cur.fetchall()]
        if "ref_by" not in ucols:
            await db.execute("ALTER TABLE users ADD COLUMN ref_by INTEGER")
        if "bonus_used" not in ucols:
            await db.execute("ALTER TABLE users ADD COLUMN bonus_used INTEGER DEFAULT 0")
        if "guide_quota" not in ucols:
            await db.execute("ALTER TABLE users ADD COLUMN guide_quota INTEGER DEFAULT 0")
        if "guide_all_until" not in ucols:
            await db.execute("ALTER TABLE users ADD COLUMN guide_all_until INTEGER DEFAULT 0")
        cur = await db.execute("PRAGMA table_info(mocks)")
        mcols = [r[1] for r in await cur.fetchall()]
        for col in ("file_id", "file_name", "akey"):
            if col not in mcols: await db.execute(f"ALTER TABLE mocks ADD COLUMN {col} TEXT")
        cur = await db.execute("PRAGMA table_info(orders)")
        if "guide_id" not in [r[1] for r in await cur.fetchall()]:
            await db.execute("ALTER TABLE orders ADD COLUMN guide_id INTEGER")
        await db.commit()

async def q(sql, args=(), one=False, write=False):
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(sql, args)
        if write:
            await db.commit(); return cur.lastrowid
        rows = [dict(r) for r in await cur.fetchall()]
        return (rows[0] if rows else None) if one else rows

async def qrc(sql, args=()):
    """Yozish va o'zgargan qatorlar sonini qaytarish."""
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute(sql, args)
        await db.commit()
        return cur.rowcount

async def get_setting(k, default):
    r = await q("SELECT v FROM settings WHERE k=?", (k,), one=True)
    return json.loads(r["v"]) if r else default

async def set_setting(k, v):
    await q("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (k, json.dumps(v, ensure_ascii=False)), write=True)

async def is_admin(uid):
    return uid in SUPER_ADMINS or bool(await q("SELECT 1 FROM admins WHERE tg_id=?", (uid,), one=True))

async def subjects():
    return [s.strip() for s in (await get_setting("subjects", DEFAULT_SUBJECTS)).split(",") if s.strip()]

def som(n): return f"{int(n):,}".replace(",", " ") + " so'm"

async def get_plans():
    plans = await get_setting("plans", DEFAULT_PLANS)
    if not plans or any("price" not in p for p in plans): plans = DEFAULT_PLANS
    return [dict(p) for p in plans]

async def grant_premium(uid, days):
    u = await q("SELECT premium_until FROM users WHERE tg_id=?", (uid,), one=True)
    until = max(int(time.time()), (u or {}).get("premium_until") or 0) + days * 86400
    await q("UPDATE users SET premium_until=? WHERE tg_id=?", (until, uid), write=True)
    bonus = guide_bonus(days)
    if bonus == "all":
        await q("UPDATE users SET guide_all_until=GREATEST(COALESCE(guide_all_until,0), ?) WHERE tg_id=?", (until, uid), write=True)
    elif bonus:
        await q("UPDATE users SET guide_quota=COALESCE(guide_quota,0)+? WHERE tg_id=?", (bonus, uid), write=True)
    return until

async def all_admins():
    return sorted(SUPER_ADMINS | {x["tg_id"] for x in await q("SELECT tg_id FROM admins")})

def is_prem(u): return (u.get("premium_until") or 0) > time.time()
def fmt(ts): return time.strftime("%d.%m.%Y", time.localtime(ts)) if ts else "—"
def day_start():
    t = time.localtime(); return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))

async def safe_edit(msg, text, kb=None):
    try:
        await msg.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e): raise

# ───────────── Referal va majburiy kanal yordamchilari ─────────────
_me = None
_sub_ok = {}   # tg_id -> a'zolik tekshirilgan vaqt (60 soniya keshi)

async def bot_username():
    global _me
    if _me is None: _me = await bot.me()
    return _me.username

async def ref_stats(uid):
    """(taklif qilinganlar, ishlatilgan bonus, ball balansi, mavjud bonus mocklar)"""
    n = (await q("SELECT COUNT(*) c FROM users WHERE ref_by=?", (uid,), one=True))["c"]
    u = await q("SELECT bonus_used FROM users WHERE tg_id=?", (uid,), one=True) or {}
    used = u.get("bonus_used") or 0
    balance = max(0, n - used * REF_NEED)
    return n, used, balance, balance // REF_NEED

async def use_bonus(uid):
    """Bitta bonus mockni atomik sarflaydi. Bonus bo'lmasa False."""
    return await qrc("UPDATE users SET bonus_used=COALESCE(bonus_used,0)+1 WHERE tg_id=? AND "
                     "COALESCE(bonus_used,0) < (SELECT COUNT(*) FROM users r WHERE r.ref_by=users.tg_id)/?",
                     (uid, REF_NEED)) > 0

async def missing_channels(uid):
    out = []
    for ch in await get_setting("channels", []):
        try:
            mem = await bot.get_chat_member(ch["id"], uid)
            ok = mem.status in ("creator", "administrator", "member") or \
                 (mem.status == "restricted" and getattr(mem, "is_member", False))
        except Exception as e:   # bot kanalda admin emas va hokazo — foydalanuvchini bloklamaymiz
            logging.warning("a'zolikni tekshirib bo'lmadi %s: %s", ch.get("id"), e); ok = True
        if not ok: out.append(ch)
    return out

async def ensure_subs(event):
    """Majburiy kanallarga a'zo bo'lmagan bo'lsa, taklif yuboradi va False qaytaradi."""
    uid = event.from_user.id
    if await is_admin(uid): return True
    if not await get_setting("channels", []): return True
    if _sub_ok.get(uid, 0) > time.time() - 60: return True
    miss = await missing_channels(uid)
    if not miss:
        _sub_ok[uid] = time.time(); return True
    b = InlineKeyboardBuilder()
    for ch in miss: b.button(text=f"📢 {ch['title']}", url=ch["link"])
    b.button(text="✅ Tekshirish", callback_data="chk"); b.adjust(1)
    msg = event
    if isinstance(event, CallbackQuery):
        msg = event.message; await event.answer()
    await msg.answer("Botdan foydalanish uchun quyidagi kanallarga a'zo bo'ling, so'ng «✅ Tekshirish» tugmasini bosing:",
                     reply_markup=b.as_markup())
    return False

# ───────────── Fayl-test: javoblarni o'qish va tekshirish ─────────────
_ITEM = re.compile(r"(\d+)\s*[-.):=]?\s*([A-Fa-f])(?![A-Za-z])[\s,;]*")
_LINE_FULL = re.compile(r"(?:\s*\d+\s*[-.):=]?\s*[A-Fa-f](?![A-Za-z])[\s,;]*)+")
_LINE_W = re.compile(r"^\s*(\d+)\s*[-.):=]\s*(.+?)\s*$")

def parse_ans(text):
    """«1-A 2-B 3-C», «1A2B3C», «ABCD…» va alohida qatordagi yozma javoblar («36-12.5») ni {raqam: javob} ga o'giradi."""
    out, t = {}, (text or "").strip()
    if t and re.fullmatch(r"[A-Fa-f\s,;]+", t):   # faqat harflar: 1 dan ketma-ket
        for i, ch in enumerate(re.sub(r"[\s,;]", "", t), 1): out[i] = ch.upper()
        return out
    for line in t.splitlines():
        if not line.strip(): continue
        if _LINE_FULL.fullmatch(line):
            for n, ch in _ITEM.findall(line): out[int(n)] = ch.upper()
        else:
            mw = _LINE_W.match(line)
            if mw: out[int(mw.group(1))] = mw.group(2)
    return out

def _norm(s):
    s = str(s).strip().lower()
    for a in "’ʻ‘`´": s = s.replace(a, "'")
    return re.sub(r"\s+", "", s).rstrip(".;")

def same_answer(user, key):
    """Foydalanuvchi javobi kalitdagi variantlardan biriga mosmi ('|' bilan ajratilgan variantlar, sonlar 0,5 = 0.5)."""
    u = _norm(user)
    if not u: return False
    for v in str(key).split("|"):
        k = _norm(v)
        if not k: continue
        if u == k: return True
        try:
            if abs(float(u.replace(",", ".")) - float(k.replace(",", "."))) < 1e-9: return True
        except ValueError: pass
    return False

def grade_file(key, given):
    """(to'g'ri, xato/javobsiz raqamlar, javobsizlar soni)"""
    score, wrong, blank = 0, [], 0
    for n in sorted(key, key=int):
        a = given.get(str(n))
        if a is None or str(a).strip() == "": blank += 1; wrong.append(int(n))
        elif same_answer(a, key[n]): score += 1
        else: wrong.append(int(n))
    return score, wrong, blank

async def send_long(target, text, limit=3800):
    msg = ""
    for line in text.split("\n"):
        if msg and len(msg) + len(line) + 1 > limit:
            await target.answer(msg); msg = ""
        msg += line + "\n"
    if msg.strip(): await target.answer(msg)

# ───────────── Klaviaturalar ─────────────
def kb(rows): return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=t) for t in r] for r in rows], resize_keyboard=True)
def main_kb(adm):
    rows = [["📝 Test yechish", "🏆 Reyting"], ["📅 Kunlik savol", "❌ Xatolarim"], ["📊 Natijalarim", "💎 Premium"],
            ["🎟 Promokod", "📖 Qo'llanmalar"], ["📚 Mavzular", "👥 Do'stlarni qo'shish"], ["👤 Profil", "❓ Yordam"] + (["⚙️ Admin panel"] if adm else [])]
    return kb(rows)
MENU = {"📝 Test yechish", "🏆 Reyting", "📊 Natijalarim", "💎 Premium", "👤 Profil", "⚙️ Admin panel",
        "📈 Statistika", "👥 Foydalanuvchilar", "📚 Mocklar", "📣 Xabar yuborish", "🔧 Sozlamalar", "⬅️ Asosiy menyu",
        "👥 Do'stlarni qo'shish", "📢 Majburiy kanal", "📖 Qo'llanmalar", "📖 Qo'llanma boshqaruvi", "📅 Kunlik savol", "❌ Xatolarim", "📉 Savol statistikasi", "🎟 Promokod", "📣 Rassilka", "📥 Excel eksport", "❓ Yordam"}
ADMIN_KB = kb([["📈 Statistika", "👥 Foydalanuvchilar"], ["📚 Mocklar", "📖 Qo'llanma boshqaruvi"], ["✏️ Mavzu qo'shish", "❓ Savol qo'shish"],
               ["📢 Majburiy kanal", "📣 Rassilka"], ["📉 Savol statistikasi"], ["📥 Excel eksport"], ["🔧 Sozlamalar", "⬅️ Asosiy menyu"]])

async def show_main(m: Message, text="Asosiy menyu 👇"):
    await m.answer(text, reply_markup=main_kb(await is_admin(m.chat.id)))

class IsAdmin(BaseFilter):
    async def __call__(self, event): return await is_admin(event.from_user.id)

class Reg(StatesGroup):
    first = State(); last = State(); phone = State()
class U(StatesGroup):
    answer = State()
class Pay(StatesGroup):
    receipt = State()
class A(StatesGroup):
    search = State(); add_q = State(); bc = State(); subj = State(); plans = State(); adm_add = State(); adm_del = State()
    price = State(); card = State(); mock_title = State(); mock_time = State(); chan_add = State()
    m_file = State(); m_key = State()
    g_title = State(); g_descr = State(); g_price = State(); g_file = State(); g_pedit = State(); g_refile = State()

class RegMW(BaseMiddleware):
    async def __call__(self, handler, event, data):
        st = await data["state"].get_state() if "state" in data else None
        if st and st.startswith("Reg:"): return await handler(event, data)
        if isinstance(event, Message) and (event.text or "").startswith("/start"): return await handler(event, data)
        u = await q("SELECT * FROM users WHERE tg_id=?", (event.from_user.id,), one=True)
        if not u or u["banned"]:
            txt = "Boshlash uchun /start bosing." if not u else "Hisobingiz bloklangan. Admin bilan bog'laning."
            if isinstance(event, Message): await event.answer(txt)
            else: await event.answer(txt, show_alert=True)
            return
        data["u"] = u
        if not (isinstance(event, CallbackQuery) and event.data == "chk"):
            if not await ensure_subs(event): return
        return await handler(event, data)

router.message.outer_middleware(RegMW())
router.callback_query.outer_middleware(RegMW())

# ───────────── Ro'yxatdan o'tish ─────────────
@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    if await q("SELECT 1 FROM users WHERE tg_id=?", (m.from_user.id,), one=True):
        if not await ensure_subs(m): return
        return await show_main(m, "Xush kelibsiz! 👇")
    parts = (m.text or "").split(maxsplit=1)
    ref = int(parts[1][4:]) if len(parts) == 2 and parts[1].startswith("ref_") and parts[1][4:].isdigit() else None
    await state.set_state(Reg.first); await state.update_data(ref=ref)
    await m.answer("Assalomu alaykum! Huquqshunoslikka tayyorlov botiga xush kelibsiz.\n\n"
                   "Ro'yxatdan o'tish uchun ismingizni yozing:", reply_markup=ReplyKeyboardRemove())

@router.message(Reg.first, F.text)
async def reg_first(m: Message, state: FSMContext):
    v = m.text.strip()
    if not 2 <= len(v) <= 40: return await m.answer("Ismni to'g'ri yozing (2-40 belgi).")
    await state.update_data(first=v); await state.set_state(Reg.last)
    await m.answer("Endi familiyangizni yozing:")

@router.message(Reg.last, F.text)
async def reg_last(m: Message, state: FSMContext):
    v = m.text.strip()
    if not 2 <= len(v) <= 40: return await m.answer("Familiyani to'g'ri yozing (2-40 belgi).")
    await state.update_data(last=v); await state.set_state(Reg.phone)
    await m.answer("Oxirgi qadam: pastdagi tugma orqali telefon raqamingizni yuboring.",
                   reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📱 Raqamni yuborish", request_contact=True)]],
                                                    resize_keyboard=True, one_time_keyboard=True))

@router.message(Reg.phone, F.contact)
async def reg_phone(m: Message, state: FSMContext):
    if m.contact.user_id != m.from_user.id:
        return await m.answer("Iltimos, o'zingizning raqamingizni yuboring (tugmani bosing).")
    d = await state.get_data()
    ph = m.contact.phone_number; ph = ph if ph.startswith("+") else "+" + ph
    ref = d.get("ref")
    if ref == m.from_user.id or not ref or not await q("SELECT 1 FROM users WHERE tg_id=?", (ref,), one=True):
        ref = None
    await q("INSERT OR REPLACE INTO users(tg_id,first_name,last_name,phone,username,created,ref_by) "
            "VALUES(?,?,?,?,?,COALESCE((SELECT created FROM users WHERE tg_id=?),?),?)",
            (m.from_user.id, d["first"], d["last"], ph, m.from_user.username, m.from_user.id, int(time.time()), ref), write=True)
    await state.clear()
    if ref:
        n, used, balance, avail = await ref_stats(ref)
        note = f"🎉 Do'stingiz {d['first']} botga qo'shildi! +1 ball. Balans: {balance} ball."
        if balance and balance % REF_NEED == 0:
            note += f"\n🎁 Sizga {avail} ta bonus mock ochildi!"
        try: await bot.send_message(ref, note)
        except Exception: pass
    await show_main(m, "✅ Ro'yxatdan o'tdingiz! Menyudan tanlang 👇")
    await ensure_subs(m)

@router.message(Reg.phone)
async def reg_phone_bad(m: Message):
    await m.answer("Raqamni yozmang, pastdagi «📱 Raqamni yuborish» tugmasini bosing.")

# ───────────── Foydalanuvchi: fanlar va mocklar ─────────────
@router.message(F.text == "⬅️ Asosiy menyu")
async def back(m: Message, state: FSMContext):
    await state.clear(); await show_main(m)

async def subjects_markup():
    b = InlineKeyboardBuilder()
    for i, s in enumerate(await subjects()): b.button(text=s, callback_data=f"s:{i}")
    b.adjust(1); return b.as_markup()

@router.message(F.text == "📝 Test yechish")
async def test_menu(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("📚 Fanni tanlang:", reply_markup=await subjects_markup())

@router.callback_query(F.data == "sub")
async def back_subjects(c: CallbackQuery):
    await c.answer(); await safe_edit(c.message, "📚 Fanni tanlang:", await subjects_markup())

async def buy_kb():
    b = InlineKeyboardBuilder()
    for i, p in enumerate(await get_plans()):
        b.button(text=f"💎 {p['title']} — {som(p['price'])}", callback_data=f"buy:{i}")
    b.adjust(1); return b.as_markup()

async def used_in_subject(uid, subject):
    r = await q("SELECT COUNT(*) c FROM attempts a JOIN mocks m ON m.id=a.mock_id WHERE a.tg_id=? AND m.subject=?",
                (uid, subject), one=True)
    return r["c"]

async def mock_list_view(uid, u, subject):
    mocks = await q("SELECT m.*, " + NSQL + " AS n FROM mocks m "
                    "WHERE m.subject=? AND m.status='live' ORDER BY m.id", (subject,))
    prem = is_prem(u)
    used = 0 if prem else await used_in_subject(uid, subject)
    avail = 0 if prem else (await ref_stats(uid))[3]
    best = {r["mock_id"]: r for r in await q(
        "SELECT mock_id, MAX(score) AS s, MAX(total) AS t FROM attempts WHERE tg_id=? AND status='done' GROUP BY mock_id", (uid,))}
    running = {r["mock_id"] for r in await q(
        "SELECT mock_id FROM attempts WHERE tg_id=? AND status='run' AND deadline>?", (uid, int(time.time())))}
    b = InlineKeyboardBuilder()
    for m in mocks:
        base = f"{'📄 ' if m['akey'] else ''}{m['title']} · {KINDS.get(m['kind'], '')} · {m['n']} savol · {m['minutes']} daq"
        if m["id"] in running: label = "▶️ " + base
        elif m["id"] in best: label = f"✅ {m['title']} · {best[m['id']]['s']}/{best[m['id']]['t']}"
        elif used >= 1: label = ("🎁 " if avail else "🔒 ") + base
        else: label = base
        b.button(text=label, callback_data=f"m:{m['id']}")
    b.button(text="⬅️ Fanlar", callback_data="sub")
    b.adjust(1)
    if not mocks:
        text = f"📚 {subject}\n\nBu fanda hozircha mock yo'q. Tez orada qo'shiladi."
    else:
        text = f"📚 {subject}\n\nMockni tanlang:"
        if not prem:
            text += "\n\nℹ️ Bepul rejada har fandan 1 ta mock yechish mumkin. Barcha mocklar uchun 💎 Premium."
    return text, b.as_markup()

@router.callback_query(F.data.startswith("s:"))
async def pick_subject(c: CallbackQuery, u):
    subs = await subjects(); i = int(c.data[2:]); await c.answer()
    if i >= len(subs): return
    text, k = await mock_list_view(c.from_user.id, u, subs[i])
    await safe_edit(c.message, text, k)

@router.callback_query(F.data.startswith("m:"))
async def mock_detail(c: CallbackQuery, u):
    mid = int(c.data[2:]); uid = c.from_user.id; await c.answer()
    m = await q("SELECT m.*, " + NSQL + " AS n FROM mocks m "
                "WHERE m.id=? AND m.status='live'", (mid,), one=True)
    if not m: return await safe_edit(c.message, "Bu mock topilmadi yoki yopilgan.")
    run = await q("SELECT 1 FROM attempts WHERE tg_id=? AND mock_id=? AND status='run' AND deadline>?",
                  (uid, mid, int(time.time())), one=True)
    prem = is_prem(u)
    locked = (not prem) and (await used_in_subject(uid, m["subject"])) >= 1 and not run and not await extras3.owns_mock(uid, mid)
    info = (f"📝 {m['title']}\n📚 Fan: {m['subject']}\n🏷 Turi: {KINDS.get(m['kind'], '')}\n"
            f"❓ Savollar: {m['n']}\n⏱ Vaqt: {m['minutes']} daqiqa")
    if m["akey"]:
        info += ("\n📄 Fayl test: «Boshlash» bosilganda fayl yuboriladi. Uni yechib, javoblarni shu yerga yozing "
                 "(yopiq va yozma javoblar tekshiriladi).")
    b = InlineKeyboardBuilder()
    if locked:
        avail = (await ref_stats(uid))[3]
        if avail:
            text = (info + f"\n\n🔒 Bu fandagi bepul mockni ishlatgansiz, lekin sizda 🎁 {avail} ta bonus mock bor.\n"
                    "Boshlasangiz 1 ta bonus sarflanadi.")
            b.button(text="🎁 Bonus bilan boshlash", callback_data=f"go:{mid}")
        else:
            text = (info + "\n\n🔒 Bepul rejada har fandan faqat 1 ta mock yechish mumkin. Bu fandagi bepul mockni ishlatgansiz.\n"
                    f"💎 Premium bilan barcha mocklar ochiladi.\n👥 Yoki {REF_NEED} ta do'st taklif qiling — 1 ta bonus mock olasiz.")
        for i, p in enumerate(await get_plans()):
            b.button(text=f"💎 {p['title']} — {som(p['price'])}", callback_data=f"buy:{i}")
        if not avail: b.button(text="👥 Do'st taklif qilish", callback_data="refinfo")
        if m.get("price"): b.button(text=f"🛒 Shu mockni sotib olish — {som(m['price'])}", callback_data=f"mb:{mid}")
    else:
        if run: text = info + "\n\n▶️ Sizda boshlangan urinish bor, davom ettirishingiz mumkin."
        else:
            text = info + "\n\nBoshlaganingizdan so'ng vaqt to'xtamaydi. Tayyor bo'lsangiz «Boshlash» ni bosing."
            if not prem: text += "\nℹ️ Bu sizning bepul mockingiz bo'ladi (har fandan 1 ta)."
        b.button(text="▶️ Davom ettirish" if run else "▶️ Boshlash", callback_data=f"go:{mid}")
    b.button(text="⬅️ Orqaga", callback_data=f"bk:{mid}")
    b.adjust(1)
    await safe_edit(c.message, text, b.as_markup())

@router.callback_query(F.data.startswith("bk:"))
async def mock_back(c: CallbackQuery, u):
    m = await q("SELECT subject FROM mocks WHERE id=?", (int(c.data[3:]),), one=True); await c.answer()
    if not m: return
    text, k = await mock_list_view(c.from_user.id, u, m["subject"]); await safe_edit(c.message, text, k)

# ───────────── Mock yechish ─────────────
async def begin_attempt(uid, u, mid):
    """(urinish, xato) qaytaradi. Boshlangan urinish bo'lsa, shuni davom ettiradi."""
    m = await q("SELECT * FROM mocks WHERE id=? AND status='live'", (mid,), one=True)
    if not m: return None, "Mock topilmadi yoki yopilgan"
    now = int(time.time())
    run = await q("SELECT * FROM attempts WHERE tg_id=? AND mock_id=? AND status='run' ORDER BY id DESC LIMIT 1",
                  (uid, mid), one=True)
    if run and run["deadline"] > now: return run, None
    if run: await finish_attempt(run["id"])
    filemode = bool(m.get("akey"))
    qids = [] if filemode else [r["id"] for r in await q("SELECT id FROM questions WHERE mock_id=? ORDER BY id", (mid,))]
    if not qids and not filemode: return None, "Bu mockda savol yo'q"
    if not m["minutes"]: return None, "Mock vaqti belgilanmagan"
    if not is_prem(u) and await used_in_subject(uid, m["subject"]) >= 1 and not await extras3.owns_mock(uid, mid):
        if not await use_bonus(uid): return None, "locked"   # bepul limit tugagan: bonus sarflanadi
    aid = await q("INSERT INTO attempts(tg_id,mock_id,started,deadline,status,qids,answers,cur) VALUES(?,?,?,?,?,?,?,0)",
                  (uid, mid, now, now + m["minutes"] * 60, "run", json.dumps(qids),
                   "{}" if filemode else json.dumps([-1] * len(qids))), write=True)
    return await q("SELECT * FROM attempts WHERE id=?", (aid,), one=True), None

async def attempt_view(att, qi):
    qs = json.loads(att["qids"]); ans = json.loads(att["answers"])
    x = await q("SELECT * FROM questions WHERE id=?", (qs[qi],), one=True) or \
        {"text": "(bu savol o'chirilgan)", "a": "—", "b": "—", "c": "—", "d": "—"}
    m = await q("SELECT * FROM mocks WHERE id=?", (att["mock_id"],), one=True) or {"title": "Mock", "kind": "dtm"}
    x, pm = extras5.shuf(x, f"a{att['id']}:{qs[qi]}", att["id"])
    left = max(0, att["deadline"] - int(time.time()))
    done = sum(1 for a in ans if a >= 0)
    text = (f"📝 {m['title']} · {KINDS.get(m['kind'], '')}\n⏳ Qoldi: {left // 60} daq {left % 60:02d} s · Belgilangan: {done}/{len(qs)}\n\n"
            f"Savol {qi + 1}/{len(qs)}\n{x['text']}\n\nA) {x['a']}\nB) {x['b']}\nC) {x['c']}\nD) {x['d']}")
    b = InlineKeyboardBuilder()
    for i, L in enumerate("ABCD"):
        b.button(text=("✅ " if ans[qi] == pm[i] else "") + L, callback_data=f"ans:{att['id']}:{qi}:{i}")
    b.button(text="⬅️", callback_data=f"nav:{att['id']}:{max(qi - 1, 0)}")
    b.button(text="🔢 Savollar", callback_data=f"grid:{att['id']}")
    b.button(text="➡️", callback_data=f"nav:{att['id']}:{min(qi + 1, len(qs) - 1)}")
    b.button(text="🏁 Yakunlash", callback_data=f"fin:{att['id']}")
    if x.get("photo"):
        b.button(text="🖼 Rasmni ko'rish", callback_data=f"qi:{x['id']}")
        text += "\n\n🖼 Bu savolda rasm bor."
    b.adjust(4, 3, 1, 1)
    return text, b.as_markup()

async def finish_attempt(aid):
    att = await q("SELECT * FROM attempts WHERE id=?", (aid,), one=True)
    if not att or att["status"] != "run": return None
    mk = await q("SELECT * FROM mocks WHERE id=?", (att["mock_id"],), one=True)
    wrong_list = None
    if mk and mk.get("akey"):   # fayl-test: javob kaliti bo'yicha tekshirish
        key = json.loads(mk["akey"]); given = json.loads(att["answers"] or "{}")
        if not isinstance(given, dict): given = {}
        score, wrong_list, blank = grade_file(key, given)
        total = len(key)
    else:
        qids = json.loads(att["qids"]); ans = json.loads(att["answers"])
        rows = {}
        if qids:
            rows = {r["id"]: r for r in await q(
                f"SELECT id, correct FROM questions WHERE id IN ({','.join('?' * len(qids))})", qids)}
        score = sum(1 for qid, a in zip(qids, ans) if a >= 0 and qid in rows and rows[qid]["correct"] == a)
        blank = sum(1 for a in ans if a < 0)
        total = len(qids)
    fin = min(int(time.time()), att["deadline"])
    if not await qrc("UPDATE attempts SET status='done', finished=?, score=?, total=? WHERE id=? AND status='run'",
                     (fin, score, total, aid)):
        return None   # boshqa joyda allaqachon yakunlangan
    await extras.record_results(att)
    u = await q("SELECT * FROM users WHERE tg_id=?", (att["tg_id"],), one=True) or {}
    m = await q("SELECT * FROM mocks WHERE id=?", (att["mock_id"],), one=True) or {"title": "Mock"}
    dur = fin - att["started"]
    pct = round(score / total * 100) if total else 0
    text = (f"🏁 Natija — {m['title']}\n\n✅ To'g'ri: {score}/{total} ({pct}%)\n❌ Xato: {total - score - blank}\n"
            f"➖ Belgilanmagan: {blank}\n⏱ Sarflangan vaqt: {dur // 60} daq {dur % 60:02d} s")
    if wrong_list:
        text += "\n\n❌ Xato yoki javobsiz savollar: " + ", ".join(map(str, wrong_list))
    text += await extras2.percentile_line(att["mock_id"], att["tg_id"], score)
    b = InlineKeyboardBuilder()
    if is_prem(u):
        b.button(text="📖 Xatolar tahlili", callback_data=f"rev:{aid}")
    else:
        text += ("\n\n💎 Xatolar tahlili, izohlar va boshqa mocklar Premium'da ochiladi. "
                 "Bepul rejada har fandan faqat 1 ta mock yechiladi.")
        for i, p in enumerate(await get_plans()):
            b.button(text=f"💎 {p['title']} — {som(p['price'])}", callback_data=f"buy:{i}")
    b.button(text="🏆 Reyting", callback_data="rtn:all")
    b.adjust(1)
    return {"tg_id": att["tg_id"], "text": text, "kb": b.as_markup(), "score": score, "total": total}

async def expire_due():
    out = []
    for r in await q("SELECT id FROM attempts WHERE status='run' AND deadline<=?", (int(time.time()),)):
        res = await finish_attempt(r["id"])
        if res: out.append(res)
    return out

async def watcher():
    while True:
        try:
            for res in await expire_due():
                try: await bot.send_message(res["tg_id"], "⏰ Vaqt tugadi!\n\n" + res["text"], reply_markup=res["kb"])
                except Exception: pass
        except Exception:
            logging.exception("watcher")
        await asyncio.sleep(20)

async def get_att(c: CallbackQuery, aid):
    att = await q("SELECT * FROM attempts WHERE id=?", (aid,), one=True)
    if not att or att["tg_id"] != c.from_user.id:
        await c.answer("Topilmadi", show_alert=True); return None
    if att["status"] != "run":
        await c.answer("Bu mock yakunlangan", show_alert=True); return None
    if int(time.time()) >= att["deadline"]:
        res = await finish_attempt(att["id"])
        await c.answer("⏰ Vaqt tugadi")
        if res: await safe_edit(c.message, "⏰ Vaqt tugadi!\n\n" + res["text"], res["kb"])
        return None
    return att

@router.callback_query(F.data.startswith("go:"))
async def go_mock(c: CallbackQuery, u, state: FSMContext):
    att, err = await begin_attempt(c.from_user.id, u, int(c.data[3:]))
    if err == "locked":
        return await c.answer(f"🔒 Bepul limit tugadi. Premium oling yoki {REF_NEED} ta do'st taklif qilib bonus mock oling "
                              "(👥 Do'stlarni qo'shish).", show_alert=True)
    if err: return await c.answer(err, show_alert=True)
    await c.answer()
    mk = await q("SELECT * FROM mocks WHERE id=?", (att["mock_id"],), one=True)
    if mk and mk.get("akey"):   # fayl-test: faylni yuborib, javoblarni kutamiz
        left = max(0, att["deadline"] - int(time.time()))
        total = len(json.loads(mk["akey"]))
        await state.set_state(U.answer); await state.update_data(aid=att["id"])
        cap = (f"📄 {mk['title']} · {KINDS.get(mk['kind'], '')}\n❓ Savollar: {total}\n⏳ Qoldi: {left // 60} daq {left % 60:02d} s\n\n"
               "Faylni yeching va javoblarni shu yerga yozib yuboring:\n"
               "• Yopiq: 1-A 2-B 3-C 4-D (yoki 1A 2B 3C)\n"
               "• Yozma javob alohida qatorda: 36-12.5\n"
               "Bir necha xabar qilib yuborishingiz mumkin. Oxirida «🏁 Topshirish» ni bosing. "
               "Vaqt tugasa, yuborganlaringiz hisoblanadi.")
        try:
            await c.message.answer_document(mk["file_id"], caption=cap)
        except Exception:
            await c.message.answer(cap + "\n\n⚠️ Faylni yuborib bo'lmadi, admin bilan bog'laning.")
        return
    text, k = await attempt_view(att, att["cur"])
    await safe_edit(c.message, text, k)

@router.message(U.answer, F.text, ~F.text.in_(MENU))
async def file_answers(m: Message, state: FSMContext, u):
    aid = (await state.get_data()).get("aid")
    att = await q("SELECT * FROM attempts WHERE id=? AND tg_id=?", (aid, m.from_user.id), one=True)
    if not att or att["status"] != "run":
        await state.clear(); return await m.answer("Bu urinish yakunlangan. «📝 Test yechish» dan davom eting.")
    if int(time.time()) >= att["deadline"]:
        res = await finish_attempt(att["id"]); await state.clear()
        return await m.answer("⏰ Vaqt tugadi!\n\n" + res["text"], reply_markup=res["kb"]) if res else None
    mk = await q("SELECT * FROM mocks WHERE id=?", (att["mock_id"],), one=True)
    key = json.loads(mk["akey"]) if mk and mk.get("akey") else {}
    new = parse_ans(m.text)
    if not new:
        return await m.answer("Javoblarni o'qib bo'lmadi. Masalan:\n1-A 2-B 3-C 4-D\n36-12.5\nyoki ketma-ket: ABCDABCD")
    given = json.loads(att["answers"] or "{}")
    if not isinstance(given, dict): given = {}
    used = unknown = 0
    for n, a in new.items():
        if str(n) in key: given[str(n)] = a; used += 1
        else: unknown += 1
    await q("UPDATE attempts SET answers=? WHERE id=?", (json.dumps(given, ensure_ascii=False), att["id"]), write=True)
    left = max(0, att["deadline"] - int(time.time()))
    t = f"✅ {used} ta javob qabul qilindi. Jami: {len(given)}/{len(key)}.\n⏳ Qoldi: {left // 60} daq {left % 60:02d} s"
    if unknown: t += f"\n⚠️ {unknown} ta raqam testda yo'q (e'tiborga olinmadi)."
    t += "\nYana javob yuborishingiz yoki topshirishingiz mumkin."
    b = InlineKeyboardBuilder()
    b.button(text="🏁 Topshirish", callback_data=f"fin2:{att['id']}")
    b.button(text="🗑 Javoblarni tozalash", callback_data=f"fclr:{att['id']}"); b.adjust(1)
    await m.answer(t, reply_markup=b.as_markup())

@router.message(U.answer, ~F.text.in_(MENU))
async def file_answers_other(m: Message):
    await m.answer("Javoblarni matn ko'rinishida yuboring. Masalan: 1-A 2-B 3-C")

@router.callback_query(F.data.startswith("fclr:"))
async def file_clear(c: CallbackQuery):
    att = await get_att(c, int(c.data[5:]))
    if not att: return
    await q("UPDATE attempts SET answers='{}' WHERE id=?", (att["id"],), write=True)
    await c.answer("Tozalandi"); await safe_edit(c.message, "🗑 Javoblar tozalandi. Qaytadan yuborishingiz mumkin.")

@router.callback_query(F.data.startswith("ans:"))
async def att_answer(c: CallbackQuery):
    _, aid, qi, ch = c.data.split(":"); aid, qi, ch = int(aid), int(qi), int(ch)
    att = await get_att(c, aid)
    if not att: return
    ans = json.loads(att["answers"])
    if not 0 <= qi < len(ans): return await c.answer()
    ch = await extras5.orig_index(att, qi, ch)
    ans[qi] = -1 if ans[qi] == ch else ch
    await q("UPDATE attempts SET answers=?, cur=? WHERE id=?", (json.dumps(ans), qi, aid), write=True)
    att["answers"] = json.dumps(ans); att["cur"] = qi
    await c.answer("✅ Belgilandi" if ans[qi] >= 0 else "Belgi olib tashlandi")
    text, k = await attempt_view(att, qi); await safe_edit(c.message, text, k)

@router.callback_query(F.data.startswith("nav:"))
async def att_nav(c: CallbackQuery):
    _, aid, qi = c.data.split(":"); aid, qi = int(aid), int(qi)
    att = await get_att(c, aid)
    if not att: return
    n = len(json.loads(att["qids"])); qi = max(0, min(qi, n - 1))
    await q("UPDATE attempts SET cur=? WHERE id=?", (qi, aid), write=True)
    att["cur"] = qi; await c.answer()
    text, k = await attempt_view(att, qi); await safe_edit(c.message, text, k)

@router.callback_query(F.data.startswith("grid:"))
async def att_grid(c: CallbackQuery):
    aid = int(c.data[5:]); att = await get_att(c, aid)
    if not att: return
    ans = json.loads(att["answers"]); left = max(0, att["deadline"] - int(time.time()))
    shown = min(len(ans), 90)
    b = InlineKeyboardBuilder()
    for i in range(shown):
        b.button(text=f"{i + 1}{'✅' if ans[i] >= 0 else ''}", callback_data=f"nav:{aid}:{i}")
    b.button(text="↩️ Savolga qaytish", callback_data=f"nav:{aid}:{att['cur']}")
    b.button(text="🏁 Yakunlash", callback_data=f"fin:{aid}")
    b.adjust(*([6] * ((shown + 5) // 6) + [1, 1]))
    await c.answer()
    await safe_edit(c.message, f"🔢 Savollar ro'yxati\n⏳ Qoldi: {left // 60} daq {left % 60:02d} s\n"
                               f"Belgilangan: {sum(1 for a in ans if a >= 0)}/{len(ans)}\n\nO'tish uchun raqamni bosing:",
                    b.as_markup())

@router.callback_query(F.data.startswith("fin:"))
async def att_fin(c: CallbackQuery):
    aid = int(c.data[4:]); att = await get_att(c, aid)
    if not att: return
    blank = sum(1 for a in json.loads(att["answers"]) if a < 0)
    b = InlineKeyboardBuilder()
    b.button(text="✅ Ha, yakunlash", callback_data=f"fin2:{aid}")
    b.button(text="↩️ Davom etish", callback_data=f"nav:{aid}:{att['cur']}")
    b.adjust(1); await c.answer()
    await safe_edit(c.message, f"🏁 Mockni yakunlaysizmi?\n\nBelgilanmagan savollar: {blank}\n"
                               "Yakunlagach javoblarni o'zgartirib bo'lmaydi.", b.as_markup())

@router.callback_query(F.data.startswith("fin2:"))
async def att_fin2(c: CallbackQuery, state: FSMContext):
    if await state.get_state() == U.answer.state: await state.clear()
    aid = int(c.data[5:]); att = await get_att(c, aid)
    if not att: return
    res = await finish_attempt(aid); await c.answer()
    if res: await safe_edit(c.message, res["text"], res["kb"])

@router.callback_query(F.data.startswith("rev:"))
async def review(c: CallbackQuery, u):
    aid = int(c.data[4:]); await c.answer()
    att = await q("SELECT * FROM attempts WHERE id=? AND tg_id=? AND status='done'", (aid, c.from_user.id), one=True)
    if not att: return
    if not is_prem(u):
        return await c.message.answer("💎 Xatolar tahlili faqat Premium'da.", reply_markup=await buy_kb())
    mk = await q("SELECT * FROM mocks WHERE id=?", (att["mock_id"],), one=True)
    if mk and mk.get("akey"):   # fayl-test tahlili: xato savollar va to'g'ri javoblar
        key = json.loads(mk["akey"]); given = json.loads(att["answers"] or "{}")
        lines = []
        for n in sorted(key, key=int):
            a = given.get(n)
            if a is not None and same_answer(a, key[n]): continue
            lines.append(f"{n}) Sizniki: {a if a not in (None, '') else '—'} → To'g'ri: {key[n].replace('|', ' yoki ')}")
        if not lines: return await c.message.answer("🎉 Xato yo'q, barcha javoblar to'g'ri!")
        return await send_long(c.message, "📖 Xatolar tahlili\n\n" + "\n".join(lines))
    qids = json.loads(att["qids"]); ans = json.loads(att["answers"])
    qs = {}
    if qids:
        qs = {r["id"]: r for r in await q(f"SELECT * FROM questions WHERE id IN ({','.join('?' * len(qids))})", qids)}
    parts = []
    for n, (qid, a) in enumerate(zip(qids, ans), 1):
        x = qs.get(qid)
        if not x or a == x["correct"]: continue
        x, pm = extras5.shuf(x, f"a{aid}:{qid}", aid)
        a = pm.index(a) if a >= 0 else a
        parts.append(f"{n}) {x['text']}\nSizning javobingiz: {'ABCD'[a] if a >= 0 else '—'}\n"
                     f"To'g'ri javob: {'ABCD'[x['correct']]}) {x['abcd'[x['correct']]]}"
                     + (f"\n💡 {x['explanation']}" if x["explanation"] else ""))
    if not parts: return await c.message.answer("🎉 Xato yo'q, barcha javoblar to'g'ri!")
    msg = ""
    for p in parts:
        if msg and len(msg) + len(p) + 2 > 3800:
            await c.message.answer(msg); msg = ""
        msg += p + "\n\n"
    if msg: await c.message.answer(msg)

# ───────────── Natijalar, profil, Premium ─────────────
@router.message(F.text == "📊 Natijalarim")
async def results(m: Message, state: FSMContext):
    await state.clear()
    rows = await q("SELECT a.score, a.total, a.finished, m.title, m.subject FROM attempts a "
                   "JOIN mocks m ON m.id=a.mock_id WHERE a.tg_id=? AND a.status='done' ORDER BY a.id DESC", (m.from_user.id,))
    if not rows: return await m.answer("Hali mock yechmadingiz. «📝 Test yechish» ni bosing.")
    tot = sum(r["total"] for r in rows); ok = sum(r["score"] for r in rows)
    t = f"📊 Yechilgan mocklar: {len(rows)}\n✅ O'rtacha natija: {round(ok / tot * 100) if tot else 0}%\n\nOxirgi natijalar:\n"
    t += "\n".join(f"• {r['subject']} · {r['title']}: {r['score']}/{r['total']} "
                   f"({round(r['score'] / r['total'] * 100) if r['total'] else 0}%) — {fmt(r['finished'])}" for r in rows[:10])
    await m.answer(t)

@router.message(F.text == "👤 Profil")
async def profile(m: Message, state: FSMContext, u):
    await state.clear()
    st = "💎 Premium: " + fmt(u["premium_until"]) + " gacha" if is_prem(u) else "Bepul reja"
    allacc, quota = await guide_access(m.from_user.id)
    if allacc: st += "\n📖 Barcha qo'llanmalar ochiq"
    elif quota: st += f"\n🎁 Bepul qo'llanma huquqi: {quota} ta"
    await m.answer(f"👤 {u['first_name']} {u['last_name']}\n📱 {u['phone']}\n{st}")

@router.message(F.text == "💎 Premium")
async def premium(m: Message, state: FSMContext, u):
    await state.clear()
    s = f"Faol: {fmt(u['premium_until'])} gacha\n\n" if is_prem(u) else ""
    await m.answer(f"💎 Premium\n\n{s}• Barcha fanlarning barcha mocklari\n• Mocklarni istalgancha qayta yechish\n"
                   "• Xatolar tahlili va izohlar\n\n🎁 Qo'llanma bonuslari:\n" + tiers_text() +
                   "\n\nBepul rejada har fandan faqat 1 ta mock yechiladi. Tarifni tanlang:",
                   reply_markup=await buy_kb())

# ───────────── Qo'llanmalar (foydalanuvchi) ─────────────
async def give_guide(uid, gid):
    """Qo'llanmani foydalanuvchiga biriktiradi va faylni yuboradi."""
    g = await q("SELECT * FROM guides WHERE id=?", (gid,), one=True)
    if not g: return
    await q("INSERT OR IGNORE INTO user_guides(tg_id,guide_id,ts) VALUES(?,?,?)", (uid, gid, int(time.time())), write=True)
    try:
        await bot.send_document(uid, g["file_id"], caption=f"📖 {g['title']}\n\nXaridingiz uchun rahmat! Omad tilaymiz 🍀")
    except Exception:
        try: await bot.send_message(uid, f"📖 {g['title']} sotib olindi, lekin faylni yuborib bo'lmadi. Admin bilan bog'laning.")
        except Exception: pass

async def guide_access(uid):
    """(hamma qo'llanma ochiqmi, qolgan bepul huquqlar soni)"""
    u = await q("SELECT guide_quota, guide_all_until FROM users WHERE tg_id=?", (uid,), one=True) or {}
    return (u.get("guide_all_until") or 0) > time.time(), u.get("guide_quota") or 0

async def owns_guide(uid, g):
    if g["price"] <= 0 or await is_admin(uid): return True
    if await q("SELECT 1 FROM user_guides WHERE tg_id=? AND guide_id=?", (uid, g["id"]), one=True): return True
    return (await guide_access(uid))[0]

async def guides_view(uid):
    gs = await q("SELECT * FROM guides WHERE active=1 ORDER BY id")
    owned = {r["guide_id"] for r in await q("SELECT guide_id FROM user_guides WHERE tg_id=?", (uid,))}
    allacc, quota = await guide_access(uid)
    if not gs: return "📖 Qo'llanmalar\n\nHozircha qo'llanma yo'q. Tez orada qo'shiladi.", None
    b = InlineKeyboardBuilder()
    for g in gs:
        price = "bepul" if g["price"] <= 0 else som(g["price"])
        have = allacc or g["id"] in owned
        b.button(text=f"✅ {g['title']}" if have else f"📖 {g['title']} — {price}", callback_data=f"gv:{g['id']}")
    b.adjust(1)
    text = "📖 Qo'llanmalar\n\nKerakli qo'llanmani tanlang. ✅ — sizda bor."
    if allacc: text += "\n\n💎 Premium: barcha qo'llanmalar siz uchun bepul."
    elif quota: text += f"\n\n🎁 Sizda {quota} ta bepul qo'llanma huquqi bor. Qo'llanmani tanlab, «Bepul olish» ni bosing."
    return text, b.as_markup()

@router.message(F.text == "📖 Qo'llanmalar")
async def guides_menu(m: Message, state: FSMContext):
    await state.clear()
    t, k = await guides_view(m.from_user.id); await m.answer(t, reply_markup=k)

@router.callback_query(F.data == "gl")
async def guides_back(c: CallbackQuery):
    await c.answer(); t, k = await guides_view(c.from_user.id); await safe_edit(c.message, t, k)

@router.callback_query(F.data.startswith("gv:"))
async def guide_detail(c: CallbackQuery):
    g = await q("SELECT * FROM guides WHERE id=? AND active=1", (int(c.data[3:]),), one=True); await c.answer()
    if not g: return await safe_edit(c.message, "Bu qo'llanma topilmadi.")
    own = await owns_guide(c.from_user.id, g)
    quota = (await guide_access(c.from_user.id))[1]
    text = f"📖 {g['title']}\n\n{g['descr'] or ''}\n\n💰 Narxi: {'bepul' if g['price'] <= 0 else som(g['price'])}"
    b = InlineKeyboardBuilder()
    if own: b.button(text="📥 Yuklab olish", callback_data=f"gd:{g['id']}")
    else:
        if quota > 0: b.button(text=f"🎁 Bepul olish (qoldi: {quota})", callback_data=f"gq:{g['id']}")
        b.button(text=f"💳 Sotib olish — {som(g['price'])}", callback_data=f"gb:{g['id']}")
    b.button(text="⬅️ Orqaga", callback_data="gl"); b.adjust(1)
    await safe_edit(c.message, text, b.as_markup())

@router.callback_query(F.data.startswith("gq:"))
async def guide_claim(c: CallbackQuery):
    uid = c.from_user.id
    g = await q("SELECT * FROM guides WHERE id=? AND active=1", (int(c.data[3:]),), one=True)
    if not g: return await c.answer("Topilmadi", show_alert=True)
    if await owns_guide(uid, g):
        await c.answer()
        return await c.message.answer_document(g["file_id"], caption=f"📖 {g['title']}")
    # atomik: huquq bo'lsagina 1 ta kamaytiradi
    if not await qrc("UPDATE users SET guide_quota=guide_quota-1 WHERE tg_id=? AND COALESCE(guide_quota,0)>0", (uid,)):
        return await c.answer("Bepul qo'llanma huquqingiz qolmagan. Sotib olishingiz mumkin.", show_alert=True)
    await c.answer("🎁 Qo'llanma bepul ochildi!")
    await give_guide(uid, g["id"])
    left = (await guide_access(uid))[1]
    await c.message.answer(f"🎁 Bonus ishlatildi. Qolgan bepul huquqlar: {left} ta.")
    t, k = await guides_view(uid); await safe_edit(c.message, t, k)

@router.callback_query(F.data.startswith("gd:"))
async def guide_download(c: CallbackQuery):
    g = await q("SELECT * FROM guides WHERE id=?", (int(c.data[3:]),), one=True)
    if not g or not await owns_guide(c.from_user.id, g): return await c.answer("Avval sotib oling", show_alert=True)
    await c.answer()
    try: await c.message.answer_document(g["file_id"], caption=f"📖 {g['title']}")
    except Exception: await c.message.answer("Faylni yuborib bo'lmadi. Admin bilan bog'laning.")

@router.callback_query(F.data.startswith("gb:"))
async def guide_buy(c: CallbackQuery, state: FSMContext):
    g = await q("SELECT * FROM guides WHERE id=? AND active=1", (int(c.data[3:]),), one=True); await c.answer()
    if not g: return
    if await owns_guide(c.from_user.id, g):
        if g["price"] <= 0: await give_guide(c.from_user.id, g["id"])
        else: await c.message.answer_document(g["file_id"], caption=f"📖 {g['title']}")
        return
    if PAYMENT_TOKEN:   # Click/Payme orqali
        return await c.message.answer_invoice(
            title=f"Qo'llanma — {g['title']}", description=(g["descr"] or g["title"])[:200],
            payload=f"g:{c.from_user.id}:{g['id']}", provider_token=PAYMENT_TOKEN, currency="UZS",
            prices=[LabeledPrice(label=g["title"][:30], amount=int(g["price"]) * 100)])
    info = await get_setting("pay_info", "")
    if not info:
        return await c.message.answer("To'lov rekvizitlari hali kiritilmagan. Admin bilan bog'laning.")
    oid = await q("INSERT INTO orders(tg_id,title,days,price,ts,guide_id) VALUES(?,?,?,?,?,?)",
                  (c.from_user.id, g["title"], 0, int(g["price"]), int(time.time()), g["id"]), write=True)
    await state.set_state(Pay.receipt); await state.update_data(order=oid)
    await c.message.answer(f"📖 {g['title']}\n💰 To'lov summasi: {som(g['price'])}\n\n{info}\n\n"
                           "To'lovni qilgach, chek rasmini (skrinshot) shu yerga yuboring. "
                           "Admin tekshirib, qo'llanmani yuboradi.")

# ───────────── Do'stlarni taklif qilish ─────────────
async def ref_view(uid):
    link = f"https://t.me/{await bot_username()}?start=ref_{uid}"
    n, used, balance, avail = await ref_stats(uid)
    left = REF_NEED - balance % REF_NEED
    text = (f"👥 Do'stlarni taklif qiling\n\nSizning havolangiz:\n{link}\n\n"
            f"Do'stingiz shu havola orqali botga kirib ro'yxatdan o'tsa, sizga 1 ball beriladi. "
            f"Har {REF_NEED} ball = bepul limitdan tashqari 1 ta qo'shimcha mock.\n\n"
            f"👤 Taklif qilingan do'stlar: {n}\n⭐️ Ball balansi: {balance}\n"
            f"🎁 Mavjud bonus mocklar: {avail}\n✅ Ishlatilgan bonuslar: {used}\n"
            f"Keyingi bonusgacha: {left} ta do'st")
    b = InlineKeyboardBuilder()
    b.button(text="📤 Do'stlarga yuborish",
             url=f"https://t.me/share/url?url={quote(link)}&text={quote('Huquqshunoslikka DTM va Milliy sertifikat tayyorlov boti 📚')}")
    b.adjust(1)
    return text, b.as_markup()

@router.message(F.text == "👥 Do'stlarni qo'shish")
async def ref_menu(m: Message, state: FSMContext):
    await state.clear()
    text, k = await ref_view(m.from_user.id); await m.answer(text, reply_markup=k)

@router.callback_query(F.data == "refinfo")
async def ref_info(c: CallbackQuery):
    await c.answer()
    text, k = await ref_view(c.from_user.id); await c.message.answer(text, reply_markup=k)

@router.callback_query(F.data == "chk")
async def check_subs_cb(c: CallbackQuery):
    _sub_ok.pop(c.from_user.id, None)
    if await missing_channels(c.from_user.id):
        return await c.answer("Hali barcha kanallarga a'zo bo'lmadingiz", show_alert=True)
    _sub_ok[c.from_user.id] = time.time()
    await c.answer("✅ Rahmat!")
    try: await c.message.delete()
    except Exception: pass
    await show_main(c.message, "Menyudan tanlang 👇")

# ───────────── Reyting ─────────────
async def rating_data(subject=None):
    sql = ("SELECT a.tg_id, a.mock_id, a.score, (a.finished - a.started) AS dur, u.first_name, u.last_name "
           "FROM attempts a JOIN users u ON u.tg_id=a.tg_id JOIN mocks m ON m.id=a.mock_id "
           "WHERE a.status='done' AND u.banned=0")
    args = ()
    if subject: sql += " AND m.subject=?"; args = (subject,)
    best = {}
    for r in await q(sql, args):   # har mockdan eng yaxshi urinish hisoblanadi
        k = (r["tg_id"], r["mock_id"]); cur = best.get(k)
        if cur is None or (r["score"], -r["dur"]) > (cur["score"], -cur["dur"]): best[k] = r
    users = {}
    for r in best.values():
        d = users.setdefault(r["tg_id"], {"id": r["tg_id"], "pts": 0, "dur": 0, "n": 0,
                                           "name": f"{r['first_name']} {(r['last_name'] or '')[:1]}."})
        d["pts"] += r["score"]; d["dur"] += r["dur"]; d["n"] += 1
    return sorted(users.values(), key=lambda d: (-d["pts"], d["dur"]))

async def rating_view(uid, scope):
    subs = await subjects()
    subject = subs[int(scope)] if scope.isdigit() and int(scope) < len(subs) else None
    ranked = await rating_data(subject)
    title = f"🏆 Reyting — {subject}" if subject else "🏆 Umumiy reyting"
    if not ranked:
        text = f"{title}\n\nHali natijalar yo'q. Birinchi bo'ling, mock yeching!"
    else:
        medals = ["🥇", "🥈", "🥉"]
        lines = [f"{medals[i] if i < 3 else str(i + 1) + '.'} {d['name']} — {d['pts']} ball ({d['n']} ta mock)"
                 + (" ← siz" if d["id"] == uid else "") for i, d in enumerate(ranked[:10])]
        text = f"{title}\n\n" + "\n".join(lines)
        pos = next((i for i, d in enumerate(ranked) if d["id"] == uid), None)
        if pos is None: text += "\n\nSiz hali bu reytingda yo'qsiz."
        elif pos >= 10: text += f"\n\nSizning o'rningiz: #{pos + 1} — {ranked[pos]['pts']} ball"
        text += (f"\n\nBall = har bir mockdagi eng yaxshi natijadagi to'g'ri javoblar yig'indisi.\n"
                 f"👥 Ishtirokchilar: {len(ranked)} · 🕒 {time.strftime('%H:%M:%S')}")
    b = InlineKeyboardBuilder()
    b.button(text="Umumiy", callback_data="rt:all")
    for i, s in enumerate(subs): b.button(text=s, callback_data=f"rt:{i}")
    b.button(text="🔄 Yangilash", callback_data=f"rt:{scope}")
    b.adjust(1)
    return text, b.as_markup()

@router.message(F.text == "🏆 Reyting")
async def rating(m: Message, state: FSMContext):
    await state.clear()
    text, k = await rating_view(m.from_user.id, "all"); await m.answer(text, reply_markup=k)

@router.callback_query(F.data.startswith("rt:"))
async def rating_cb(c: CallbackQuery):
    await c.answer("Yangilandi")
    text, k = await rating_view(c.from_user.id, c.data[3:]); await safe_edit(c.message, text, k)

@router.callback_query(F.data.startswith("rtn:"))
async def rating_new(c: CallbackQuery):
    await c.answer()
    text, k = await rating_view(c.from_user.id, c.data[4:]); await c.message.answer(text, reply_markup=k)

# ───────────── To'lov ─────────────
@router.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery, state: FSMContext):
    plans = await get_plans(); i = int(c.data[4:])
    await c.answer()
    if i >= len(plans): return
    p = plans[i]
    p = await extras3.apply_promo(c.from_user.id, p)
    if PAYMENT_TOKEN:   # Click/Payme orqali avtomatik to'lov
        return await c.message.answer_invoice(
            title=f"Premium — {p['title']}", description="Barcha mocklar va xatolar tahlili",
            payload=f"{c.from_user.id}:{p['days']}", provider_token=PAYMENT_TOKEN, currency="UZS",
            prices=[LabeledPrice(label=p["title"], amount=int(p["price"]) * 100)])
    info = await get_setting("pay_info", "")   # kartaga o'tkazma + chek
    if not info:
        return await c.message.answer("To'lov rekvizitlari hali kiritilmagan. Admin bilan bog'laning.")
    oid = await q("INSERT INTO orders(tg_id,title,days,price,ts) VALUES(?,?,?,?,?)",
                  (c.from_user.id, p["title"], p["days"], int(p["price"]), int(time.time())), write=True)
    await state.set_state(Pay.receipt); await state.update_data(order=oid)
    await c.message.answer(f"💎 Premium — {p['title']}\n💰 To'lov summasi: {som(p['price'])}\n\n{info}\n\n"
                           "To'lovni qilgach, chek rasmini (skrinshot) shu yerga yuboring. "
                           "Admin tekshirib, Premiumni yoqadi.")

@router.message(Pay.receipt, F.photo | F.document)
async def pay_receipt(m: Message, state: FSMContext, u):
    oid = (await state.get_data()).get("order")
    o = await q("SELECT * FROM orders WHERE id=?", (oid,), one=True)
    if not o or o["status"] != "new":
        await state.clear()
        return await m.answer("Buyurtma topilmadi. «💎 Premium» bo'limidan qaytadan tanlang.")
    await q("UPDATE orders SET status='wait' WHERE id=?", (oid,), write=True)
    what = f"📖 Qo'llanma: {o['title']}" if o.get("guide_id") else f"🛒 {o['title']}" if o["days"] < 0 else f"💎 {o['title']} ({o['days']} kun)"
    cap = (f"🧾 Yangi to'lov\n👤 {u['first_name']} {u['last_name']} (@{u['username'] or '—'})\n"
           f"📱 {u['phone']}\n🆔 {u['tg_id']}\n{what}\n💰 {som(o['price'])}")
    kbd = InlineKeyboardBuilder()
    kbd.button(text="✅ Tasdiqlash", callback_data=f"o:ok:{oid}")
    kbd.button(text="❌ Rad etish", callback_data=f"o:no:{oid}")
    for aid in await all_admins():
        try:
            if m.photo: await bot.send_photo(aid, m.photo[-1].file_id, caption=cap, reply_markup=kbd.as_markup())
            else: await bot.send_document(aid, m.document.file_id, caption=cap, reply_markup=kbd.as_markup())
        except Exception: pass
    await state.clear()
    await m.answer("✅ Chek qabul qilindi. Admin tekshirgach " +
                   ("qo'llanma sizga yuboriladi." if o.get("guide_id") else "mock ochiladi." if o["days"] < 0 else "Premium yoqiladi."))

@router.message(Pay.receipt, F.text, ~F.text.in_(MENU))
async def pay_receipt_text(m: Message):
    await m.answer("Chek rasmini (skrinshot) yuboring yoki menyudan boshqa bo'limni tanlang.")

@router.callback_query(F.data.startswith("o:"), IsAdmin())
async def a_order(c: CallbackQuery):
    _, act, oid = c.data.split(":"); oid = int(oid)
    o = await q("SELECT * FROM orders WHERE id=?", (oid,), one=True)
    if not o or o["status"] != "wait":
        return await c.answer("Bu buyurtma allaqachon ko'rib chiqilgan", show_alert=True)
    if act == "ok" and o.get("guide_id"):
        await q("UPDATE orders SET status='done' WHERE id=?", (oid,), write=True)
        await q("INSERT INTO pays(tg_id,plan,amount,method,ts) VALUES(?,?,?,?,?)",
                (o["tg_id"], "Qo'llanma: " + o["title"], o["price"], "karta", int(time.time())), write=True)
        await give_guide(o["tg_id"], o["guide_id"])
        msg, note = None, "✅ Tasdiqlandi, qo'llanma yuborildi"
    elif act == "ok" and o["days"] < 0:
        await q("UPDATE orders SET status='done' WHERE id=?", (oid,), write=True)
        await q("INSERT INTO pays(tg_id,plan,amount,method,ts) VALUES(?,?,?,?,?)",
                (o["tg_id"], o["title"], o["price"], "karta", int(time.time())), write=True)
        await extras3.grant_mock(o["tg_id"], -o["days"])
        msg, note = "✅ To'lov tasdiqlandi! Mock ochildi. «📝 Test yechish» dan boshlang.", "✅ Tasdiqlandi, mock ochildi"
    elif act == "ok":
        until = await grant_premium(o["tg_id"], o["days"])
        await q("UPDATE orders SET status='done' WHERE id=?", (oid,), write=True)
        await q("INSERT INTO pays(tg_id,plan,amount,method,ts) VALUES(?,?,?,?,?)",
                (o["tg_id"], o["title"], o["price"], "karta", int(time.time())), write=True)
        msg, note = f"💎 To'lov tasdiqlandi! Premium {fmt(until)} gacha faol.\n{bonus_text(o['days'])}", "✅ Tasdiqlandi"
    else:
        await q("UPDATE orders SET status='rejected' WHERE id=?", (oid,), write=True)
        msg, note = "❌ To'lov tasdiqlanmadi. Savol bo'lsa admin bilan bog'laning.", "❌ Rad etildi"
    if msg:
        try: await bot.send_message(o["tg_id"], msg)
        except Exception: pass
    try: await c.message.edit_caption(caption=f"{c.message.caption}\n\n{note}")
    except Exception: pass
    await c.answer(note)

@router.pre_checkout_query()
async def pre_checkout(p: PreCheckoutQuery): await p.answer(ok=True)

@router.message(F.successful_payment)
async def paid(m: Message):
    sp = m.successful_payment
    if sp.invoice_payload.startswith("m:"):
        return await extras3.paid_mock(m, sp)
    if sp.invoice_payload.startswith("g:"):   # qo'llanma to'lovi: g:<user>:<guide>
        _, uid, gid = sp.invoice_payload.split(":")
        await q("INSERT INTO pays(tg_id,plan,amount,method,ts) VALUES(?,?,?,?,?)",
                (int(uid), f"Qo'llanma #{gid}", sp.total_amount // 100, "telegram", int(time.time())), write=True)
        await give_guide(int(uid), int(gid))
        return await m.answer("✅ To'lov qabul qilindi. Rahmat!")
    uid, days = (int(x) for x in sp.invoice_payload.split(":")[:2])
    until = await grant_premium(uid, days)
    await q("INSERT INTO pays(tg_id,plan,amount,method,ts) VALUES(?,?,?,?,?)",
            (uid, f"{days} kun", sp.total_amount // 100, "telegram", int(time.time())), write=True)
    await m.answer(f"💎 Premium faollashtirildi: {fmt(until)} gacha. Rahmat!\n{bonus_text(days)}")

# ───────────── Admin menyusi ─────────────
@router.message(F.text == "⚙️ Admin panel", IsAdmin())
async def admin_panel(m: Message, state: FSMContext):
    await state.clear(); await m.answer("⚙️ Admin panel", reply_markup=ADMIN_KB)

@router.message(F.text == "📈 Statistika", IsAdmin())
async def a_stats(m: Message, state: FSMContext):
    await state.clear()
    one = lambda s, a=(): q(s, a, one=True)
    now = int(time.time())
    users = (await one("SELECT COUNT(*) c FROM users"))["c"]
    prem = (await one("SELECT COUNT(*) c FROM users WHERE premium_until>?", (now,)))["c"]
    new = (await one("SELECT COUNT(*) c FROM users WHERE created>=?", (day_start(),)))["c"]
    mk = (await one("SELECT COUNT(*) c FROM mocks"))["c"]
    refs = (await one("SELECT COUNT(*) c FROM users WHERE ref_by IS NOT NULL"))["c"]
    qs = (await one("SELECT COUNT(*) c FROM questions WHERE mock_id IS NOT NULL"))["c"]
    att = (await one("SELECT COUNT(*) c FROM attempts WHERE started>=?", (day_start(),)))["c"]
    pay = await one("SELECT COALESCE(SUM(amount),0) s, COUNT(*) c FROM pays")
    await m.answer(f"📈 Statistika\n\n👥 Foydalanuvchilar: {users} (bugun +{new})\n💎 Premium: {prem}\n"
                   f"🔗 Taklif orqali kelganlar: {refs}\n"
                   f"📝 Mocklar: {mk} (savollar: {qs})\n✍️ Bugungi urinishlar: {att}\n"
                   f"💰 Daromad: {som(pay['s'])} ({pay['c']} ta to'lov)")

# — Foydalanuvchilar
@router.message(F.text == "👥 Foydalanuvchilar", IsAdmin())
async def a_users(m: Message, state: FSMContext):
    await state.set_state(A.search)
    await m.answer("Qidirish uchun ism, familiya, telefon, @username yoki ID yozing.\nOxirgi 10 ta foydalanuvchi uchun «.» yozing.")

async def user_card(tg_id):
    u = await q("SELECT * FROM users WHERE tg_id=?", (tg_id,), one=True)
    if not u: return "Foydalanuvchi topilmadi.", None
    t = (f"👤 {u['first_name']} {u['last_name']}\n📱 {u['phone']}\n🆔 {u['tg_id']}"
         + (f" @{u['username']}" if u["username"] else "") + "\n"
         + (f"💎 Premium: {fmt(u['premium_until'])} gacha" if is_prem(u) else "Bepul reja")
         + ("\n🚫 Bloklangan" if u["banned"] else ""))
    b = InlineKeyboardBuilder()
    for d in (30, 90, 365): b.button(text=f"💎 +{d} kun", callback_data=f"u:p:{tg_id}:{d}")
    b.button(text="❌ Premiumni olish", callback_data=f"u:p:{tg_id}:0")
    b.button(text="✅ Blokdan chiqarish" if u["banned"] else "🚫 Bloklash", callback_data=f"u:b:{tg_id}:{0 if u['banned'] else 1}")
    b.button(text="🗑 O'chirish", callback_data=f"u:d:{tg_id}:0")
    b.adjust(3, 1, 2); return t, b.as_markup()

@router.message(A.search, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_search(m: Message):
    s = m.text.strip()
    if s == ".": rows = await q("SELECT tg_id FROM users ORDER BY created DESC LIMIT 10")
    else:
        like = f"%{s.lstrip('@')}%"
        rows = await q("SELECT tg_id FROM users WHERE first_name LIKE ? OR last_name LIKE ? OR phone LIKE ? "
                       "OR username LIKE ? OR CAST(tg_id AS TEXT) LIKE ? ORDER BY created DESC LIMIT 10", (like,) * 5)
    if not rows: return await m.answer("Hech narsa topilmadi. Yana urinib ko'ring.")
    for r in rows:
        t, k = await user_card(r["tg_id"]); await m.answer(t, reply_markup=k)

@router.callback_query(F.data.startswith("u:"), IsAdmin())
async def a_user_act(c: CallbackQuery):
    _, act, tid, val = c.data.split(":"); tid, val = int(tid), int(val)
    if act in ("b", "d") and tid in SUPER_ADMINS: return await c.answer("Asosiy adminni o'zgartirib bo'lmaydi", show_alert=True)
    if act == "p":
        if val == 0:
            until = 0
            await q("UPDATE users SET premium_until=0, guide_all_until=0 WHERE tg_id=?", (tid,), write=True)
        else:
            until = await grant_premium(tid, val)
        if until:
            try: await bot.send_message(tid, f"💎 Sizga Premium berildi: {fmt(until)} gacha!\n{bonus_text(val)}")
            except Exception: pass
    elif act == "b":
        await q("UPDATE users SET banned=? WHERE tg_id=?", (val, tid), write=True)
    elif act == "d":
        for t in ("users", "results", "attempts", "admins"): await q(f"DELETE FROM {t} WHERE tg_id=?", (tid,), write=True)
        await c.message.edit_text("🗑 Foydalanuvchi o'chirildi."); return await c.answer()
    t, k = await user_card(tid)
    await c.message.edit_text(t, reply_markup=k); await c.answer("Bajarildi")

# — Mocklar (admin)
async def subj_kb(prefix):
    b = InlineKeyboardBuilder()
    for i, s in enumerate(await subjects()): b.button(text=s, callback_data=f"{prefix}:{i}")
    b.adjust(1); return b.as_markup()

async def mock_panel(mid):
    m = await q("SELECT m.*, " + NSQL + " AS n FROM mocks m WHERE m.id=?", (mid,), one=True)
    if not m: return "Mock topilmadi.", None
    live = m["status"] == "live"
    vaqt = f"{m['minutes']} daqiqa" if m["minutes"] else "belgilanmagan"
    holat = "🟢 foydalanuvchilarga ochiq" if live else "⚪️ yashirin"
    t = (f"📝 {m['title']}\n📚 Fan: {m['subject']}\n🏷 Turi: {KINDS.get(m['kind'], '')}\n"
         f"❓ Savollar: {m['n']}\n⏱ Vaqt: {vaqt}\nHolat: {holat}\n💰 Bir martalik narx: {som(m['price']) if m.get('price') else '—'}")
    if m["akey"]:
        t += f"\n📄 Fayl test: {m['file_name'] or 'fayl'} · javob kaliti: {m['n']} ta (botdagi savollar ishlatilmaydi)"
    if not live: t += "\n\nMock ochilishi uchun savollar (yoki fayl + javob kaliti) qo'shing va vaqtni belgilang."
    b = InlineKeyboardBuilder()
    b.button(text="➕ Savol qo'shish", callback_data=f"amq:{mid}")
    b.button(text="🗑 Savollar", callback_data=f"amd:{mid}")
    b.button(text="⏱ Vaqtni belgilash", callback_data=f"amt:{mid}")
    b.button(text="🙈 Yashirish" if live else "👁 Ochish", callback_data=f"amv:{mid}")
    b.button(text="🔁 Turini almashtirish", callback_data=f"amy:{mid}")
    b.button(text="📄 Faylni almashtirish + kalit" if m["akey"] else "📄 Fayl test (fayl + javob kaliti)", callback_data=f"amf:{mid}")
    if m["akey"]: b.button(text="🧹 Fayl rejimini o'chirish", callback_data=f"amfx:{mid}")
    b.button(text="🗑 Mockni o'chirish", callback_data=f"amx:{mid}")
    b.button(text="💰 Bir martalik narx", callback_data=f"amp:{mid}")
    b.button(text="🏷 Mavzu belgilash", callback_data=f"amm:{mid}")
    b.button(text="⬅️ Orqaga", callback_data=f"amb:{mid}")
    b.adjust(2, 2, 1)
    return t, b.as_markup()

async def am_list_view(i):
    subs = await subjects()
    if i >= len(subs): return "Fan topilmadi.", None
    s = subs[i]
    rows = await q("SELECT m.*, " + NSQL + " AS n FROM mocks m "
                   "WHERE m.subject=? ORDER BY m.id", (s,))
    b = InlineKeyboardBuilder()
    for r in rows:
        b.button(text=f"{'🟢' if r['status'] == 'live' else '⚪️'} {r['title']} · {KINDS.get(r['kind'], '')} · "
                      f"{r['n']} savol · {r['minutes'] or '—'} daq", callback_data=f"ame:{r['id']}")
    b.button(text="➕ Yangi mock", callback_data=f"amn:{i}")
    b.adjust(1)
    return f"📚 {s}\n🟢 — foydalanuvchilarga ochiq, ⚪️ — yashirin\n\nMockni tanlang yoki yangisini yarating:", b.as_markup()

@router.message(F.text == "📚 Mocklar", IsAdmin())
async def a_mocks(m: Message, state: FSMContext):
    await state.clear(); await m.answer("Qaysi fan mocklari?", reply_markup=await subj_kb("am"))

@router.callback_query(F.data.startswith("am:"), IsAdmin())
async def a_mock_list(c: CallbackQuery):
    await c.answer(); t, k = await am_list_view(int(c.data[3:])); await safe_edit(c.message, t, k)

@router.callback_query(F.data.startswith("amn:"), IsAdmin())
async def a_mock_new(c: CallbackQuery, state: FSMContext):
    i = int(c.data[4:]); subs = await subjects(); await c.answer()
    if i >= len(subs): return
    await state.set_state(A.mock_title); await state.update_data(subject=subs[i])
    await c.message.answer(f"Fan: {subs[i]}\n\nYangi mock nomini yozing (masalan: Mock 1):")

@router.message(A.mock_title, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_mock_title(m: Message, state: FSMContext):
    t = m.text.strip()
    if not 1 <= len(t) <= 40: return await m.answer("Nom 1-40 belgidan iborat bo'lsin.")
    await state.update_data(title=t)
    b = InlineKeyboardBuilder()
    b.button(text="DTM", callback_data="amk:dtm"); b.button(text="Milliy sertifikat", callback_data="amk:ms"); b.adjust(2)
    await m.answer("Mock turini tanlang:", reply_markup=b.as_markup())

@router.callback_query(F.data.startswith("amk:"), IsAdmin())
async def a_mock_kind(c: CallbackQuery, state: FSMContext):
    d = await state.get_data(); kind = c.data[4:]; await c.answer()
    if kind not in KINDS or not d.get("title") or not d.get("subject"):
        return await c.message.answer("Jarayon eskirgan. Qaytadan boshlang: «📚 Mocklar».")
    mid = await q("INSERT INTO mocks(subject,title,kind,created) VALUES(?,?,?,?)",
                  (d["subject"], d["title"], kind, int(time.time())), write=True)
    await state.clear()
    t, k = await mock_panel(mid)
    await c.message.answer("✅ Mock yaratildi. Endi savollar qo'shing, so'ng vaqtni belgilang.\n\n" + t, reply_markup=k)

@router.callback_query(F.data.startswith("ame:"), IsAdmin())
async def a_mock_open(c: CallbackQuery, state: FSMContext):
    await state.clear(); await c.answer()
    t, k = await mock_panel(int(c.data[4:])); await safe_edit(c.message, t, k)

@router.callback_query(F.data.startswith("amb:"), IsAdmin())
async def a_mock_back(c: CallbackQuery):
    m = await q("SELECT subject FROM mocks WHERE id=?", (int(c.data[4:]),), one=True); await c.answer()
    subs = await subjects()
    if not m or m["subject"] not in subs: return await safe_edit(c.message, "Fan topilmadi.")
    t, k = await am_list_view(subs.index(m["subject"])); await safe_edit(c.message, t, k)

@router.callback_query(F.data.startswith("amq:"), IsAdmin())
async def a_mock_addq(c: CallbackQuery, state: FSMContext):
    mid = int(c.data[4:]); await c.answer()
    m = await q("SELECT title FROM mocks WHERE id=?", (mid,), one=True)
    if not m: return
    await state.set_state(A.add_q); await state.update_data(mock_id=mid)
    await c.message.answer(
        f"«{m['title']}» ga savol qo'shamiz.\n\nSavolni shu formatda yuboring:\n\n"
        "Savol matni\nA) birinchi variant\nB) ikkinchi variant\nC) uchinchi variant\nD) to'rtinchi variant\n"
        "To'g'ri: B\nIzoh: (ixtiyoriy)\nMavzu: (ixtiyoriy, masalan Konstitutsiyaviy huquq)\n\n"
        "Bir nechta savol qo'shish uchun ularni alohida qatordagi --- bilan ajrating.\n"
        "Tugatgach «⏱ Vaqtni belgilash» tugmasini bosing.")

OPT = re.compile(r"^\s*([A-Da-d])\s*[\)\.]\s*(.+?)\s*$")
COR = re.compile(r"^\s*(?:to['’ʻ`]?g['’ʻ`]?ri|javob|answer)\s*[:\-]\s*([A-Da-d])\b", re.I)
EXP = re.compile(r"^\s*izoh\s*:\s*(.+)$", re.I)
PRE = re.compile(r"^\s*premium\s*:\s*(.+)$", re.I)
TOP = re.compile(r"^\s*mavzu\s*:\s*(.+)$", re.I)

def parse_questions(raw):
    good, bad = [], 0
    for blk in re.split(r"(?m)^\s*-{3,}\s*$", raw):
        lines = [l for l in blk.strip().splitlines() if l.strip()]
        if not lines: continue
        qt, opts, cor, exp, prem, top = [], {}, None, "", 0, ""
        for l in lines:
            mc, me, mp, mo = COR.match(l), EXP.match(l), PRE.match(l), OPT.match(l)
            if mc: cor = "ABCD".index(mc.group(1).upper())
            elif me: exp = me.group(1).strip()
            elif TOP.match(l): top = TOP.match(l).group(1).strip()
            elif mp: prem = int(mp.group(1).strip().lower() in ("ha", "yes", "1", "true"))
            elif mo and qt: opts["ABCD".index(mo.group(1).upper())] = mo.group(2)
            elif not opts: qt.append(l.strip())
        if qt and len(opts) == 4 and cor is not None:
            good.append((" ".join(qt), opts[0], opts[1], opts[2], opts[3], cor, exp, prem, top))
        else: bad += 1
    return good, bad

@router.message(A.add_q, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_addq_text(m: Message, state: FSMContext):
    mid = (await state.get_data()).get("mock_id")
    mk = await q("SELECT * FROM mocks WHERE id=?", (mid,), one=True)
    if not mk:
        await state.clear(); return await m.answer("Mock topilmadi.")
    good, bad = parse_questions(m.text)
    for g in good:
        await q("INSERT INTO questions(subject,mock_id,text,a,b,c,d,correct,explanation,premium,topic) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (mk["subject"], mid) + g, write=True)
    n = (await q("SELECT COUNT(*) c FROM questions WHERE mock_id=?", (mid,), one=True))["c"]
    t = f"✅ {len(good)} ta savol qo'shildi. Mockda jami: {n} ta."
    if bad: t += f"\n⚠️ {bad} ta blok o'qilmadi (4 ta variant va «To'g'ri: B» qatori bo'lishi shart)."
    b = InlineKeyboardBuilder()
    b.button(text="⏱ Tayyor — vaqtni belgilash", callback_data=f"amt:{mid}")
    b.button(text="📋 Mock paneli", callback_data=f"ame:{mid}"); b.adjust(1)
    await m.answer(t + "\nYana savol yuborishingiz mumkin.", reply_markup=b.as_markup())

@router.callback_query(F.data.startswith("amt:"), IsAdmin())
async def a_mock_time(c: CallbackQuery, state: FSMContext):
    mid = int(c.data[4:]); await c.answer()
    m = await q("SELECT * FROM mocks WHERE id=?", (mid,), one=True)
    if not m: return
    await state.set_state(A.mock_time); await state.update_data(mock_id=mid)
    cur = f"Hozirgi vaqt: {m['minutes']} daqiqa\n" if m["minutes"] else ""
    await c.message.answer(f"«{m['title']}» ({KINDS.get(m['kind'], '')}) uchun yechish vaqtini daqiqada yozing.\n{cur}Masalan: 90")

@router.message(A.mock_time, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_mock_time_set(m: Message, state: FSMContext):
    digits = re.sub(r"\D", "", m.text)
    if not digits or not 1 <= int(digits) <= 600:
        return await m.answer("1 dan 600 gacha daqiqani raqam bilan yozing, masalan: 90")
    mid = (await state.get_data()).get("mock_id"); await state.clear()
    mk = await q("SELECT * FROM mocks WHERE id=?", (mid,), one=True)
    if not mk: return await m.answer("Mock topilmadi.")
    n = (await q("SELECT " + NSQL + " AS c FROM mocks m WHERE m.id=?", (mid,), one=True))["c"]
    first = not mk["minutes"]
    status = "live" if (n and first) else mk["status"]
    await q("UPDATE mocks SET minutes=?, status=? WHERE id=?", (int(digits), status, mid), write=True)
    head = f"✅ Vaqt: {int(digits)} daqiqa."
    if status == "live" and first: head += " Mock foydalanuvchilarga ochildi 🟢"
    elif not n: head += " Savollar yo'q, shuning uchun mock hali yashirin."
    t, k = await mock_panel(mid)
    await m.answer(head + "\n\n" + t, reply_markup=k)

@router.callback_query(F.data.startswith("amv:"), IsAdmin())
async def a_mock_toggle(c: CallbackQuery):
    mid = int(c.data[4:])
    m = await q("SELECT m.*, " + NSQL + " AS n FROM mocks m WHERE m.id=?", (mid,), one=True)
    if not m: return await c.answer("Topilmadi", show_alert=True)
    if m["status"] != "live":
        if not m["n"]: return await c.answer("Avval savol qo'shing", show_alert=True)
        if not m["minutes"]: return await c.answer("Avval vaqtni belgilang", show_alert=True)
        new = "live"
    else: new = "draft"
    await q("UPDATE mocks SET status=? WHERE id=?", (new, mid), write=True)
    await c.answer("Bajarildi"); t, k = await mock_panel(mid); await safe_edit(c.message, t, k)

@router.callback_query(F.data.startswith("amy:"), IsAdmin())
async def a_mock_kind_toggle(c: CallbackQuery):
    mid = int(c.data[4:]); m = await q("SELECT kind FROM mocks WHERE id=?", (mid,), one=True)
    if not m: return await c.answer("Topilmadi", show_alert=True)
    await q("UPDATE mocks SET kind=? WHERE id=?", ("ms" if m["kind"] == "dtm" else "dtm", mid), write=True)
    await c.answer("Bajarildi"); t, k = await mock_panel(mid); await safe_edit(c.message, t, k)

@router.callback_query(F.data.startswith("amd:"), IsAdmin())
async def a_mock_qs(c: CallbackQuery):
    mid = int(c.data[4:]); await c.answer()
    rows = await q("SELECT * FROM questions WHERE mock_id=? ORDER BY id DESC LIMIT 10", (mid,))
    if not rows: return await c.message.answer("Bu mockda savol yo'q.")
    await c.message.answer("Oxirgi 10 ta savol:")
    for x in rows:
        b = InlineKeyboardBuilder(); b.button(text="🗑 O'chirish", callback_data=f"qd:{x['id']}")
        await c.message.answer(f"#{x['id']} {x['text']}\nTo'g'ri: {'ABCD'[x['correct']]}", reply_markup=b.as_markup())

@router.callback_query(F.data.startswith("qd:"), IsAdmin())
async def a_delq(c: CallbackQuery):
    await q("DELETE FROM questions WHERE id=?", (int(c.data[3:]),), write=True)
    await c.message.edit_text("🗑 Savol o'chirildi."); await c.answer()

@router.callback_query(F.data.startswith("amx:"), IsAdmin())
async def a_mock_del_ask(c: CallbackQuery):
    mid = int(c.data[4:]); await c.answer()
    b = InlineKeyboardBuilder()
    b.button(text="✅ Ha, o'chirish", callback_data=f"amx2:{mid}"); b.button(text="↩️ Bekor", callback_data=f"ame:{mid}"); b.adjust(1)
    await safe_edit(c.message, "🗑 Mock, uning savollari va foydalanuvchilarning shu mockdagi natijalari (reyting ham) o'chadi. Davom etasizmi?",
                    b.as_markup())

@router.callback_query(F.data.startswith("amx2:"), IsAdmin())
async def a_mock_del(c: CallbackQuery):
    mid = int(c.data[5:])
    for t in ("questions", "attempts"): await q(f"DELETE FROM {t} WHERE mock_id=?", (mid,), write=True)
    await q("DELETE FROM mocks WHERE id=?", (mid,), write=True)
    await c.answer("O'chirildi"); await safe_edit(c.message, "🗑 Mock o'chirildi.")

# — Fayl-test (admin): fayl + javob kaliti
KEY_HELP = ("Javob kalitini yuboring. Har bir javob raqami bilan:\n\n"
            "1-A 2-B 3-C 4-D 5-A\n6-C 7-D 8-B\n"
            "36-12.5\n37-x=3 | x = 3.0\n\n"
            "• Yopiq savollar: raqam-harf (bir qatorga bir nechtasi mumkin yoki ABCD… ketma-ket).\n"
            "• Yozma javoblar: alohida qatorda «raqam-javob». Bir nechta to'g'ri variant bo'lsa | bilan ajrating.\n"
            "  Sonlar 0,5 va 0.5 bir xil hisoblanadi; katta-kichik harf va bo'sh joy e'tiborga olinmaydi.\n"
            "Bir necha xabar qilib yuborsangiz, oxirgisi to'liq kalit bo'lishi kerak.")

@router.callback_query(F.data.startswith("amf:"), IsAdmin())
async def a_mock_file(c: CallbackQuery, state: FSMContext):
    mid = int(c.data[4:]); await c.answer()
    if not await q("SELECT 1 FROM mocks WHERE id=?", (mid,), one=True): return
    await state.set_state(A.m_file); await state.update_data(mock_id=mid)
    await c.message.answer("📄 Test faylini yuboring (PDF yoki Word) — hujjat (document) sifatida.\n"
                           "Foydalanuvchi mockni boshlaganda shu fayl unga yuboriladi.")

@router.message(A.m_file, F.document, IsAdmin())
async def a_mock_file_got(m: Message, state: FSMContext):
    await state.update_data(file_id=m.document.file_id, file_name=m.document.file_name or "test")
    await state.set_state(A.m_key)
    await m.answer("✅ Fayl qabul qilindi.\n\n" + KEY_HELP)

@router.message(A.m_file, ~F.text.in_(MENU), IsAdmin())
async def a_mock_file_bad(m: Message):
    await m.answer("Faylni hujjat (document) sifatida yuboring: 📎 → Fayl.")

@router.message(A.m_key, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_mock_key(m: Message, state: FSMContext):
    d = await state.get_data(); mid = d.get("mock_id")
    key = parse_ans(m.text)
    if not key or not d.get("file_id"):
        return await m.answer("Kalitni o'qib bo'lmadi. Masalan:\n1-A 2-B 3-C\n36-12.5")
    await q("UPDATE mocks SET file_id=?, file_name=?, akey=? WHERE id=?",
            (d["file_id"], d.get("file_name"), json.dumps({str(n): key[n] for n in sorted(key)}, ensure_ascii=False), mid), write=True)
    await state.clear()
    closed = sum(1 for a in key.values() if re.fullmatch(r"[A-F]", a))
    gaps = sorted(set(range(1, max(key) + 1)) - set(key))
    t = f"✅ Kalit saqlandi: {len(key)} ta javob ({closed} ta yopiq, {len(key) - closed} ta yozma)."
    if gaps: t += f"\n⚠️ Kalitda raqamlar tushib qolgan: {', '.join(map(str, gaps[:20]))}"
    mk = await q("SELECT * FROM mocks WHERE id=?", (mid,), one=True)
    if mk and mk["minutes"] and mk["status"] != "live": t += "\nMockni ochish uchun «👁 Ochish» ni bosing."
    elif mk and not mk["minutes"]: t += "\nEndi «⏱ Vaqtni belgilash» ni bosing — shundan keyin mock ochiladi."
    pt, pk = await mock_panel(mid); await m.answer(t + "\n\n" + pt, reply_markup=pk)

@router.callback_query(F.data.startswith("amfx:"), IsAdmin())
async def a_mock_file_off(c: CallbackQuery):
    mid = int(c.data[5:])
    await q("UPDATE mocks SET file_id=NULL, file_name=NULL, akey=NULL WHERE id=?", (mid,), write=True)
    await c.answer("Fayl rejimi o'chirildi"); t, k = await mock_panel(mid); await safe_edit(c.message, t, k)

# — Qo'llanmalar (admin)
async def guide_panel(gid):
    g = await q("SELECT * FROM guides WHERE id=?", (gid,), one=True)
    if not g: return "Qo'llanma topilmadi.", None
    sold = (await q("SELECT COUNT(*) c FROM user_guides WHERE guide_id=?", (gid,), one=True))["c"]
    t = (f"📖 {g['title']}\n{g['descr'] or ''}\n\n💰 Narx: {'bepul' if g['price'] <= 0 else som(g['price'])}\n"
         f"📎 Fayl: {g['file_name'] or '—'}\nHolat: {'🟢 sotuvda' if g['active'] else '⚪️ yashirin'}\n🛒 Sotilgan: {sold}")
    b = InlineKeyboardBuilder()
    b.button(text="✏️ Narxni o'zgartirish", callback_data=f"agp:{gid}")
    b.button(text="📎 Faylni almashtirish", callback_data=f"agf:{gid}")
    b.button(text="🙈 Yashirish" if g["active"] else "👁 Sotuvga chiqarish", callback_data=f"agv:{gid}")
    b.button(text="🗑 O'chirish", callback_data=f"agx:{gid}")
    b.button(text="⬅️ Orqaga", callback_data="agl")
    b.adjust(1); return t, b.as_markup()

async def guide_list_view():
    gs = await q("SELECT * FROM guides ORDER BY id")
    b = InlineKeyboardBuilder()
    for g in gs:
        b.button(text=f"{'🟢' if g['active'] else '⚪️'} {g['title']} · {'bepul' if g['price'] <= 0 else som(g['price'])}",
                 callback_data=f"age:{g['id']}")
    b.button(text="➕ Yangi qo'llanma", callback_data="agn"); b.adjust(1)
    return "📖 Qo'llanmalar boshqaruvi\n\nQo'llanmani tanlang yoki yangisini qo'shing:", b.as_markup()

@router.message(F.text == "📖 Qo'llanma boshqaruvi", IsAdmin())
async def a_guides(m: Message, state: FSMContext):
    await state.clear(); t, k = await guide_list_view(); await m.answer(t, reply_markup=k)

@router.callback_query(F.data == "agl", IsAdmin())
async def a_guides_back(c: CallbackQuery, state: FSMContext):
    await state.clear(); await c.answer(); t, k = await guide_list_view(); await safe_edit(c.message, t, k)

@router.callback_query(F.data.startswith("age:"), IsAdmin())
async def a_guide_open(c: CallbackQuery, state: FSMContext):
    await state.clear(); await c.answer()
    t, k = await guide_panel(int(c.data[4:])); await safe_edit(c.message, t, k)

@router.callback_query(F.data == "agn", IsAdmin())
async def a_guide_new(c: CallbackQuery, state: FSMContext):
    await c.answer(); await state.set_state(A.g_title)
    await c.message.answer("Yangi qo'llanma nomini yozing (masalan: Huquq asoslari — to'liq qo'llanma):")

@router.message(A.g_title, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_guide_title(m: Message, state: FSMContext):
    if not 2 <= len(m.text.strip()) <= 80: return await m.answer("Nom 2-80 belgidan iborat bo'lsin.")
    await state.update_data(title=m.text.strip()); await state.set_state(A.g_descr)
    await m.answer("Qisqa tavsif yozing (nimalar bor, necha sahifa va hokazo). Tavsif kerak bo'lmasa «-» yozing:")

@router.message(A.g_descr, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_guide_descr(m: Message, state: FSMContext):
    t = m.text.strip()
    await state.update_data(descr="" if t == "-" else t[:800]); await state.set_state(A.g_price)
    await m.answer("Narxini so'mda yozing (masalan: 49000). Bepul bo'lsa 0 yozing:")

@router.message(A.g_price, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_guide_price(m: Message, state: FSMContext):
    digits = re.sub(r"\D", "", m.text)
    if not digits: return await m.answer("Faqat raqam yozing, masalan: 49000")
    await state.update_data(price=int(digits)); await state.set_state(A.g_file)
    await m.answer("Endi qo'llanma faylini yuboring (PDF yoki boshqa hujjat — document sifatida):")

@router.message(A.g_file, F.document, IsAdmin())
async def a_guide_file(m: Message, state: FSMContext):
    d = await state.get_data(); await state.clear()
    gid = await q("INSERT INTO guides(title,descr,price,file_id,file_name,created) VALUES(?,?,?,?,?,?)",
                  (d["title"], d.get("descr", ""), d["price"], m.document.file_id, m.document.file_name or "fayl", int(time.time())),
                  write=True)
    t, k = await guide_panel(gid); await m.answer("✅ Qo'llanma qo'shildi va sotuvga chiqdi.\n\n" + t, reply_markup=k)

@router.message(A.g_file, ~F.text.in_(MENU), IsAdmin())
async def a_guide_file_bad(m: Message):
    await m.answer("Faylni hujjat (document) sifatida yuboring: 📎 → Fayl.")

@router.callback_query(F.data.startswith("agp:"), IsAdmin())
async def a_guide_price_ask(c: CallbackQuery, state: FSMContext):
    gid = int(c.data[4:]); await c.answer()
    g = await q("SELECT * FROM guides WHERE id=?", (gid,), one=True)
    if not g: return
    await state.set_state(A.g_pedit); await state.update_data(gid=gid)
    await c.message.answer(f"«{g['title']}» hozirgi narxi: {som(g['price'])}\nYangi narxni so'mda yozing (bepul uchun 0):")

@router.message(A.g_pedit, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_guide_price_set(m: Message, state: FSMContext):
    digits = re.sub(r"\D", "", m.text)
    if not digits: return await m.answer("Faqat raqam yozing, masalan: 49000")
    gid = (await state.get_data())["gid"]; await state.clear()
    await q("UPDATE guides SET price=? WHERE id=?", (int(digits), gid), write=True)
    t, k = await guide_panel(gid); await m.answer("✅ Narx yangilandi.\n\n" + t, reply_markup=k)

@router.callback_query(F.data.startswith("agf:"), IsAdmin())
async def a_guide_file_ask(c: CallbackQuery, state: FSMContext):
    await c.answer(); await state.set_state(A.g_refile); await state.update_data(gid=int(c.data[4:]))
    await c.message.answer("Yangi faylni yuboring (document sifatida):")

@router.message(A.g_refile, F.document, IsAdmin())
async def a_guide_file_set(m: Message, state: FSMContext):
    gid = (await state.get_data())["gid"]; await state.clear()
    await q("UPDATE guides SET file_id=?, file_name=? WHERE id=?", (m.document.file_id, m.document.file_name or "fayl", gid), write=True)
    t, k = await guide_panel(gid); await m.answer("✅ Fayl almashtirildi.\n\n" + t, reply_markup=k)

@router.message(A.g_refile, ~F.text.in_(MENU), IsAdmin())
async def a_guide_refile_bad(m: Message):
    await m.answer("Faylni hujjat (document) sifatida yuboring.")

@router.callback_query(F.data.startswith("agv:"), IsAdmin())
async def a_guide_toggle(c: CallbackQuery):
    gid = int(c.data[4:])
    await q("UPDATE guides SET active=1-COALESCE(active,0) WHERE id=?", (gid,), write=True)
    await c.answer("Bajarildi"); t, k = await guide_panel(gid); await safe_edit(c.message, t, k)

@router.callback_query(F.data.startswith("agx:"), IsAdmin())
async def a_guide_del_ask(c: CallbackQuery):
    gid = int(c.data[4:]); await c.answer()
    b = InlineKeyboardBuilder()
    b.button(text="✅ Ha, o'chirish", callback_data=f"agy:{gid}"); b.button(text="↩️ Bekor", callback_data=f"age:{gid}"); b.adjust(1)
    await safe_edit(c.message, "🗑 Qo'llanma o'chiriladi (xaridorlar ro'yxati ham). Davom etasizmi?\n"
                               "Faqat yashirmoqchi bo'lsangiz, «🙈 Yashirish» dan foydalaning.", b.as_markup())

@router.callback_query(F.data.startswith("agy:"), IsAdmin())
async def a_guide_del(c: CallbackQuery):
    gid = int(c.data[4:])
    await q("DELETE FROM user_guides WHERE guide_id=?", (gid,), write=True)
    await q("DELETE FROM guides WHERE id=?", (gid,), write=True)
    await c.answer("O'chirildi"); t, k = await guide_list_view(); await safe_edit(c.message, t, k)

# — Majburiy kanallar
async def chan_view():
    chans = await get_setting("channels", [])
    b = InlineKeyboardBuilder()
    for i, ch in enumerate(chans): b.button(text=f"🗑 {ch['title']}", callback_data=f"chd:{i}")
    b.button(text="➕ Kanal qo'shish", callback_data="cha"); b.adjust(1)
    lst = "\n".join(f"{i + 1}. {ch['title']} ({ch['id']})" for i, ch in enumerate(chans)) or "Hozircha yo'q — obuna talab qilinmaydi."
    return ("📢 Majburiy kanallar\n\n" + lst + "\n\nFoydalanuvchilar botdan foydalanishdan oldin shu kanallarga a'zo bo'lishi shart.\n"
            "⚠️ Bot har bir kanalda admin bo'lishi kerak (a'zolikni tekshirish uchun)."), b.as_markup()

@router.message(F.text == "📢 Majburiy kanal", IsAdmin())
async def a_chan(m: Message, state: FSMContext):
    await state.clear(); t, k = await chan_view(); await m.answer(t, reply_markup=k)

@router.callback_query(F.data == "cha", IsAdmin())
async def a_chan_ask(c: CallbackQuery, state: FSMContext):
    await c.answer(); await state.set_state(A.chan_add)
    await c.message.answer("Avval botni kanalga ADMIN qiling, keyin kanal usernameni yuboring: @kanal_nomi\n\n"
                           "Maxfiy kanal bo'lsa, ID va taklif havolasini shunday yuboring:\n"
                           "-1001234567890|https://t.me/+taklifhavola")

@router.message(A.chan_add, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_chan_add(m: Message, state: FSMContext):
    raw, link = m.text.strip(), None
    if "|" in raw: raw, link = [x.strip() for x in raw.split("|", 1)]
    if raw.startswith("https://t.me/"): raw = "@" + raw.rstrip("/").split("/")[-1]
    elif raw.lstrip("-").isdigit(): raw = int(raw)
    elif not raw.startswith("@"): raw = "@" + raw
    try:
        chat = await bot.get_chat(raw)
        me = await bot.get_chat_member(chat.id, (await bot.me()).id)
    except Exception:
        return await m.answer("Kanal topilmadi yoki bot unga qo'shilmagan. Botni kanalga admin qilib, qayta yuboring.")
    if me.status not in ("administrator", "creator"):
        return await m.answer("Bot kanalda admin emas. Botni admin qiling va qayta yuboring.")
    if not link:
        if not chat.username: return await m.answer("Maxfiy kanal uchun ID|havola formatida yuboring.")
        link = f"https://t.me/{chat.username}"
    chans = await get_setting("channels", [])
    if any(c["id"] == chat.id for c in chans): return await m.answer("Bu kanal allaqachon qo'shilgan.")
    chans.append({"id": chat.id, "title": chat.title or str(chat.id), "link": link})
    await set_setting("channels", chans); _sub_ok.clear(); await state.clear()
    t, k = await chan_view(); await m.answer("✅ Kanal qo'shildi.\n\n" + t, reply_markup=k)

@router.callback_query(F.data.startswith("chd:"), IsAdmin())
async def a_chan_del(c: CallbackQuery):
    chans = await get_setting("channels", []); i = int(c.data[4:])
    if i < len(chans): chans.pop(i)
    await set_setting("channels", chans); _sub_ok.clear(); await c.answer("O'chirildi")
    t, k = await chan_view(); await safe_edit(c.message, t, k)

# — Xabar yuborish
@router.message(F.text == "📣 Xabar yuborish", IsAdmin())
async def a_bc(m: Message, state: FSMContext):
    await state.set_state(A.bc); await m.answer("Hamma foydalanuvchilarga yuboriladigan xabar matnini yozing:")

@router.message(A.bc, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_bc_text(m: Message, state: FSMContext):
    await state.update_data(text=m.text)
    b = InlineKeyboardBuilder(); b.button(text="✅ Yuborish", callback_data="bc:yes"); b.button(text="❌ Bekor", callback_data="bc:no")
    await m.answer(f"Quyidagi xabar yuboriladi:\n\n{m.text}", reply_markup=b.as_markup())

@router.callback_query(F.data.startswith("bc:"), IsAdmin())
async def a_bc_go(c: CallbackQuery, state: FSMContext):
    text = (await state.get_data()).get("text"); await state.clear(); await c.answer()
    if c.data != "bc:yes" or not text: return await c.message.edit_text("Bekor qilindi.")
    ids = [x["tg_id"] for x in await q("SELECT tg_id FROM users WHERE banned=0")]
    await c.message.edit_text(f"📣 {len(ids)} ta foydalanuvchiga yuborilmoqda…")
    async def run():
        for i in ids:
            try: await bot.send_message(i, text)
            except Exception: pass
            await asyncio.sleep(0.05)
    asyncio.create_task(run())

# — Sozlamalar
@router.message(F.text == "🔧 Sozlamalar", IsAdmin())
async def a_settings(m: Message, state: FSMContext):
    await state.clear()
    b = InlineKeyboardBuilder()
    b.button(text="📚 Fanlar", callback_data="st:sub"); b.button(text="💎 Narxlar", callback_data="st:plans")
    b.button(text="💳 To'lov rekvizitlari", callback_data="st:card")
    b.button(text="👮 Adminlar", callback_data="st:adm"); b.adjust(1)
    await m.answer("🔧 Sozlamalar", reply_markup=b.as_markup())

@router.callback_query(F.data.startswith("st:"), IsAdmin())
async def a_st(c: CallbackQuery, state: FSMContext):
    act = c.data[3:]; await c.answer()
    if act == "sub":
        await state.set_state(A.subj)
        await c.message.answer(f"Hozirgi fanlar:\n{', '.join(await subjects())}\n\nYangi ro'yxatni vergul bilan yozing.\n"
                               "⚠️ Fan nomini o'zgartirsangiz, eski nom ostidagi mocklar foydalanuvchilarga ko'rinmay qoladi.")
    elif act == "plans":
        await state.clear()
        b = InlineKeyboardBuilder()
        for i, p in enumerate(await get_plans()):
            b.button(text=f"✏️ {p['title']} — {som(p['price'])}", callback_data=f"pe:{i}")
        b.button(text="📝 Butun ro'yxatni tahrirlash", callback_data="st:planslist")
        b.adjust(1)
        await c.message.answer("💎 Premium narxlari. O'zgartirmoqchi bo'lgan tarifni tanlang:", reply_markup=b.as_markup())
    elif act == "planslist":
        await state.set_state(A.plans)
        cur = "\n".join(f"{p['title']}|{p['days']}|{p['price']}" for p in await get_plans())
        await c.message.answer(f"Hozirgi tariflar (nomi|kun|narx so'mda):\n{cur}\n\n"
                               "Yangi ro'yxatni shu formatda, har qatorga bittadan yozing (tarif qo'shish yoki olib tashlash ham mumkin):")
    elif act == "card":
        await state.set_state(A.card)
        cur = await get_setting("pay_info", "") or "kiritilmagan"
        await c.message.answer(f"Hozirgi to'lov rekvizitlari:\n{cur}\n\nYangisini yozing, masalan:\n"
                               "Karta: 8600 1234 5678 9012\nEgasi: Ism Familiya\nFoydalanuvchiga shu matn ko'rsatiladi.")
    elif act == "adm":
        adm = [x["tg_id"] for x in await q("SELECT tg_id FROM admins")]
        b = InlineKeyboardBuilder(); b.button(text="➕ Qo'shish", callback_data="st:adda"); b.button(text="➖ Olib tashlash", callback_data="st:addr")
        await c.message.answer("Asosiy adminlar: " + ", ".join(map(str, sorted(SUPER_ADMINS))) +
                               "\nQo'shilgan adminlar: " + (", ".join(map(str, adm)) or "yo'q"), reply_markup=b.as_markup())
    elif act in ("adda", "addr"):
        await state.set_state(A.adm_add if act == "adda" else A.adm_del)
        await c.message.answer("Foydalanuvchining Telegram ID raqamini yozing:")

@router.message(A.subj, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_set_subj(m: Message, state: FSMContext):
    await set_setting("subjects", m.text.strip()); await state.clear(); await m.answer("✅ Fanlar saqlandi.")

@router.message(A.plans, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_set_plans(m: Message, state: FSMContext):
    plans = []
    try:
        for l in m.text.strip().splitlines():
            t, d, pr = [x.strip() for x in l.split("|")]
            plans.append({"title": t, "days": int(d), "price": int(re.sub(r"\D", "", pr))})
        assert plans and all(p["days"] > 0 and p["price"] > 0 for p in plans)
    except Exception:
        return await m.answer("Format noto'g'ri. Masalan:\n1 oy|30|69000\n3 oy|90|199000")
    await set_setting("plans", plans); await state.clear(); await m.answer("✅ Narxlar saqlandi.")

@router.message(A.adm_add, F.text, ~F.text.in_(MENU), IsAdmin())
@router.message(A.adm_del, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_set_admin(m: Message, state: FSMContext):
    if not m.text.strip().isdigit(): return await m.answer("Faqat raqamli ID yozing.")
    tid = int(m.text.strip()); add = await state.get_state() == A.adm_add.state
    if add: await q("INSERT OR IGNORE INTO admins(tg_id) VALUES(?)", (tid,), write=True)
    else: await q("DELETE FROM admins WHERE tg_id=?", (tid,), write=True)
    await state.clear(); await m.answer("✅ Admin qo'shildi." if add else "✅ Admin olib tashlandi.")

@router.callback_query(F.data.startswith("pe:"), IsAdmin())
async def a_price_pick(c: CallbackQuery, state: FSMContext):
    i = int(c.data[3:]); plans = await get_plans(); await c.answer()
    if i >= len(plans): return
    await state.set_state(A.price); await state.update_data(idx=i)
    await c.message.answer(f"«{plans[i]['title']}» hozirgi narxi: {som(plans[i]['price'])}\n"
                           "Yangi narxni so'mda yozing (masalan: 69000):")

@router.message(A.price, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_price_set(m: Message, state: FSMContext):
    digits = re.sub(r"\D", "", m.text)
    if not digits or int(digits) <= 0: return await m.answer("Faqat raqam yozing, masalan: 69000")
    i = (await state.get_data())["idx"]; plans = await get_plans()
    plans[i]["price"] = int(digits)
    await set_setting("plans", plans); await state.clear()
    await m.answer(f"✅ «{plans[i]['title']}» narxi: {som(plans[i]['price'])}")

@router.message(A.card, F.text, ~F.text.in_(MENU), IsAdmin())
async def a_set_card(m: Message, state: FSMContext):
    await set_setting("pay_info", m.text.strip()); await state.clear()
    await m.answer("✅ To'lov rekvizitlari saqlandi.")

extras.setup(router, globals())
extras2.setup(router, globals())
extras3.setup(router, globals())
extras4.setup(router, globals())
extras5.setup(router, globals())
edu.setup(router, globals())

@router.message()
async def fallback(m: Message):
    await show_main(m, "Menyudan tanlang 👇")

# ───────────── Ishga tushirish ─────────────
async def main():
    logging.basicConfig(level=logging.INFO)
    import health
    await health.start()
    await init_db()
    await extras.init()
    await extras2.init()
    await extras3.init()
    await extras5.init()
    await edu.init()
    await bot.delete_webhook(drop_pending_updates=True)
    await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
    bg = asyncio.create_task(watcher())   # vaqti tugagan mocklarni yakunlaydi
    bg2 = extras.start_tasks()
    bg3 = extras3.start_tasks()
    try:
        await dp.start_polling(bot)
    finally:
        bg.cancel(); bg2.cancel(); bg3.cancel()

if __name__ == "__main__":
    asyncio.run(main())
