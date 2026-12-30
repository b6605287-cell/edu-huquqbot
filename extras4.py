import asyncio, os, re, time

from aiogram import F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}
_tasks = set()
SEG = {"all": "👥 Hammasi", "prem": "💎 Premium", "free": "🆓 Bepul", "idle": "😴 Nofaol (14 kun)"}


class B(StatesGroup):
    content = State()
    btn = State()


class C(StatesGroup):
    msg = State()
    reply = State()


def Q(*a, **k):
    return G["q"](*a, **k)


def stamp(ts):
    return time.strftime("%d.%m.%Y %H:%M", time.localtime(ts)) if ts else ""


def cl(v):
    return "'" + v if isinstance(v, str) and v.startswith("=") else v


# ——— Excel eksport ———
async def collect(kind):
    now = int(time.time())
    if kind == "users":
        head = ["ID", "Ism", "Familiya", "Telefon", "Username", "Premium", "Premium tugashi",
                "Taklif qilgan ID", "Ro'yxatdan o'tgan", "Bloklangan", "Tugatilgan mocklar", "Oxirgi faollik"]
        rows = []
        for r in await Q("SELECT u.*, (SELECT COUNT(*) FROM attempts a WHERE a.tg_id=u.tg_id AND a.status='done') AS n_done, "
                         "(SELECT MAX(a.started) FROM attempts a WHERE a.tg_id=u.tg_id) AS last_act "
                         "FROM users u ORDER BY u.created"):
            prem = (r["premium_until"] or 0) > now
            rows.append([r["tg_id"], r["first_name"], r["last_name"], r["phone"], r["username"] or "",
                         "Ha" if prem else "Yo'q", stamp(r["premium_until"]) if prem else "", r["ref_by"] or "",
                         stamp(r["created"]), "Ha" if r["banned"] else "", r["n_done"], stamp(r["last_act"])])
        return "Foydalanuvchilar", head, rows
    if kind == "pays":
        head = ["№", "Sana", "Foydalanuvchi ID", "Ism", "Telefon", "Reja / mahsulot", "Summa (so'm)", "Usul"]
        rows, total = [], 0
        for r in await Q("SELECT p.*, u.first_name, u.last_name, u.phone FROM pays p "
                         "LEFT JOIN users u ON u.tg_id=p.tg_id ORDER BY p.id"):
            total += r["amount"] or 0
            rows.append([r["id"], stamp(r["ts"]), r["tg_id"], f"{r['first_name'] or ''} {r['last_name'] or ''}".strip(),
                         r["phone"] or "", r["plan"], r["amount"], r["method"]])
        rows.append(["", "", "", "", "", "JAMI", total, ""])
        return "To'lovlar", head, rows
    head = ["Sana", "Foydalanuvchi ID", "Ism", "Fan", "Mock", "To'g'ri", "Jami", "Foiz", "Vaqt (daq)"]
    rows = []
    for r in await Q("SELECT a.finished, a.tg_id, a.score, a.total, (a.finished-a.started) AS dur, "
                     "u.first_name, u.last_name, m.subject, m.title FROM attempts a "
                     "LEFT JOIN users u ON u.tg_id=a.tg_id LEFT JOIN mocks m ON m.id=a.mock_id "
                     "WHERE a.status='done' ORDER BY a.id DESC LIMIT 20000"):
        pct = round(r["score"] / r["total"] * 100) if r["total"] else 0
        rows.append([stamp(r["finished"]), r["tg_id"], f"{r['first_name'] or ''} {r['last_name'] or ''}".strip(),
                     r["subject"] or "", r["title"] or "", r["score"], r["total"], pct, round((r["dur"] or 0) / 60, 1)])
    return "Mock natijalari", head, rows


def _write(path, title, head, rows):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append(head)
    for r in rows:
        ws.append([cl(v) for v in r])
    for col in ws.columns:
        w = max((len(str(c.value)) for c in col if c.value is not None), default=8)
        ws.column_dimensions[col[0].column_letter].width = min(w + 2, 40)
    ws.freeze_panes = "A2"
    wb.save(path)


# ——— Rassilka ———
async def seg_ids(seg):
    now = int(time.time())
    d14 = now - 14 * 86400
    sql = "SELECT u.tg_id FROM users u WHERE u.banned=0"
    args = ()
    if seg == "prem":
        sql += " AND COALESCE(u.premium_until,0)>?"
        args = (now,)
    elif seg == "free":
        sql += " AND COALESCE(u.premium_until,0)<=?"
        args = (now,)
    elif seg == "idle":
        sql += (" AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.tg_id=u.tg_id AND a.started>=?)"
                " AND NOT EXISTS(SELECT 1 FROM results r WHERE r.tg_id=u.tg_id AND r.ts>=?)")
        args = (d14, d14)
    return [r["tg_id"] for r in await Q(sql, args)]


