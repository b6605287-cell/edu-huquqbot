"""🔔 «Limit yangilandi» eslatmasi.

Har kuni 10:00 da (Toshkent vaqti, admin o'zgartiradi: /limitvaqt) bot quyidagi foydalanuvchilarga eslatma yuboradi:
  • bepul (Premium emas), bloklanmagan;
  • oxirgi 7 kunda kamida 1 ta mock boshlagan (ya'ni avval yechgan);
  • joriy kunlik davrda (23:00 dan beri) HECH QANDAY mockni boshlamagan.
1 ta bo'lsa ham mock boshlab qo'ygan foydalanuvchiga eslatma KETMAYDI.
7 kundan beri jim bo'lganlarga yuborilmaydi (bezovta qilmaslik uchun).
Takror yuborilmaydi: `notif` jadvalida har kun uchun belgi (restartdan keyin ham).
Bot 10:00 da o'chiq bo'lsa, 12:00 gacha yuboriladi. Limit soni va davr hisobi — extras8.
"""
import asyncio, logging, re, time

from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

import extras8

G = {}

KEY = "limit_remind_time"       # settings: «HH:MM» yoki «off»
DEFAULT_TIME = "10:00"
WINDOW_MIN = 120                # bot o'chiq bo'lsa, belgilangan vaqtdan keyin shuncha daqiqagacha yuboriladi
ACTIVE_DAYS = 7                 # shu kun ichida mock boshlagan bo'lsa eslatiladi
TZ_SEC = extras8.TZ_HOURS * 3600


def Q(*a, **k):
    return G["q"](*a, **k)


def tash_parts(ts=None):
    """(kun belgisi YYYY-MM-DD, kun boshidan o'tgan daqiqalar) — Toshkent vaqti bilan, server zonasiga bog'liq emas."""
    ts = int(time.time() if ts is None else ts) + TZ_SEC
    return time.strftime("%Y-%m-%d", time.gmtime(ts)), ts % 86400 // 60


def parse_hm(s):
    m = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?", (s or "").strip())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    return h * 60 + mi if h < 24 and mi < 60 else None


def fmt_hm(mins):
    return f"{mins // 60:02d}:{mins % 60:02d}"


async def get_time():
    v = str(await G["get_setting"](KEY, DEFAULT_TIME)).strip().lower()
    if v == "off":
        return v
    mins = parse_hm(v)
    return fmt_hm(mins) if mins is not None else DEFAULT_TIME


async def targets(ts=None):
    now = int(time.time() if ts is None else ts)
    return [r["tg_id"] for r in await Q(
        "SELECT u.tg_id FROM users u WHERE u.banned=0 AND COALESCE(u.premium_until,0)<=? "
        "AND EXISTS(SELECT 1 FROM attempts a WHERE a.tg_id=u.tg_id AND a.started>=?) "
        "AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.tg_id=u.tg_id AND a.started>=?)",
        (now, now - ACTIVE_DAYS * 86400, extras8.window_start(now)))]


async def send_all(ts=None):
    day, _ = tash_parts(ts)
    lim = await extras8.get_limit()
    text = (f"🔔 Bepul limitingiz yangilandi! Bugun {lim} ta mock yechishingiz mumkin.\n"
            "Boshlash uchun «📝 Test yechish» tugmasini bosing 👇")
    sent = 0
    for uid in await targets(ts):
        if not await G["qrc"]("INSERT OR IGNORE INTO notif(tg_id,kind) VALUES(?,?)", (uid, f"lim{day}")):
            continue   # bugun allaqachon yuborilgan
        try:
            await G["bot"].send_message(uid, text)
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    return sent


async def tick(ts=None):
    """Vaqti kelgan bo'lsa va bugun yuborilmagan bo'lsa yuboradi. Yuborilganlar sonini (yoki None) qaytaradi."""
    v = await get_time()
    if v == "off":
        return None
    day, mins = tash_parts(ts)
    target = parse_hm(v)
    if target <= mins < target + WINDOW_MIN and await G["get_setting"]("last_limit_remind", "") != day:
        await G["set_setting"]("last_limit_remind", day)
        return await send_all(ts)
    return None


async def scheduler():
    while True:
        try:
            await tick()
        except Exception:
            logging.exception("limit eslatmasi")
        await asyncio.sleep(60)


def start_tasks():
    return asyncio.create_task(scheduler())


def setup(router, g):
    G.update(g)

    @router.message(Command("limitvaqt"), g["IsAdmin"]())
    async def cmd_limit_time(m: Message, command: CommandObject):
        a = (command.args or "").strip().lower()
        cur = await get_time()
        state = "o'chirilgan 🔴" if cur == "off" else f"har kuni soat {cur} da 🟢"
        if not a:
            return await m.answer(f"🔔 «Limit yangilandi» eslatmasi: {state}\n"
                                  "Kimga: bepul, oxirgi 7 kunda mock boshlagan, lekin bugungi davrda (23:00 dan beri) "
                                  "hech narsa boshlamaganlarga.\n\nVaqtni o'zgartirish: /limitvaqt 10:30\nO'chirish: /limitvaqt off")
        if a == "off":
            await G["set_setting"](KEY, "off")
            return await m.answer("🔴 Eslatma o'chirildi. Qayta yoqish: /limitvaqt 10:00")
        mins = parse_hm(a)
        if mins is None:
            return await m.answer("Vaqtni shunday yozing: /limitvaqt 10:30 (soat 0–23, daqiqa 00–59)")
        await G["set_setting"](KEY, fmt_hm(mins))
        day, now_m = tash_parts()
        if mins > now_m:
            await G["set_setting"]("last_limit_remind", "")   # yangi vaqt hali kelmagan: bugun ham ishlaydi
            extra = "\nBugun shu vaqtda yuboriladi."
        else:
            await G["set_setting"]("last_limit_remind", day)  # bugungi vaqt o'tgan: darhol yubormaslik uchun
            extra = "\nBugungi vaqt o'tib bo'lgan, yangi vaqt ertadan ishlaydi."
        await m.answer(f"✅ Eslatma: har kuni soat {fmt_hm(mins)} da (Toshkent vaqti).{extra}")
