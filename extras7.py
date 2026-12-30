"""🎯 Kirish testi.

Yangi foydalanuvchi /start bosganda ro'yxatdan o'tishdan OLDIN, admin yaratgan savollar bazasidan
tasodifiy N ta (default 5) savolni yechadi. Test tugagach ism → familiya → telefon bosqichiga o'tadi.
Referal (ref_) kodi test davomida ham saqlanadi va ro'yxatdan o'tish tugagach hisoblanadi (bot_buttons.reg_phone).
Savollar va variantlar tartibi har bir foydalanuvchi uchun har xil (extras5.shuf).
Holat DB da (intro_sess), shuning uchun bot qayta ishga tushsa ham test davom etadi (FSM ga bog'liq emas).
Callback prefikslari: foydalanuvchi — «iq:», admin — «ik:».
"""
import json, random, time

import pgshim as aiosqlite
from aiogram import F
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, ReplyKeyboardRemove
from aiogram.utils.keyboard import InlineKeyboardBuilder
import extras5

G = {}

BTN_ADMIN = "🎯 Kirish testi"   # admin menyusi
DEFAULT_N = 5                   # har bir yangi foydalanuvchiga nechta savol tushadi
MAX_N = 20
RECOMMENDED_POOL = 10           # bazada tavsiya etilgan savollar soni

SCHEMA = """
CREATE TABLE IF NOT EXISTS intro_q(
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, a TEXT, b TEXT, c TEXT, d TEXT,
  correct INTEGER, explanation TEXT DEFAULT '', created INTEGER);
CREATE TABLE IF NOT EXISTS intro_sess(
  tg_id INTEGER PRIMARY KEY, ref INTEGER, qids TEXT, answers TEXT DEFAULT '{}',
  status TEXT DEFAULT 'run', score INTEGER DEFAULT 0, total INTEGER DEFAULT 0, started INTEGER, finished INTEGER);
"""
# intro_sess.status: run (test ketmoqda) → done (tugagan, ro'yxatdan o'tish bosqichi)
# intro_sess.answers: {"<savol indeksi>": <ekrandagi variant 0-3>}


class I7(StatesGroup):
    add = State()
    num = State()


def Q(*a, **k):
    return G["q"](*a, **k)


async def init():
    async with aiosqlite.connect(G["DB"]) as db:
        await db.executescript(SCHEMA)
        await db.commit()


async def is_on():
    return bool(await G["get_setting"]("intro_on", True))


async def get_n():
    try:
        n = int(await G["get_setting"]("intro_n", DEFAULT_N))
    except Exception:
        n = DEFAULT_N
    return max(1, min(n, MAX_N))


async def pool_ids():
    return [r["id"] for r in await Q("SELECT id FROM intro_q ORDER BY id")]


# ——— Savol ko'rinishi ———
async def load_q(uid, qid):
    """Savolni shu foydalanuvchi uchun aralashtirilgan variantlar bilan qaytaradi."""
    x = await Q("SELECT * FROM intro_q WHERE id=?", (qid,), one=True)
    if not x:
        return None
    y, _ = extras5.shuf(x, f"i{uid}:{qid}")
    return y


def qtext(x, qi, total):
    return (f"🎯 Kirish testi · {qi + 1}/{total}\n\n{x['text']}\n\n"
            f"A) {x['a']}\nB) {x['b']}\nC) {x['c']}\nD) {x['d']}")


def q_kb(qi):
    b = InlineKeyboardBuilder()
    for k, L in enumerate("ABCD"):
        b.button(text=L, callback_data=f"iq:a:{qi}:{k}")
    b.adjust(4)
    return b.as_markup()


async def next_view(uid, s, qi):
    """qi dan boshlab birinchi mavjud (o'chirilmagan) savolni topadi: (matn, klaviatura, indeks) yoki None."""
    qids = json.loads(s["qids"])
    while qi < len(qids):
        x = await load_q(uid, qids[qi])
        if x:
            return qtext(x, qi, len(qids)), q_kb(qi), qi
        qi += 1
    return None


def first_unanswered(ans):
    i = 0
    while str(i) in ans:
        i += 1
    return i


