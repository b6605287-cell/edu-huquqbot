"""📢 Yangiliklar — bot yangiliklari kanali.

• Foydalanuvchi menyusida «📢 Yangiliklar» tugmasi. Bosilganda kanal havolasi tugmali xabar bilan yuboriladi.
• Kanal hali ulanmagan bo'lsa — «tayyorlanmoqda» xabari chiqadi.
• Admin «📢 Yangiliklar kanali» bo'limida ochiq (public) kanal @username ni kiritadi yoki ulanishni uzadi.
  Kodni qayta yozish shart emas.
• Kanal ochiq bo'lishi kerak; bot kanalda admin bo'lishi shart emas. Postlarni Telegram kanal adminlari yozadi.
Callback prefiksi: admin — «nw:».
"""
import re

import pgshim as aiosqlite
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}

BTN_USER = "📢 Yangiliklar"            # foydalanuvchi menyusi
BTN_ADMIN = "📢 Yangiliklar kanali"    # admin menyusi

SCHEMA = """
CREATE TABLE IF NOT EXISTS news_cfg(k TEXT PRIMARY KEY, v TEXT);
"""

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")


class NW(StatesGroup):
    target = State()


def Q(*a, **k):
    return G["q"](*a, **k)


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        await db.commit()


async def get_cfg(k):
    r = await Q("SELECT v FROM news_cfg WHERE k=?", (k,), one=True)
    return r["v"] if r else ""


async def set_cfg(k, v):
    await Q("INSERT INTO news_cfg(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (k, v), write=True)


async def del_cfg(k):
    await Q("DELETE FROM news_cfg WHERE k=?", (k,), write=True)


def parse_username(raw):
    """«@kanal», «kanal», «https://t.me/kanal» → «kanal». Yaroqsiz bo'lsa None (taklif havolalari ham rad etiladi)."""
    t = (raw or "").strip()
    t = re.sub(r"^(https?://)?(www\.)?t\.me/", "", t, flags=re.I)
    t = t.strip("/ ").lstrip("@")
    return t if USERNAME_RE.match(t) else None


async def admin_view():
    u = await get_cfg("username")
    title = await get_cfg("title")
    b = InlineKeyboardBuilder()
    b.button(text="✏️ Kanalni kiritish / o'zgartirish", callback_data="nw:e")
    if u:
        b.button(text="🗑 Ulanishni uzish", callback_data="nw:x")
    b.adjust(1)
    if u:
        head = f"📢 Yangiliklar kanali\n\n🟢 Ulangan: {title or '@' + u}\n🔗 https://t.me/{u}"
    else:
        head = ("📢 Yangiliklar kanali\n\n⚪️ Hali ulanmagan. Foydalanuvchilar «📢 Yangiliklar» tugmasini bossa, "
                "«tayyorlanmoqda» xabari chiqadi.")
    return head + "\n\nKanal ochiq (public) bo'lishi kerak. Bot kanalda admin bo'lishi shart emas.", b.as_markup()


def setup(router, g):
    G.update(g)
    IsAdmin, MENU, safe_edit = g["IsAdmin"], g["MENU"], g["safe_edit"]

    # ═══ Foydalanuvchi ═══
    @router.message(F.text == BTN_USER)
    async def news_menu(m: Message, state: FSMContext):
        await state.clear()
        u = await get_cfg("username")
        if not u:
            return await m.answer("📢 Yangiliklar kanali hozircha tayyorlanmoqda. Tez orada e'lon qilinadi.")
        title = await get_cfg("title")
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="📢 Kanalga o'tish", url=f"https://t.me/{u}")]])
        await m.answer(f"📢 {title or 'Bot yangiliklari'}\n\nBot yangiliklari shu kanalda e'lon qilinadi.",
                       reply_markup=kb)

    # ═══ Admin ═══
    @router.message(F.text == BTN_ADMIN, IsAdmin())
    async def nw_admin_menu(m: Message, state: FSMContext):
        await state.clear()
        t, k = await admin_view()
        await m.answer(t, reply_markup=k)

    @router.callback_query(F.data.startswith("nw:"), IsAdmin())
    async def nw_cb(c, state: FSMContext):
        act = c.data.split(":", 1)[1]
        if act == "e":
            await c.answer()
            await state.set_state(NW.target)
            return await c.message.answer(
                "Ochiq kanalning username'ini yuboring, masalan:\n@huquq_yangiliklari\n"
                "yoki https://t.me/huquq_yangiliklari\n\n(Bekor qilish uchun menyudan boshqa bo'limni tanlang.)")
        if act == "x":
            await state.clear()
            await del_cfg("username")
            await del_cfg("title")
            await c.answer("Ulanish uzildi")
            t, k = await admin_view()
            return await safe_edit(c.message, t, k)
        await c.answer()

    @router.message(NW.target, F.text, ~F.text.in_(MENU), IsAdmin())
    async def nw_target(m: Message, state: FSMContext):
        u = parse_username(m.text)
        if not u:
            return await m.answer("Username noto'g'ri. Masalan: @huquq_yangiliklari yoki "
                                  "https://t.me/huquq_yangiliklari (faqat ochiq kanal; taklif havolasi emas).")
        try:
            chat = await G["bot"].get_chat("@" + u)
        except Exception:
            return await m.answer("Kanal topilmadi. Username to'g'ri va kanal ochiq ekanini tekshirib, "
                                  "qayta yuboring.")
        if chat.type != "channel":
            return await m.answer("Bu kanal emas. Kanal username'ini yuboring.")
        await set_cfg("username", chat.username or u)
        await set_cfg("title", chat.title or "")
        await state.clear()
        t, k = await admin_view()
        await m.answer("✅ Kanal ulandi. Endi «📢 Yangiliklar» tugmasi shu kanalga olib boradi.\n\n" + t,
                       reply_markup=k)
