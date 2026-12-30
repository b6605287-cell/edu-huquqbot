"""🎓 Online darslar.

• Admin «🎓 Darslar boshqaruvi» orqali dars (kurs) yaratadi: nom, tavsif/jadval, narx, yopiq Telegram kanal yoki guruh.
• Foydalanuvchi menyusida «🎓 Online darslar»: darslar ro'yxati → tafsilot → qo'shilish.
• Kirish shanba mock chiptasiga o'xshash: Premium — bepul (har dars uchun admin o'chirib qo'yishi mumkin),
  oddiy foydalanuvchi — bir martalik narx (Telegram invoice yoki karta + chek → admin tasdiqlaydi). Narx 0 bo'lsa — hamma uchun bepul.
• Kanal usuli: admin kanal/guruh ID sini beradi (bot u yerda admin bo'lishi shart) → har bir foydalanuvchiga 24 soat
  amal qiladigan BIR KISHILIK havola yaratiladi. Yoki doimiy taklif havolasi beriladi (u boshqalarga uzatilishi mumkin).
• Admin: talabalar ro'yxati, talabalarga xabar yuborish (dars vaqti, eslatma), yashirish/ochish, o'chirish.
Callback prefikslari: foydalanuvchi — «ol:», admin — «oa:». Payload (invoice): «c:<user>:<dars>».
"""
import asyncio, logging, re, time

import pgshim as aiosqlite
from aiogram import F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message)
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}
_tasks = set()

BTN_USER = "🎓 Online darslar"        # foydalanuvchi menyusi
BTN_ADMIN = "🎓 Darslar boshqaruvi"   # admin menyusi
LINK_TTL = 24 * 3600                  # bir kishilik havola amal qilish muddati (soniya)

SCHEMA = """
CREATE TABLE IF NOT EXISTS ol_course(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, descr TEXT DEFAULT '', price INTEGER DEFAULT 0,
  link TEXT DEFAULT '', chat_id INTEGER, premium_free INTEGER DEFAULT 1, active INTEGER DEFAULT 1, created INTEGER);
CREATE TABLE IF NOT EXISTS ol_access(
  id INTEGER PRIMARY KEY AUTOINCREMENT, course_id INTEGER, tg_id INTEGER, status TEXT, kind TEXT,
  price INTEGER DEFAULT 0, ts INTEGER, UNIQUE(course_id, tg_id));
"""
# ol_access.status: new (chek kutilmoqda) → wait (admin tekshiryapti) → ok (kirish bor); kind: paid | premium | free
ICON = {"paid": "💳", "premium": "💎", "free": "🆓"}


class OD(StatesGroup):
    receipt = State()
    title = State()
    descr = State()
    price = State()
    target = State()
    edit = State()
    msg = State()


def Q(*a, **k):
    return G["q"](*a, **k)


def som(n):
    return G["som"](n)


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        await db.commit()


# ——— Yordamchilar ———
async def get_course(cid, active_only=False):
    sql = "SELECT * FROM ol_course WHERE id=?" + (" AND active=1" if active_only else "")
    return await Q(sql, (cid,), one=True)


async def acc_row(cid, uid):
    return await Q("SELECT * FROM ol_access WHERE course_id=? AND tg_id=?", (cid, uid), one=True)


async def has_access(uid, u, c):
    if (c["price"] or 0) <= 0:
        return True
    if c["premium_free"] and G["is_prem"](u):
        return True
    if await G["is_admin"](uid):
        return True
    r = await acc_row(c["id"], uid)
    return bool(r and r["status"] == "ok")


def price_line(c):
    if (c["price"] or 0) <= 0:
        return "💰 Narxi: bepul"
    if c["premium_free"]:
        return f"💎 Premium — bepul\n🆓 Oddiy foydalanuvchi — {som(c['price'])} (bir martalik)"
    return f"💰 Narxi: {som(c['price'])} (bir martalik)"


async def make_link(c):
    """Kanal ID berilgan bo'lsa — bir kishilik havola, aks holda doimiy havola."""
    if c.get("chat_id"):
        try:
            l = await G["bot"].create_chat_invite_link(c["chat_id"], member_limit=1,
                                                       expire_date=int(time.time()) + LINK_TTL)
            return l.invite_link
        except Exception as e:
            logging.warning("havola yaratib bo'lmadi (dars %s): %s", c.get("id"), e)
    return c.get("link") or ""


