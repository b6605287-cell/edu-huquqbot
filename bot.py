import logging
import os
import random
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

import db

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("edu-bot")

ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
LETTERS = ["A", "B", "C", "D"]
TG_LIMIT = 4000  # Telegram xabar uzunligi chegarasi (4096) dan biroz kam


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def chunks(text: str, size: int = TG_LIMIT):
    while text:
        yield text[:size]
        text = text[size:]


# ---------- Talaba buyruqlari ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Assalomu alaykum! Bu bot orqali mavzularni o'rganib, test yechishingiz mumkin.\n\n"
        "/mavzular - mavzular ro'yxati\n"
        "/natija - mening natijalarim\n"
        "/cancel - joriy testni to'xtatish"
    )


async def topics_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    topics = db.list_topics()
    if not topics:
        await update.message.reply_text("Hozircha mavzular yo'q.")
        return
    kb = [[InlineKeyboardButton(t["name"], callback_data=f"t:{t['id']}")] for t in topics]
    await update.message.reply_text("Mavzuni tanlang:", reply_markup=InlineKeyboardMarkup(kb))


async def on_topic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    topic_id = int(q.data.split(":")[1])
    topic = db.get_topic(topic_id)
    if not topic:
        await q.edit_message_text("Mavzu topilmadi.")
        return
    n = db.count_questions(topic_id)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📖 Materialni o'qish", callback_data=f"m:{topic_id}")],
        [InlineKeyboardButton(f"📝 Testni boshlash ({n} ta savol)", callback_data=f"q:{topic_id}")],
    ])
    await q.edit_message_text(f"<b>{topic['name']}</b>", parse_mode=ParseMode.HTML, reply_markup=kb)


async def on_material(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    topic = db.get_topic(int(q.data.split(":")[1]))
    body = topic["material"] or "Bu mavzu uchun material hali kiritilmagan."
    for part in chunks(body):
        await q.message.reply_text(part)


async def on_quiz_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    topic_id = int(q.data.split(":")[1])
    rows = list(db.get_questions(topic_id))
    if not rows:
        await q.message.reply_text("Bu mavzuda savollar yo'q.")
        return
    random.shuffle(rows)
    context.user_data["quiz"] = {
        "topic_id": topic_id,
        "ids": [r["id"] for r in rows],
        "idx": 0,
        "score": 0,
    }
    await send_question(q.message, context)


async def send_question(message, context: ContextTypes.DEFAULT_TYPE):
    quiz = context.user_data["quiz"]
    qrow = db.get_questions(quiz["topic_id"])
    qmap = {r["id"]: r for r in qrow}
    row = qmap[quiz["ids"][quiz["idx"]]]
    total = len(quiz["ids"])
    text = (
        f"<b>{quiz['idx'] + 1}/{total}.</b> {row['text']}\n\n"
        f"A) {row['opt_a']}\nB) {row['opt_b']}\nC) {row['opt_c']}\nD) {row['opt_d']}"
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton(L, callback_data=f"a:{quiz['idx']}:{L}") for L in LETTERS
    ]])
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def on_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    quiz = context.user_data.get("quiz")
    _, idx_s, letter = q.data.split(":")
    if not quiz or int(idx_s) != quiz["idx"]:
        await q.answer("Bu savol allaqachon javoblangan.", show_alert=False)
        return
    await q.answer()

    qmap = {r["id"]: r for r in db.get_questions(quiz["topic_id"])}
    row = qmap[quiz["ids"][quiz["idx"]]]
    correct = letter == row["answer"]
    if correct:
        quiz["score"] += 1
    verdict = "✅ To'g'ri!" if correct else f"❌ Noto'g'ri. To'g'ri javob: {row['answer']}"
    explanation = f"\n💡 {row['explanation']}" if row["explanation"] else ""
    await q.edit_message_text(
        f"<b>{quiz['idx'] + 1}.</b> {row['text']}\nSizning javob: {letter}\n\n{verdict}{explanation}",
        parse_mode=ParseMode.HTML,
    )

    quiz["idx"] += 1
    if quiz["idx"] < len(quiz["ids"]):
        await send_question(q.message, context)
        return

    total = len(quiz["ids"])
    user = q.from_user
    db.save_result(user.id, user.full_name, quiz["topic_id"], quiz["score"], total)
    pct = round(quiz["score"] / total * 100)
    await q.message.reply_text(
        f"🏁 Test tugadi!\nNatija: <b>{quiz['score']}/{total}</b> ({pct}%)\n\n"
        "Natijalaringizni /natija buyrug'i bilan ko'rishingiz mumkin.",
        parse_mode=ParseMode.HTML,
    )
    context.user_data.pop("quiz", None)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.pop("quiz", None):
        await update.message.reply_text("Test to'xtatildi.")
    else:
        await update.message.reply_text("Hozir faol test yo'q.")