# ——— Test tugashi → ro'yxatdan o'tishga o'tish ———
async def finish(target, uid, state, s):
    if not await G["qrc"]("UPDATE intro_sess SET status='done', finished=? WHERE tg_id=? AND status='run'",
                          (int(time.time()), uid)):
        return   # boshqa joyda allaqachon yakunlangan
    qids = json.loads(s["qids"])
    ans = json.loads(s["answers"] or "{}")
    score = total = 0
    for i, qid in enumerate(qids):
        if str(i) not in ans:
            continue
        x = await load_q(uid, qid)
        if not x:
            continue
        total += 1
        score += int(x["correct"] == ans[str(i)])
    await Q("UPDATE intro_sess SET score=?, total=? WHERE tg_id=?", (score, total, uid), write=True)
    if total:
        pct = round(score / total * 100)
        mood = ("🔥 Ajoyib natija!" if pct >= 80 else
                "👍 Yaxshi, lekin yana mashq qilish kerak." if pct >= 50 else
                "📚 Tayyorgarlik kerak. Bot sizga aynan shunda yordam beradi.")
        text = (f"🏁 Test yakunlandi!\n\n✅ To'g'ri javoblar: {score}/{total} ({pct}%)\n{mood}\n\n"
                "Endi ro'yxatdan o'tamiz — shundan keyin barcha mocklar, reyting va boshqa imkoniyatlar ochiladi.")
    else:
        text = "Endi ro'yxatdan o'tamiz."
    await target.answer(text)
    await state.set_state(G["Reg"].first)
    await state.update_data(ref=s["ref"])
    await target.answer("Ro'yxatdan o'tish uchun ismingizni yozing:", reply_markup=ReplyKeyboardRemove())


# ——— /start dan chaqiriladi (bot_buttons.start) ———
async def begin(m, state, ref):
    """(test_ko'rsatildimi, ref) qaytaradi. True bo'lsa, /start oqimi shu yerda tugaydi."""
    uid = m.from_user.id
    if ref == uid:
        ref = None
    s = await Q("SELECT * FROM intro_sess WHERE tg_id=?", (uid,), one=True)
    fresh = False
    if not s:
        if not await is_on():
            return False, ref
        ids = await pool_ids()
        if not ids:
            return False, ref
        picked = random.sample(ids, min(await get_n(), len(ids)))
        await Q("INSERT OR IGNORE INTO intro_sess(tg_id,ref,qids,answers,started) VALUES(?,?,?,?,?)",
                (uid, ref, json.dumps(picked), "{}", int(time.time())), write=True)
        s = await Q("SELECT * FROM intro_sess WHERE tg_id=?", (uid,), one=True)
        fresh = True
    elif ref and ref != s["ref"]:
        await Q("UPDATE intro_sess SET ref=? WHERE tg_id=?", (ref, uid), write=True)
        s["ref"] = ref
    ref = ref or s["ref"]
    if s["status"] != "run":
        return False, ref   # test allaqachon yechilgan: to'g'ridan-to'g'ri ro'yxatdan o'tish
    n = len(json.loads(s["qids"]))
    await m.answer(
        ("Assalomu alaykum! Huquqshunoslikka tayyorlov botiga xush kelibsiz. 👋\n\n"
         f"Avval {n} ta savollik qisqa test yechib, bilimingizni sinab ko'ring. "
         "Test tugagach ro'yxatdan o'tasiz.") if fresh else "Testni davom ettiramiz 👇",
        reply_markup=ReplyKeyboardRemove())
    v = await next_view(uid, s, first_unanswered(json.loads(s["answers"] or "{}")))
    if v is None:   # barcha savollar javob berilgan yoki o'chirilgan
        await finish(m, uid, state, s)
        return True, ref
    await m.answer(v[0], reply_markup=v[1])
    return True, ref


