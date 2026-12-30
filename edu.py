"""
Ta'lim bo'limi: mavzular, materiallar va testlar — faqat tugmalar orqali.
Foydalanuvchi: 📚 Mavzular -> mavzu -> 📖 Material / 📝 Test
Admin:        ✏️ Mavzu qo'shish, ❓ Savol qo'shish (tugmalar orqali)
Ma'lumotlar: Neon PostgreSQL (pgshim orqali), jadvallar: edu_topics, edu_questions, edu_results.
"""
import json
import re

from aiogram import F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import pgshim as _db

G = {}

EDU_SCHEMA = """
CREATE TABLE IF NOT EXISTS edu_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    material TEXT NOT NULL DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS edu_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id INTEGER NOT NULL,
    question TEXT NOT NULL,
    options TEXT NOT NULL,
    answer TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS edu_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id BIGINT NOT NULL,
    topic_id INTEGER NOT NULL,
    score INTEGER NOT NULL,
    total INTEGER NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
"""

EDU_BTN = "📚 Mavzular"
EDU_ADM_TOPIC = "✏️ Mavzu qo'shish"
EDU_ADM_Q = "❓ Savol qo'shish"
EDU_MENU = {EDU_BTN, EDU_ADM_TOPIC, EDU_ADM_Q}


class EduSt(StatesGroup):
    topic = State()
    question = State()
    test = State()


async def _q(sql, args=(), one=False, write=False):
    async with _db.connect("") as db:
        cur = await db.execute(sql, args)
        if write:
            await db.commit()
            return None
        return await (cur.fetchone() if one else cur.fetchall())


async def init():
    async with _db.connect("") as db:
        await db.executescript(EDU_SCHEMA)


def parse_block(block):
    """Savol blogi: 1-qator savol, 'A) ...' variantlar, 'Javob: A' to'g'ri javob."""
    lines = [ln.strip() for ln in block.strip().splitlines() if ln.strip()]
    if len(lines) < 4:
        return None, "kamida savol, 2 ta variant va 'Javob:' bo'lishi kerak"
    question = lines[0]
    options, answer = [], None
    for ln in lines[1:]:
        m = re.match(r"^([A-Da-d])[\)\.]\s*(.+)$", ln)
        if m:
            options.append((m.group(1).upper(), m.group(2).strip()))
            continue
        m = re.match(r"^(?:Javob|To'g'ri|togri)\s*:\s*([A-Da-d])", ln, re.I)
        if m:
            answer = m.group(1).upper()
    if len(options) < 2:
        return None, "kamida 2 ta variant (A) B) ...) kerak"
    if not answer or answer not in [o[0] for o in options]:
        return None, "'Javob: A' (variant harfi) kerak"
    return {"question": question, "options": options, "answer": answer}, None


async def topics_kb(prefix, extra=None):
    rows = await _q("SELECT id, name FROM edu_topics ORDER BY id")
    b = InlineKeyboardBuilder()
    for r in rows:
        b.button(text=r["name"], callback_data=f"{prefix}:{r['id']}")
    b.adjust(1)
    return b.as_markup(), len(rows)


def topic_menu_kb(tid, is_admin):
    b = InlineKeyboardBuilder()
    b.button(text="📖 Material", callback_data=f"ed:m:{tid}")
    b.button(text="📝 Test yechish", callback_data=f"ed:s:{tid}")
    if is_admin:
        b.button(text="❓ Savol qo'shish", callback_data=f"ed:aq:{tid}")
    b.button(text="⬅️ Mavzular", callback_data="ed:list")
    b.adjust(2, 1, 1)
    return b.as_markup()


