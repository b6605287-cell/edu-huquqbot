"""🤖 AI ustoz (Online darslar bo'limida).

Oqim:  🎓 Online darslar → [👨‍🏫 Online ustoz | 🤖 AI ustoz]
       🤖 AI ustoz → kitoblar (8, 9, 10, 11) → mavzular → 3 rejim:
         📖 Mavzuni tushuntir · 💬 Savol berish · 🎯 Meni sinab ko'r
       Qo'shimcha: ❌ Xatolarim dagi xato ostida «🤖 AI tushuntirsin» (4-rejim).

Limit:
  • 💎 Premium, pullik dars sotib olganlar (ol_access: status=ok, kind=paid) va adminlar — cheksiz.
  • Qolganlar — kuniga N ta MAVZU (default 1; admin o'zgartiradi). Kun — Toshkent vaqti bilan 00:00 dan.
    Xato tushuntirish — kuniga M ta (default 3).
  • Xarajatni cheklash: har bir foydalanuvchiga kuniga ko'pi bilan K ta AI xabar (default 40, hammaga).
Model: Claude Haiku (admin settings.ai_model yoki AI_MODEL muhit o'zgaruvchisi orqali almashtiriladi).
Kerak: ANTHROPIC_API_KEY (muhit o'zgaruvchisi) va `pip install anthropic`.
Callback prefikslari: foydalanuvchi — «ai:», admin — «ak:». Holat DB da (ai_sess), FSM ga bog'liq emas.
"""
import asyncio, importlib.util, logging, os, time

import pgshim as aiosqlite
from aiogram import F
from aiogram.filters import BaseFilter, StateFilter
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}

BTN_ADMIN = "🤖 AI ustoz boshqaruvi"   # admin menyusi
BOOKS = (8, 9, 10, 11)
DEFAULT_MODEL = "claude-haiku-5-5"
TZ_SEC = 5 * 3600          # Toshkent = UTC+5
SESSION_TTL = 30 * 60      # savol-javob sessiyasi nofaol bo'lsa tugaydi
MAX_TOKENS = 800
HIST = 8                   # suhbat xotirasi (oxirgi xabarlar soni)
CONTENT_MAX = 20000        # admin biriktiradigan darslik matni (belgi)
CONTENT_USE = 12000        # AI ga beriladigan qismi
USER_MAX = 1500            # foydalanuvchi xabari (belgi)
Q_TOPIC, Q_ERR, Q_CAP = (1, 2, 3, 5, 10), (1, 3, 5, 10), (20, 40, 80, 150)
DISCLAIMER = "\n\nℹ️ O'quv maqsadida. Muhim joyda (modda raqami, jazo) rasmiy manbadan tekshiring."

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_topic(
  id INTEGER PRIMARY KEY AUTOINCREMENT, book INTEGER, title TEXT, content TEXT DEFAULT '',
  active INTEGER DEFAULT 1, created INTEGER);
CREATE TABLE IF NOT EXISTS ai_use(tg_id INTEGER, day TEXT, k TEXT, PRIMARY KEY(tg_id, day, k));
CREATE TABLE IF NOT EXISTS ai_chat(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, topic_id INTEGER, mode TEXT, role TEXT, content TEXT, ts INTEGER);
CREATE INDEX IF NOT EXISTS ix_ai_chat_u ON ai_chat(tg_id, ts);
CREATE INDEX IF NOT EXISTS ix_ai_chat_t ON ai_chat(tg_id, topic_id, mode, id);
CREATE TABLE IF NOT EXISTS ai_sess(
  tg_id INTEGER PRIMARY KEY, topic_id INTEGER, mode TEXT, since INTEGER DEFAULT 0, ts INTEGER);
