"""🤖 AI izohi (Gemini + Groq zaxira).

• Premium foydalanuvchi mock tugagach «🤖 AI izohi» tugmasini bosadi → xato/javobsiz savollar ro'yxati → savolni tanlaydi →
  AI nega to'g'ri javob to'g'ri va nega foydalanuvchining javobi noto'g'ri ekanini o'zbek tilida tushuntiradi.
• Avval Gemini, u xato bersa yoki limitga yetsa — avtomatik Groq. Kalitlar faqat .env da: GEMINI_API_KEY, GROQ_API_KEY.
• Bir xil (savol, javob) uchun izoh keshlanadi (ai_cache): qayta so'ralsa AI chaqirilmaydi va limit sarflanmaydi.
• Kunlik limit har foydalanuvchiga (default 10, admin /ai limit N). Adminlar uchun cheksiz.
• Faqat bot ichidagi savollar uchun (fayl-testlarda savol matni yo'q).
• Admin: /ai (holat), /ai on|off, /ai limit N, /ai model gemini|groq NOM, /ai test, /ai clear [savol_id].
Callback prefiksi: «ai:». Yangi jadvallar: ai_log, ai_cache (init() yaratadi). Sozlamalar: ai_on, ai_daily, ai_model_gemini, ai_model_groq.
"""
import asyncio, json, logging, os, re, time

import aiohttp
import pgshim as aiosqlite
from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}

DEFAULT_DAILY = 10
MAX_DAILY = 200
TIMEOUT = 25                      # soniya (har bir provayder uchun)
MAX_BTN = 40                      # ro'yxatda ko'rsatiladigan savollar soni
GEMINI_DEFAULT = "gemini-flash-latest"
GROQ_DEFAULT = "llama-3.3-70b-versatile"
DISCLAIMER = "\n\n⚠️ Bu AI javobi. Qonun matni bilan tekshirib ko'ring."

