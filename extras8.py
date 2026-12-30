"""🎚 Kunlik mock limiti (bepul foydalanuvchilar uchun).

• Bepul foydalanuvchi kuniga N ta mock boshlay oladi. N — admin panelda: «🎚 Kunlik limit» (default 1).
• «Kun» Toshkent vaqti bilan 23:00 dan 23:00 gacha: limit har kuni 23:00 da yangilanadi.
• Premium — cheksiz. Alohida sotib olingan mocklar (extras3.mock_buy) limitga sanalmaydi.
• Limit tugagach 🎁 referal bonusi sarflanishi mumkin (avvalgidek, bot_buttons.begin_attempt).
• Boshlangan urinishni davom ettirish limitga ta'sir qilmaydi.
• Limit fan bo'yicha emas, barcha fanlar bo'yicha umumiy hisoblanadi.
Hisob DB dagi attempts.started bo'yicha (alohida jadval kerak emas), shuning uchun bot qayta ishga tushsa ham to'g'ri ishlaydi.
Sozlama: settings.daily_free_limit.
"""
import time

from aiogram import F
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}

BTN_ADMIN = "🎚 Kunlik limit"   # admin menyusi
KEY = "daily_free_limit"        # settings kaliti
DEFAULT_LIMIT = 1               # sozlama kiritilmagan bo'lsa
MAX_LIMIT = 50
RESET_HOUR = 23                 # Toshkent vaqti bilan limit yangilanadigan soat
TZ_HOURS = 5                    # Toshkent = UTC+5 (yozgi/qishki vaqt yo'q)
QUICK = (1, 2, 3, 5, 10)        # admin paneldagi tezkor tugmalar


class L8(StatesGroup):
    num = State()


def Q(*a, **k):
    return G["q"](*a, **k)


# ——— Vaqt oynasi (server vaqt zonasiga bog'liq emas) ———
def _now(ts):
    return int(time.time() if ts is None else ts)


def window_start(ts=None):
    """Joriy «kun» boshlanishi: eng oxirgi 23:00 (Toshkent) — unix vaqtida."""
    ts = _now(ts)
    shift = ((RESET_HOUR - TZ_HOURS) % 24) * 3600   # 23:00 Toshkent = 18:00 UTC
    return ts - (ts - shift) % 86400


def next_reset(ts=None):
    ts = _now(ts)
    return window_start(ts) + 86400


def left_text(ts=None):
    ts = _now(ts)
    left = max(0, next_reset(ts) - ts)
    h, m = left // 3600, left % 3600 // 60
    return f"{h} soat {m} daq" if h else f"{m} daq"


def reset_note(ts=None):
    return f"Limit har kuni {RESET_HOUR:02d}:00 da yangilanadi (yana {left_text(ts)})."


# ——— Limit va hisob ———
async def get_limit():
    try:
        n = int(await G["get_setting"](KEY, DEFAULT_LIMIT))
    except Exception:
        n = DEFAULT_LIMIT
    return max(1, min(n, MAX_LIMIT))


async def used_today(uid):
    """Joriy davrda foydalanuvchi boshlagan urinishlar soni (sotib olingan mocklar sanalmaydi)."""
    r = await Q("SELECT COUNT(*) AS c FROM attempts a WHERE a.tg_id=? AND a.started>=? "
                "AND NOT EXISTS(SELECT 1 FROM mock_buy b WHERE b.tg_id=a.tg_id AND b.mock_id=a.mock_id)",
                (uid, window_start()), one=True)
    return r["c"]


async def limit_line():
    return f"Bugungi bepul limit ({await get_limit()} ta) tugadi. {reset_note()}"


