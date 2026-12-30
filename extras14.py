"""💎 Tariflar: Start / Pro / Elita.

• Bepul: kuniga N ta mock (extras8, admin «🎚 Kunlik limit»), AI ustoz yo'q.
• 🥉 Start: kuniga 7 ta mock, AI ustoz kuniga 4 ta mavzu, xatolar tahlili.
• 🥈 Pro: mocklar cheksiz, AI ustoz kuniga 5 ta mavzu, 1 ta qo'llanma bepul (1 oy va undan uzoq xaridda).
• 🥇 Elita: hammasi cheksiz, AI ustoz cheksiz, barcha qo'llanmalar, shanba imtihoni va online darslar bepul.
Raqamlar va narxlar admin panelda «💎 Tariflar» orqali o'zgaradi (settings.tier_cfg, settings.tier_prices).
users.tier — tarif nomi; muddat avvalgidek users.premium_until. Tarifi yozilmagan eski Premium egalari = Pro.
Callback prefikslari: foydalanuvchi — «tr:», admin — «ta:». Invoice payload: «<user>:<kun>:<tarif>».
"""
import json, logging, re, time

import pgshim as aiosqlite
from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import extras3, extras8

G = {}

BTN_ADMIN = "💎 Tariflar"
ORDER = ("start", "pro", "elita")
RANK = {"free": 0, "start": 1, "pro": 2, "elita": 3}
NAMES = {"free": "🆓 Bepul", "start": "🥉 Start", "pro": "🥈 Pro", "elita": "🥇 Elita"}
BIG = 10 ** 6

# o'zgartiriladigan limitlar: mock — kuniga mock, ai — kuniga AI ustoz mavzulari, err — kuniga xato tushuntirish
DEFAULT_CFG = {"start": {"mock": 7, "ai": 4, "err": 5}, "pro": {"ai": 5, "err": 10}, "elita": {}}
DEFAULT_PRICES = {
    "start": [{"title": "1 hafta", "days": 7, "price": 15000}, {"title": "1 oy", "days": 30, "price": 39000},
              {"title": "3 oy", "days": 90, "price": 109000}, {"title": "6 oy", "days": 180, "price": 199000}],
    "pro": [{"title": "1 hafta", "days": 7, "price": 25000}, {"title": "1 oy", "days": 30, "price": 69000},
            {"title": "3 oy", "days": 90, "price": 189000}, {"title": "6 oy", "days": 180, "price": 349000}],
    "elita": [{"title": "1 hafta", "days": 7, "price": 45000}, {"title": "1 oy", "days": 30, "price": 129000},
              {"title": "3 oy", "days": 90, "price": 349000}, {"title": "6 oy", "days": 180, "price": 649000}],
}


class TA(StatesGroup):
    prices = State()


def Q(*a, **k):
    return G["q"](*a, **k)


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        for tbl in ("users", "orders"):
            cur = await db.execute(f"PRAGMA table_info({tbl})")
            if "tier" not in [r[1] for r in await cur.fetchall()]:
                await db.execute(f"ALTER TABLE {tbl} ADD COLUMN tier TEXT")
        await db.commit()


# ——— Tarif va limitlar ———
def active(u):
    return bool(u) and (u.get("premium_until") or 0) > time.time()


def tier_of(u):
    """free | start | pro | elita. Tarifi yozilmagan faol Premium = pro."""
    if not active(u):
        return "free"
    t = (u.get("tier") or "").lower()
    return t if t in ORDER else "pro"


async def cfg():
    out = {t: dict(v) for t, v in DEFAULT_CFG.items()}
    try:
        saved = await G["get_setting"]("tier_cfg", {})
    except Exception:
        saved = {}
    if isinstance(saved, dict):
        for t, v in saved.items():
            if t in out and isinstance(v, dict):
                for k, x in v.items():
                    if k in out[t] and isinstance(x, int) and 0 <= x <= 500:
                        out[t][k] = x
    return out


async def set_cfg(tier, key, val):
    try:
        saved = await G["get_setting"]("tier_cfg", {})
    except Exception:
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    saved.setdefault(tier, {})[key] = int(val)
    await G["set_setting"]("tier_cfg", saved)


def unl_mock(u):
    """Mock limiti yo'qmi (Pro, Elita)."""
    return tier_of(u) in ("pro", "elita")


async def mock_limit(u):
    t = tier_of(u)
    if t == "start":
        return (await cfg())["start"]["mock"]
    if t in ("pro", "elita"):
        return BIG
    return await extras8.get_limit()


async def limit_line(u):
    return f"Bugungi limit ({await mock_limit(u)} ta) tugadi. {extras8.reset_note()}"