async def my_results(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.user_results(update.effective_user.id)
    if not rows:
        await update.message.reply_text("Hali test yechmagansiz.")
        return
    lines = [
        f"• {r['topic']}: {r['score']}/{r['total']} ({r['created_at']:%d.%m.%Y %H:%M})" for r in rows
    ]
    await update.message.reply_text("Oxirgi natijalaringiz:\n" + "\n".join(lines))


# ---------- Admin buyruqlari ----------


def split_command(text: str, command: str):
    """Buyruq va argumentni ajratadi. Argument buyruq bilan bir qatorda ham, keyingi qatorda ham bo'lishi mumkin."""
    lines = text.strip().split("\n")
    first = lines[0].replace(command, "", 1).strip()
    rest_lines = lines[1:]
    if not first and rest_lines:
        first = rest_lines.pop(0).strip()
    return first, "\n".join(rest_lines).strip()

async def add_topic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    name, material = split_command(update.message.text, "/addtopic")
    if not name:
        await update.message.reply_text(
            "Format:\n/addtopic Mavzu nomi\nMaterial matni (keyingi qatorlarda)"
        )
        return
    db.upsert_topic(name, material)
    await update.message.reply_text(f"✅ Mavzu saqlandi: {name}")


BLOCK_RE = re.compile(r"^([ABCD])\)\s*(.+)$")


def parse_questions(body: str):
    """Savollar bo'sh qator bilan ajratiladi. Har bir blok formati:
    Savol: ...
    A) ...
    B) ...
    C) ...
    D) ...
    Javob: A
    Izoh: ... (ixtiyoriy)
    """
    items, errors = [], []
    blocks = [b for b in re.split(r"\n\s*\n", body.strip()) if b.strip()]
    # Telegram apostrof belgilarini "’" ga almashtirishi mumkin, shuni oddiy "'" ga keltiramiz
    body = body.replace("\u2019", "'").replace("\u2018", "'").replace("\u02bc", "'")
    blocks = [b for b in re.split(r"\n\s*\n", body.strip()) if b.strip()]
    for n, block in enumerate(blocks, 1):
        item = {"text": None, "answer": None, "explanation": "", "A": None, "B": None, "C": None, "D": None}
        for line in block.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.lower().startswith("savol:"):
                item["text"] = line[6:].strip()
            elif line.lower().startswith(("javob:", "to'g'ri:", "togri:")):
                item["answer"] = line.split(":", 1)[1].strip().upper()
            elif line.lower().startswith("izoh:"):
                item["explanation"] = line[5:].strip()
            else:
                m = BLOCK_RE.match(line)
                if m:
                    item[m.group(1)] = m.group(2).strip()
                elif item["text"] is None:
                    # "Savol:" belgisiz birinchi qator ham savol matni hisoblanadi
                    item["text"] = line
        missing = [k for k in ("text", "answer", "A", "B", "C", "D") if not item[k]]
        if item["answer"] not in LETTERS:
            missing.append("to'g'ri Javob (A/B/C/D)")
        if missing:
            errors.append(f"{n}-blok: yetishmayapti -> {', '.join(missing)}")
        else:
            items.append(item)
    return items, errors


async def add_questions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    cmd = "/addquestions" if update.message.text.startswith("/addquestions") else "/addquestion"
    topic_name, body = split_command(update.message.text, cmd)
    topic = db.get_topic_by_name(topic_name)
    if not topic:
        await update.message.reply_text(
            f"'{topic_name}' nomli mavzu topilmadi. Avval /addtopic bilan yarating."
        )
        return
    items, errors = parse_questions(body)
    if items:
        db.add_questions(topic["id"], items)
    msg = f"✅ {len(items)} ta savol '{topic['name']}' mavzusiga qo'shildi."
    if errors:
        msg += "\n\n⚠️ Xatolar (bu bloklar qo'shilmadi):\n" + "\n".join(errors)
    await update.message.reply_text(msg)


async def help_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(
        "Admin buyruqlari:\n"
        "/addtopic Nomi (keyingi qatorga material matni)\n"
        "/addquestions Mavzu nomi (keyingi qatorlarda savol bloklari, bo'sh qator bilan ajratilgan)"
    )


# ---------- Ishga tushirish ----------

def start_health_server():
    """Ba'zi bepul hostinglar (Render, Koyeb) web-port talab qiladi. Shu sababli kichik HTTP server ishlatiladi."""
    port = os.getenv("PORT")
    if not port:
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = HTTPServer(("0.0.0.0", int(port)), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    token = os.environ["BOT_TOKEN"]
    db.init_db()
    start_health_server()

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("mavzular", topics_cmd))
    app.add_handler(CommandHandler("natija", my_results))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("addtopic", add_topic))
    app.add_handler(CommandHandler("addquestions", add_questions))
    app.add_handler(CommandHandler("addquestion", add_questions))
    app.add_handler(CommandHandler("admin", help_admin))
    app.add_handler(CallbackQueryHandler(on_topic, pattern=r"^t:\d+$"))
    app.add_handler(CallbackQueryHandler(on_material, pattern=r"^m:\d+$"))
    app.add_handler(CallbackQueryHandler(on_quiz_start, pattern=r"^q:\d+$"))
    app.add_handler(CallbackQueryHandler(on_answer, pattern=r"^a:\d+:[ABCD]$"))

    log.info("Bot ishga tushdi")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