# ——— Foydalanuvchi: javob va «keyingi» tugmalari ———
async def on_cb(c: CallbackQuery, state):
    uid = c.from_user.id
    s = await Q("SELECT * FROM intro_sess WHERE tg_id=?", (uid,), one=True)
    if not s or s["status"] != "run":
        return await c.answer("Test yakunlangan yoki topilmadi. /start ni bosing.", show_alert=True)
    qids = json.loads(s["qids"])
    ans = json.loads(s["answers"] or "{}")
    try:
        parts = c.data.split(":")
        act = parts[1]
        qi = int(parts[2])
        k = int(parts[3]) if act == "a" else None
    except (IndexError, ValueError):
        return await c.answer()
    if not 0 <= qi <= len(qids):
        return await c.answer()

    if act == "a":
        if qi >= len(qids) or not 0 <= k <= 3:
            return await c.answer()
        if str(qi) in ans:
            return await c.answer("Bu savolga javob berilgan")
        x = await load_q(uid, qids[qi])
        if not x:
            return await c.answer("Savol topilmadi", show_alert=True)
        ans[str(qi)] = k
        # ikki marta bosilsa, ikkinchisi e'tiborga olinmaydi (answers o'zgarmaguncha yangilanadi)
        if not await G["qrc"]("UPDATE intro_sess SET answers=? WHERE tg_id=? AND status='run' AND answers=?",
                              (json.dumps(ans), uid, s["answers"])):
            return await c.answer()
        head = "✅ To'g'ri!" if x["correct"] == k else f"❌ Noto'g'ri. Siz: {'ABCD'[k]}"
        t = f"{head}\n\n{x['text']}\n\nTo'g'ri javob: {'ABCD'[x['correct']]}) {x['abcd'[x['correct']]]}"
        if x.get("explanation"):
            t += f"\n💡 {x['explanation']}"
        b = InlineKeyboardBuilder()
        b.button(text="🏁 Natijani ko'rish" if qi + 1 >= len(qids) else "➡️ Keyingi savol",
                 callback_data=f"iq:n:{qi + 1}")
        await c.answer()
        return await G["safe_edit"](c.message, t, b.as_markup())

    if act == "n":
        if qi > 0 and str(qi - 1) not in ans:
            return await c.answer()   # oldingi savolga javob berilmagan
        await c.answer()
        v = await next_view(uid, s, qi)
        if v is None:
            return await finish(c.message, uid, state, s)
        return await G["safe_edit"](c.message, v[0], v[1])
    await c.answer()


# ——— Admin ———
async def admin_view():
    pool = (await Q("SELECT COUNT(*) AS c FROM intro_q", one=True))["c"]
    n, on = await get_n(), await is_on()
    st = await Q("SELECT COUNT(*) AS s, COALESCE(SUM(status='done'),0) AS d, "
                 "AVG(CASE WHEN status='done' AND total>0 THEN score*100.0/total END) AS avg FROM intro_sess", one=True)
    reg = (await Q("SELECT COUNT(*) AS c FROM intro_sess s JOIN users u ON u.tg_id=s.tg_id "
                   "WHERE s.status='done'", one=True))["c"]
    holat = "🟢 yoqilgan" if on else "🔴 o'chirilgan"
    t = (f"🎯 Kirish testi\n\nHolat: {holat}\n"
         f"📚 Savollar bazasi: {pool} ta\n"
         f"🎲 Har bir yangi foydalanuvchiga: {min(n, pool)} ta tasodifiy savol (sozlama: {n})\n\n"
         f"👥 Testni boshlagan: {st['s']}\n🏁 Tugatgan: {st['d']}\n✅ Tugatib, ro'yxatdan o'tgan: {reg}")
    if st["avg"] is not None:
        t += f"\n📊 O'rtacha natija: {round(st['avg'])}%"
    if on and pool == 0:
        t += "\n\n⚠️ Bazada savol yo'q — yangi foydalanuvchilar testsiz, to'g'ridan-to'g'ri ro'yxatdan o'tadi."
    elif pool < max(n, RECOMMENDED_POOL):
        t += (f"\n\n⚠️ Savollar kam: tavsiya — kamida {max(n, RECOMMENDED_POOL)} ta, "
              "shunda har kimga turli savollar tushadi.")
    b = InlineKeyboardBuilder()
    b.button(text="➕ Savol qo'shish", callback_data="ik:a")
    b.button(text="🗑 Savollar ro'yxati", callback_data="ik:l")
    b.button(text="🔢 Savollar soni", callback_data="ik:n")
    b.button(text="🔴 O'chirish" if on else "🟢 Yoqish", callback_data="ik:t")
    b.adjust(2, 2)
    return t, b.as_markup()


async def admin_menu(m: Message, state):
    await state.clear()
    t, k = await admin_view()
    await m.answer(t, reply_markup=k)