def mk_markup(btn):
    if not btn:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=btn["t"], url=btn["u"])]])


async def send_one(chat_id, d, markup):
    bot = G["bot"]
    if d["kind"] == "photo":
        await bot.send_photo(chat_id, d["photo"], caption=d["text"] or None, reply_markup=markup)
    else:
        await bot.send_message(chat_id, d["text"], reply_markup=markup)


# ——— FAQ ———
async def get_faq():
    f = await G["get_setting"]("faq", None)
    if f is not None:
        return f
    n = G["REF_NEED"]
    return [
        {"q": "Bepul rejada nimalar bor?",
         "a": "Har fandan 1 ta mock, 📅 Kunlik savol va ❌ Xatolarim."},
        {"q": "Premium nima beradi?",
         "a": "Barcha mocklar, ularni istalgancha qayta yechish, va xatolar tahlili."},
        {"q": "To'lovni qanday qilaman?",
         "a": "«💎 Premium» bo'limida tarifni tanlang. To'lov rekvizitlari ko'rsatiladi. To'lagach chek rasmini "
              "yuboring, admin tasdiqlagach Premium yoqiladi."},
        {"q": "Do'st taklif qilish qanday ishlaydi?",
         "a": f"«👥 Do'stlarni qo'shish» dagi havolani yuboring. Har {n} ta do'st ro'yxatdan o'tsa, 1 ta bonus mock olasiz."},
        {"q": "Promokod qanday ishlatiladi?",
         "a": "«🎟 Promokod» ni bosib kodni yozing, so'ng «💎 Premium» dan tarifni tanlang. Chegirma avtomatik qo'llanadi."},
    ]


async def help_view():
    b = InlineKeyboardBuilder()
    for i, f in enumerate(await get_faq()):
        b.button(text=f["q"][:60], callback_data=f"fq:{i}")
    b.button(text="✉️ Admin bilan bog'lanish", callback_data="ct")
    b.adjust(1)
    return "❓ Yordam\n\nSavolni tanlang yoki adminga yozing:", b.as_markup()


async def relay(m, u):
    bot = G["bot"]
    head = (f"✉️ Yangi xabar\n👤 {u['first_name']} {u['last_name']}"
            + (f" (@{u['username']})" if u["username"] else "") + f"\n📱 {u['phone']}\n🆔 {u['tg_id']}")
    b = InlineKeyboardBuilder()
    b.button(text="↩️ Javob berish", callback_data=f"cr:{u['tg_id']}")
    sent = 0
    for aid in await G["all_admins"]():
        try:
            if m.photo:
                await bot.send_photo(aid, m.photo[-1].file_id, caption=(head + "\n\n" + (m.caption or ""))[:1024],
                                     reply_markup=b.as_markup())
            else:
                await bot.send_message(aid, (head + "\n\n" + m.text)[:4000], reply_markup=b.as_markup())
            sent += 1
        except Exception:
            pass
    return sent