def setup(router, g):
    G.update(g)
    IsAdmin = g["IsAdmin"]
    MENU = g["MENU"]
    MENU.update(EDU_MENU)

    @router.message(F.text == EDU_BTN)
    async def edu_list(m: Message, state: FSMContext):
        await state.clear()
        kbd, n = await topics_kb("ed:t")
        if not n:
            return await m.answer("Hozircha mavzular yo'q.")
        await m.answer("Mavzuni tanlang 👇", reply_markup=kbd)

    @router.callback_query(F.data == "ed:list")
    async def edu_list_cb(c: CallbackQuery):
        kbd, n = await topics_kb("ed:t")
        await c.message.answer("Mavzuni tanlang 👇", reply_markup=kbd)
        await c.answer()

    @router.callback_query(F.data.startswith("ed:t:"))
    async def edu_topic(c: CallbackQuery):
        tid = int(c.data.split(":")[2])
        t = await _q("SELECT name FROM edu_topics WHERE id=?", (tid,), one=True)
        if not t:
            return await c.answer("Topilmadi", show_alert=True)
        is_adm = await IsAdmin()(c)
        await c.message.answer(f"📚 {t['name']}", reply_markup=topic_menu_kb(tid, is_adm))
        await c.answer()

    @router.callback_query(F.data.startswith("ed:m:"))
    async def edu_material(c: CallbackQuery):
        tid = int(c.data.split(":")[2])
        t = await _q("SELECT name, material FROM edu_topics WHERE id=?", (tid,), one=True)
        text = (t["material"] or "Material hali kiritilmagan.") if t else "Topilmadi"
        for i in range(0, len(text), 3800):
            await c.message.answer(text[i:i + 3800])
        await c.answer()

    # ---- Test ----
    async def send_question(c_or_m, state, send):
        data = await state.get_data()
        idx, qids, score = data["idx"], data["qids"], data["score"]
        if idx >= len(qids):
            total = len(qids)
            await _q("INSERT INTO edu_results(tg_id, topic_id, score, total) VALUES (?,?,?,?)",
                     (data["uid"], data["tid"], score, total), write=True)
            await state.clear()
            return await send(f"🏁 Natija: {score}/{total}", None)
        q = await _q("SELECT id, question, options FROM edu_questions WHERE id=?", (qids[idx],), one=True)
        opts = json.loads(q["options"])
        b = InlineKeyboardBuilder()
        for letter, text in opts:
            b.button(text=f"{letter}) {text}"[:60], callback_data=f"ed:a:{q['id']}:{letter}")
        b.adjust(1)
        await send(f"❓ {idx + 1}/{len(qids)}\n{q['question']}", b.as_markup())

    @router.callback_query(F.data.startswith("ed:s:"))
    async def edu_start(c: CallbackQuery, state: FSMContext):
        tid = int(c.data.split(":")[2])
        rows = await _q("SELECT id FROM edu_questions WHERE topic_id=? ORDER BY id", (tid,))
        if not rows:
            return await c.answer("Bu mavzuda savollar yo'q", show_alert=True)
        await state.set_state(EduSt.test)
        await state.update_data(tid=tid, qids=[r["id"] for r in rows], idx=0, score=0, uid=c.from_user.id)
        await c.answer()
        await send_question(c, state, lambda t, kb: c.message.answer(t, reply_markup=kb))

    @router.callback_query(F.data.startswith("ed:a:"))
    async def edu_answer(c: CallbackQuery, state: FSMContext):
        _, _, qid, letter = c.data.split(":")
        data = await state.get_data()
        if not data or "qids" not in data:
            return await c.answer("Test faol emas", show_alert=True)
        q = await _q("SELECT answer FROM edu_questions WHERE id=?", (int(qid),), one=True)
        ok = q and q["answer"] == letter
        await state.update_data(idx=data["idx"] + 1, score=data["score"] + (1 if ok else 0))
        await c.answer("✅ To'g'ri" if ok else f"❌ Noto'g'ri. To'g'ri javob: {q['answer']}", show_alert=True)
        await send_question(c, state, lambda t, kb: c.message.answer(t, reply_markup=kb))

    # ---- Admin: mavzu qo'shish ----
    @router.message(F.text == EDU_ADM_TOPIC, IsAdmin())
    async def adm_topic_start(m: Message, state: FSMContext):
        await state.set_state(EduSt.topic)
        await m.answer("Mavzu nomini yuboring. Matn bo'lsa, birinchi qatorga nom, keyingi qatorlarga material yozing.")

    @router.message(EduSt.topic, F.text, ~F.text.in_(MENU), IsAdmin())
    async def adm_topic_save(m: Message, state: FSMContext):
        lines = m.text.strip().split("\n", 1)
        name = lines[0].strip()[:200]
        material = lines[1].strip() if len(lines) > 1 else ""
        await _q("INSERT INTO edu_topics(name, material) VALUES (?,?) "
                 "ON CONFLICT (name) DO UPDATE SET material=EXCLUDED.material", (name, material), write=True)
        await state.clear()
        await m.answer(f"✅ «{name}» mavzusi saqlandi.")

    # ---- Admin: savol qo'shish ----
    @router.message(F.text == EDU_ADM_Q, IsAdmin())
    async def adm_q_start(m: Message, state: FSMContext):
        kbd, n = await topics_kb("ed:aq")
        if not n:
            return await m.answer("Avval mavzu qo'shing.")
        await m.answer("Savol qaysi mavzuga qo'shilsin?", reply_markup=kbd)

    @router.callback_query(F.data.startswith("ed:aq:"))
    async def adm_q_topic(c: CallbackQuery, state: FSMContext):
        tid = int(c.data.split(":")[2])
        await state.set_state(EduSt.question)
        await state.update_data(tid=tid)
        await c.message.answer(
            "Savollarni yuboring. Har bir savol alohida blok, bloklar bo'sh qator bilan ajratiladi:\n\n"
            "Savol matni\nA) variant\nB) variant\nJavob: A")
        await c.answer()

    @router.message(EduSt.question, F.text, ~F.text.in_(MENU), IsAdmin())
    async def adm_q_save(m: Message, state: FSMContext):
        data = await state.get_data()
        tid = data["tid"]
        ok, errs = 0, []
        for i, block in enumerate(re.split(r"\n\s*\n", m.text.strip()), 1):
            if not block.strip():
                continue
            parsed, err = parse_block(block)
            if err:
                errs.append(f"{i}-blok: {err}")
                continue
            await _q("INSERT INTO edu_questions(topic_id, question, options, answer) VALUES (?,?,?,?)",
                     (tid, parsed["question"], json.dumps(parsed["options"], ensure_ascii=False), parsed["answer"]),
                     write=True)
            ok += 1
        msg = f"✅ {ok} ta savol qo'shildi."
        if errs:
            msg += "\n⚠️ Xatolar:\n" + "\n".join(errs)
        await m.answer(msg)