"""
# ai_use.k: «t<mavzu id>» (bugun ochilgan mavzu) yoki «e<vaqt>» (xato tushuntirish)
# ai_chat.mode: e (tushuntir) · q (savol) · z (sinov) · x (xato tushuntirish)

BASE = ("Sen O'zbekiston huquqi bo'yicha o'quvchilarga DTM va Milliy sertifikatga tayyorlanishda yordam beradigan ustozsan. "
        "Faqat o'zbek tilida (lotin yozuvida), sodda va aniq javob ber. "
        "Telegram uchun oddiy matn yoz: markdown belgilarini (**, #, `) ishlatma; ro'yxat kerak bo'lsa raqam yoki tire ishlat. "
        "Javob 250 so'zdan oshmasin. "
        "Modda raqami, sana yoki jazo miqdorini aniq bilmasang, to'qima: 'aniq raqamni rasmiy manbadan tekshiring' deb ayt. "
        "Faqat huquq va o'qishga oid savollarga javob ber; boshqa mavzuga 'Men faqat huquq bo'yicha yordam bera olaman' deb qaytar. ")
TASKS = {
    "e": ("Vazifa: mavzuni qisqa konspekt qilib tushuntir: asosiy tushunchalar, 3-5 ta muhim fikr va bitta oddiy hayotiy misol. "
          "Oxirida 'Savolingiz bormi?' deb so'ra."),
    "q": "Vazifa: o'quvchining savollariga shu mavzu doirasida javob ber. Savol mavzudan juda uzoq bo'lsa, mavzuga qaytishni taklif qil.",
    "z": ("Vazifa: o'quvchini shu mavzu bo'yicha sinab ko'r. Har safar BITTA test savol ber (A, B, C, D variantlar bilan). "
          "O'quvchi javob bergach, to'g'ri yoki noto'g'riligini ayt, 1-2 gapda izohla va keyingi savolni ber. Bir vaqtda faqat bitta savol."),
    "x": ("Vazifa: o'quvchi xato qilgan test savolini tushuntir: nega to'g'ri javob aynan shu, nega o'quvchi tanlagan variant noto'g'ri, "
          "va esda saqlash uchun qisqa maslahat. Faqat shu savol haqida yoz."),
}

_busy = set()
_client = None


class AD(StatesGroup):
    topics = State()
    content = State()
    name = State()


def Q(*a, **k):
    return G["q"](*a, **k)


# ——— Vaqt, sozlamalar ———
def tday(ts=None):
    return time.strftime("%Y-%m-%d", time.gmtime((time.time() if ts is None else ts) + TZ_SEC))


def tday_start():
    ts = int(time.time())
    return ts - (ts + TZ_SEC) % 86400


async def _num(key, default, lo, hi):
    try:
        n = int(await G["get_setting"](key, default))
    except Exception:
        n = default
    return max(lo, min(n, hi))


async def topic_limit():
    return await _num("ai_topic_limit", 1, 1, 50)


async def err_limit():
    return await _num("ai_err_limit", 3, 1, 100)


async def msg_cap():
    return await _num("ai_msg_cap", 40, 5, 500)


async def is_on():
    return bool(await G["get_setting"]("ai_on", True))


async def get_model():
    m = await G["get_setting"]("ai_model", os.getenv("AI_MODEL", DEFAULT_MODEL))
    return str(m or DEFAULT_MODEL)


def problem():
    """AI ishlamaydigan sabab (matn) yoki None."""
    if not os.getenv("ANTHROPIC_API_KEY"):
        return "no_key"
    if importlib.util.find_spec("anthropic") is None:
        return "no_lib"
    return None


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        await db.commit()


# ——— Foydalanuvchi huquqi va limit ———
async def unlimited(uid, u):
    if G["is_prem"](u) or await G["is_admin"](uid):
        return True
    try:   # pullik dars sotib olgan (extras10 ulangan bo'lsa)
        return bool(await Q("SELECT 1 FROM ol_access WHERE tg_id=? AND status='ok' AND kind='paid' LIMIT 1",
                            (uid,), one=True))
    except Exception:
        return False


async def used_topics(uid):
    return {r["k"] for r in await Q("SELECT k FROM ai_use WHERE tg_id=? AND day=? AND k LIKE 't%'", (uid, tday()))}


async def access(uid, u, tid):
    """(ruxsat, bugun ochilgan mavzular soni, limit). Cheksiz foydalanuvchida (True, None, None)."""
    if await unlimited(uid, u):
        return True, None, None
    used, lim = await used_topics(uid), await topic_limit()
    return (f"t{tid}" in used or len(used) < lim), len(used), lim


async def mark_topic(uid, tid):
    await Q("INSERT OR IGNORE INTO ai_use(tg_id,day,k) VALUES(?,?,?)", (uid, tday(), f"t{tid}"), write=True)


async def limit_note(uid, u):
    if await unlimited(uid, u):
        return "💎 Siz uchun AI ustoz cheksiz."
    used, lim = await used_topics(uid), await topic_limit()
    return (f"🆓 Bepul rejada kuniga {lim} ta mavzu (bugun: {min(len(used), lim)}/{lim}), har kuni 00:00 da yangilanadi.\n"
            "💎 Premium yoki pullik dars egalari uchun cheksiz.")


# ——— AI chaqiruvi ———
async def call_ai(system, msgs):
    """(matn, xato) qaytaradi."""
    global _client
    p = problem()
    if p:
        return None, p
    try:
        import anthropic
        if _client is None:
            _client = anthropic.AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY"), timeout=60)
        r = await _client.messages.create(model=await get_model(), max_tokens=MAX_TOKENS, system=system, messages=msgs)
        text = "".join(b.text for b in r.content if getattr(b, "type", "") == "text").strip()
        if not text:
            return None, "fail"
        return text, None
    except Exception:
        logging.exception("AI chaqiruvi")
        return None, "fail"


def clean(text):
    out = []
    for line in text.replace("**", "").replace("__", "").splitlines():
        out.append(line.lstrip("# ").rstrip() if line.lstrip().startswith("#") else line.rstrip())
    return "\n".join(out).strip()


def build_system(topic, mode):
    if mode == "x" or not topic:
        return BASE + TASKS["x"]
    s = BASE + f"Joriy mavzu: {topic['book']}-kitob, «{topic['title']}». "
    content = (topic.get("content") or "").strip()
    if content:
        s += ("Quyida darslikdan olingan matn bor. Asosan shunga tayan; matnda bo'lmagan narsani qo'shsang, "
              "buni 'darslikda yo'q, umumiy ma'lumot' deb belgila.\n---\n" + content[:CONTENT_USE] + "\n---\n")
    return s + TASKS.get(mode, TASKS["q"])


ERR_TEXT = {
    "cap": "⏳ Bugungi AI xabarlar limiti tugadi. Ertaga davom ettiramiz.",
    "no_key": "AI ustoz hozircha sozlanmagan. Admin bilan bog'laning (❓ Yordam).",
    "no_lib": "AI ustoz hozircha sozlanmagan. Admin bilan bog'laning (❓ Yordam).",
    "fail": "⚠️ AI hozir javob bera olmadi. Birozdan keyin urinib ko'ring.",
}


async def run_ai(uid, topic, mode, msgs, user_text):
    """(javob, xato). Muvaffaqiyatli bo'lsagina suhbat jurnaliga yoziladi."""
    used = (await Q("SELECT COUNT(*) AS c FROM ai_chat WHERE tg_id=? AND role='user' AND ts>=?",
                    (uid, tday_start()), one=True))["c"]
    if used >= await msg_cap():
        return None, "cap"
    text, err = await call_ai(build_system(topic, mode), msgs)
    if err:
        return None, err
    text = clean(text)
    now, tid = int(time.time()), (topic["id"] if topic else 0)
    await Q("INSERT INTO ai_chat(tg_id,topic_id,mode,role,content,ts) VALUES(?,?,?,?,?,?)",
            (uid, tid, mode, "user", user_text, now), write=True)
    await Q("INSERT INTO ai_chat(tg_id,topic_id,mode,role,content,ts) VALUES(?,?,?,?,?,?)",
            (uid, tid, mode, "assistant", text, now), write=True)
    return text, None


