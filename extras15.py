"""🔊 AI ustoz ovozi.

1) «🔊 Ovozga aylantirish» tugmasi: AI ustoz javobi ostida chiqadi. Bosilsa, javob o'zbekcha ovozli xabar qilib yuboriladi.
   Ovoz: edge-tts (Microsoft uz-UZ-MadinaNeural / SardorNeural, bepul, kalit kerak emas). Zaxira: ElevenLabs
   (ELEVENLABS_API_KEY + ELEVENLABS_VOICE_ID .env da bo'lsa). Bir xil matn qayta so'ralsa, Telegram file_id keshdan olinadi
   (generatsiya ham, limit ham sarflanmaydi).
2) 🎤 Ovozli savol: AI ustoz «💬 Savol berish» yoki «🎯 Meni sinab ko'r» sessiyasida foydalanuvchi ovozli xabar yuborsa,
   bot uni matnga o'giradi (Gemini → Groq Whisper), «🎤 Eshitdim: ...» deb ko'rsatadi va xuddi matnli savoldagidek javob beradi.

extras11 (AI ustoz) funksiyalaridan foydalanadi: InAI, get_topic, history, run_ai, send_reply, after_kb, ERR_TEXT, _busy.
Limitlar (admin /ovoz bilan): har bir foydalanuvchiga kuniga N ta ovozga aylantirish va M ta ovozli savol (adminlar cheksiz).
Kun — Toshkent vaqti 00:00 dan. Jadvallar (init() yaratadi): voice_use, voice_cache. Callback: «av:t».
Sozlamalar: voice_on, voice_name, voice_tts_lim, voice_stt_lim.
Admin: /ovoz (holat), /ovoz on|off, /ovoz tts N, /ovoz stt N, /ovoz voice madina|sardor, /ovoz test.
Kerak: pip install edge-tts   (aiohttp aiogram bilan keladi).
"""
import asyncio, base64, hashlib, io, logging, os, re, time

import aiohttp
import pgshim as aiosqlite
from aiogram import F
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.types import BufferedInputFile, CallbackQuery, Message

import extras11 as E

G = {}

TTS_DEFAULT = 15          # kuniga ovozga aylantirish (bir foydalanuvchiga)
STT_DEFAULT = 20          # kuniga ovozli savol
MAX_SEC = 90              # ovozli savol davomiyligi (soniya)
MAX_CHARS = 1800          # ovozga aylantiriladigan matn (belgi)
TZ_SEC = 5 * 3600         # Toshkent = UTC+5
TIMEOUT = 40
VOICES = {"madina": "uz-UZ-MadinaNeural", "sardor": "uz-UZ-SardorNeural"}
GEMINI_DEFAULT = "gemini-flash-latest"
STT_PROMPT = ("Transcribe this voice message. The speaker speaks Uzbek (it may contain some Russian or English words). "
              "Write exactly what is said, in Uzbek Latin script. Output ONLY the transcript, with no comments, "
              "no translation and no quotes. If there is no speech, output nothing.")

SCHEMA = """
CREATE TABLE IF NOT EXISTS voice_use(tg_id INTEGER, day TEXT, k TEXT, n INTEGER DEFAULT 0, PRIMARY KEY(tg_id, day, k));
CREATE TABLE IF NOT EXISTS voice_cache(h TEXT PRIMARY KEY, file_id TEXT, ts INTEGER);
"""

_vbusy = set()
EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿⌀-⏿️‍]")


def Q(*a, **k):
    return G["q"](*a, **k)


def tday():
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + TZ_SEC))


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        await db.commit()


# ——— Sozlamalar ———
async def is_on():
    return bool(await G["get_setting"]("voice_on", True))


async def voice_short():
    v = str(await G["get_setting"]("voice_name", "madina")).lower()
    return v if v in VOICES else "madina"


async def limit_of(k):
    key, default = ("voice_tts_lim", TTS_DEFAULT) if k == "tts" else ("voice_stt_lim", STT_DEFAULT)
    try:
        n = int(await G["get_setting"](key, default))
    except Exception:
        n = default
    return max(1, min(n, 500))


async def take(uid, k):
    """Bitta amalni atomik hisoblaydi. Limit tugagan bo'lsa False. Adminlar cheksiz."""
    if await G["is_admin"](uid):
        return True
    lim = await limit_of(k)
    n = await G["qrc"]("INSERT INTO voice_use(tg_id,day,k,n) VALUES(?,?,?,1) "
                       "ON CONFLICT(tg_id,day,k) DO UPDATE SET n=n+1 WHERE n<?", (uid, tday(), k, lim))
    return n > 0