async def send_join(chat_id, c, head):
    """Foydalanuvchiga «qo'shilish» havolasini yuboradi. True — havola yuborildi."""
    link = await make_link(c)
    try:
        if not link:
            await G["bot"].send_message(chat_id, head + "\n\n⚠️ Qo'shilish havolasi hali kiritilmagan. "
                                                        "«❓ Yordam» orqali admin bilan bog'laning.")
            return False
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔗 Darsga qo'shilish", url=link)]])
        note = f"\n\nHavola faqat sizga, {LINK_TTL // 3600} soat amal qiladi." if c.get("chat_id") else ""
        await G["bot"].send_message(chat_id, head + note, reply_markup=kb)
        return True
    except Exception:
        logging.exception("send_join")
        return False


async def safe_send(chat_id, text):
    for _ in range(3):
        try:
            await G["bot"].send_message(chat_id, text)
            return True
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except Exception:
            return False
    return False


async def record_free(uid, cid, kind):
    """Bepul kirish (Premium yoki bepul dars): talabalar ro'yxatiga yozadi."""
    await Q("INSERT INTO ol_access(course_id,tg_id,status,kind,price,ts) VALUES(?,?,'ok',?,0,?) "
            "ON CONFLICT(course_id,tg_id) DO UPDATE SET status='ok', kind=excluded.kind WHERE status<>'ok'",
            (cid, uid, kind, int(time.time())), write=True)


async def parse_target(raw):
    """Admin kiritgan kanal/havolani tahlil qiladi: (chat_id, link, xato).
    Qabul qilinadi: https://t.me/+... (doimiy havola) | -100123... yoki @kanal (bot admin bo'lishi shart) [|havola]."""
    raw = (raw or "").strip()
    link = ""
    if "|" in raw:
        raw, link = [x.strip() for x in raw.split("|", 1)]
    if re.match(r"^https?://", raw, re.I):
        return None, raw, None
    if raw.lstrip("-").isdigit() or raw.startswith("@"):
        bot = G["bot"]
        try:
            chat = await bot.get_chat(int(raw) if raw.lstrip("-").isdigit() else raw)
            me = await bot.get_chat_member(chat.id, (await bot.me()).id)
        except Exception:
            return None, "", ("Kanal/guruh topilmadi yoki bot unga qo'shilmagan. "
                              "Botni kanalga admin qilib, qayta yuboring.")
        if me.status not in ("administrator", "creator"):
            return None, "", "Bot u yerda admin emas. Botni admin qiling (a'zolarni taklif qilish huquqi bilan) va qayta yuboring."
        return chat.id, link, None
    return None, "", ("Formatni tekshiring: taklif havolasi (https://t.me/+...) yoki kanal ID si (-1001234567890) "
                      "yuboring.")


# ——— Foydalanuvchi ko'rinishlari ———
async def list_view(uid, u):
    cs = await Q("SELECT * FROM ol_course WHERE active=1 ORDER BY id")
    if not cs:
        return "🎓 Online darslar\n\nHozircha online darslar yo'q. Tez orada e'lon qilinadi.", None
    b = InlineKeyboardBuilder()
    for c in cs:
        if await has_access(uid, u, c):
            label = f"✅ {c['title']}"
        else:
            r = await acc_row(c["id"], uid)
            label = f"🧾 {c['title']}" if r and r["status"] == "wait" else f"🎓 {c['title']} — {som(c['price'])}"
        b.button(text=label, callback_data=f"ol:v:{c['id']}")
    b.adjust(1)
    return "🎓 Online darslar\n\nDarsni tanlang. ✅ — sizda kirish bor.", b.as_markup()