async def history(uid, tid, mode, since):
    rows = await Q("SELECT role, content FROM ai_chat WHERE tg_id=? AND topic_id=? AND mode=? AND id>? "
                   "ORDER BY id DESC LIMIT ?", (uid, tid, mode, since, HIST))
    rows.reverse()
    while rows and rows[0]["role"] != "user":
        rows.pop(0)
    return [{"role": r["role"], "content": r["content"]} for r in rows]


async def last_chat_id():
    return (await Q("SELECT COALESCE(MAX(id),0) AS m FROM ai_chat", one=True))["m"]


async def set_session(uid, tid, mode, since):
    await Q("INSERT INTO ai_sess(tg_id,topic_id,mode,since,ts) VALUES(?,?,?,?,?) ON CONFLICT(tg_id) DO UPDATE SET "
            "topic_id=excluded.topic_id, mode=excluded.mode, since=excluded.since, ts=excluded.ts",
            (uid, tid, mode, since, int(time.time())), write=True)


async def end_session(uid):
    await Q("DELETE FROM ai_sess WHERE tg_id=?", (uid,), write=True)


def split_text(text, limit=3900):
    out = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > limit // 2 else limit
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    out.append(text)
    return out


async def send_reply(target, text, kb=None):
    parts = split_text(text)
    for i, part in enumerate(parts):
        await target.answer(part, reply_markup=kb if i == len(parts) - 1 else None)


async def typing(chat_id):
    try:
        await G["bot"].send_chat_action(chat_id, "typing")
    except Exception:
        pass


# ——— Foydalanuvchi ko'rinishlari ———
async def get_topic(tid):
    return await Q("SELECT * FROM ai_topic WHERE id=?", (tid,), one=True)


async def root_view(uid, u):
    """«🎓 Online darslar» bosilganda birinchi ekran (extras10.ol_menu dan chaqiriladi)."""
    if not await is_on():
        import extras10
        return await extras10.list_view(uid, u)
    b = InlineKeyboardBuilder()
    b.button(text="👨‍🏫 Online ustoz", callback_data="ol:l")
    b.button(text="🤖 AI ustoz", callback_data="ai:r")
    b.adjust(1)
    return ("🎓 Online darslar\n\n👨‍🏫 Online ustoz — jonli darslar (yopiq guruh)\n"
            "🤖 AI ustoz — darslik mavzulari bo'yicha 24/7 yordamchi\n\nTanlang:"), b.as_markup()