async def ai_topics(u):
    """Kuniga nechta AI ustoz mavzusi (0 — yo'q, BIG — cheksiz)."""
    t = tier_of(u)
    if t == "elita":
        return BIG
    if t in ("start", "pro"):
        return (await cfg())[t]["ai"]
    return 0


async def ai_errs(u):
    """Kuniga nechta xato tushuntirish."""
    t = tier_of(u)
    if t == "elita":
        return BIG
    if t in ("start", "pro"):
        return (await cfg())[t]["err"]
    try:
        n = int(await G["get_setting"]("ai_err_limit", 3))
    except Exception:
        n = 3
    return max(1, min(n, 100))


def weekly_free(u):
    return tier_of(u) == "elita"


def courses_free(u):
    return tier_of(u) == "elita"


def badge(u):
    t = tier_of(u)
    if t == "free":
        return "Bepul reja"
    return f"{NAMES[t]}: {G['fmt'](u['premium_until'])} gacha"


async def tier_plans(tier):
    try:
        saved = await G["get_setting"]("tier_prices", {})
    except Exception:
        saved = {}
    pl = saved.get(tier) if isinstance(saved, dict) else None
    ok = (isinstance(pl, list) and pl and all(isinstance(p, dict) and {"title", "days", "price"} <= set(p) for p in pl))
    return [dict(p) for p in (pl if ok else DEFAULT_PRICES[tier])]


def month_price(plans):
    for p in plans:
        if p["days"] == 30:
            return p["price"]
    return plans[0]["price"]


async def apply_tier(uid, tier, days):
    """To'lov tasdiqlangach tarifni yozadi va tarifga qarab qo'llanma huquqini beradi."""
    tier = (tier or "").lower()
    if tier not in ORDER:
        return
    await Q("UPDATE users SET tier=? WHERE tg_id=?", (tier, uid), write=True)
    u = await Q("SELECT premium_until FROM users WHERE tg_id=?", (uid,), one=True) or {}
    until = u.get("premium_until") or 0
    if tier == "elita":
        await Q("UPDATE users SET guide_all_until=GREATEST(COALESCE(guide_all_until,0), ?) WHERE tg_id=?",
                (until, uid), write=True)
    elif tier == "pro" and days >= 30:
        await Q("UPDATE users SET guide_quota=COALESCE(guide_quota,0)+1 WHERE tg_id=?", (uid,), write=True)


# ——— Foydalanuvchi ko'rinishlari ———
async def menu_view(u):
    c = await cfg()
    lim = await extras8.get_limit()
    s, p = c["start"], c["pro"]
    t = "💎 Tariflar\n\n"
    if tier_of(u) != "free":
        t += f"Sizning tarifingiz: {badge(u)}\n\n"
    t += (f"🆓 Bepul — kuniga {lim} ta mock, 📅 kunlik savol\n\n"
          f"🥉 Start\n• kuniga {s['mock']} ta mock\n• 🤖 AI ustoz: kuniga {s['ai']} ta mavzu\n• 📖 Xatolar tahlili\n\n"
          f"🥈 Pro\n• mocklar cheksiz\n• 🤖 AI ustoz: kuniga {p['ai']} ta mavzu\n• 📖 Xatolar tahlili\n"
          "• 🎁 1 ta qo'llanma bepul (1 oy va undan uzoq xaridda)\n\n"
          "🥇 Elita\n• hammasi cheksiz, 🤖 AI ustoz cheksiz\n• 🎁 barcha qo'llanmalar bepul\n"
          "• 🗓 shanba imtihoni va 🎓 online darslar bepul\n\nTarifni tanlang:")
    b = InlineKeyboardBuilder()
    for tier in ORDER:
        b.button(text=f"{NAMES[tier]} · {G['som'](month_price(await tier_plans(tier)))}/oy", callback_data=f"tr:t:{tier}")
    b.adjust(1)
    return t, b.as_markup()


async def tier_view(u, tier):
    plans = await tier_plans(tier)
    cur = tier_of(u)
    t = f"{NAMES[tier]}\n\nMuddatni tanlang:"
    if cur != "free" and RANK[cur] < RANK[tier]:
        t += (f"\n\nℹ️ Hozirgi tarifingiz ({NAMES[cur]}, {G['fmt'](u['premium_until'])} gacha) shu tarifga o'tadi, "
              "qolgan muddat ham yangi tarif bilan davom etadi.")
    b = InlineKeyboardBuilder()
    for i, p in enumerate(plans):
        b.button(text=f"{p['title']} — {G['som'](p['price'])}", callback_data=f"tr:p:{tier}:{i}")
    b.button(text="⬅️ Tariflar", callback_data="tr:b")
    b.adjust(1)
    return t, b.as_markup()