async def detail_view(uid, u, cid):
    back = InlineKeyboardBuilder()
    back.button(text="⬅️ Darslar", callback_data="ol:l")
    c = await get_course(cid, active_only=True)
    if not c:
        return "Bu dars topilmadi yoki yopilgan.", back.as_markup()
    parts = [f"🎓 {c['title']}"]
    if c["descr"]:
        parts.append(c["descr"])
    parts.append(price_line(c))
    b = InlineKeyboardBuilder()
    if await has_access(uid, u, c):
        parts.append("✅ Sizda kirish bor.")
        b.button(text="🔗 Darsga qo'shilish", callback_data=f"ol:j:{cid}")
    else:
        r = await acc_row(cid, uid)
        if r and r["status"] == "wait":
            parts.append("🧾 Chekingiz admin tomonidan tekshirilmoqda. Tasdiqlangach sizga xabar keladi.")
        else:
            if c["premium_free"]:
                parts.append("💎 Premium obunangiz bo'lsa, bu dars sizga bepul.")
            b.button(text=f"💳 Sotib olish — {som(c['price'])}", callback_data=f"ol:b:{cid}")
    b.button(text="⬅️ Darslar", callback_data="ol:l")
    b.adjust(1)
    return "\n\n".join(parts), b.as_markup()


# ——— Admin ko'rinishlari ———
async def admin_list_view():
    cs = await Q("SELECT c.*, (SELECT COUNT(*) FROM ol_access a WHERE a.course_id=c.id AND a.status='ok') AS n, "
                 "(SELECT COUNT(*) FROM ol_access a WHERE a.course_id=c.id AND a.status='wait') AS w "
                 "FROM ol_course c ORDER BY c.id")
    b = InlineKeyboardBuilder()
    for c in cs:
        b.button(text=f"{'🟢' if c['active'] else '⚪️'} {c['title']} · {c['n']} talaba"
                      + (f" · 🧾{c['w']}" if c["w"] else ""), callback_data=f"oa:o:{c['id']}")
    b.button(text="➕ Yangi dars", callback_data="oa:n")
    b.adjust(1)
    head = "🎓 Online darslar boshqaruvi\n🟢 — foydalanuvchilarga ochiq, ⚪️ — yashirin\n\n"
    return head + ("Darsni tanlang yoki yangisini yarating:" if cs else "Hali dars yo'q. «➕ Yangi dars» ni bosing."), b.as_markup()


async def admin_course_view(cid):
    c = await Q("SELECT c.*, (SELECT COUNT(*) FROM ol_access a WHERE a.course_id=c.id AND a.status='ok') AS n, "
                "(SELECT COUNT(*) FROM ol_access a WHERE a.course_id=c.id AND a.status='wait') AS w "
                "FROM ol_course c WHERE c.id=?", (cid,), one=True)
    if not c:
        return "Dars topilmadi.", None
    if c["chat_id"]:
        kirish = f"🔒 yopiq kanal/guruh (ID {c['chat_id']}) — har kimga bir kishilik havola"
        if c["link"]:
            kirish += "\n   zaxira havola: bor"
    elif c["link"]:
        kirish = f"🔗 doimiy havola: {c['link']}\n   ⚠️ Doimiy havolani talaba boshqalarga uzatishi mumkin."
    else:
        kirish = "⚠️ kiritilmagan — talabaga havola yubora olmaymiz"
    t = (f"🎓 {c['title']}\n{c['descr'] or '—'}\n\n"
         f"💰 Narx: {som(c['price']) if c['price'] > 0 else 'bepul'}\n"
         f"💎 Premium uchun bepul: {'ha' if c['premium_free'] else 'yo`q'}\n"
         f"Kirish: {kirish}\n"
         f"Holat: {'🟢 ochiq' if c['active'] else '⚪️ yashirin'}\n\n"
         f"👥 Talabalar: {c['n']}" + (f" · 🧾 chek kutayotgan: {c['w']}" if c["w"] else ""))
    b = InlineKeyboardBuilder()
    b.button(text="✏️ Nomi", callback_data=f"oa:e:{cid}:t")
    b.button(text="📝 Tavsif / jadval", callback_data=f"oa:e:{cid}:d")
    b.button(text="💰 Narx", callback_data=f"oa:e:{cid}:p")
    b.button(text="🔗 Kanal / havola", callback_data=f"oa:e:{cid}:l")
    b.button(text="💎 Premium bepul: " + ("🔴 o'chirish" if c["premium_free"] else "🟢 yoqish"), callback_data=f"oa:pf:{cid}")
    b.button(text="🙈 Yashirish" if c["active"] else "👁 Ochish", callback_data=f"oa:v:{cid}")
    b.button(text="👥 Talabalar", callback_data=f"oa:s:{cid}")
    b.button(text="📣 Talabalarga xabar", callback_data=f"oa:m:{cid}")
    b.button(text="🗑 O'chirish", callback_data=f"oa:x:{cid}")
    b.button(text="⬅️ Orqaga", callback_data="oa:l")
    b.adjust(2, 2, 1, 1, 2, 1, 1)
    return t, b.as_markup()