# ——— Admin ———
async def stats():
    """(mock boshlagan bepul foydalanuvchilar, limitga yetganlar, jami urinishlar) — joriy davr uchun."""
    now = int(time.time())
    lim = await get_limit()
    rows = await Q("SELECT a.tg_id, COUNT(*) AS c FROM attempts a JOIN users u ON u.tg_id=a.tg_id "
                   "WHERE a.started>=? AND COALESCE(u.premium_until,0)<=? "
                   "AND NOT EXISTS(SELECT 1 FROM mock_buy b WHERE b.tg_id=a.tg_id AND b.mock_id=a.mock_id) "
                   "GROUP BY a.tg_id", (window_start(now), now))
    return len(rows), sum(1 for r in rows if r["c"] >= lim), sum(r["c"] for r in rows)


async def admin_view():
    lim = await get_limit()
    users, full, total = await stats()
    t = (f"🎚 Kunlik mock limiti\n\n"
         f"📝 Bepul foydalanuvchi: kuniga {lim} ta mock\n"
         f"🔄 Limit har kuni {RESET_HOUR:02d}:00 da (Toshkent vaqti) yangilanadi.\n"
         f"⏳ Keyingi yangilanishgacha: {left_text()}\n\n"
         f"📊 Joriy davrda (oxirgi yangilanishdan beri):\n"
         f"👥 Mock boshlagan bepul foydalanuvchilar: {users}\n"
         f"🔒 Limitga yetganlar: {full}\n"
         f"✍️ Jami boshlangan urinishlar: {total}\n\n"
         "💎 Premium — cheksiz. Sotib olingan mocklar limitga sanalmaydi, 🎁 referal bonusi limitdan keyin ishlatiladi.\n\n"
         "Limitni o'zgartirish uchun raqamni tanlang:")
    b = InlineKeyboardBuilder()
    for n in QUICK:
        b.button(text=f"✅ {n}" if n == lim else str(n), callback_data=f"lm:s:{n}")
    b.button(text="✏️ Boshqa son", callback_data="lm:n")
    b.button(text="🔄 Yangilash", callback_data="lm:v")
    b.adjust(len(QUICK), 2)
    return t, b.as_markup()


def setup(router, g):
    G.update(g)
    IsAdmin, MENU, safe_edit = g["IsAdmin"], g["MENU"], g["safe_edit"]

    @router.message(F.text == BTN_ADMIN, IsAdmin())
    async def lm_menu(m: Message, state):
        await state.clear()
        t, k = await admin_view()
        await m.answer(t, reply_markup=k)

    @router.callback_query(F.data.startswith("lm:"), IsAdmin())
    async def lm_cb(c: CallbackQuery, state):
        parts = c.data.split(":")
        act = parts[1] if len(parts) > 1 else ""
        if act == "v":
            await state.clear()
            await c.answer("Yangilandi")
            t, k = await admin_view()
            return await safe_edit(c.message, t, k)
        if act == "s":
            n = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            if not 1 <= n <= MAX_LIMIT:
                return await c.answer()
            await G["set_setting"](KEY, n)
            await state.clear()
            await c.answer(f"✅ Kunlik limit: {n} ta")
            t, k = await admin_view()
            return await safe_edit(c.message, t, k)
        if act == "n":
            await c.answer()
            await state.set_state(L8.num)
            return await c.message.answer(
                f"Bepul foydalanuvchi uchun kunlik mock limitini yozing (1–{MAX_LIMIT}).\n"
                f"Hozir: {await get_limit()} ta. Limit har kuni {RESET_HOUR:02d}:00 da yangilanadi.")
        await c.answer()

    @router.message(L8.num, F.text, ~F.text.in_(MENU), IsAdmin())
    async def lm_num(m: Message, state):
        digits = "".join(ch for ch in m.text if ch.isdigit())
        if not digits or not 1 <= int(digits) <= MAX_LIMIT:
            return await m.answer(f"1 dan {MAX_LIMIT} gacha raqam yozing, masalan: 3")
        await G["set_setting"](KEY, int(digits))
        await state.clear()
        t, k = await admin_view()
        await m.answer(f"✅ Endi bepul foydalanuvchi kuniga {int(digits)} ta mock yecha oladi.\n\n" + t, reply_markup=k)
