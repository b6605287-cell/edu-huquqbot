"""🗓 Shanba mock imtihoni.

• Ro'yxat: har dushanba 01:00 dan shanba 22:00 gacha (bot oladi). Premium — bepul, oddiy foydalanuvchi — bir martalik chipta.
• Admin «🗓 Shanba mock» → «▶️ Mockni boshlash» → Milliy sertifikat test faylini (PDF/Word) yuboradi.
• Fayl ro'yxatdan o'tganlarga yuboriladi, 90 daqiqa boshlanadi. Tugashiga 10 daqiqa qolganda eslatma ketadi.
• Foydalanuvchilar javoblarni bitta yoki bir nechta xabarda yuboradi. Vaqt tugagach har bir foydalanuvchining
  javoblari bitta qilib, ism-familiyasi bilan adminlarga yuboriladi. Hisoblash va e'lon qilish — adminning ishi.
Holat DB da saqlanadi, shuning uchun bot qayta ishga tushsa ham imtihon davom etadi.
"""
import asyncio, datetime, logging, re, time

import pgshim as aiosqlite
from aiogram import F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}
_tasks = set()

BTN_USER = "🗓 Shanba imtihoni"   # foydalanuvchi menyusi
BTN_ADMIN = "🗓 Shanba mock"      # admin menyusi
EXAM_MIN = 90                     # imtihon davomiyligi (daqiqa)
REMIND_MIN = 10                   # tugashiga necha daqiqa qolganda eslatiladi
DEFAULT_PRICE = 19000             # oddiy foydalanuvchi uchun chipta (so'm); admin panelda o'zgartiriladi
OPEN_H, CLOSE_H = 1, 22           # ro'yxat: dushanba 01:00 → shanba 13:00
DOC_EXT = (".pdf", ".docx", ".doc")
DOC_MIME = {"application/pdf", "application/msword",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS weekly(
  week TEXT PRIMARY KEY, status TEXT DEFAULT 'reg', file_id TEXT, file_name TEXT,
  started INTEGER, deadline INTEGER, reminded INTEGER DEFAULT 0, created INTEGER);
CREATE TABLE IF NOT EXISTS weekly_reg(
  id INTEGER PRIMARY KEY AUTOINCREMENT, week TEXT, tg_id INTEGER, status TEXT,
  kind TEXT, price INTEGER DEFAULT 0, ts INTEGER, UNIQUE(week, tg_id));
CREATE TABLE IF NOT EXISTS weekly_ans(
  id INTEGER PRIMARY KEY AUTOINCREMENT, week TEXT, tg_id INTEGER, msg_id INTEGER, text TEXT, ts INTEGER);
CREATE INDEX IF NOT EXISTS ix_wans ON weekly_ans(week, tg_id);
"""
# weekly.status: reg (ro'yxat) → run (imtihon ketmoqda) → done (yakunlangan)
# weekly_reg.status: new (chek kutilmoqda) → wait (admin tekshiryapti) → ok (ro'yxatda); kind: premium | paid | free


class SX(StatesGroup):
    receipt = State()
    file = State()
    price = State()


def Q(*a, **k):
    return G["q"](*a, **k)


def som(n):
    return G["som"](n)


# ——— Vaqt va hafta ———
def _at(d, h):
    return int(time.mktime((d.year, d.month, d.day, h, 0, 0, 0, 0, -1)))


def window(ts=None):
    """(dushanba sanasi, shanba sanasi, ro'yxat ochilishi, ro'yxat yopilishi) — joriy hafta uchun."""
    t = time.localtime(ts if ts is not None else time.time())
    mon = datetime.date(t.tm_year, t.tm_mon, t.tm_mday) - datetime.timedelta(days=t.tm_wday)
    sat = mon + datetime.timedelta(days=5)
    return mon, sat, _at(mon, OPEN_H), _at(sat, CLOSE_H)


def dmy(d):
    return d.strftime("%d.%m.%Y")


def hm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


# ——— Yordamchilar ———
async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        await db.commit()


async def get_price():
    try:
        return int(await G["get_setting"]("weekly_price", DEFAULT_PRICE))
    except Exception:
        return DEFAULT_PRICE


async def get_week(week, create=False):
    if create:
        await Q("INSERT OR IGNORE INTO weekly(week,created) VALUES(?,?)", (week, int(time.time())), write=True)
    return await Q("SELECT * FROM weekly WHERE week=?", (week,), one=True)


def pname(r):
    return f"{r['fn']} {r['ln']}".strip() or str(r["tg_id"])


async def participants(week):
    return await Q("SELECT r.tg_id, r.kind, COALESCE(u.first_name,'') AS fn, COALESCE(u.last_name,'') AS ln "
                   "FROM weekly_reg r LEFT JOIN users u ON u.tg_id=r.tg_id "
                   "WHERE r.week=? AND r.status='ok' ORDER BY u.first_name, u.last_name, r.tg_id", (week,))


async def counts(week):
    d = {"premium": 0, "paid": 0, "free": 0, "wait": 0}
    for r in await Q("SELECT status, kind, COUNT(*) AS c FROM weekly_reg WHERE week=? GROUP BY status, kind", (week,)):
        if r["status"] == "ok":
            d[r["kind"] if r["kind"] in d else "paid"] += r["c"]
        elif r["status"] == "wait":
            d["wait"] += r["c"]
    d["ok"] = d["premium"] + d["paid"] + d["free"]
    return d


def chunks(text, limit=3900):
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out or [""]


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


async def clear_fsm(uid):
    """Foydalanuvchining eskirib qolgan FSM holati (masalan, oddiy fayl-test) javoblarni «yutib» yubormasligi uchun."""
    try:
        bot = G["bot"]
        await FSMContext(G["dp"].storage, StorageKey(bot_id=bot.id, chat_id=uid, user_id=uid)).clear()
    except Exception:
        logging.exception("clear_fsm")


# ——— Foydalanuvchi ko'rinishi ———
async def user_view(uid, u):
    mon, sat, start, end = window()
    week, now = mon.isoformat(), int(time.time())
    w = await get_week(week)
    status = w["status"] if w else "reg"
    reg = await Q("SELECT * FROM weekly_reg WHERE week=? AND tg_id=?", (week, uid), one=True)
    st = reg["status"] if reg else None
    price = await get_price()
    free = G["is_prem"](u) or price <= 0
    nxt = mon if now < start else mon + datetime.timedelta(days=7)
    later = f"Keyingi ro'yxat: dushanba, {dmy(nxt)} soat {OPEN_H:02d}:00 da ochiladi."
    head = f"🗓 Shanba mock imtihoni — {dmy(sat)}\n\n"
    b = InlineKeyboardBuilder()
    if status == "run":
        if st == "ok" and now < w["deadline"]:
            left = w["deadline"] - now
            text = (head + f"▶️ Imtihon davom etmoqda!\n⏳ Qoldi: {left // 60} daq {left % 60:02d} s\n\n"
                    "Javoblaringizni shu yerga yozib yuboring (bitta yoki bir nechta xabarda).")
            b.button(text="📄 Faylni qayta olish", callback_data="sx:file")
        elif st == "ok":
            text = head + "⏰ Imtihon vaqti tugadi. Javoblaringiz adminga topshirildi, natijalarni admin e'lon qiladi."
        else:
            text = head + "Imtihon boshlangan, ro'yxat yopilgan.\n\n" + later
    elif status == "done":
        text = head + ("✅ Imtihon yakunlandi. Natijalarni admin e'lon qiladi." if st == "ok"
                       else "Imtihon yakunlandi, ro'yxat yopilgan.\n\n" + later)
    elif st == "ok":
        text = head + ("✅ Siz ro'yxatdan o'tgansiz.\nImtihon shanba kuni boshlanadi — test fayli shu bot orqali "
                       "yuboriladi. Botni bloklamang va shanba kuni xabarlarni kuzating.")
    elif start <= now < end:
        if st == "wait":
            text = head + "🧾 Chekingiz admin tomonidan tekshirilmoqda. Tasdiqlangach sizga xabar keladi."
        else:
            text = (head + f"📝 Milliy sertifikat uslubidagi mock · ⏱ {EXAM_MIN} daqiqa\n"
                    "Test fayl ko'rinishida shu bot orqali yuboriladi, javoblarni ham shu yerga yozasiz. "
                    "Natijalarni admin e'lon qiladi.\n\n"
                    f"💎 Premium — bepul\n🆓 Oddiy foydalanuvchi — "
                    + (f"{som(price)} (bir martalik chipta)" if price > 0 else "bepul")
                    + f"\n\nRo'yxat shanba soat {CLOSE_H:02d}:00 gacha ochiq.")
            b.button(text="✅ Ro'yxatdan o'tish (bepul)" if free else f"💳 Chipta olish — {som(price)}",
                     callback_data="sx:reg")
    else:
        text = (head + f"Ro'yxat yopiq (dushanba {OPEN_H:02d}:00 dan shanba {CLOSE_H:02d}:00 gacha ochiq).\n\n" + later)
    b.adjust(1)
    return text, b.as_markup()


# ——— Admin ko'rinishi ———
async def admin_view():
    mon, sat, start, end = window()
    week, now = mon.isoformat(), int(time.time())
    w = await get_week(week, create=True)
    c = await counts(week)
    price = await get_price()
    n_ans = (await Q("SELECT COUNT(DISTINCT tg_id) AS c FROM weekly_ans WHERE week=?", (week,), one=True))["c"]
    open_ = w["status"] == "reg" and start <= now < end
    t = (f"🗓 Shanba mock — {dmy(sat)}\n"
         f"Ro'yxat: dushanba {OPEN_H:02d}:00 → shanba {CLOSE_H:02d}:00 ({'🟢 ochiq' if open_ else '🔴 yopiq'})\n"
         f"💰 Chipta: {som(price) if price > 0 else 'bepul'} (Premium — bepul)\n\n"
         f"👥 Ro'yxatdan o'tgan: {c['ok']} (💎 {c['premium']} · 💳 {c['paid']}"
         + (f" · 🆓 {c['free']}" if c["free"] else "") + ")\n")
    if c["wait"]:
        t += f"🧾 Chek tekshiruvini kutayotgan: {c['wait']}\n"
    b = InlineKeyboardBuilder()
    if w["status"] == "reg":
        t += "\nHolat: ⚪️ imtihon hali boshlanmagan"
        b.button(text="▶️ Mockni boshlash", callback_data="sx:go")
    elif w["status"] == "run":
        left = max(0, w["deadline"] - now)
        t += (f"\nHolat: 🟡 imtihon davom etmoqda — {hm(w['deadline'])} gacha ({left // 60} daq qoldi)\n"
              f"✍️ Javob yuborgan: {n_ans}/{c['ok']}")
    else:
        t += f"\nHolat: ✅ yakunlangan\n✍️ Javob yuborgan: {n_ans}/{c['ok']}"
        b.button(text="📨 Javoblarni qayta yuborish", callback_data="sx:resend")
    b.button(text="👥 Ro'yxat", callback_data="sx:list")
    if w["status"] == "reg":
        b.button(text="💰 Chipta narxi", callback_data="sx:price")
    b.button(text="🔄 Yangilash", callback_data="sx:ref")
    b.adjust(1, 2, 1)
    return t, b.as_markup()


# ——— Imtihon: tarqatish, eslatma, yakunlash ———
async def distribute(week, admin_id):
    """Test faylini ro'yxatdan o'tganlarga yuboradi."""
    bot = G["bot"]
    w = await get_week(week)
    regs = await participants(week)
    sat = datetime.date.fromisoformat(week) + datetime.timedelta(days=5)
    cap = (f"📝 Milliy sertifikat — Shanba mock ({dmy(sat)})\n"
           f"⏱ Vaqt: {EXAM_MIN} daqiqa — {hm(w['deadline'])} gacha\n\n"
           "Testni yeching va javoblarni shu yerga yozib yuboring — bitta xabarda yoki bir nechta xabarda. "
           "Masalan: 1-A 2-B 3-C ... 36-12.5\n"
           "Yuborgan xabaringizni tahrirlasangiz, javob yangilanadi (vaqt tugamaguncha).\n"
           f"Tugashiga {REMIND_MIN} daqiqa qolganda eslataman. Natijalarni admin e'lon qiladi. Omad! 🍀")
    ok, fail = 0, []
    for r in regs:
        sent = False
        await clear_fsm(r["tg_id"])
        for _ in range(2):
            try:
                await bot.send_document(r["tg_id"], w["file_id"], caption=cap)
                sent = True
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except Exception:
                break
        if sent:
            ok += 1
        else:
            fail.append(pname(r))
        await asyncio.sleep(0.05)
    rep = f"✅ Test fayli {ok} ta ishtirokchiga yuborildi.\n⏱ Tugash vaqti: {hm(w['deadline'])}"
    if fail:
        rep += f"\n⚠️ Yetib bormadi ({len(fail)}): " + ", ".join(fail)
    await safe_send(admin_id, rep)


async def notify_participants(week, text):
    for r in await participants(week):
        await safe_send(r["tg_id"], text)
        await asyncio.sleep(0.05)


async def remind(w):
    if not await G["qrc"]("UPDATE weekly SET reminded=1 WHERE week=? AND reminded=0", (w["week"],)):
        return
    await notify_participants(
        w["week"], f"⏰ {REMIND_MIN} daqiqa qoldi! Javoblaringizni yuboring.\n"
                   "Bitta xabarda yoki bir nechta xabarda yuborishingiz mumkin. Vaqt tugagach javoblar qabul qilinmaydi.")


def person_msgs(name, uid, texts):
    parts = chunks("\n".join(texts), 3800)
    out = [f"👤 {name} (ID: {uid})\n\n{parts[0]}"]
    out += [f"👤 {name} — davomi:\n\n{p}" for p in parts[1:]]
    return out


async def deliver_answers(week, targets):
    """Har bir foydalanuvchining javoblarini bitta qilib, ism-familiyasi bilan adminlarga yuboradi."""
    regs = await participants(week)
    by = {}
    for a in await Q("SELECT tg_id, text FROM weekly_ans WHERE week=? ORDER BY id", (week,)):
        by.setdefault(a["tg_id"], []).append(a["text"])
    sent = [r for r in regs if r["tg_id"] in by]
    silent = [r for r in regs if r["tg_id"] not in by]
    sat = datetime.date.fromisoformat(week) + datetime.timedelta(days=5)
    head = (f"📋 Shanba mock javoblari — {dmy(sat)}\n👥 Ro'yxatdan o'tgan: {len(regs)}\n"
            f"✍️ Javob yuborgan: {len(sent)}")
    if silent:
        head += "\n➖ Javob yubormagan: " + ", ".join(pname(r) for r in silent)
    for t in targets:
        for part in chunks(head):
            await safe_send(t, part)
        for r in sent:
            for msg in person_msgs(pname(r), r["tg_id"], by[r["tg_id"]]):
                await safe_send(t, msg)
                await asyncio.sleep(0.1)
        await safe_send(t, "✅ Hammasi shu. Hisoblash va natijalarni e'lon qilish sizda.")


async def finish_week(w):
    if not await G["qrc"]("UPDATE weekly SET status='done' WHERE week=? AND status='run'", (w["week"],)):
        return
    await notify_participants(
        w["week"], "⏰ Imtihon vaqti tugadi! Yuborgan javoblaringiz adminga topshirildi. "
                   "Natijalarni admin e'lon qiladi.")
    hook = G.get("on_weekly_done")
    if hook:
        await hook(w["week"])
    else:
        await deliver_answers(w["week"], await G["all_admins"]())


async def tick():
    w = await Q("SELECT * FROM weekly WHERE status='run' ORDER BY started LIMIT 1", one=True)
    if not w:
        return
    now = int(time.time())
    if now >= w["deadline"]:
        await finish_week(w)
    elif now >= w["deadline"] - REMIND_MIN * 60 and not w["reminded"]:
        await remind(w)


async def scheduler():
    while True:
        try:
            await tick()
        except Exception:
            logging.exception("weekly scheduler")
        await asyncio.sleep(15)


def start_tasks():
    return asyncio.create_task(scheduler())


# ——— Telegram invoice (PAYMENT_TOKEN bo'lsa) ———
async def pre_checkout(p):
    try:
        _, uid, week = p.invoice_payload.split(":")
    except ValueError:
        return await p.answer(ok=False, error_message="To'lov ma'lumoti noto'g'ri.")
    mon, sat, start, end = window()
    w = await get_week(week)
    if week != mon.isoformat() or not w or w["status"] != "reg" or not start <= time.time() < end:
        return await p.answer(ok=False, error_message="Ro'yxat yopilgan.")
    await p.answer(ok=True)


async def paid_weekly(m, sp):
    _, uid, week = sp.invoice_payload.split(":")
    uid = int(uid)
    now = int(time.time())
    amount = sp.total_amount // 100
    sat = datetime.date.fromisoformat(week) + datetime.timedelta(days=5)
    await Q("INSERT INTO pays(tg_id,plan,amount,method,ts) VALUES(?,?,?,?,?)",
            (uid, f"Shanba mock {dmy(sat)}", amount, "telegram", now), write=True)
    w = await get_week(week)
    if w and w["status"] == "reg":
        await Q("INSERT INTO weekly_reg(week,tg_id,status,kind,price,ts) VALUES(?,?,'ok','paid',?,?) "
                "ON CONFLICT(week,tg_id) DO UPDATE SET status='ok', kind='paid', price=excluded.price, ts=excluded.ts",
                (week, uid, amount, now), write=True)
        return await m.answer("✅ To'lov qabul qilindi. Siz shanba mock imtihoniga ro'yxatdan o'tdingiz!\n"
                              "Test fayli shanba kuni shu bot orqali yuboriladi.")
    await m.answer("To'lov qabul qilindi, lekin ro'yxat yopilgan. Admin bilan bog'laning (❓ Yordam).")
    for aid in await G["all_admins"]():
        await safe_send(aid, f"⚠️ Shanba mock: ro'yxat yopilgandan keyin to'lov keldi (ID {uid}, {som(amount)}). "
                             "Pulni qaytaring yoki qo'lda hal qiling.")


# ——— Imtihon vaqtida javob qabul qilish filtri (DB asosida — restartdan keyin ham ishlaydi) ———
class InExam(BaseFilter):
    async def __call__(self, event):
        w = await Q("SELECT * FROM weekly WHERE status='run' LIMIT 1", one=True)
        if not w:
            return False
        r = await Q("SELECT 1 FROM weekly_reg WHERE week=? AND tg_id=? AND status='ok'",
                    (w["week"], event.from_user.id), one=True)
        return {"wk": w} if r else False


def setup(router, g):
    G.update(g)
    IsAdmin, MENU, safe_edit = g["IsAdmin"], g["MENU"], g["safe_edit"]

    async def refresh(c, uid, u):
        t, k = await user_view(uid, u)
        await safe_edit(c.message, t, k)

    # ═══ Foydalanuvchi ═══
    @router.message(F.text == BTN_USER)
    async def sx_menu(m: Message, state: FSMContext, u):
        await state.clear()
        t, k = await user_view(m.from_user.id, u)
        await m.answer(t, reply_markup=k)

    @router.callback_query(F.data == "sx:reg")
    async def sx_reg(c: CallbackQuery, state: FSMContext, u):
        uid = c.from_user.id
        mon, sat, start, end = window()
        week, now = mon.isoformat(), int(time.time())
        w = await get_week(week, create=True)
        if w["status"] != "reg" or not start <= now < end:
            await c.answer("Ro'yxat yopilgan", show_alert=True)
            return await refresh(c, uid, u)
        reg = await Q("SELECT * FROM weekly_reg WHERE week=? AND tg_id=?", (week, uid), one=True)
        if reg and reg["status"] == "ok":
            return await c.answer("Siz allaqachon ro'yxatdan o'tgansiz", show_alert=True)
        if reg and reg["status"] == "wait":
            return await c.answer("Chekingiz tekshirilmoqda. Admin tasdiqlashini kuting.", show_alert=True)
        price = await get_price()
        prem = g["is_prem"](u)
        if prem or price <= 0:
            await Q("INSERT INTO weekly_reg(week,tg_id,status,kind,price,ts) VALUES(?,?,'ok',?,0,?) "
                    "ON CONFLICT(week,tg_id) DO UPDATE SET status='ok', kind=excluded.kind, price=0, ts=excluded.ts",
                    (week, uid, "premium" if prem else "free", now), write=True)
            await c.answer("✅ Ro'yxatdan o'tdingiz!")
            return await refresh(c, uid, u)
        await c.answer()
        if g["PAYMENT_TOKEN"]:   # Click/Payme orqali
            return await c.message.answer_invoice(
                title=f"Shanba mock — {dmy(sat)}", description="Milliy sertifikat uslubidagi mock imtihon (bir martalik chipta)",
                payload=f"w:{uid}:{week}", provider_token=g["PAYMENT_TOKEN"], currency="UZS",
                prices=[g["LabeledPrice"](label="Shanba mock", amount=price * 100)])
        info = await g["get_setting"]("pay_info", "")
        if not info:
            return await c.message.answer("To'lov rekvizitlari hali kiritilmagan. Admin bilan bog'laning.")
        await Q("INSERT INTO weekly_reg(week,tg_id,status,kind,price,ts) VALUES(?,?,'new','paid',?,?) "
                "ON CONFLICT(week,tg_id) DO UPDATE SET price=excluded.price, ts=excluded.ts",
                (week, uid, price, now), write=True)
        r = await Q("SELECT id FROM weekly_reg WHERE week=? AND tg_id=?", (week, uid), one=True)
        await state.set_state(SX.receipt)
        await state.update_data(rid=r["id"])
        await c.message.answer(f"🗓 Shanba mock — {dmy(sat)}\n💰 To'lov summasi: {som(price)}\n\n{info}\n\n"
                               "To'lovni qilgach, chek rasmini (skrinshot) shu yerga yuboring. "
                               "Admin tekshirib, sizni ro'yxatga qo'shadi.")

    @router.message(SX.receipt, F.photo | F.document)
    async def sx_receipt(m: Message, state: FSMContext, u):
        rid = (await state.get_data()).get("rid")
        r = await Q("SELECT * FROM weekly_reg WHERE id=?", (rid,), one=True)
        if not r or r["status"] != "new":
            await state.clear()
            return await m.answer("Buyurtma topilmadi. «🗓 Shanba imtihoni» bo'limidan qaytadan boshlang.")
        mon, sat, start, end = window()
        w = await get_week(r["week"])
        if r["week"] != mon.isoformat() or not w or w["status"] != "reg" or time.time() >= end:
            await state.clear()
            return await m.answer("Ro'yxat yopilgan. Savol bo'lsa «❓ Yordam» orqali admin bilan bog'laning.")
        await Q("UPDATE weekly_reg SET status='wait' WHERE id=?", (rid,), write=True)
        cap = (f"🧾 Shanba mock — chipta\n👤 {u['first_name']} {u['last_name']} (@{u['username'] or '—'})\n"
               f"📱 {u['phone']}\n🆔 {u['tg_id']}\n🗓 {dmy(sat)}\n💰 {som(r['price'])}")
        kbd = InlineKeyboardBuilder()
        kbd.button(text="✅ Tasdiqlash", callback_data=f"sx:ok:{rid}")
        kbd.button(text="❌ Rad etish", callback_data=f"sx:no:{rid}")
        bot = g["bot"]
        for aid in await g["all_admins"]():
            try:
                if m.photo:
                    await bot.send_photo(aid, m.photo[-1].file_id, caption=cap, reply_markup=kbd.as_markup())
                else:
                    await bot.send_document(aid, m.document.file_id, caption=cap, reply_markup=kbd.as_markup())
            except Exception:
                pass
        await state.clear()
        await m.answer("✅ Chek qabul qilindi. Admin tekshirgach sizni ro'yxatga qo'shadi va xabar beradi.")

    @router.message(SX.receipt, F.text, ~F.text.in_(MENU))
    async def sx_receipt_text(m: Message):
        await m.answer("Chek rasmini (skrinshot) yuboring yoki menyudan boshqa bo'limni tanlang.")

    @router.callback_query(F.data == "sx:file")
    async def sx_file_again(c: CallbackQuery):
        week = window()[0].isoformat()
        w = await get_week(week)
        reg = await Q("SELECT 1 FROM weekly_reg WHERE week=? AND tg_id=? AND status='ok'", (week, c.from_user.id), one=True)
        if not w or w["status"] != "run" or not reg or time.time() >= w["deadline"]:
            return await c.answer("Hozir imtihon yo'q", show_alert=True)
        await c.answer()
        try:
            await c.message.answer_document(w["file_id"], caption=f"📝 Shanba mock · {hm(w['deadline'])} gacha")
        except Exception:
            await c.message.answer("Faylni yuborib bo'lmadi. Admin bilan bog'laning.")

    # ═══ Imtihon vaqtida javoblar ═══
    @router.message(F.text, ~F.text.startswith("/"), ~F.text.in_(MENU), InExam())
    async def exam_text(m: Message, wk):
        now = int(time.time())
        if now >= wk["deadline"]:
            return await m.answer("⏰ Imtihon vaqti tugadi, javoblar qabul qilinmaydi.")
        uid = m.from_user.id
        await Q("INSERT INTO weekly_ans(week,tg_id,msg_id,text,ts) VALUES(?,?,?,?,?)",
                (wk["week"], uid, m.message_id, m.text, now), write=True)
        n = (await Q("SELECT COUNT(*) AS c FROM weekly_ans WHERE week=? AND tg_id=?", (wk["week"], uid), one=True))["c"]
        left = wk["deadline"] - now
        new = G["parse_ans"](m.text)
        shown = ", ".join(f"{k}-{v}" for k, v in sorted(new.items()))
        line = f"🔍 Tushunildi: {shown}" if new else "⚠️ Bu xabardan javob o'qilmadi. Format: 1-A 2-B 3-C (yozma: 36-12.5)"
        await m.reply(f"✅ Qabul qilindi.\n{line}\n⏳ Qoldi: {left // 60} daq {left % 60:02d} s")

    @router.edited_message(F.text, InExam())
    async def exam_edit(m: Message, wk):
        if time.time() >= wk["deadline"]:
            return
        n = await g["qrc"]("UPDATE weekly_ans SET text=? WHERE week=? AND tg_id=? AND msg_id=?",
                           (m.text, wk["week"], m.from_user.id, m.message_id))
        if n:
            await m.reply("✏️ Javob yangilandi.")

    @router.message(~F.text, InExam())
    async def exam_other(m: Message, wk):
        await m.answer("Javoblarni matn ko'rinishida yuboring. Masalan: 1-A 2-B 3-C")

    # ═══ Admin ═══
    @router.message(F.text == BTN_ADMIN, IsAdmin())
    async def sx_admin(m: Message, state: FSMContext):
        await state.clear()
        t, k = await admin_view()
        await m.answer(t, reply_markup=k)

    @router.callback_query(F.data == "sx:ref", IsAdmin())
    async def sx_admin_refresh(c: CallbackQuery):
        await c.answer("Yangilandi")
        t, k = await admin_view()
        await safe_edit(c.message, t, k)

    @router.callback_query(F.data == "sx:list", IsAdmin())
    async def sx_list(c: CallbackQuery):
        await c.answer()
        rows = await participants(window()[0].isoformat())
        if not rows:
            return await c.message.answer("Hali hech kim ro'yxatdan o'tmagan.")
        icon = {"premium": "💎", "paid": "💳", "free": "🆓"}
        lines = [f"{i}. {pname(r)} {icon.get(r['kind'], '')}" for i, r in enumerate(rows, 1)]
        for part in chunks("👥 Ro'yxatdan o'tganlar:\n\n" + "\n".join(lines)):
            await c.message.answer(part)

    @router.callback_query(F.data == "sx:price", IsAdmin())
    async def sx_price_ask(c: CallbackQuery, state: FSMContext):
        await c.answer()
        await state.set_state(SX.price)
        cur = await get_price()
        await c.message.answer(f"Hozirgi chipta narxi: {som(cur) if cur > 0 else 'bepul'}\n"
                               "Yangi narxni so'mda yozing (masalan: 19000). Hamma uchun bepul qilish uchun 0 yozing:")

    @router.message(SX.price, F.text, ~F.text.in_(MENU), IsAdmin())
    async def sx_price_set(m: Message, state: FSMContext):
        digits = re.sub(r"\D", "", m.text)
        if not digits:
            return await m.answer("Faqat raqam yozing, masalan: 19000")
        await g["set_setting"]("weekly_price", int(digits))
        await state.clear()
        await m.answer(f"✅ Chipta narxi: {som(int(digits)) if int(digits) else 'bepul'}")

    # — Mockni boshlash
    @router.callback_query(F.data == "sx:go", IsAdmin())
    async def sx_go(c: CallbackQuery, state: FSMContext):
        week = window()[0].isoformat()
        w = await get_week(week, create=True)
        if w["status"] != "reg":
            return await c.answer("Imtihon allaqachon boshlangan yoki yakunlangan", show_alert=True)
        if time.time() >= window()[3]:
            return await c.answer("Shanba 22:00 dan keyin test boshlanmaydi", show_alert=True)
        if not (await counts(week))["ok"]:
            return await c.answer("Hali hech kim ro'yxatdan o'tmagan", show_alert=True)
        await c.answer()
        await state.set_state(SX.file)
        await state.update_data(week=week)
        await c.message.answer("📄 Milliy sertifikat testini yuboring (PDF yoki Word faylini hujjat — document — sifatida).\n"
                               "Bekor qilish uchun menyudan boshqa bo'limni tanlang.")

    @router.message(SX.file, F.document, IsAdmin())
    async def sx_file_got(m: Message, state: FSMContext):
        name = m.document.file_name or ""
        if not (name.lower().endswith(DOC_EXT) or (m.document.mime_type or "") in DOC_MIME):
            return await m.answer("Faqat PDF yoki Word (.pdf, .docx) fayl yuboring.")
        d = await state.get_data()
        week = d.get("week")
        if not week:
            await state.clear()
            return await m.answer("Jarayon eskirgan. «🗓 Shanba mock» dan qaytadan boshlang.")
        await state.update_data(file_id=m.document.file_id, file_name=name or "test")
        c = await counts(week)
        t = (f"📄 {name or 'test'}\n👥 Ishtirokchilar: {c['ok']} ta\n⏱ Vaqt: {EXAM_MIN} daqiqa\n")
        if c["wait"]:
            t += f"⚠️ Tasdiqlanmagan to'lovlar: {c['wait']} ta (ular ro'yxatga kirmaydi)\n"
        t += "\nYuborilsinmi? Yuborilgach vaqt darhol boshlanadi va ro'yxat yopiladi."
        b = InlineKeyboardBuilder()
        b.button(text="✅ Yuborish va boshlash", callback_data="sx:yes")
        b.button(text="❌ Bekor", callback_data="sx:cancel")
        b.adjust(1)
        await m.answer(t, reply_markup=b.as_markup())

    @router.message(SX.file, ~F.text.in_(MENU), IsAdmin())
    async def sx_file_bad(m: Message):
        await m.answer("Faylni hujjat (document) sifatida yuboring: 📎 → Fayl (PDF yoki Word).")

    @router.callback_query(F.data.in_({"sx:yes", "sx:cancel"}), IsAdmin())
    async def sx_confirm(c: CallbackQuery, state: FSMContext):
        d = await state.get_data()
        await state.clear()
        await c.answer()
        if c.data == "sx:cancel":
            return await safe_edit(c.message, "Bekor qilindi.")
        if not d.get("file_id") or not d.get("week"):
            return await safe_edit(c.message, "Jarayon eskirgan. «🗓 Shanba mock» dan qaytadan boshlang.")
        now = int(time.time())
        if time.time() >= window()[3]:
            return await safe_edit(c.message, "⏰ Shanba 22:00 dan keyin test boshlanmaydi. Bu test bekor qilindi.")
        deadline = now + EXAM_MIN * 60
        if not await g["qrc"]("UPDATE weekly SET status='run', file_id=?, file_name=?, started=?, deadline=?, reminded=0 "
                              "WHERE week=? AND status='reg'", (d["file_id"], d["file_name"], now, deadline, d["week"])):
            return await safe_edit(c.message, "Imtihon allaqachon boshlangan.")
        n = (await counts(d["week"]))["ok"]
        await safe_edit(c.message, f"🚀 Imtihon boshlandi! Test fayli {n} ta ishtirokchiga yuborilmoqda…\n"
                                   f"⏱ Tugash vaqti: {hm(deadline)}. Javoblar shundan keyin sizga yuboriladi.")
        t = asyncio.create_task(distribute(d["week"], c.from_user.id))
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)

    @router.callback_query(F.data == "sx:resend", IsAdmin())
    async def sx_resend(c: CallbackQuery):
        week = window()[0].isoformat()
        w = await get_week(week)
        if not w or w["status"] != "done":
            return await c.answer("Imtihon hali yakunlanmagan", show_alert=True)
        await c.answer("Yuborilmoqda…")
        t = asyncio.create_task(deliver_answers(week, [c.from_user.id]))
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)

    # — Chek tasdiqlash / rad etish
    @router.callback_query(F.data.regexp(r"^sx:(ok|no):\d+$"), IsAdmin())
    async def sx_decide(c: CallbackQuery):
        _, act, rid = c.data.split(":")
        r = await Q("SELECT * FROM weekly_reg WHERE id=?", (int(rid),), one=True)
        if not r or r["status"] != "wait":
            return await c.answer("Bu buyurtma allaqachon ko'rib chiqilgan", show_alert=True)
        sat = datetime.date.fromisoformat(r["week"]) + datetime.timedelta(days=5)
        if act == "ok":
            w = await get_week(r["week"])
            if not w or w["status"] != "reg":
                return await c.answer("Imtihon boshlangan yoki yakunlangan — ro'yxat yopiq. "
                                      "Bu to'lovni qaytaring yoki rad eting.", show_alert=True)
            if not await g["qrc"]("UPDATE weekly_reg SET status='ok' WHERE id=? AND status='wait'", (r["id"],)):
                return await c.answer("Bu buyurtma allaqachon ko'rib chiqilgan", show_alert=True)
            await Q("INSERT INTO pays(tg_id,plan,amount,method,ts) VALUES(?,?,?,?,?)",
                    (r["tg_id"], f"Shanba mock {dmy(sat)}", r["price"], "karta", int(time.time())), write=True)
            msg = ("✅ To'lov tasdiqlandi! Siz shanba mock imtihoniga ro'yxatdan o'tdingiz.\n"
                   "Test fayli shanba kuni shu bot orqali yuboriladi.")
            note = "✅ Tasdiqlandi"
        else:
            await g["qrc"]("DELETE FROM weekly_reg WHERE id=? AND status='wait'", (r["id"],))
            msg = "❌ To'lov tasdiqlanmadi. Savol bo'lsa «❓ Yordam» orqali admin bilan bog'laning."
            note = "❌ Rad etildi"
        await safe_send(r["tg_id"], msg)
        try:
            await c.message.edit_caption(caption=f"{c.message.caption}\n\n{note}")
        except Exception:
            pass
        await c.answer(note)