async def books_view(uid, u):
    cnt = {r["book"]: r["c"] for r in await Q("SELECT book, COUNT(*) AS c FROM ai_topic WHERE active=1 GROUP BY book")}
    b = InlineKeyboardBuilder()
    for n in BOOKS:
        b.button(text=f"📘 {n}-kitob" + (f" · {cnt[n]} mavzu" if cnt.get(n) else ""), callback_data=f"ai:b:{n}")
    b.button(text="⬅️ Orqaga", callback_data="ai:0")
    b.adjust(1)
    return "🤖 AI ustoz\n\nKitobni tanlang:\n\n" + await limit_note(uid, u), b.as_markup()


async def topics_view(book, uid, u):
    rows = await Q("SELECT * FROM ai_topic WHERE book=? AND active=1 ORDER BY id", (book,))
    used = set() if await unlimited(uid, u) else await used_topics(uid)
    b = InlineKeyboardBuilder()
    for t in rows:
        b.button(text=("✅ " if f"t{t['id']}" in used else "📖 ") + t["title"][:55], callback_data=f"ai:t:{t['id']}")
    b.button(text="⬅️ Kitoblar", callback_data="ai:r")
    b.adjust(1)
    head = f"📘 {book}-kitob\n\n"
    head += "Mavzuni tanlang:" if rows else "Bu kitobda hozircha mavzu yo'q. Tez orada qo'shiladi."
    return head + "\n\n" + await limit_note(uid, u), b.as_markup()


async def lock_view(topic):
    lim = await topic_limit()
    b = InlineKeyboardBuilder()
    for i, p in enumerate(await G["get_plans"]()):
        b.button(text=f"💎 {p['title']} — {G['som'](p['price'])}", callback_data=f"buy:{i}")
    b.button(text="🎓 Pullik dars (Online ustoz)", callback_data="ol:l")
    b.button(text="⬅️ Mavzular", callback_data=f"ai:b:{topic['book']}")
    b.adjust(1)
    return (f"🔒 Bugungi bepul limit tugadi (kuniga {lim} ta mavzu). Limit har kuni 00:00 da yangilanadi.\n\n"
            "💎 Premium yoki pullik darsni sotib olsangiz, AI ustoz cheksiz ochiladi."), b.as_markup()


async def topic_view(uid, u, tid):
    topic = await get_topic(tid)
    back = InlineKeyboardBuilder()
    back.button(text="⬅️ Kitoblar", callback_data="ai:r")
    if not topic or not topic["active"]:
        return "Bu mavzu topilmadi.", back.as_markup()
    ok, _, _ = await access(uid, u, tid)
    if not ok:
        return await lock_view(topic)
    b = InlineKeyboardBuilder()
    b.button(text="📖 Mavzuni tushuntir", callback_data=f"ai:m:e:{tid}")
    b.button(text="💬 Savol berish", callback_data=f"ai:m:q:{tid}")
    b.button(text="🎯 Meni sinab ko'r", callback_data=f"ai:m:z:{tid}")
    b.button(text="⬅️ Mavzular", callback_data=f"ai:b:{topic['book']}")
    b.adjust(1)
    return (f"📖 {topic['title']}\n📘 {topic['book']}-kitob\n\nQanday ishlaymiz?\n\n"
            + await limit_note(uid, u)), b.as_markup()


def after_kb(topic, with_end=False):
    b = InlineKeyboardBuilder()
    tid = topic["id"]
    if with_end:
        b.button(text="⏹ Tugatish", callback_data=f"ai:x:{tid}")
    else:
        b.button(text="💬 Savol berish", callback_data=f"ai:m:q:{tid}")
        b.button(text="🎯 Meni sinab ko'r", callback_data=f"ai:m:z:{tid}")
    b.button(text="⬅️ Mavzular", callback_data=f"ai:b:{topic['book']}")
    b.adjust(1)
    return b.as_markup()