# ——— Admin ko'rinishi ———
async def admin_view():
    c = await cfg()
    now = int(time.time())
    cnt = {t: 0 for t in ORDER}
    for r in await Q("SELECT COALESCE(NULLIF(tier,''),'pro') AS t, COUNT(*) AS n FROM users "
                     "WHERE premium_until>? GROUP BY 1", (now,)):
        if r["t"] in cnt:
            cnt[r["t"]] += r["n"]
        else:
            cnt["pro"] += r["n"]
    pr = {t: await tier_plans(t) for t in ORDER}
    s, p = c["start"], c["pro"]
    t = (f"💎 Tariflar (admin)\n\n🆓 Bepul: kuniga {await extras8.get_limit()} ta mock («🎚 Kunlik limit» bo'limida)\n\n"
         f"🥉 Start · faol: {cnt['start']}\nkuniga {s['mock']} ta mock · AI ustoz {s['ai']} mavzu/kun · xato tushuntirish {s['err']}/kun\n"
         f"1 oy: {G['som'](month_price(pr['start']))}\n\n"
         f"🥈 Pro · faol: {cnt['pro']} (tarifi yozilmagan eski Premium ham shu yerda)\n"
         f"mocklar cheksiz · AI ustoz {p['ai']} mavzu/kun · xato tushuntirish {p['err']}/kun · 1 ta qo'llanma\n"
         f"1 oy: {G['som'](month_price(pr['pro']))}\n\n"
         f"🥇 Elita · faol: {cnt['elita']}\nhammasi cheksiz\n1 oy: {G['som'](month_price(pr['elita']))}\n\n"
         "Raqamni tanlang (✅ — hozirgi):")
    b = InlineKeyboardBuilder()
    for n in (3, 5, 7, 10):
        b.button(text=f"🥉 mock {n}" + (" ✅" if n == s["mock"] else ""), callback_data=f"ta:sm:{n}")
    for n in (2, 3, 4, 5):
        b.button(text=f"🥉 AI {n}" + (" ✅" if n == s["ai"] else ""), callback_data=f"ta:sa:{n}")
    for n in (3, 5, 8, 10):
        b.button(text=f"🥈 AI {n}" + (" ✅" if n == p["ai"] else ""), callback_data=f"ta:pa:{n}")
    for tier in ORDER:
        b.button(text=f"✏️ {NAMES[tier]} narxlari", callback_data=f"ta:pr:{tier}")
    b.button(text="🔄 Yangilash", callback_data="ta:v")
    b.adjust(4, 4, 4, 3, 1)
    return t, b.as_markup()


def parse_plans(text):
    plans = []
    for l in text.strip().splitlines():
        t, d, pr = [x.strip() for x in l.split("|")]
        plans.append({"title": t, "days": int(d), "price": int(re.sub(r"\D", "", pr))})
    assert plans and all(p["days"] > 0 and p["price"] > 0 and p["title"] for p in plans)
    return plans