async def refund(uid, k):
    await Q("UPDATE voice_use SET n=MAX(0,n-1) WHERE tg_id=? AND day=? AND k=?", (uid, tday(), k), write=True)


# ——— Matnni ovozga tayyorlash ———
def speech_text(text):
    t = (text or "").replace(E.DISCLAIMER.strip(), "")
    t = "\n".join(l for l in t.splitlines() if not l.strip().startswith("ℹ️"))
    t = EMOJI.sub("", t)
    t = re.sub(r"[*_`#>]+", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{2,}", "\n", t).strip()
    if len(t) > MAX_CHARS:
        cut = t[:MAX_CHARS]
        i = max(cut.rfind(". "), cut.rfind("\n"), cut.rfind("? "), cut.rfind("! "))
        t = cut[:i + 1] if i > MAX_CHARS // 2 else cut
    return t.strip()


# ——— TTS ———
async def _tts_edge(text, voice):
    import edge_tts   # pip install edge-tts
    buf = bytearray()

    async def run():
        async for ch in edge_tts.Communicate(text, voice).stream():
            if ch["type"] == "audio":
                buf.extend(ch["data"])

    await asyncio.wait_for(run(), TIMEOUT)
    if not buf:
        raise RuntimeError("edge-tts: bo'sh ovoz")
    return bytes(buf)


async def _tts_eleven(text):
    key, vid = os.getenv("ELEVENLABS_API_KEY", "").strip(), os.getenv("ELEVENLABS_VOICE_ID", "").strip()
    if not key or not vid:
        raise RuntimeError("ElevenLabs sozlanmagan")
    model = os.getenv("ELEVENLABS_MODEL", "eleven_v3")
    timeout = aiohttp.ClientTimeout(total=TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(f"https://api.elevenlabs.io/v1/text-to-speech/{vid}?output_format=mp3_44100_64",
                          headers={"xi-api-key": key, "Content-Type": "application/json"},
                          json={"text": text, "model_id": model}) as r:
            if r.status != 200:
                raise RuntimeError(f"ElevenLabs HTTP {r.status} {(await r.text())[:120]}")
            return await r.read()


async def synth(text, voice_key=None):
    """(mp3 baytlar, provayder). Avval edge-tts, keyin ElevenLabs (bo'lsa). Ishlamasa RuntimeError."""
    voice = VOICES[voice_key or await voice_short()]
    errs = []
    for name, fn in (("edge-tts", lambda: _tts_edge(text, voice)), ("ElevenLabs", lambda: _tts_eleven(text))):
        try:
            return await fn(), name
        except Exception as e:
            logging.warning("TTS %s xato: %s", name, e)
            errs.append(f"{name}: {e}")
    raise RuntimeError("; ".join(errs))


# ——— STT ———
async def _post(url, headers, **kw):
    timeout = aiohttp.ClientTimeout(total=TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(url, headers=headers, **kw) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status} {(await r.text())[:150]}")
            return await r.json()


async def _stt_gemini(audio):
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY yo'q")
    model = str(await G["get_setting"]("ai_model_gemini", os.getenv("GEMINI_MODEL", "").strip() or GEMINI_DEFAULT))
    data = await _post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        {"x-goog-api-key": key, "Content-Type": "application/json"},
        json={"contents": [{"role": "user", "parts": [
            {"text": STT_PROMPT},
            {"inlineData": {"mimeType": "audio/ogg", "data": base64.b64encode(audio).decode()}}]}],
              "generationConfig": {"temperature": 0, "maxOutputTokens": 3000}})
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


async def _stt_groq(audio):
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GROQ_API_KEY yo'q")
    form = aiohttp.FormData()
    form.add_field("file", audio, filename="voice.ogg", content_type="audio/ogg")
    form.add_field("model", os.getenv("GROQ_STT_MODEL", "whisper-large-v3-turbo"))
    form.add_field("language", "uz")
    form.add_field("response_format", "json")
    data = await _post("https://api.groq.com/openai/v1/audio/transcriptions",
                       {"Authorization": f"Bearer {key}"}, data=form)
    return data.get("text", "")


def clean_stt(t):
    t = (t or "").strip().strip('"«»“”').strip()
    return re.sub(r"\s+", " ", t)


async def transcribe(audio):
    """(matn, provayder). Avval Gemini, keyin Groq Whisper. Ikkalasi ham ishlamasa RuntimeError; nutq yo'q bo'lsa ('', nom)."""
    errs = []
    for name, fn in (("Gemini", _stt_gemini), ("Groq", _stt_groq)):
        try:
            text = clean_stt(await fn(audio))
            if text:
                return text, name
            errs.append(f"{name}: bo'sh")
        except Exception as e:
            logging.warning("STT %s xato: %s", name, e)
            errs.append(f"{name}: {e}")
    if all(e.endswith("bo'sh") for e in errs):
        return "", "-"
    raise RuntimeError("; ".join(errs))


async def download(bot, file_obj):
    buf = io.BytesIO()
    await bot.download(file_obj, destination=buf)
    return buf.getvalue()


def setup(router, g):
    G.update(g)
    IsAdmin = g["IsAdmin"]
    bot = g["bot"]

    # ═══ 🔊 Ovozga aylantirish tugmasi ═══
    @router.callback_query(F.data == "av:t")
    async def av_tts(c: CallbackQuery, u):
        uid = c.from_user.id
        if not await is_on():
            return await c.answer("Ovozli javob vaqtincha o'chirilgan.", show_alert=True)
        text = speech_text(c.message.text or "")
        if len(text) < 3:
            return await c.answer("Ovozga aylantirish uchun matn topilmadi.", show_alert=True)
        v = await voice_short()
        h = hashlib.sha1(f"{v}|{text}".encode()).hexdigest()
        hit = await Q("SELECT file_id FROM voice_cache WHERE h=?", (h,), one=True)
        if hit:
            try:
                await c.answer("🔊")
                return await c.message.answer_voice(hit["file_id"])
            except Exception:
                logging.warning("keshdagi ovoz yuborilmadi, qaytadan yaratiladi")
        if uid in _vbusy:
            return await c.answer("⏳ Oldingi ovoz tayyorlanmoqda…", show_alert=True)
        if not await take(uid, "tts"):
            return await c.answer(f"Bugungi ovozli javob limiti tugadi ({await limit_of('tts')} ta). "
                                  "Ertaga qayta urinib ko'ring.", show_alert=True)
        await c.answer("🔊 Ovoz tayyorlanmoqda…")
        _vbusy.add(uid)
        try:
            try:
                await bot.send_chat_action(c.message.chat.id, "record_voice")
            except Exception:
                pass
            audio, prov = await synth(text, v)
            msg = await c.message.answer_voice(BufferedInputFile(audio, filename="javob.mp3"))
            try:
                await Q("INSERT OR REPLACE INTO voice_cache(h,file_id,ts) VALUES(?,?,?)",
                        (h, msg.voice.file_id, int(time.time())), write=True)
            except Exception:
                logging.exception("voice_cache")
        except Exception:
            logging.exception("av_tts")
            await refund(uid, "tts")
            try:
                await c.message.answer("🔇 Hozir ovozga aylantirib bo'lmadi. Birozdan keyin qayta urinib ko'ring (limit sarflanmadi).")
            except Exception:
                pass
        finally:
            _vbusy.discard(uid)

    # ═══ 🎤 Ovozli savol (AI ustoz sessiyasida) ═══
    @router.message(StateFilter(None), F.voice, E.InAI())
    async def ai_voice(m: Message, ses, u):
        uid = m.from_user.id
        if not await is_on():
            return await m.answer("Ovozli savol vaqtincha o'chirilgan. Savolni matn bilan yozing.")
        topic = await E.get_topic(ses["topic_id"])
        if not topic or not topic["active"]:
            await E.end_session(uid)
            return await m.answer("Bu mavzu yopilgan. «🎓 Online darslar» dan qayta tanlang.")
        if (m.voice.duration or 0) > MAX_SEC:
            return await m.answer(f"Ovozli xabar {MAX_SEC} soniyadan oshmasin. Qisqaroq yozib yuboring yoki matn yozing.")
        if uid in E._busy:
            return await m.answer("⏳ Oldingi javob tayyorlanmoqda, biroz kuting.")
        if not await take(uid, "stt"):
            return await m.answer(f"Bugungi ovozli savol limiti tugadi ({await limit_of('stt')} ta). "
                                  "Savolni matn bilan yozishingiz mumkin.")
        E._busy.add(uid)
        try:
            try:
                await bot.send_chat_action(m.chat.id, "typing")
            except Exception:
                pass
            try:
                text, _ = await transcribe(await download(bot, m.voice))
            except Exception:
                logging.exception("ai_voice: STT")
                await refund(uid, "stt")
                return await m.answer("🎤 Ovozni o'qib bo'lmadi. Qayta yuboring yoki savolni matn bilan yozing.")
            if not text:
                await refund(uid, "stt")
                return await m.answer("🎤 Nutq eshitilmadi. Aniqroq gapirib qayta yuboring yoki matn yozing.")
            text = text[:E.USER_MAX]
            await m.answer(f"🎤 Eshitdim: «{text}»")
            msgs = await E.history(uid, topic["id"], ses["mode"], ses["since"])
            msgs.append({"role": "user", "content": text})
            out, err = await E.run_ai(uid, topic, ses["mode"], msgs, text)
            if err:
                await refund(uid, "stt")
                return await m.answer(E.ERR_TEXT.get(err, E.ERR_TEXT["fail"]))
            await Q("UPDATE ai_sess SET ts=? WHERE tg_id=?", (int(time.time()), uid), write=True)
            await E.send_reply(m, out, E.after_kb(topic, with_end=True))
        finally:
            E._busy.discard(uid)

    # Sessiyasiz ovozli xabar: tushuntirish (boshqa handlerlar ushlamagan holatda)
    @router.message(StateFilter(None), F.voice)
    async def voice_hint(m: Message):
        await m.answer("🎤 Ovozli savol uchun: «🎓 Online darslar» → «🤖 AI ustoz» → mavzu → «💬 Savol berish» ni tanlang, "
                       "so'ng ovozli xabar yuboring.")

    # ═══ Admin: /ovoz ═══
    @router.message(Command("ovoz"), IsAdmin())
    async def cmd_ovoz(m: Message, command: CommandObject):
        a = (command.args or "").split()
        sub = a[0].lower() if a else ""
        if sub in ("on", "off"):
            await g["set_setting"]("voice_on", sub == "on")
            return await m.answer("🟢 Ovozli funksiyalar yoqildi." if sub == "on" else "🔴 Ovozli funksiyalar o'chirildi.")
        if sub in ("tts", "stt"):
            if len(a) < 2 or not a[1].isdigit() or not 1 <= int(a[1]) <= 500:
                return await m.answer(f"Format: /ovoz {sub} 15 (1–500)")
            await g["set_setting"]("voice_tts_lim" if sub == "tts" else "voice_stt_lim", int(a[1]))
            what = "ovozga aylantirish" if sub == "tts" else "ovozli savol"
            return await m.answer(f"✅ Bir foydalanuvchi kuniga {int(a[1])} ta {what} qila oladi.")
        if sub == "voice":
            if len(a) < 2 or a[1].lower() not in VOICES:
                return await m.answer("Format: /ovoz voice madina (ayol) yoki /ovoz voice sardor (erkak)")
            await g["set_setting"]("voice_name", a[1].lower())
            return await m.answer(f"✅ Ovoz: {a[1].lower()}. (Yangi ovoz bilan qayta yaratiladi, eski keshga tegmaydi.)")
        if sub == "test":
            try:
                audio, prov = await synth("Assalomu alaykum! Bu ovozli javobni sinash uchun qisqa xabar.")
                await m.answer_voice(BufferedInputFile(audio, filename="test.mp3"), caption=f"✅ TTS ishladi: {prov}")
            except Exception as e:
                await m.answer(f"❌ TTS ishlamadi:\n{str(e)[:600]}\n\nedge-tts o'rnatilganmi? pip install -U edge-tts")
            return
        try:
            import edge_tts  # noqa: F401
            edge = "✅"
        except ImportError:
            edge = "❌ pip install edge-tts"
        st = await Q("SELECT COALESCE(SUM(CASE WHEN k='tts' THEN n END),0) AS t, COALESCE(SUM(CASE WHEN k='stt' THEN n END),0) AS s, "
                     "COUNT(DISTINCT tg_id) AS u FROM voice_use WHERE day=?", (tday(),), one=True)
        cache = (await Q("SELECT COUNT(*) AS c FROM voice_cache", one=True))["c"]
        mark = lambda ok: "✅" if ok else "❌"
        eleven = bool(os.getenv("ELEVENLABS_API_KEY") and os.getenv("ELEVENLABS_VOICE_ID"))
        await m.answer(
            f"🔊 Ovozli funksiyalar: {'🟢 yoqilgan' if await is_on() else '🔴 o`chirilgan'}\n"
            f"🗣 Ovoz: {await voice_short()} ({VOICES[await voice_short()]})\n"
            f"👤 Kunlik limit: ovozga aylantirish {await limit_of('tts')} · ovozli savol {await limit_of('stt')} (admin — cheksiz)\n\n"
            f"TTS: edge-tts {edge} · ElevenLabs zaxira {mark(eleven)}\n"
            f"STT: Gemini {mark(os.getenv('GEMINI_API_KEY'))} · Groq Whisper {mark(os.getenv('GROQ_API_KEY'))}\n\n"
            f"📊 Bugun: {st['t']} ta ovoz, {st['s']} ta ovozli savol ({st['u']} foydalanuvchi) · keshda: {cache} ta ovoz\n\n"
            "Buyruqlar:\n/ovoz on | /ovoz off\n/ovoz tts 15 | /ovoz stt 20\n/ovoz voice madina|sardor\n/ovoz test — ovozni sinash")