def setup(router, g):
    G.update(g)
    IsAdmin, MENU, safe_edit = g["IsAdmin"], g["MENU"], g["safe_edit"]
    bot = g["bot"]

    # ——— Excel eksport ———
    @router.message(F.text == "📥 Excel eksport", IsAdmin())
    async def a_export(m: Message, state: FSMContext):
        await state.clear()
        b = InlineKeyboardBuilder()
        b.button(text="👥 Foydalanuvchilar", callback_data="xp:users")
        b.button(text="💰 To'lovlar", callback_data="xp:pays")
        b.button(text="📝 Mock natijalari", callback_data="xp:att")
        b.adjust(1)
        await m.answer("📥 Excel eksport. Qaysi ma'lumot kerak?\n⚠️ Faylda telefon raqamlari bor, boshqalarga yubormang.",
                       reply_markup=b.as_markup())

    @router.callback_query(F.data.startswith("xp:"), IsAdmin())
    async def a_export_go(c: CallbackQuery):
        kind = c.data[3:]
        if kind not in ("users", "pays", "att"):
            return await c.answer()
        await c.answer("Tayyorlanmoqda…")
        path = f"export_tmp_{kind}.xlsx"
        try:
            title, head, rows = await collect(kind)
            await asyncio.to_thread(_write, path, title, head, rows)
        except ImportError:
            return await c.message.answer("openpyxl o'rnatilmagan. Konsolda: cd /opt/huquqbot && "
                                          "venv/bin/pip install openpyxl && systemctl restart huquqbot")
        try:
            await c.message.answer_document(FSInputFile(path, filename=f"{kind}_{time.strftime('%Y-%m-%d')}.xlsx"),
                                            caption=f"📥 {title}: {len(rows)} ta qator")
        finally:
            if os.path.exists(path):
                os.remove(path)

    # ——— Rassilka ———
    @router.message(F.text == "📣 Rassilka", IsAdmin())
    async def a_bc(m: Message, state: FSMContext):
        await state.clear()
        b = InlineKeyboardBuilder()
        for k, v in SEG.items():
            b.button(text=f"{v} ({len(await seg_ids(k))})", callback_data=f"bs:{k}")
        b.adjust(1)
        await m.answer("📣 Rassilka\n\nKimlarga yuboramiz?", reply_markup=b.as_markup())

    @router.callback_query(F.data.startswith("bs:"), IsAdmin())
    async def a_bc_seg(c: CallbackQuery, state: FSMContext):
        seg = c.data[3:]
        await c.answer()
        if seg not in SEG:
            return
        await state.set_state(B.content)
        await state.update_data(seg=seg)
        await c.message.answer(f"Segment: {SEG[seg]}\n\nXabarni yuboring: oddiy matn yoki rasm. "
                               "Rasm bo'lsa, matnni rasmning izohiga (caption) yozing.")

    async def got_content(m, state, kind, text, photo=None):
        limit = 1000 if kind == "photo" else 4000
        if len(text) > limit:
            return await m.answer(f"Matn juda uzun (ko'pi bilan {limit} belgi). Qisqartirib qayta yuboring.")
        await state.update_data(kind=kind, text=text, photo=photo)
        await state.set_state(B.btn)
        await m.answer("Tugma qo'shasizmi? Shu formatda yozing:\nTugma matni | https://havola\n\n"
                       "Masalan: 💎 Premium olish | https://t.me/bot_nomi\n"
                       "Tugma kerak bo'lmasa «-» yozing.")

    @router.message(B.content, F.photo, IsAdmin())
    async def a_bc_photo(m: Message, state: FSMContext):
        await got_content(m, state, "photo", m.caption or "", m.photo[-1].file_id)

    @router.message(B.content, F.text, ~F.text.in_(MENU), IsAdmin())
    async def a_bc_text(m: Message, state: FSMContext):
        await got_content(m, state, "text", m.text)

    @router.message(B.btn, F.text, ~F.text.in_(MENU), IsAdmin())
    async def a_bc_btn(m: Message, state: FSMContext):
        t = m.text.strip()
        btn = None
        if t != "-":
            if "|" not in t:
                return await m.answer("Format: Tugma matni | https://havola  (yoki tugmasiz uchun «-»)")
            bt, bu = [x.strip() for x in t.split("|", 1)]
            if not bt or len(bt) > 60 or not re.match(r"^https?://", bu):
                return await m.answer("Tugma matni 1-60 belgi, havola esa http:// yoki https:// bilan boshlansin.")
            btn = {"t": bt, "u": bu}
        d = await state.get_data()
        n = len(await seg_ids(d["seg"]))
        await m.answer("👀 Ko'rinishi:")
        try:
            await send_one(m.chat.id, d, mk_markup(btn))
        except Exception as e:
            return await m.answer(f"Xabarni ko'rsatib bo'lmadi: {e}\nTugmani qayta yuboring.")
        await state.update_data(btn=btn)
        b = InlineKeyboardBuilder()
        b.button(text=f"✅ Yuborish ({n} ta)", callback_data="bx:yes")
        b.button(text="❌ Bekor", callback_data="bx:no")
        b.adjust(1)
        await m.answer(f"Segment: {SEG[d['seg']]}\nQabul qiluvchilar: {n} ta. Yuboraymi?", reply_markup=b.as_markup())

    @router.callback_query(F.data.startswith("bx:"), IsAdmin())
    async def a_bc_go(c: CallbackQuery, state: FSMContext):
        d = await state.get_data()
        await state.clear()
        await c.answer()
        if not d.get("seg") or "kind" not in d:
            return await c.message.edit_text("Bu rassilka allaqachon yuborilgan yoki bekor qilingan.")
        if c.data != "bx:yes":
            return await c.message.edit_text("Bekor qilindi.")
        ids = await seg_ids(d["seg"])
        await c.message.edit_text(f"📣 {len(ids)} ta foydalanuvchiga yuborilmoqda…")
        markup = mk_markup(d.get("btn"))
        admin_id = c.from_user.id

        async def run():
            ok = fail = 0
            for i in ids:
                for attempt in (1, 2):
                    try:
                        await send_one(i, d, markup)
                        ok += 1
                        break
                    except TelegramRetryAfter as e:
                        await asyncio.sleep(e.retry_after + 1)
                        if attempt == 2:
                            fail += 1
                    except Exception:
                        fail += 1
                        break
                await asyncio.sleep(0.05)
            try:
                await bot.send_message(admin_id, f"✅ Rassilka tugadi.\nYetkazildi: {ok}\n"
                                                 f"Yetmadi: {fail} (botni bloklaganlar va hokazo)")
            except Exception:
                pass

        t = asyncio.create_task(run())
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)

    # ——— Yordam (FAQ) va adminga yozish ———
    @router.message(F.text == "❓ Yordam")
    async def help_menu(m: Message, state: FSMContext):
        await state.clear()
        text, k = await help_view()
        await m.answer(text, reply_markup=k)

    @router.callback_query(F.data == "fqb")
    async def faq_back(c: CallbackQuery):
        await c.answer()
        text, k = await help_view()
        await safe_edit(c.message, text, k)

    @router.callback_query(F.data.startswith("fq:"))
    async def faq_show(c: CallbackQuery):
        i = int(c.data[3:])
        await c.answer()
        faq = await get_faq()
        if i >= len(faq):
            return
        b = InlineKeyboardBuilder()
        b.button(text="✉️ Admin bilan bog'lanish", callback_data="ct")
        b.button(text="⬅️ Orqaga", callback_data="fqb")
        b.adjust(1)
        await safe_edit(c.message, f"❓ {faq[i]['q']}\n\n{faq[i]['a']}", b.as_markup())

    @router.callback_query(F.data == "ct")
    async def contact_start(c: CallbackQuery, state: FSMContext):
        await c.answer()
        await state.set_state(C.msg)
        await c.message.answer("✉️ Adminga xabaringizni yozing (matn yoki rasm). "
                               "Bekor qilish uchun menyudan boshqa bo'limni tanlang.")

    @router.message(C.msg, F.text, ~F.text.in_(MENU))
    async def contact_text(m: Message, state: FSMContext, u):
        sent = await relay(m, u)
        await state.clear()
        await m.answer("✅ Xabaringiz adminga yuborildi. Javob shu bot orqali keladi." if sent
                       else "Xabarni yuborib bo'lmadi, keyinroq urinib ko'ring.")

    @router.message(C.msg, F.photo)
    async def contact_photo(m: Message, state: FSMContext, u):
        sent = await relay(m, u)
        await state.clear()
        await m.answer("✅ Xabaringiz adminga yuborildi. Javob shu bot orqali keladi." if sent
                       else "Xabarni yuborib bo'lmadi, keyinroq urinib ko'ring.")

    @router.callback_query(F.data.startswith("cr:"), IsAdmin())
    async def a_reply_ask(c: CallbackQuery, state: FSMContext):
        await c.answer()
        await state.set_state(C.reply)
        await state.update_data(to=int(c.data[3:]))
        await c.message.answer("↩️ Javob matnini yozing (foydalanuvchiga yuboriladi):")

    @router.message(C.reply, F.text, ~F.text.in_(MENU), IsAdmin())
    async def a_reply_send(m: Message, state: FSMContext):
        to = (await state.get_data()).get("to")
        await state.clear()
        try:
            await bot.send_message(to, "💬 Admin javobi:\n\n" + m.text)
            await m.answer("✅ Javob yuborildi.")
        except Exception:
            await m.answer("Yuborib bo'lmadi (foydalanuvchi botni bloklagan bo'lishi mumkin).")

    # ——— Admin: FAQ boshqaruvi ———
    @router.message(Command("faqs"), IsAdmin())
    async def a_faqs(m: Message):
        faq = await get_faq()
        lst = "\n".join(f"{i + 1}. {f['q']}" for i, f in enumerate(faq)) or "Bo'sh."
        await m.answer(f"❓ FAQ ro'yxati:\n{lst}\n\nQo'shish: /faqadd Savol | Javob\nO'chirish: /faqdel RAQAM")

    @router.message(Command("faqadd"), IsAdmin())
    async def a_faqadd(m: Message, command: CommandObject):
        a = command.args or ""
        if "|" not in a:
            return await m.answer("Format: /faqadd Savol | Javob")
        qq, aa = [x.strip() for x in a.split("|", 1)]
        if not qq or not aa or len(qq) > 100 or len(aa) > 3000:
            return await m.answer("Savol 1-100 belgi, javob 1-3000 belgi bo'lsin.")
        faq = await get_faq()
        faq.append({"q": qq, "a": aa})
        await g["set_setting"]("faq", faq)
        await m.answer(f"✅ Qo'shildi. Jami: {len(faq)}")

    @router.message(Command("faqdel"), IsAdmin())
    async def a_faqdel(m: Message, command: CommandObject):
        a = (command.args or "").strip()
        faq = await get_faq()
        if not a.isdigit() or not 1 <= int(a) <= len(faq):
            return await m.answer("Format: /faqdel RAQAM (raqamlar /faqs da)")
        removed = faq.pop(int(a) - 1)
        await g["set_setting"]("faq", faq)
        await m.answer(f"🗑 O'chirildi: {removed['q']}")