# ——— Admin ko'rinishlari ———
async def admin_view():
    on, lim, el, cap = await is_on(), await topic_limit(), await err_limit(), await msg_cap()
    n_all = (await Q("SELECT COUNT(*) AS c FROM ai_topic", one=True))["c"]
    n_act = (await Q("SELECT COUNT(*) AS c FROM ai_topic WHERE active=1", one=True))["c"]
    ds = tday_start()
    s = await Q("SELECT COUNT(DISTINCT tg_id) AS u, COALESCE(SUM(role='assistant'),0) AS a FROM ai_chat WHERE ts>=?",
                (ds,), one=True)
    tot = (await Q("SELECT COUNT(*) AS c FROM ai_chat WHERE role='assistant'", one=True))["c"]
    p = problem()
    api = {"no_key": "🔴 ANTHROPIC_API_KEY yo'q", "no_lib": "🔴 `pip install anthropic` kerak"}.get(p, "🟢 tayyor")
    t = (f"🤖 AI ustoz\n\nHolat: {'🟢 yoqilgan' if on else '🔴 o`chirilgan (Online darslarda ko`rinmaydi)'}\n"
         f"API: {api}\nModel: {await get_model()}\n\n"
         f"📚 Mavzular: {n_act} faol / {n_all} jami\n\n"
         f"📚 Bepul: kuniga {lim} ta mavzu\n❌ Bepul: kuniga {el} ta xato tushuntirish\n"
         f"💬 Har bir foydalanuvchiga kuniga {cap} ta AI xabar (hammaga, xarajatni cheklaydi)\n"
         "💎 Premium, pullik dars egalari va adminlar mavzu limitidan ozod.\n\n"
         f"📊 Bugun: {s['u']} foydalanuvchi, {s['a']} ta javob · Jami javoblar: {tot}\n\n"
         "Tugmalar: 📚 mavzu limiti · ❌ xato tushuntirish limiti · 💬 kunlik xabar limiti")
    b = InlineKeyboardBuilder()
    b.button(text="🔴 O'chirish" if on else "🟢 Yoqish", callback_data="ak:t")
    for n in Q_TOPIC:
        b.button(text=f"📚 {n}" + (" ✅" if n == lim else ""), callback_data=f"ak:s:{n}")
    for n in Q_ERR:
        b.button(text=f"❌ {n}" + (" ✅" if n == el else ""), callback_data=f"ak:e:{n}")
    for n in Q_CAP:
        b.button(text=f"💬 {n}" + (" ✅" if n == cap else ""), callback_data=f"ak:c:{n}")
    b.button(text="📘 Kitoblar va mavzular", callback_data="ak:bl")
    b.button(text="🔄 Yangilash", callback_data="ak:v")
    b.adjust(1, len(Q_TOPIC), len(Q_ERR), len(Q_CAP), 1, 1)
    return t, b.as_markup()


async def abooks_view():
    cnt = {r["book"]: r["c"] for r in await Q("SELECT book, COUNT(*) AS c FROM ai_topic GROUP BY book")}
    b = InlineKeyboardBuilder()
    for n in BOOKS:
        b.button(text=f"📘 {n}-kitob · {cnt.get(n, 0)} mavzu", callback_data=f"ak:b:{n}")
    b.button(text="⬅️ Orqaga", callback_data="ak:v")
    b.adjust(1)
    return "📘 Kitobni tanlang:", b.as_markup()


async def abook_view(book):
    rows = await Q("SELECT * FROM ai_topic WHERE book=? ORDER BY id", (book,))
    b = InlineKeyboardBuilder()
    for t in rows:
        b.button(text=f"{'🟢' if t['active'] else '⚪️'} {t['title'][:50]}" + (" 📝" if (t['content'] or '').strip() else ""),
                 callback_data=f"ak:o:{t['id']}")
    b.button(text="➕ Mavzular qo'shish", callback_data=f"ak:n:{book}")
    b.button(text="⬅️ Kitoblar", callback_data="ak:bl")
    b.adjust(1)
    return (f"📘 {book}-kitob · {len(rows)} mavzu\n🟢 ochiq · ⚪️ yashirin · 📝 darslik matni biriktirilgan\n\n"
            "Mavzuni tanlang yoki yangilarini qo'shing:"), b.as_markup()


async def atopic_view(tid):
    t = await get_topic(tid)
    if not t:
        return "Mavzu topilmadi.", None
    n = len((t["content"] or "").strip())
    text = (f"📖 {t['title']}\n📘 {t['book']}-kitob\nHolat: {'🟢 ochiq' if t['active'] else '⚪️ yashirin'}\n"
            f"📝 Darslik matni: {f'{n} belgi' if n else 'yo`q (AI o`z bilimidan tushuntiradi)'}\n\n"
            "💡 Darslik matnini biriktirsangiz, AI aynan shu matnga tayanadi va xato qilish ehtimoli kamayadi.")
    b = InlineKeyboardBuilder()
    b.button(text="📝 Matn biriktirish", callback_data=f"ak:ct:{tid}")
    b.button(text="🧹 Matnni tozalash", callback_data=f"ak:cc:{tid}")
    b.button(text="✏️ Nomi", callback_data=f"ak:nm:{tid}")
    b.button(text="🙈 Yashirish" if t["active"] else "👁 Ochish", callback_data=f"ak:tv:{tid}")
    b.button(text="🗑 O'chirish", callback_data=f"ak:x:{tid}")
    b.button(text="⬅️ Orqaga", callback_data=f"ak:b:{t['book']}")
    b.adjust(2, 2, 1, 1)
    return text, b.as_markup()