async def admin_cb(c: CallbackQuery, state):
    parts = c.data.split(":")
    act = parts[1] if len(parts) > 1 else ""
    await c.answer()
    if act == "v":
        await state.clear()
        t, k = await admin_view()
        return await G["safe_edit"](c.message, t, k)
    if act == "t":
        await G["set_setting"]("intro_on", not await is_on())
        t, k = await admin_view()
        return await G["safe_edit"](c.message, t, k)
    if act == "a":
        await state.set_state(I7.add)
        return await c.message.answer(
            "🎯 Kirish testi savollarini shu formatda yuboring:\n\n"
            "Savol matni\nA) birinchi variant\nB) ikkinchi variant\nC) uchinchi variant\nD) to'rtinchi variant\n"
            "To'g'ri: B\nIzoh: (ixtiyoriy)\n\n"
            "Bir nechta savolni alohida qatordagi --- bilan ajrating. 10 tagacha savol yetarli.")
    if act == "n":
        await state.set_state(I7.num)
        return await c.message.answer(f"Har bir yangi foydalanuvchiga nechta savol tushsin? (1–{MAX_N})\n"
                                      f"Hozir: {await get_n()}")
    if act == "l":
        rows = await Q("SELECT * FROM intro_q ORDER BY id")
        if not rows:
            return await c.message.answer("Savollar yo'q. «➕ Savol qo'shish» ni bosing.")
        await c.message.answer(f"Savollar bazasi ({len(rows)} ta):")
        for x in rows:
            b = InlineKeyboardBuilder()
            b.button(text="🗑 O'chirish", callback_data=f"ik:d:{x['id']}")
            await c.message.answer(f"#{x['id']} {x['text']}\nTo'g'ri: {'ABCD'[x['correct']]}) {x['abcd'[x['correct']]]}",
                                   reply_markup=b.as_markup())
        return
    if act == "d" and len(parts) > 2 and parts[2].isdigit():
        await G["qrc"]("DELETE FROM intro_q WHERE id=?", (int(parts[2]),))
        return await G["safe_edit"](c.message, "🗑 Savol o'chirildi.")


async def admin_add(m: Message, state):
    good, bad = G["parse_questions"](m.text)
    now = int(time.time())
    for g in good:   # g = (matn, a, b, c, d, to'g'ri, izoh, premium, mavzu)
        await Q("INSERT INTO intro_q(text,a,b,c,d,correct,explanation,created) VALUES(?,?,?,?,?,?,?,?)",
                tuple(g[:7]) + (now,), write=True)
    total = (await Q("SELECT COUNT(*) AS c FROM intro_q", one=True))["c"]
    t = f"✅ {len(good)} ta savol qo'shildi. Bazada jami: {total} ta."
    if bad:
        t += f"\n⚠️ {bad} ta blok o'qilmadi (4 ta variant va «To'g'ri: B» qatori bo'lishi shart)."
    b = InlineKeyboardBuilder()
    b.button(text="📋 Kirish testi paneli", callback_data="ik:v")
    await m.answer(t + "\nYana savol yuborishingiz mumkin.", reply_markup=b.as_markup())


async def admin_num(m: Message, state):
    digits = "".join(ch for ch in m.text if ch.isdigit())
    if not digits or not 1 <= int(digits) <= MAX_N:
        return await m.answer(f"1 dan {MAX_N} gacha raqam yozing, masalan: 5")
    await G["set_setting"]("intro_n", int(digits))
    await state.clear()
    t, k = await admin_view()
    await m.answer(f"✅ Endi har bir yangi foydalanuvchiga {int(digits)} ta savol tushadi.\n\n" + t, reply_markup=k)


def setup(router, g):
    G.update(g)
    IsAdmin, MENU = g["IsAdmin"], g["MENU"]

    router.callback_query(F.data.startswith("iq:"))(on_cb)
    router.message(F.text == BTN_ADMIN, IsAdmin())(admin_menu)
    router.callback_query(F.data.startswith("ik:"), IsAdmin())(admin_cb)
    router.message(I7.add, F.text, ~F.text.in_(MENU), IsAdmin())(admin_add)
    router.message(I7.num, F.text, ~F.text.in_(MENU), IsAdmin())(admin_num)