EDIT_PROMPT = {
    "t": "Yangi nomni yozing (2-80 belgi):",
    "d": "Yangi tavsifni yozing (nimalar o'tiladi, dars jadvali, kunlari va soatlari). Tozalash uchun «-» yozing:",
    "p": "Yangi narxni so'mda yozing (masalan: 150000). Bepul qilish uchun 0 yozing:",
    "l": ("Yopiq kanal/guruhni yuboring:\n\n"
          "• Tavsiya: kanal ID si, masalan -1001234567890 (yoki @kanal). Avval botni u yerga ADMIN qiling "
          "(a'zolarni taklif qilish huquqi bilan) — bot har bir talabaga bir kishilik havola yaratadi.\n"
          "• Yoki doimiy taklif havolasi: https://t.me/+abcdef (talaba uni boshqalarga uzatishi mumkin)."),
}


async def paid_course(m, sp):
    """Telegram invoice orqali to'lov (payload: c:<user>:<dars>). bot_buttons.paid() dan chaqiriladi."""
    _, uid, cid = sp.invoice_payload.split(":")
    uid, cid = int(uid), int(cid)
    amount = sp.total_amount // 100
    c = await get_course(cid)
    title = c["title"] if c else f"#{cid}"
    await Q("INSERT INTO pays(tg_id,plan,amount,method,ts) VALUES(?,?,?,?,?)",
            (uid, f"Online dars: {title}", amount, "telegram", int(time.time())), write=True)
    await Q("INSERT INTO ol_access(course_id,tg_id,status,kind,price,ts) VALUES(?,?,'ok','paid',?,?) "
            "ON CONFLICT(course_id,tg_id) DO UPDATE SET status='ok', kind='paid', price=excluded.price, ts=excluded.ts",
            (cid, uid, amount, int(time.time())), write=True)
    if not c:
        return await m.answer("✅ To'lov qabul qilindi, lekin bu dars topilmadi. Admin bilan bog'laning (❓ Yordam).")
    await send_join(uid, c, f"✅ To'lov qabul qilindi! Rahmat.\n🎓 {c['title']}")