class InAI(BaseFilter):
    """Foydalanuvchi AI savol-javob sessiyasida bo'lsa (DB asosida)."""
    async def __call__(self, event):
        s = await Q("SELECT * FROM ai_sess WHERE tg_id=?", (event.from_user.id,), one=True)
        if not s:
            return False
        if time.time() - s["ts"] > SESSION_TTL:
            await end_session(event.from_user.id)
            return False
        return {"ses": s}


def setup(router, g):
    G.update(g)
    IsAdmin, MENU, safe_edit = g["IsAdmin"], g["MENU"], g["safe_edit"]

    # ═══ Foydalanuvchi ═══
    @router.callback_query(F.data.startswith("ai:"))
    async def ai_cb(c: CallbackQuery, u):
        uid = c.from_user.id
        p = c.data.split(":")
        act = p[1] if len(p) > 1 else ""
        arg = int(p[2]) if len(p) > 2 and p[2].isdigit() else None

        if act == "0":
            await c.answer()
            t, k = await root_view(uid, u)
            return await safe_edit(c.message, t, k)
        if act == "r":
            await c.answer()
            t, k = await books_view(uid, u)
            return await safe_edit(c.message, t, k)
        if act == "b" and arg in BOOKS:
            await c.answer()
            t, k = await topics_view(arg, uid, u)
            return await safe_edit(c.message, t, k)
        if act == "t" and arg is not None:
            await c.answer()
            t, k = await topic_view(uid, u, arg)
            return await safe_edit(c.message, t, k)
        if act == "x":
            await end_session(uid)
            await c.answer("Tugatildi")
            topic = await get_topic(arg) if arg else None
            if topic:
                t, k = await topic_view(uid, u, topic["id"])
                return await c.message.answer(t, reply_markup=k)
            return
        if act == "m" and len(p) > 3 and p[3].isdigit():
            return await ai_mode(c, u, p[2], int(p[3]))
        if act == "e":
            return await ai_explain_error(c, u)
        await c.answer()

    async def ai_mode(c, u, mode, tid):
        uid = c.from_user.id
        topic = await get_topic(tid)
        if mode not in ("e", "q", "z") or not topic or not topic["active"]:
            return await c.answer("Mavzu topilmadi", show_alert=True)
        ok, _, _ = await access(uid, u, tid)
        if not ok:
            await c.answer()
            t, k = await lock_view(topic)
            return await safe_edit(c.message, t, k)
        if problem():
            return await c.answer(ERR_TEXT["no_key"], show_alert=True)
        if uid in _busy:
            return await c.answer("⏳ Oldingi javob tayyorlanmoqda…", show_alert=True)
        await c.answer("⏳" if mode != "q" else None)
        if mode == "q":
            await mark_topic(uid, tid)
            await set_session(uid, tid, "q", await last_chat_id())
            return await c.message.answer(
                f"💬 Savol berish · {topic['title']}\n\nShu mavzu bo'yicha savolingizni yozing. "
                "Tugatish uchun pastdagi tugmani bosing.", reply_markup=after_kb(topic, with_end=True))
        _busy.add(uid)
        try:
            await typing(c.message.chat.id)
            if mode == "e":
                msgs = [{"role": "user", "content": "Mavzuni tushuntirib ber."}]
                text, err = await run_ai(uid, topic, "e", msgs, "(mavzuni tushuntir)")
                if err:
                    return await c.message.answer(ERR_TEXT[err])
                await mark_topic(uid, tid)
                return await send_reply(c.message, text + DISCLAIMER, after_kb(topic))
            since = await last_chat_id()   # «z»: sinov
            msgs = [{"role": "user", "content": "Boshlaymiz. Birinchi savolni ber."}]
            text, err = await run_ai(uid, topic, "z", msgs, msgs[0]["content"])
            if err:
                return await c.message.answer(ERR_TEXT[err])
            await mark_topic(uid, tid)
            await set_session(uid, tid, "z", since)
            await send_reply(c.message, "🎯 Sinov boshlandi. Javobingizni (A, B, C yoki D) yozing.\n\n" + text,
                             after_kb(topic, with_end=True))
        finally:
            _busy.discard(uid)

    async def ai_explain_error(c, u):
        uid = c.from_user.id
        text = (c.message.text or "").strip()
        if not text:
            return await c.answer()
        unl = await unlimited(uid, u)
        if not unl:
            n = (await Q("SELECT COUNT(*) AS c FROM ai_use WHERE tg_id=? AND day=? AND k LIKE 'e%'",
                         (uid, tday()), one=True))["c"]
            if n >= await err_limit():
                return await c.answer("Bugungi bepul tushuntirish limiti tugadi. Premium yoki pullik dars bilan cheksiz.",
                                      show_alert=True)
        if problem():
            return await c.answer(ERR_TEXT["no_key"], show_alert=True)
        if uid in _busy:
            return await c.answer("⏳ Oldingi javob tayyorlanmoqda…", show_alert=True)
        await c.answer("⏳ AI tushuntirmoqda…")
        _busy.add(uid)
        try:
            await typing(c.message.chat.id)
            msg = "Quyidagi test natijasini tushuntir:\n\n" + text[:2500]
            out, err = await run_ai(uid, None, "x", [{"role": "user", "content": msg}], "(xato tushuntirish)")
            if err:
                return await c.message.answer(ERR_TEXT[err])
            if not unl:
                await Q("INSERT OR IGNORE INTO ai_use(tg_id,day,k) VALUES(?,?,?)",
                        (uid, tday(), f"e{time.time_ns()}"), write=True)
            await send_reply(c.message, "🤖 " + out + DISCLAIMER)
        finally:
            _busy.discard(uid)

    @router.message(StateFilter(None), F.text, ~F.text.startswith("/"), ~F.text.in_(MENU), InAI())
    async def ai_text(m: Message, ses):
        uid = m.from_user.id
        topic = await get_topic(ses["topic_id"])
        if not topic or not topic["active"]:
            await end_session(uid)
            return await m.answer("Bu mavzu yopilgan. «🎓 Online darslar» dan qayta tanlang.")
        if uid in _busy:
            return await m.answer("⏳ Oldingi javob tayyorlanmoqda, biroz kuting.")
        _busy.add(uid)
        try:
            await typing(m.chat.id)
            msgs = await history(uid, topic["id"], ses["mode"], ses["since"])
            user_text = m.text.strip()[:USER_MAX]
            msgs.append({"role": "user", "content": user_text})
            text, err = await run_ai(uid, topic, ses["mode"], msgs, user_text)
            if err:
                return await m.answer(ERR_TEXT[err])
            await Q("UPDATE ai_sess SET ts=? WHERE tg_id=?", (int(time.time()), uid), write=True)
            await send_reply(m, text, after_kb(topic, with_end=True))
        finally:
            _busy.discard(uid)

    # ═══ Admin ═══
    @router.message(F.text == BTN_ADMIN, IsAdmin())
    async def ak_menu(m: Message, state):
        await state.clear()
        t, k = await admin_view()
        await m.answer(t, reply_markup=k)

    @router.callback_query(F.data.startswith("ak:"), IsAdmin())
    async def ak_cb(c: CallbackQuery, state):
        p = c.data.split(":")
        act = p[1] if len(p) > 1 else ""
        arg = int(p[2]) if len(p) > 2 and p[2].isdigit() else None

        async def show(t, k):
            await c.answer()
            await safe_edit(c.message, t, k)

        if act == "v":
            await state.clear()
            t, k = await admin_view()
            return await show(t, k)
        if act == "t":
            await g["set_setting"]("ai_on", not await is_on())
            t, k = await admin_view()
            return await show(t, k)
        if act in ("s", "e", "c") and arg is not None:
            key = {"s": "ai_topic_limit", "e": "ai_err_limit", "c": "ai_msg_cap"}[act]
            await g["set_setting"](key, arg)
            t, k = await admin_view()
            return await show(t, k)
        if act == "bl":
            await state.clear()
            t, k = await abooks_view()
            return await show(t, k)
        if act == "b" and arg in BOOKS:
            await state.clear()
            t, k = await abook_view(arg)
            return await show(t, k)
        if act == "n" and arg in BOOKS:
            await c.answer()
            await state.set_state(AD.topics)
            await state.update_data(book=arg)
            return await c.message.answer(
                f"📘 {arg}-kitob mavzularini yuboring — har qatorga bitta mavzu nomi, masalan:\n\n"
                "Huquq tushunchasi va belgilari\nDavlat va huquq\nKonstitutsiya asoslari\n\n"
                "(bir xabarda ko'pi bilan 60 ta mavzu)")
        if arg is None:
            return await c.answer()
        t = await get_topic(arg)
        if not t:
            await c.answer("Mavzu topilmadi", show_alert=True)
            tt, kk = await abooks_view()
            return await safe_edit(c.message, tt, kk)
        if act == "o":
            await state.clear()
            tt, kk = await atopic_view(arg)
            return await show(tt, kk)
        if act == "tv":
            await Q("UPDATE ai_topic SET active=1-COALESCE(active,0) WHERE id=?", (arg,), write=True)
            tt, kk = await atopic_view(arg)
            return await show(tt, kk)
        if act == "cc":
            await Q("UPDATE ai_topic SET content='' WHERE id=?", (arg,), write=True)
            tt, kk = await atopic_view(arg)
            return await show(tt, kk)
        if act == "ct":
            await c.answer()
            await state.set_state(AD.content)
            await state.update_data(tid=arg)
            b = InlineKeyboardBuilder()
            b.button(text="✅ Tayyor", callback_data=f"ak:o:{arg}")
            return await c.message.answer(
                f"📝 «{t['title']}» uchun darslik matnini yuboring. Matn uzun bo'lsa, bir necha xabarga bo'lib yuboring — "
                f"hammasi ketma-ket qo'shiladi (jami {CONTENT_MAX} belgigacha). Tugagach «✅ Tayyor» ni bosing.",
                reply_markup=b.as_markup())
        if act == "nm":
            await c.answer()
            await state.set_state(AD.name)
            await state.update_data(tid=arg)
            return await c.message.answer(f"Yangi nomni yozing (hozir: {t['title']}):")
        if act == "x":
            b = InlineKeyboardBuilder()
            b.button(text="✅ Ha, o'chirish", callback_data=f"ak:y:{arg}")
            b.button(text="↩️ Bekor", callback_data=f"ak:o:{arg}")
            b.adjust(1)
            return await show(f"🗑 «{t['title']}» mavzusi o'chiriladi. Davom etasizmi?\n"
                              "(Faqat yashirmoqchi bo'lsangiz, «🙈 Yashirish» dan foydalaning.)", b.as_markup())
        if act == "y":
            await Q("DELETE FROM ai_topic WHERE id=?", (arg,), write=True)
            tt, kk = await abook_view(t["book"])
            return await show(tt, kk)
        await c.answer()

    @router.message(AD.topics, F.text, ~F.text.in_(MENU), IsAdmin())
    async def ak_topics(m: Message, state):
        book = (await state.get_data()).get("book")
        if book not in BOOKS:
            await state.clear()
            return await m.answer("Jarayon eskirgan. «🤖 AI ustoz boshqaruvi» dan qaytadan boshlang.")
        have = {r["title"].strip().lower() for r in await Q("SELECT title FROM ai_topic WHERE book=?", (book,))}
        added = skipped = 0
        for line in m.text.splitlines()[:60]:
            t = line.strip().lstrip("-•*0123456789.) ").strip()
            if not 2 <= len(t) <= 120 or t.lower() in have:
                skipped += bool(line.strip())
                continue
            have.add(t.lower())
            await Q("INSERT INTO ai_topic(book,title,created) VALUES(?,?,?)", (book, t, int(time.time())), write=True)
            added += 1
        await state.clear()
        tt, kk = await abook_view(book)
        note = f"✅ {added} ta mavzu qo'shildi."
        if skipped:
            note += f"\n⚠️ {skipped} ta qator o'tkazib yuborildi (takror yoki juda qisqa/uzun)."
        await m.answer(note + "\n\n" + tt, reply_markup=kk)

    @router.message(AD.content, F.text, ~F.text.in_(MENU), IsAdmin())
    async def ak_content(m: Message, state):
        tid = (await state.get_data()).get("tid")
        t = await get_topic(tid) if tid else None
        if not t:
            await state.clear()
            return await m.answer("Mavzu topilmadi.")
        cur = (t["content"] or "").strip()
        new = (cur + "\n" + m.text.strip()).strip() if cur else m.text.strip()
        cut = len(new) > CONTENT_MAX
        new = new[:CONTENT_MAX]
        await Q("UPDATE ai_topic SET content=? WHERE id=?", (new, tid), write=True)
        b = InlineKeyboardBuilder()
        b.button(text="✅ Tayyor", callback_data=f"ak:o:{tid}")
        await m.answer(f"✅ Qabul qilindi. Jami: {len(new)} belgi." + (" ⚠️ Limitga yetdi, ortig'i kesildi." if cut else "")
                       + "\nYana yuborishingiz yoki «✅ Tayyor» ni bosishingiz mumkin.", reply_markup=b.as_markup())

    @router.message(AD.name, F.text, ~F.text.in_(MENU), IsAdmin())
    async def ak_name(m: Message, state):
        tid = (await state.get_data()).get("tid")
        t = m.text.strip()
        if not tid or not await get_topic(tid):
            await state.clear()
            return await m.answer("Mavzu topilmadi.")
        if not 2 <= len(t) <= 120:
            return await m.answer("Nom 2-120 belgidan iborat bo'lsin.")
        await Q("UPDATE ai_topic SET title=? WHERE id=?", (t, tid), write=True)
        await state.clear()
        tt, kk = await atopic_view(tid)
        await m.answer("✅ Saqlandi.\n\n" + tt, reply_markup=kk)