def setup(router, g):
    G.update(g)
    IsAdmin, MENU, safe_edit = g["IsAdmin"], g["MENU"], g["safe_edit"]

    # ═══ Foydalanuvchi: tarif tanlash va to'lov ═══
    @router.callback_query(F.data.startswith("tr:"))
    async def tr_cb(c: CallbackQuery, state: FSMContext, u):
        uid = c.from_user.id
        parts = c.data.split(":")
        act = parts[1] if len(parts) > 1 else ""
        if act in ("m", "b"):
            await c.answer()
            t, k = await menu_view(u)
            if act == "b":
                return await safe_edit(c.message, t, k)
            return await c.message.answer(t, reply_markup=k)
        tier = parts[2] if len(parts) > 2 else ""
        if tier not in ORDER:
            return await c.answer()
        cur = tier_of(u)
        if RANK[cur] > RANK[tier]:
            return await c.answer(f"Sizda hozir {NAMES[cur]} faol ({g['fmt'](u['premium_until'])} gacha). "
                                  f"{NAMES[tier]} ni muddat tugagach olasiz.", show_alert=True)
        if act == "t":
            await c.answer()
            t, k = await tier_view(u, tier)
            return await safe_edit(c.message, t, k)
        if act != "p":
            return await c.answer()
        plans = await tier_plans(tier)
        try:
            i = int(parts[3])
        except (IndexError, ValueError):
            return await c.answer()
        if not 0 <= i < len(plans):
            return await c.answer()
        await c.answer()
        base = plans[i]
        p = {"title": f"{NAMES[tier]} · {base['title']}", "days": int(base["days"]), "price": int(base["price"])}
        p = await extras3.apply_promo(uid, p)
        if g["PAYMENT_TOKEN"]:   # Click/Payme orqali
            return await c.message.answer_invoice(
                title=f"{NAMES[tier]} — {base['title']}"[:32], description="Tarif obunasi",
                payload=f"{uid}:{p['days']}:{tier}", provider_token=g["PAYMENT_TOKEN"], currency="UZS",
                prices=[g["LabeledPrice"](label=p["title"][:30], amount=int(p["price"]) * 100)])
        info = await g["get_setting"]("pay_info", "")
        if not info:
            return await c.message.answer("To'lov rekvizitlari hali kiritilmagan. Admin bilan bog'laning.")
        oid = await Q("INSERT INTO orders(tg_id,title,days,price,ts,tier) VALUES(?,?,?,?,?,?)",
                      (uid, p["title"], p["days"], int(p["price"]), int(time.time()), tier), write=True)
        await state.set_state(g["Pay"].receipt)
        await state.update_data(order=oid)
        await c.message.answer(f"💎 {p['title']}\n💰 To'lov summasi: {g['som'](p['price'])}\n\n{info}\n\n"
                               "To'lovni qilgach, chek rasmini (skrinshot) shu yerga yuboring. "
                               "Admin tekshirib, tarifni yoqadi.")

    # ═══ Admin ═══
    @router.message(F.text == BTN_ADMIN, IsAdmin())
    async def ta_menu(m: Message, state: FSMContext):
        await state.clear()
        t, k = await admin_view()
        await m.answer(t, reply_markup=k)

    @router.callback_query(F.data.startswith("ta:"), IsAdmin())
    async def ta_cb(c: CallbackQuery, state: FSMContext):
        parts = c.data.split(":")
        act = parts[1] if len(parts) > 1 else ""
        if act == "v":
            await state.clear()
            await c.answer("Yangilandi")
        elif act in ("sm", "sa", "pa") and len(parts) > 2 and parts[2].isdigit():
            tier, key = {"sm": ("start", "mock"), "sa": ("start", "ai"), "pa": ("pro", "ai")}[act]
            n = int(parts[2])
            if not 1 <= n <= 500:
                return await c.answer()
            await set_cfg(tier, key, n)
            await c.answer("✅ Saqlandi")
        elif act == "pr" and len(parts) > 2 and parts[2] in ORDER:
            tier = parts[2]
            await c.answer()
            await state.set_state(TA.prices)
            await state.update_data(tier=tier)
            cur = "\n".join(f"{p['title']}|{p['days']}|{p['price']}" for p in await tier_plans(tier))
            return await c.message.answer(
                f"{NAMES[tier]} narxlari (nomi|kun|narx so'mda):\n{cur}\n\n"
                "Yangi ro'yxatni shu formatda, har qatorga bittadan yozing (muddat qo'shish yoki olib tashlash mumkin).")
        else:
            return await c.answer()
        t, k = await admin_view()
        await safe_edit(c.message, t, k)

    @router.message(TA.prices, F.text, ~F.text.in_(MENU), IsAdmin())
    async def ta_prices(m: Message, state: FSMContext):
        tier = (await state.get_data()).get("tier")
        if tier not in ORDER:
            await state.clear()
            return await m.answer("Jarayon eskirgan. «💎 Tariflar» dan qaytadan boshlang.")
        try:
            plans = parse_plans(m.text)
        except Exception:
            return await m.answer("Format noto'g'ri. Masalan:\n1 oy|30|69000\n3 oy|90|189000")
        saved = await g["get_setting"]("tier_prices", {})
        if not isinstance(saved, dict):
            saved = {}
        saved[tier] = plans
        await g["set_setting"]("tier_prices", saved)
        await state.clear()
        t, k = await admin_view()
        await m.answer(f"✅ {NAMES[tier]} narxlari saqlandi.\n\n" + t, reply_markup=k)

    @router.message(Command("tier"), IsAdmin())
    async def cmd_tier(m: Message, command: CommandObject):
        a = (command.args or "").split()
        if len(a) != 2 or not a[0].isdigit() or a[1].lower() not in ORDER:
            return await m.answer("Format: /tier ID start|pro|elita\nMasalan: /tier 123456789 elita\n"
                                  "(foydalanuvchida Premium muddati faol bo'lishi kerak — muddatni «👥 Foydalanuvchilar» dan bering)")
        uid, tier = int(a[0]), a[1].lower()
        u = await Q("SELECT * FROM users WHERE tg_id=?", (uid,), one=True)
        if not u:
            return await m.answer("Foydalanuvchi topilmadi.")
        if not active(u):
            return await m.answer("Bu foydalanuvchida faol Premium yo'q. Avval «👥 Foydalanuvchilar» dan muddat bering.")
        await apply_tier(uid, tier, 0)
        await m.answer(f"✅ {u['first_name']} {u['last_name']}: {NAMES[tier]} ({g['fmt'](u['premium_until'])} gacha).")