def setup(router, g):
    G.update(g)
    IsAdmin, MENU, safe_edit = g["IsAdmin"], g["MENU"], g["safe_edit"]

    # ═══ Foydalanuvchi ═══
    @router.message(F.text == BTN_USER)
    async def ol_menu(m: Message, state: FSMContext, u):
        await state.clear()
        t, k = await list_view(m.from_user.id, u)
        await m.answer(t, reply_markup=k)

    @router.callback_query(F.data == "ol:l")
    async def ol_list(c: CallbackQuery, u):
        await c.answer()
        t, k = await list_view(c.from_user.id, u)
        await safe_edit(c.message, t, k)

    @router.callback_query(F.data.startswith("ol:v:"))
    async def ol_detail(c: CallbackQuery, u):
        await c.answer()
        t, k = await detail_view(c.from_user.id, u, int(c.data[5:]))
        await safe_edit(c.message, t, k)

    @router.callback_query(F.data.startswith("ol:j:"))
    async def ol_join(c: CallbackQuery, u):
        uid = c.from_user.id
        course = await get_course(int(c.data[5:]), active_only=True)
        if not course:
            return await c.answer("Bu dars yopilgan", show_alert=True)
        if not await has_access(uid, u, course):
            return await c.answer("Avval darsni sotib oling", show_alert=True)
        if not await g["is_admin"](uid):
            await record_free(uid, course["id"], "premium" if (course["price"] or 0) > 0 else "free")
        if not (course.get("chat_id") or course.get("link")):
            return await c.answer("Qo'shilish havolasi hali kiritilmagan. Admin bilan bog'laning.", show_alert=True)
        await c.answer()
        await send_join(uid, course, f"🎓 {course['title']}")

    @router.callback_query(F.data.startswith("ol:b:"))
    async def ol_buy(c: CallbackQuery, state: FSMContext, u):
        uid = c.from_user.id
        cid = int(c.data[5:])
        course = await get_course(cid, active_only=True)
        if not course:
            return await c.answer("Bu dars yopilgan", show_alert=True)
        await c.answer()
        if await has_access(uid, u, course):
            return await c.message.answer("Sizda bu darsga kirish bor. «🎓 Online darslar» dan qo'shiling.")
        r = await acc_row(cid, uid)
        if r and r["status"] == "wait":
            return await c.message.answer("🧾 Chekingiz tekshirilmoqda. Admin tasdiqlashini kuting.")
        price = int(course["price"])
        if g["PAYMENT_TOKEN"]:   # Click/Payme orqali
            return await c.message.answer_invoice(
                title=f"Online dars — {course['title']}"[:32], description=(course["descr"] or course["title"])[:200],
                payload=f"c:{uid}:{cid}", provider_token=g["PAYMENT_TOKEN"], currency="UZS",
                prices=[g["LabeledPrice"](label=course["title"][:30], amount=price * 100)])
        info = await g["get_setting"]("pay_info", "")
        if not info:
            return await c.message.answer("To'lov rekvizitlari hali kiritilmagan. Admin bilan bog'laning.")
        await Q("INSERT INTO ol_access(course_id,tg_id,status,kind,price,ts) VALUES(?,?,'new','paid',?,?) "
                "ON CONFLICT(course_id,tg_id) DO UPDATE SET status='new', price=excluded.price, ts=excluded.ts "
                "WHERE status<>'ok'", (cid, uid, price, int(time.time())), write=True)
        r = await acc_row(cid, uid)
        await state.set_state(OD.receipt)
        await state.update_data(aid=r["id"])
        await c.message.answer(f"🎓 {course['title']}\n💰 To'lov summasi: {som(price)}\n\n{info}\n\n"
                               "To'lovni qilgach, chek rasmini (skrinshot) shu yerga yuboring. "
                               "Admin tekshirib, sizga qo'shilish havolasini yuboradi.")

    @router.message(OD.receipt, F.photo | F.document)
    async def ol_receipt(m: Message, state: FSMContext, u):
        aid = (await state.get_data()).get("aid")
        r = await Q("SELECT * FROM ol_access WHERE id=?", (aid,), one=True)
        if not r or r["status"] != "new" or r["tg_id"] != m.from_user.id:
            await state.clear()
            return await m.answer("Buyurtma topilmadi. «🎓 Online darslar» bo'limidan qaytadan boshlang.")
        c = await get_course(r["course_id"])
        if not c or not c["active"]:
            await state.clear()
            return await m.answer("Bu dars yopilgan. Savol bo'lsa «❓ Yordam» orqali admin bilan bog'laning.")
        await Q("UPDATE ol_access SET status='wait' WHERE id=?", (aid,), write=True)
        cap = (f"🧾 Online dars — to'lov\n👤 {u['first_name']} {u['last_name']} (@{u['username'] or '—'})\n"
               f"📱 {u['phone']}\n🆔 {u['tg_id']}\n🎓 {c['title']}\n💰 {som(r['price'])}")
        kbd = InlineKeyboardBuilder()
        kbd.button(text="✅ Tasdiqlash", callback_data=f"oa:ok:{aid}")
        kbd.button(text="❌ Rad etish", callback_data=f"oa:no:{aid}")
        bot = g["bot"]
        for adm in await g["all_admins"]():
            try:
                if m.photo:
                    await bot.send_photo(adm, m.photo[-1].file_id, caption=cap, reply_markup=kbd.as_markup())
                else:
                    await bot.send_document(adm, m.document.file_id, caption=cap, reply_markup=kbd.as_markup())
            except Exception:
                pass
        await state.clear()
        await m.answer("✅ Chek qabul qilindi. Admin tekshirgach sizga qo'shilish havolasi yuboriladi.")

    @router.message(OD.receipt, F.text, ~F.text.in_(MENU))
    async def ol_receipt_text(m: Message):
        await m.answer("Chek rasmini (skrinshot) yuboring yoki menyudan boshqa bo'limni tanlang.")

    # ═══ Admin: chekni tasdiqlash / rad etish (umumiy «oa:» handlerdan oldin) ═══
    @router.callback_query(F.data.regexp(r"^oa:(ok|no):\d+$"), IsAdmin())
    async def ol_decide(c: CallbackQuery):
        _, act, aid = c.data.split(":")
        r = await Q("SELECT * FROM ol_access WHERE id=?", (int(aid),), one=True)
        if not r or r["status"] != "wait":
            return await c.answer("Bu buyurtma allaqachon ko'rib chiqilgan", show_alert=True)
        course = await get_course(r["course_id"])
        title = course["title"] if course else f"#{r['course_id']}"
        if act == "ok":
            if not await g["qrc"]("UPDATE ol_access SET status='ok' WHERE id=? AND status='wait'", (r["id"],)):
                return await c.answer("Bu buyurtma allaqachon ko'rib chiqilgan", show_alert=True)
            await Q("INSERT INTO pays(tg_id,plan,amount,method,ts) VALUES(?,?,?,?,?)",
                    (r["tg_id"], f"Online dars: {title}", r["price"], "karta", int(time.time())), write=True)
            note = "✅ Tasdiqlandi"
            if course:
                await send_join(r["tg_id"], course, f"✅ To'lov tasdiqlandi!\n🎓 {title}")
            else:
                await safe_send(r["tg_id"], "✅ To'lov tasdiqlandi, lekin dars topilmadi. Admin bilan bog'laning.")
        else:
            await g["qrc"]("DELETE FROM ol_access WHERE id=? AND status='wait'", (r["id"],))
            await safe_send(r["tg_id"], "❌ To'lov tasdiqlanmadi. Savol bo'lsa «❓ Yordam» orqali admin bilan bog'laning.")
            note = "❌ Rad etildi"
        try:
            await c.message.edit_caption(caption=f"{c.message.caption}\n\n{note}")
        except Exception:
            pass
        await c.answer(note)

    # ═══ Admin: boshqaruv ═══
    @router.message(F.text == BTN_ADMIN, IsAdmin())
    async def oa_menu(m: Message, state: FSMContext):
        await state.clear()
        t, k = await admin_list_view()
        await m.answer(t, reply_markup=k)

    async def show_course(m, cid, head=""):
        t, k = await admin_course_view(cid)
        await m.answer(head + t, reply_markup=k)

    @router.callback_query(F.data.startswith("oa:"), IsAdmin())
    async def oa_cb(c: CallbackQuery, state: FSMContext):
        parts = c.data.split(":")
        act = parts[1] if len(parts) > 1 else ""
        cid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None

        if act == "l":
            await state.clear()
            await c.answer()
            t, k = await admin_list_view()
            return await safe_edit(c.message, t, k)
        if act == "n":
            await c.answer()
            await state.set_state(OD.title)
            return await c.message.answer("🎓 Yangi dars nomini yozing (masalan: Huquq asoslari — online kurs):")
        if act == "mg":   # talabalarga xabar: yuborishni tasdiqlash
            d = await state.get_data()
            await state.clear()
            await c.answer()
            course = await get_course(d.get("cid")) if d.get("cid") else None
            if not course or not d.get("text"):
                return await safe_edit(c.message, "Jarayon eskirgan. Qaytadan boshlang.")
            ids = [r["tg_id"] for r in await Q("SELECT tg_id FROM ol_access WHERE course_id=? AND status='ok'", (course["id"],))]
            await safe_edit(c.message, f"📣 {len(ids)} ta talabaga yuborilmoqda…")
            text = f"🎓 {course['title']}\n\n{d['text']}"
            admin_id = c.from_user.id

            async def run():
                ok = 0
                for i in ids:
                    ok += await safe_send(i, text)
                    await asyncio.sleep(0.05)
                await safe_send(admin_id, f"✅ Xabar yuborildi: {ok}/{len(ids)} (qolganlar botni bloklagan bo'lishi mumkin).")

            t = asyncio.create_task(run())
            _tasks.add(t)
            t.add_done_callback(_tasks.discard)
            return
        if act == "mc":
            await state.clear()
            await c.answer()
            return await safe_edit(c.message, "Bekor qilindi.")
        if cid is None:
            return await c.answer()

        course = await get_course(cid)
        if not course:
            await c.answer("Dars topilmadi", show_alert=True)
            t, k = await admin_list_view()
            return await safe_edit(c.message, t, k)

        if act == "o":
            await state.clear()
            await c.answer()
            t, k = await admin_course_view(cid)
            return await safe_edit(c.message, t, k)
        if act in ("v", "pf"):
            col = "active" if act == "v" else "premium_free"
            await Q(f"UPDATE ol_course SET {col}=1-COALESCE({col},0) WHERE id=?", (cid,), write=True)
            await c.answer("Bajarildi")
            t, k = await admin_course_view(cid)
            return await safe_edit(c.message, t, k)
        if act == "e":
            field = parts[3] if len(parts) > 3 else ""
            if field not in EDIT_PROMPT:
                return await c.answer()
            await c.answer()
            await state.set_state(OD.edit)
            await state.update_data(cid=cid, field=field)
            return await c.message.answer(f"«{course['title']}»\n\n{EDIT_PROMPT[field]}")
        if act == "s":
            await c.answer()
            rows = await Q("SELECT a.kind, COALESCE(u.first_name,'') AS fn, COALESCE(u.last_name,'') AS ln, a.tg_id "
                           "FROM ol_access a LEFT JOIN users u ON u.tg_id=a.tg_id "
                           "WHERE a.course_id=? AND a.status='ok' ORDER BY a.id", (cid,))
            if not rows:
                return await c.message.answer("Hali talaba yo'q.")
            lines = [f"{i}. {(r['fn'] + ' ' + r['ln']).strip() or r['tg_id']} {ICON.get(r['kind'], '')}"
                     for i, r in enumerate(rows, 1)]
            return await g["send_long"](c.message, f"👥 «{course['title']}» talabalari ({len(rows)}):\n"
                                                   "💳 to'lagan · 💎 Premium · 🆓 bepul\n\n" + "\n".join(lines))
        if act == "m":
            await c.answer()
            await state.set_state(OD.msg)
            await state.update_data(cid=cid)
            return await c.message.answer(f"📣 «{course['title']}» talabalariga yuboriladigan xabar matnini yozing "
                                          "(masalan: dars vaqti, havola, eslatma):")
        if act == "x":
            await c.answer()
            b = InlineKeyboardBuilder()
            b.button(text="✅ Ha, o'chirish", callback_data=f"oa:y:{cid}")
            b.button(text="↩️ Bekor", callback_data=f"oa:o:{cid}")
            b.adjust(1)
            return await safe_edit(c.message, "🗑 Dars va talabalar ro'yxati o'chadi (to'lov tarixi qoladi). "
                                              "Faqat yashirmoqchi bo'lsangiz «🙈 Yashirish» dan foydalaning. Davom etasizmi?",
                                   b.as_markup())
        if act == "y":
            await Q("DELETE FROM ol_access WHERE course_id=?", (cid,), write=True)
            await Q("DELETE FROM ol_course WHERE id=?", (cid,), write=True)
            await c.answer("O'chirildi")
            t, k = await admin_list_view()
            return await safe_edit(c.message, t, k)
        await c.answer()

    # — Yangi dars: nom → tavsif → narx → kanal/havola
    @router.message(OD.title, F.text, ~F.text.in_(MENU), IsAdmin())
    async def oa_title(m: Message, state: FSMContext):
        t = m.text.strip()
        if not 2 <= len(t) <= 80:
            return await m.answer("Nom 2-80 belgidan iborat bo'lsin.")
        await state.update_data(title=t)
        await state.set_state(OD.descr)
        await m.answer("Tavsif yozing: nimalar o'tiladi, dars jadvali (kunlari, soatlari). Kerak bo'lmasa «-» yozing:")

    @router.message(OD.descr, F.text, ~F.text.in_(MENU), IsAdmin())
    async def oa_descr(m: Message, state: FSMContext):
        t = m.text.strip()
        await state.update_data(descr="" if t == "-" else t[:1500])
        await state.set_state(OD.price)
        await m.answer("Narxini so'mda yozing (masalan: 150000). Bepul bo'lsa 0 yozing:")

    @router.message(OD.price, F.text, ~F.text.in_(MENU), IsAdmin())
    async def oa_price(m: Message, state: FSMContext):
        digits = re.sub(r"\D", "", m.text)
        if not digits:
            return await m.answer("Faqat raqam yozing, masalan: 150000")
        await state.update_data(price=int(digits))
        await state.set_state(OD.target)
        await m.answer(EDIT_PROMPT["l"])

    @router.message(OD.target, F.text, ~F.text.in_(MENU), IsAdmin())
    async def oa_target(m: Message, state: FSMContext):
        chat_id, link, err = await parse_target(m.text)
        if err:
            return await m.answer(err)
        d = await state.get_data()
        if not d.get("title"):
            await state.clear()
            return await m.answer("Jarayon eskirgan. «🎓 Darslar boshqaruvi» dan qaytadan boshlang.")
        await state.clear()
        cid = await Q("INSERT INTO ol_course(title,descr,price,link,chat_id,created) VALUES(?,?,?,?,?,?)",
                      (d["title"], d.get("descr", ""), d.get("price", 0), link, chat_id, int(time.time())), write=True)
        await show_course(m, cid, "✅ Dars yaratildi va foydalanuvchilarga ochildi.\n\n")

    # — Tahrirlash
    @router.message(OD.edit, F.text, ~F.text.in_(MENU), IsAdmin())
    async def oa_edit(m: Message, state: FSMContext):
        d = await state.get_data()
        cid, field = d.get("cid"), d.get("field")
        if not cid or field not in EDIT_PROMPT or not await get_course(cid):
            await state.clear()
            return await m.answer("Jarayon eskirgan. «🎓 Darslar boshqaruvi» dan qaytadan boshlang.")
        t = m.text.strip()
        if field == "t":
            if not 2 <= len(t) <= 80:
                return await m.answer("Nom 2-80 belgidan iborat bo'lsin.")
            await Q("UPDATE ol_course SET title=? WHERE id=?", (t, cid), write=True)
        elif field == "d":
            await Q("UPDATE ol_course SET descr=? WHERE id=?", ("" if t == "-" else t[:1500], cid), write=True)
        elif field == "p":
            digits = re.sub(r"\D", "", t)
            if not digits:
                return await m.answer("Faqat raqam yozing, masalan: 150000")
            await Q("UPDATE ol_course SET price=? WHERE id=?", (int(digits), cid), write=True)
        else:
            chat_id, link, err = await parse_target(t)
            if err:
                return await m.answer(err)
            await Q("UPDATE ol_course SET chat_id=?, link=? WHERE id=?", (chat_id, link, cid), write=True)
        await state.clear()
        await show_course(m, cid, "✅ Saqlandi.\n\n")

    # — Talabalarga xabar
    @router.message(OD.msg, F.text, ~F.text.in_(MENU), IsAdmin())
    async def oa_msg(m: Message, state: FSMContext):
        d = await state.get_data()
        course = await get_course(d.get("cid")) if d.get("cid") else None
        if not course:
            await state.clear()
            return await m.answer("Dars topilmadi.")
        t = m.text.strip()
        if not t or len(t) > 3500:
            return await m.answer("Xabar 1-3500 belgidan iborat bo'lsin.")
        n = (await Q("SELECT COUNT(*) AS c FROM ol_access WHERE course_id=? AND status='ok'", (course["id"],), one=True))["c"]
        if not n:
            await state.clear()
            return await m.answer("Bu darsda hali talaba yo'q.")
        await state.update_data(text=t)
        b = InlineKeyboardBuilder()
        b.button(text=f"✅ Yuborish ({n} ta)", callback_data="oa:mg")
        b.button(text="❌ Bekor", callback_data="oa:mc")
        b.adjust(1)
        await m.answer(f"Quyidagi xabar {n} ta talabaga yuboriladi:\n\n🎓 {course['title']}\n\n{t}", reply_markup=b.as_markup())
