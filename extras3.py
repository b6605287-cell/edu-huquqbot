import asyncio, datetime, logging, re, time

import pgshim as aiosqlite
from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}
PRIZE = [7, 5, 3]   # haftalik top-3 uchun Premium kunlari
MEDALS = ["🥇", "🥈", "🥉"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, percent INTEGER, max_uses INTEGER DEFAULT 0,
  used INTEGER DEFAULT 0, active INTEGER DEFAULT 1, created INTEGER);
CREATE TABLE IF NOT EXISTS promo_use(tg_id INTEGER, code TEXT, ts INTEGER, PRIMARY KEY(tg_id, code));
CREATE TABLE IF NOT EXISTS mock_buy(tg_id INTEGER, mock_id INTEGER, ts INTEGER, PRIMARY KEY(tg_id, mock_id));
"""


class P(StatesGroup):
    code = State()
    mprice = State()


def Q(*a, **k):
    return G["q"](*a, **k)


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        cur = await db.execute("PRAGMA table_info(mocks)")
        cols = [r[1] for r in await cur.fetchall()]
        if "price" not in cols:
            await db.execute("ALTER TABLE mocks ADD COLUMN price INTEGER DEFAULT 0")
        await db.commit()


# ——— Promokod ———
async def check_promo(uid, code):
    code = (code or "").strip().upper()
    p = await Q("SELECT * FROM promos WHERE code=?", (code,), one=True)
    if not p or not p["active"]:
        return None, "Bunday promokod yo'q yoki o'chirilgan."
    if p["max_uses"] and p["used"] >= p["max_uses"]:
        return None, "Bu promokodning limiti tugagan."
    if await Q("SELECT 1 FROM promo_use WHERE tg_id=? AND code=?", (uid, code), one=True):
        return None, "Siz bu promokodni allaqachon ishlatgansiz."
    return p, None


async def apply_promo(uid, p):
    """Tarif narxiga foydalanuvchining faol promokodini qo'llaydi (bir marta)."""
    key = f"promo_{uid}"
    code = await G["get_setting"](key, "")
    if not code:
        return p
    await G["set_setting"](key, "")
    pr, err = await check_promo(uid, code)
    if not pr:
        return p
    if not await G["qrc"]("UPDATE promos SET used=used+1 WHERE code=? AND (max_uses=0 OR used<max_uses)", (code,)):
        return p
    await Q("INSERT OR IGNORE INTO promo_use(tg_id,code,ts) VALUES(?,?,?)", (uid, code, int(time.time())), write=True)
    new = dict(p)
    new["price"] = max(1000, int(p["price"]) * (100 - pr["percent"]) // 100)
    new["title"] = f"{p['title']} (promo {code} -{pr['percent']}%)"
    return new


# ——— Bir martalik mock ———
async def owns_mock(uid, mid):
    return bool(await Q("SELECT 1 FROM mock_buy WHERE tg_id=? AND mock_id=?", (uid, mid), one=True))


async def grant_mock(uid, mid):
    await Q("INSERT OR IGNORE INTO mock_buy(tg_id,mock_id,ts) VALUES(?,?,?)", (uid, mid, int(time.time())), write=True)


async def paid_mock(m, sp):
    _, uid, mid = sp.invoice_payload.split(":")
    await Q("INSERT INTO pays(tg_id,plan,amount,method,ts) VALUES(?,?,?,?,?)",
            (int(uid), f"Mock #{mid}", sp.total_amount // 100, "telegram", int(time.time())), write=True)
    await grant_mock(int(uid), int(mid))
    await m.answer("✅ To'lov qabul qilindi. Mock ochildi: «📝 Test yechish» dan boshlang. Rahmat!")


# ——— Haftalik reyting ———
def week_start(ts=None):
    t = time.localtime(ts or time.time())
    d = datetime.date(t.tm_year, t.tm_mon, t.tm_mday) - datetime.timedelta(days=t.tm_wday)
    return int(time.mktime((d.year, d.month, d.day, 0, 0, 0, 0, 0, -1)))


async def week_rank(ws, we):
    adm = set(await G["all_admins"]())
    rows = await Q("SELECT a.tg_id, a.mock_id, a.score, (a.finished - a.started) AS dur, u.first_name, u.last_name "
                   "FROM attempts a JOIN users u ON u.tg_id=a.tg_id "
                   "WHERE a.status='done' AND u.banned=0 AND a.finished>=? AND a.finished<?", (ws, we))
    best = {}
    for r in rows:
        if r["tg_id"] in adm:
            continue
        k = (r["tg_id"], r["mock_id"])
        cur = best.get(k)
        if cur is None or (r["score"], -r["dur"]) > (cur["score"], -cur["dur"]):
            best[k] = r
    users = {}
    for r in best.values():
        d = users.setdefault(r["tg_id"], {"id": r["tg_id"], "pts": 0, "dur": 0, "n": 0,
                                           "name": f"{r['first_name']} {(r['last_name'] or '')[:1]}."})
        d["pts"] += r["score"]
        d["dur"] += r["dur"]
        d["n"] += 1
    return sorted([d for d in users.values() if d["pts"] > 0], key=lambda d: (-d["pts"], d["dur"]))


async def weekly_text(uid):
    ws = week_start()
    we = ws + 7 * 86400
    ranked = await week_rank(ws, we)
    left = max(0, we - int(time.time()))
    text = ("🏅 Haftalik reyting\n\n🎁 Har hafta top-3 ga bepul Premium: "
            + ", ".join(f"{MEDALS[i]} {d} kun" for i, d in enumerate(PRIZE))
            + f"\n⏳ Hafta tugashiga: {left // 86400} kun {left % 86400 // 3600} soat\n\n")
    if not ranked:
        text += "Bu hafta hali natijalar yo'q. Mock yeching va birinchi bo'ling!"
    else:
        text += "\n".join(f"{MEDALS[i] if i < 3 else str(i + 1) + '.'} {d['name']} — {d['pts']} ball ({d['n']} ta mock)"
                          + (" ← siz" if d["id"] == uid else "") for i, d in enumerate(ranked[:10]))
        pos = next((i for i, d in enumerate(ranked) if d["id"] == uid), None)
        if pos is None:
            text += "\n\nSiz bu hafta hali reytingda yo'qsiz."
        elif pos >= 10:
            text += f"\n\nSizning o'rningiz: #{pos + 1} — {ranked[pos]['pts']} ball"
        text += "\n\nBall = shu hafta tugatilgan har mockdagi eng yaxshi natija yig'indisi."
    last = await G["get_setting"]("last_winners", [])
    if last:
        text += "\n\n🏆 O'tgan hafta g'oliblari:\n" + "\n".join(last)
    return text


async def award_week():
    ws = week_start() - 7 * 86400
    we = week_start()
    key = time.strftime("%Y-%m-%d", time.localtime(ws))
    if await G["get_setting"]("last_week_award", "") == key:
        return
    await G["set_setting"]("last_week_award", key)
    ranked = await week_rank(ws, we)
    winners = []
    for i, d in enumerate(ranked[:3]):
        until = await G["grant_premium"](d["id"], PRIZE[i])
        winners.append(f"{MEDALS[i]} {d['name']} — {d['pts']} ball (+{PRIZE[i]} kun Premium)")
        try:
            await G["bot"].send_message(
                d["id"], f"🎉 Tabriklaymiz! Siz o'tgan haftalik reytingda {i + 1}-o'rinni egalladingiz "
                         f"({d['pts']} ball).\n🎁 Sovg'a: {PRIZE[i]} kun Premium. {G['fmt'](until)} gacha faol.")
        except Exception:
            pass
    await G["set_setting"]("last_winners", winners)
    summary = ("🏅 Haftalik g'oliblar belgilandi:\n" + "\n".join(winners)) if winners else "🏅 O'tgan haftada g'oliblar yo'q (hech kim mock yechmagan)."
    for aid in await G["all_admins"]():
        try:
            await G["bot"].send_message(aid, summary)
        except Exception:
            pass


async def scheduler():
    while True:
        try:
            t = time.localtime()
            pass   # haftalik mukofot o'chirilgan
        except Exception:
            logging.exception("weekly scheduler")
        await asyncio.sleep(600)


def start_tasks():
    return asyncio.create_task(scheduler())


def setup(router, g):
    G.update(g)
    IsAdmin, MENU, safe_edit, som = g["IsAdmin"], g["MENU"], g["safe_edit"], g["som"]

    # ——— Foydalanuvchi: promokod ———
    @router.message(F.text == "🎟 Promokod")
    async def promo_ask(m: Message, state: FSMContext):
        await state.set_state(P.code)
        await m.answer("🎟 Promokodingizni yozing:")

    @router.message(P.code, F.text, ~F.text.in_(MENU))
    async def promo_set(m: Message, state: FSMContext):
        pr, err = await check_promo(m.from_user.id, m.text)
        if not pr:
            return await m.answer(f"❌ {err}\nBoshqa kod yozing yoki menyudan boshqa bo'limni tanlang.")
        await G["set_setting"](f"promo_{m.from_user.id}", pr["code"])
        await state.clear()
        await m.answer(f"✅ Promokod qabul qilindi: -{pr['percent']}% chegirma.\n"
                       "Endi «💎 Premium» bo'limidan tarifni tanlang, chegirma to'lov summasiga avtomatik qo'llanadi.")

    # ——— Admin: promokod buyruqlari ———
    @router.message(Command("promo"), IsAdmin())
    async def a_promo(m: Message, command: CommandObject):
        a = (command.args or "").split()
        if len(a) < 2 or not a[1].isdigit() or not 1 <= int(a[1]) <= 90 or not re.fullmatch(r"[A-Za-z0-9_]{3,20}", a[0]):
            return await m.answer("Format: /promo KOD FOIZ [LIMIT]\nMasalan: /promo BLOGER10 20 100\n"
                                  "(KOD — 3-20 belgi, FOIZ — 1-90, LIMIT — nechta odam ishlata oladi, 0 yoki yozilmasa cheksiz)")
        lim = int(a[2]) if len(a) > 2 and a[2].isdigit() else 0
        await Q("INSERT INTO promos(code,percent,max_uses,created) VALUES(?,?,?,?) ON CONFLICT(code) DO UPDATE SET "
                "percent=excluded.percent, max_uses=excluded.max_uses, active=1",
                (a[0].upper(), int(a[1]), lim, int(time.time())), write=True)
        await m.answer(f"✅ Promokod: {a[0].upper()} · -{a[1]}% · limit: {lim or 'cheksiz'}")

    @router.message(Command("promos"), IsAdmin())
    async def a_promos(m: Message):
        rows = await Q("SELECT * FROM promos ORDER BY created DESC")
        if not rows:
            return await m.answer("Promokodlar yo'q. Yaratish: /promo KOD FOIZ [LIMIT]")
        await m.answer("🎟 Promokodlar\n\n" + "\n".join(
            f"{'🟢' if r['active'] else '⚪️'} {r['code']} · -{r['percent']}% · ishlatilgan: {r['used']}/{r['max_uses'] or '∞'}"
            for r in rows) + "\n\nO'chirish: /promodel KOD")

    @router.message(Command("promodel"), IsAdmin())
    async def a_promodel(m: Message, command: CommandObject):
        code = (command.args or "").strip().upper()
        n = await G["qrc"]("UPDATE promos SET active=0 WHERE code=?", (code,))
        await m.answer("✅ O'chirildi." if n else "Bunday promokod topilmadi.")

    # ——— Admin: mockga bir martalik narx ———
    @router.callback_query(F.data.startswith("amp:"), IsAdmin())
    async def a_mprice_ask(c: CallbackQuery, state: FSMContext):
        mid = int(c.data[4:])
        await c.answer()
        mk = await Q("SELECT * FROM mocks WHERE id=?", (mid,), one=True)
        if not mk:
            return
        await state.set_state(P.mprice)
        await state.update_data(mock_id=mid)
        cur = som(mk["price"]) if mk.get("price") else "yo'q"
        await c.message.answer(f"«{mk['title']}» uchun bir martalik narx: {cur}\n"
                               "Yangi narxni so'mda yozing (masalan: 15000). Sotuvni o'chirish uchun 0 yozing:")

    @router.message(P.mprice, F.text, ~F.text.in_(MENU), IsAdmin())
    async def a_mprice_set(m: Message, state: FSMContext):
        digits = re.sub(r"\D", "", m.text)
        if not digits:
            return await m.answer("Faqat raqam yozing, masalan: 15000")
        mid = (await state.get_data()).get("mock_id")
        await state.clear()
        await Q("UPDATE mocks SET price=? WHERE id=?", (int(digits), mid), write=True)
        await m.answer(f"✅ Narx: {som(int(digits)) if int(digits) else 'sotuv o`chirildi'}")

    # ——— Foydalanuvchi: mockni sotib olish ———
    @router.callback_query(F.data.startswith("mb:"))
    async def buy_mock(c: CallbackQuery, state: FSMContext):
        mid = int(c.data[3:])
        uid = c.from_user.id
        await c.answer()
        mk = await Q("SELECT * FROM mocks WHERE id=? AND status='live'", (mid,), one=True)
        if not mk or not (mk.get("price") or 0) > 0:
            return await c.message.answer("Bu mock sotuvda emas.")
        if await owns_mock(uid, mid):
            return await c.message.answer("Siz bu mockni allaqachon sotib olgansiz. «📝 Test yechish» dan boshlang.")
        price = int(mk["price"])
        if g["PAYMENT_TOKEN"]:
            return await c.message.answer_invoice(
                title=f"Mock — {mk['title']}", description=f"{mk['subject']} fanidan mock (istalgancha qayta yechish)",
                payload=f"m:{uid}:{mid}", provider_token=g["PAYMENT_TOKEN"], currency="UZS",
                prices=[g["LabeledPrice"](label=mk["title"][:30], amount=price * 100)])
        info = await g["get_setting"]("pay_info", "")
        if not info:
            return await c.message.answer("To'lov rekvizitlari hali kiritilmagan. Admin bilan bog'laning.")
        oid = await Q("INSERT INTO orders(tg_id,title,days,price,ts) VALUES(?,?,?,?,?)",
                      (uid, f"Mock: {mk['title']}", -mid, price, int(time.time())), write=True)
        await state.set_state(g["Pay"].receipt)
        await state.update_data(order=oid)
        await c.message.answer(f"🛒 {mk['title']} ({mk['subject']})\n💰 To'lov summasi: {som(price)}\n\n{info}\n\n"
                               "To'lovni qilgach, chek rasmini (skrinshot) shu yerga yuboring. "
                               "Admin tekshirib, mockni ochadi.")
