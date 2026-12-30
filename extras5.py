import json, logging, random, re

import pgshim as aiosqlite
from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

G = {}
SHUF_FROM = 0
BAD = re.compile(r"(?i:barcha|hammasi|hech biri|ikkalasi|yuqoridagi|aytilganlar)|\b[A-D]\s*(?:va|,)\s*[A-D]\b")


class Im(StatesGroup):
    photo = State()


def Q(*a, **k):
    return G["q"](*a, **k)


def shuf(x, seed, att_id=None):
    """Variantlarni aralashtiradi. (yangi_savol, tartib) qaytaradi: yangi[i] = eski[tartib[i]]."""
    ident = [0, 1, 2, 3]
    try:
        if att_id is not None and att_id < SHUF_FROM:
            return x, ident
        if x.get("correct") not in (0, 1, 2, 3):
            return x, ident
        if any(BAD.search(str(x[k])) for k in "abcd"):
            return x, ident
        pm = ident[:]
        random.Random(seed).shuffle(pm)
        y = dict(x)
        for i, k in enumerate("abcd"):
            y[k] = x["abcd"[pm[i]]]
        y["correct"] = pm.index(x["correct"])
        return y, pm
    except Exception:
        logging.exception("shuf")
        return x, ident


async def nres(uid, qid):
    r = await Q("SELECT COUNT(*) AS c FROM results WHERE tg_id=? AND qid=?", (uid, qid), one=True)
    return r["c"]


async def orig_index(att, qi, ch):
    """Ekrandagi tugma raqamini (0-3) savolning asl variant raqamiga o'giradi."""
    try:
        qid = json.loads(att["qids"])[qi]
        x = await Q("SELECT * FROM questions WHERE id=?", (qid,), one=True)
        if not x:
            return ch
        _, pm = shuf(x, f"a{att['id']}:{qid}", att["id"])
        return pm[ch]
    except Exception:
        logging.exception("orig_index")
        return ch


async def init():
    global SHUF_FROM
    async with aiosqlite.connect(G["DB"]) as db:
        cur = await db.execute("PRAGMA table_info(questions)")
        cols = [r[1] for r in await cur.fetchall()]
        if "photo" not in cols:
            await db.execute("ALTER TABLE questions ADD COLUMN photo TEXT")
        await db.commit()
    v = await G["get_setting"]("shuffle_from", None)
    if v is None:
        r = await Q("SELECT COALESCE(MAX(id),0) AS m FROM attempts", one=True)
        v = r["m"] + 1
        await G["set_setting"]("shuffle_from", v)
    SHUF_FROM = int(v)


def setup(router, g):
    G.update(g)
    IsAdmin, MENU, A = g["IsAdmin"], g["MENU"], g["A"]

    @router.callback_query(F.data.startswith("qi:"))
    async def show_img(c: CallbackQuery):
        x = await Q("SELECT id, photo FROM questions WHERE id=?", (int(c.data[3:]),), one=True)
        await c.answer()
        if not x or not x["photo"]:
            return await c.message.answer("Rasm topilmadi.")
        try:
            await c.message.answer_photo(x["photo"], caption=f"🖼 Savol #{x['id']} rasmi")
        except Exception:
            await c.message.answer("Rasmni yuborib bo'lmadi.")

    # Admin: rasmli savol qo'shish (rasm + izohda savol formati)
    @router.message(A.add_q, F.photo, IsAdmin())
    async def a_addq_photo(m: Message, state: FSMContext):
        mid = (await state.get_data()).get("mock_id")
        mk = await Q("SELECT * FROM mocks WHERE id=?", (mid,), one=True)
        if not mk:
            await state.clear()
            return await m.answer("Mock topilmadi.")
        good, bad = g["parse_questions"](m.caption or "")
        if len(good) != 1:
            return await m.answer("Rasm bilan faqat 1 ta savol yuboriladi. Savolni rasmning izohiga (caption) "
                                  "odatdagi formatda yozing:\n\nSavol matni\nA) ...\nB) ...\nC) ...\nD) ...\nTo'g'ri: B")
        qid = await Q("INSERT INTO questions(subject,mock_id,text,a,b,c,d,correct,explanation,premium,topic,photo) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (mk["subject"], mid) + good[0] + (m.photo[-1].file_id,), write=True)
        n = (await Q("SELECT COUNT(*) AS c FROM questions WHERE mock_id=?", (mid,), one=True))["c"]
        b = InlineKeyboardBuilder()
        b.button(text="⏱ Tayyor — vaqtni belgilash", callback_data=f"amt:{mid}")
        b.button(text="📋 Mock paneli", callback_data=f"ame:{mid}")
        b.adjust(1)
        await m.answer(f"✅ Rasmli savol qo'shildi (#{qid}). Mockda jami: {n} ta.\nYana savol yuborishingiz mumkin.",
                       reply_markup=b.as_markup())

    # Admin: mavjud savolga rasm biriktirish
    @router.message(Command("qimg"), IsAdmin())
    async def a_qimg(m: Message, command: CommandObject, state: FSMContext):
        a = (command.args or "").split()
        if not a or not a[0].isdigit():
            return await m.answer("Format: /qimg SAVOL_ID\nRasmni olib tashlash: /qimg SAVOL_ID off\n"
                                  "Savol ID sini mock panelidagi «🗑 Savollar» ro'yxatidan oling (#123).")
        qid = int(a[0])
        if not await Q("SELECT 1 FROM questions WHERE id=?", (qid,), one=True):
            return await m.answer("Bunday savol yo'q.")
        if len(a) > 1 and a[1].lower() == "off":
            await Q("UPDATE questions SET photo=NULL WHERE id=?", (qid,), write=True)
            return await m.answer("🗑 Rasm olib tashlandi.")
        await state.set_state(Im.photo)
        await state.update_data(qid=qid)
        await m.answer(f"#{qid} savol uchun rasmni yuboring (rasm sifatida).")

    @router.message(Im.photo, F.photo, IsAdmin())
    async def a_qimg_set(m: Message, state: FSMContext):
        qid = (await state.get_data()).get("qid")
        await state.clear()
        await Q("UPDATE questions SET photo=? WHERE id=?", (m.photo[-1].file_id, qid), write=True)
        await m.answer(f"✅ #{qid} savolga rasm biriktirildi.")

    @router.message(Im.photo, ~F.text.in_(MENU), IsAdmin())
    async def a_qimg_bad(m: Message):
        await m.answer("Rasm yuboring (📎 → Rasm). Bekor qilish uchun menyudan boshqa bo'limni tanlang.")