SYSTEM = (
    "Sen O'zbekiston huquqi bo'yicha test savollarini tushuntiruvchi repetitorsan. "
    "Faqat o'zbek tilida (lotin yozuvi), sodda va aniq yoz. Javob 120 so'zdan oshmasin. "
    "Tuzilma: 1) nega to'g'ri javob to'g'ri; 2) foydalanuvchi tanlagan javob nega noto'g'ri (agar u javob bergan bo'lsa); "
    "3) eslab qolish uchun bitta qisqa maslahat. "
    "Variant harflarini (A, B, C, D) ishlatma — javob matnining o'zini ayt. "
    "Qonun, modda yoki raqamni aniq bilmasang, to'qima: «aniq moddani qonun matnidan tekshiring» de. "
    "Markdown ishlatma (yulduzcha, #, backtick yo'q), oddiy matn yoz."
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_log(tg_id INTEGER, day TEXT, n INTEGER DEFAULT 0, PRIMARY KEY(tg_id, day));
CREATE TABLE IF NOT EXISTS ai_cache(qid INTEGER, ans INTEGER, text TEXT, provider TEXT, ts INTEGER, PRIMARY KEY(qid, ans));
"""

_busy = set()
_sem = None


def Q(*a, **k):
    return G["q"](*a, **k)


def today():
    return time.strftime("%Y-%m-%d")


def _semaphore():
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(3)   # bir vaqtda ko'pi bilan 3 ta AI so'rovi
    return _sem


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        await db.commit()


# ——— Sozlamalar ———
async def is_on():
    return bool(await G["get_setting"]("ai_on", True))


async def daily_limit():
    try:
        n = int(await G["get_setting"]("ai_daily", DEFAULT_DAILY))
    except Exception:
        n = DEFAULT_DAILY
    return max(1, min(n, MAX_DAILY))


def key_of(name):
    return os.getenv("GEMINI_API_KEY" if name == "gemini" else "GROQ_API_KEY", "").strip()


async def model_of(name):
    env = os.getenv("GEMINI_MODEL" if name == "gemini" else "GROQ_MODEL", "").strip()
    default = GEMINI_DEFAULT if name == "gemini" else GROQ_DEFAULT
    return str(await G["get_setting"](f"ai_model_{name}", env or default))


# ——— AI chaqirish ———
def clean(t):
    t = (t or "").replace("**", "").replace("__", "").replace("`", "")
    t = re.sub(r"(?m)^\s*#+\s*", "", t)
    return t.strip()[:3300]


async def _post(url, headers, body):
    timeout = aiohttp.ClientTimeout(total=TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(url, headers=headers, json=body) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status} {(await r.text())[:150]}")
            return await r.json()


async def _gemini(prompt):
    key = key_of("gemini")
    if not key:
        raise RuntimeError("GEMINI_API_KEY yo'q")
    model = await model_of("gemini")
    data = await _post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        {"x-goog-api-key": key, "Content-Type": "application/json"},
        {"systemInstruction": {"parts": [{"text": SYSTEM}]},
         "contents": [{"role": "user", "parts": [{"text": prompt}]}],
         "generationConfig": {"temperature": 0.3, "maxOutputTokens": 2000}})
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


async def _groq(prompt):
    key = key_of("groq")
    if not key:
        raise RuntimeError("GROQ_API_KEY yo'q")
    model = await model_of("groq")
    data = await _post(
        "https://api.groq.com/openai/v1/chat/completions",
        {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        {"model": model, "temperature": 0.3, "max_tokens": 900,
         "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]})
    return data["choices"][0]["message"]["content"]


async def ask(prompt):
    """(matn, provayder nomi). Avval Gemini, keyin Groq. Ikkalasi ham ishlamasa RuntimeError."""
    errs = []
    for name, fn in (("Gemini", _gemini), ("Groq", _groq)):
        try:
            text = clean(await fn(prompt))
            if text:
                return text, name
            errs.append(f"{name}: bo'sh javob")
        except Exception as e:
            logging.warning("AI %s xato: %s", name, e)
            errs.append(f"{name}: {e}")
    raise RuntimeError("; ".join(errs))


def build_prompt(x, a):
    opts = "\n".join(f"- {x[k]}" for k in "abcd")
    mine = x["abcd"[a]] if isinstance(a, int) and 0 <= a <= 3 else "javob bermagan"
    p = (f"Savol: {x['text']}\n\nVariantlar:\n{opts}\n\n"
         f"To'g'ri javob: {x['abcd'[x['correct']]]}\nFoydalanuvchi javobi: {mine}")
    if x.get("explanation"):
        p += f"\nAdmin izohi: {x['explanation']}"
    return p


# ——— Limit ———
async def used_today(uid):
    r = await Q("SELECT n FROM ai_log WHERE tg_id=? AND day=?", (uid, today()), one=True)
    return r["n"] if r else 0


async def take(uid):
    """Bitta so'rovni atomik hisoblaydi. Limit tugagan bo'lsa False. Adminlar uchun cheksiz."""
    if await G["is_admin"](uid):
        return True
    lim = await daily_limit()
    n = await G["qrc"]("INSERT INTO ai_log(tg_id,day,n) VALUES(?,?,1) "
                       "ON CONFLICT(tg_id,day) DO UPDATE SET n=n+1 WHERE n<?", (uid, today(), lim))
    return n > 0


async def refund(uid):
    await Q("UPDATE ai_log SET n=MAX(0,n-1) WHERE tg_id=? AND day=?", (uid, today()), write=True)


# ——— Xato savollar ———
async def wrong_items(att):
    """[(indeks, savol_id, foydalanuvchi_javobi)] — xato yoki javobsiz savollar (faqat bot ichidagi mock)."""
    try:
        qids = json.loads(att["qids"] or "[]")
        ans = json.loads(att["answers"] or "[]")
    except Exception:
        return []
    if not qids or not isinstance(ans, list):
        return []
    rows = {r["id"]: r for r in await Q(
        f"SELECT id, correct FROM questions WHERE id IN ({','.join('?' * len(qids))})", qids)}
    return [(n, qid, a) for n, (qid, a) in enumerate(zip(qids, ans))
            if qid in rows and a != rows[qid]["correct"]]


async def allowed(uid, u):
    return G["is_prem"](u) or await G["is_admin"](uid)


def setup(router, g):
    G.update(g)
    IsAdmin = g["IsAdmin"]

    async def get_att(uid, aid):
        return await Q("SELECT * FROM attempts WHERE id=? AND tg_id=? AND status='done'", (aid, uid), one=True)

    async def is_file_mock(att):
        mk = await Q("SELECT akey FROM mocks WHERE id=?", (att["mock_id"],), one=True)
        return bool(mk and mk.get("akey"))

    # ——— Foydalanuvchi: xato savollar ro'yxati ———
    @router.callback_query(F.data.startswith("ai:r:"))
    async def ai_list(c: CallbackQuery, u):
        uid = c.from_user.id
        if not await allowed(uid, u):
            return await c.answer("🤖 AI izohi faqat Premium'da.", show_alert=True)
        if not await is_on():
            return await c.answer("AI izohi vaqtincha o'chirilgan.", show_alert=True)
        att = await get_att(uid, int(c.data[5:]))
        if not att:
            return await c.answer("Urinish topilmadi", show_alert=True)
        if await is_file_mock(att):
            return await c.answer("AI izohi faqat bot ichidagi savollar uchun. Fayl-testda savol matni yo'q.", show_alert=True)
        items = await wrong_items(att)
        if not items:
            return await c.answer("🎉 Xato yo'q, izoh kerak emas!", show_alert=True)
        await c.answer()
        lim = await daily_limit()
        quota = "cheksiz" if await g["is_admin"](uid) else f"{await used_today(uid)}/{lim}"
        b = InlineKeyboardBuilder()
        for n, qid, a in items[:MAX_BTN]:
            b.button(text=str(n + 1), callback_data=f"ai:q:{att['id']}:{n}")
        b.adjust(6)
        extra = f"\n(dastlabki {MAX_BTN} tasi ko'rsatildi)" if len(items) > MAX_BTN else ""
        await c.message.answer(
            f"🤖 AI izohi\n\nXato yoki javobsiz savollar: {len(items)} ta.{extra}\n"
            "Izoh kerak bo'lgan savol raqamini bosing.\n\n"
            f"Bugungi AI so'rovlari: {quota}\n"
            "ℹ️ Bir xil savolni qayta so'rasangiz, limit sarflanmaydi.", reply_markup=b.as_markup())

    # ——— Foydalanuvchi: bitta savol izohi ———
    @router.callback_query(F.data.startswith("ai:q:"))
    async def ai_explain(c: CallbackQuery, u):
        uid = c.from_user.id
        if not await allowed(uid, u):
            return await c.answer("🤖 AI izohi faqat Premium'da.", show_alert=True)
        if not await is_on():
            return await c.answer("AI izohi vaqtincha o'chirilgan.", show_alert=True)
        try:
            _, _, aid, n = c.data.split(":")
            aid, n = int(aid), int(n)
        except ValueError:
            return await c.answer()
        if uid in _busy:
            return await c.answer("Oldingi izoh tayyorlanmoqda, biroz kuting…", show_alert=True)
        att = await get_att(uid, aid)
        if not att:
            return await c.answer("Urinish topilmadi", show_alert=True)
        item = next((t for t in await wrong_items(att) if t[0] == n), None)
        if not item:
            return await c.answer("Bu savol topilmadi yoki to'g'ri javob berilgan", show_alert=True)
        _, qid, a = item
        x = await Q("SELECT * FROM questions WHERE id=?", (qid,), one=True)
        if not x:
            return await c.answer("Savol o'chirilgan", show_alert=True)
        head = (f"🤖 {n + 1}-savol izohi\n\n❓ {x['text'][:300]}\n"
                f"✅ To'g'ri javob: {x['abcd'[x['correct']]]}\n\n")
        hit = await Q("SELECT text FROM ai_cache WHERE qid=? AND ans=?", (qid, a), one=True)
        if hit:
            await c.answer()
            return await c.message.answer(head + hit["text"] + DISCLAIMER)
        if not await take(uid):
            return await c.answer(f"Bugungi AI limiti tugadi ({await daily_limit()} ta). Ertaga qayta urinib ko'ring.",
                                  show_alert=True)
        await c.answer()
        _busy.add(uid)
        wait = await c.message.answer("🤖 Izoh tayyorlanmoqda…")
        try:
            async with _semaphore():
                text, prov = await ask(build_prompt(x, a))
            await Q("INSERT OR REPLACE INTO ai_cache(qid,ans,text,provider,ts) VALUES(?,?,?,?,?)",
                    (qid, a, text, prov, int(time.time())), write=True)
            await wait.edit_text(head + text + DISCLAIMER)
        except Exception:
            logging.exception("ai_explain")
            await refund(uid)
            try:
                await wait.edit_text("😕 AI hozir javob bera olmadi. Keyinroq qayta urinib ko'ring (limit sarflanmadi).")
            except Exception:
                pass
        finally:
            _busy.discard(uid)

    # ——— Admin: /ai ———
    @router.message(Command("ai"), IsAdmin())
    async def cmd_ai(m: Message, command: CommandObject):
        a = (command.args or "").split()
        sub = a[0].lower() if a else ""
        if sub in ("on", "off"):
            await g["set_setting"]("ai_on", sub == "on")
            return await m.answer("🟢 AI izohi yoqildi." if sub == "on" else "🔴 AI izohi o'chirildi.")
        if sub == "limit":
            if len(a) < 2 or not a[1].isdigit() or not 1 <= int(a[1]) <= MAX_DAILY:
                return await m.answer(f"Format: /ai limit 10 (1–{MAX_DAILY})")
            await g["set_setting"]("ai_daily", int(a[1]))
            return await m.answer(f"✅ Har bir Premium foydalanuvchi kuniga {int(a[1])} ta AI izoh so'ray oladi.")
        if sub == "model":
            if len(a) < 3 or a[1].lower() not in ("gemini", "groq") or not re.fullmatch(r"[\w.\-:/]{3,80}", a[2]):
                return await m.answer("Format: /ai model gemini gemini-flash-latest\nyoki: /ai model groq llama-3.3-70b-versatile")
            await g["set_setting"](f"ai_model_{a[1].lower()}", a[2])
            return await m.answer(f"✅ {a[1].lower()} modeli: {a[2]}")
        if sub == "clear":
            if len(a) > 1 and a[1].isdigit():
                n = await g["qrc"]("DELETE FROM ai_cache WHERE qid=?", (int(a[1]),))
            else:
                n = await g["qrc"]("DELETE FROM ai_cache")
            return await m.answer(f"🗑 Keshdan {n} ta izoh o'chirildi.")
        if sub == "test":
            try:
                text, prov = await ask("Bitta qisqa jumla bilan o'zbekcha salom ber.")
                return await m.answer(f"✅ {prov} ishladi:\n{text[:300]}")
            except Exception as e:
                return await m.answer(f"❌ Ikkala provayder ham ishlamadi:\n{str(e)[:600]}")
        st = await Q("SELECT COALESCE(SUM(n),0) AS s, COUNT(*) AS u FROM ai_log WHERE day=?", (today(),), one=True)
        cache = (await Q("SELECT COUNT(*) AS c FROM ai_cache", one=True))["c"]
        mark = lambda name: "✅" if key_of(name) else "❌ (.env da yo'q)"
        await m.answer(
            f"🤖 AI izohi: {'🟢 yoqilgan' if await is_on() else '🔴 o`chirilgan'}\n"
            f"👤 Kunlik limit: {await daily_limit()} ta (Premium foydalanuvchiga; admin — cheksiz)\n"
            f"🔑 Gemini: {mark('gemini')} · model: {await model_of('gemini')}\n"
            f"🔑 Groq: {mark('groq')} · model: {await model_of('groq')}\n"
            f"📊 Bugun: {st['s']} ta so'rov ({st['u']} foydalanuvchi) · keshda: {cache} ta izoh\n\n"
            "Buyruqlar:\n/ai on | /ai off\n/ai limit 10\n/ai model gemini NOM | /ai model groq NOM\n"
            "/ai test — ulanishni tekshirish\n/ai clear [savol_id] — keshni tozalash")
