import os
import json
import sqlite3
import logging
from datetime import datetime, timezone, timedelta

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, ContextTypes
)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
DB_PATH = os.environ.get("DB_PATH", "final_touch.db")
QUESTIONS_FILE = os.environ.get("QUESTIONS_FILE", "questions.json")
TEST_MINUTES = int(os.environ.get("TEST_MINUTES", "30"))
CORRECT_MARKS = 1.0
NEGATIVE_MARKS = 0.25

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO
)
log = logging.getLogger("final-touch")


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as con:
        con.execute("""
        CREATE TABLE IF NOT EXISTS attempts (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            started_at TEXT,
            deadline TEXT,
            q_index INTEGER DEFAULT 0,
            correct INTEGER DEFAULT 0,
            wrong INTEGER DEFAULT 0,
            unanswered INTEGER DEFAULT 0,
            score REAL DEFAULT 0,
            finished INTEGER DEFAULT 0
        )
        """)
        con.execute("""
        CREATE TABLE IF NOT EXISTS answers (
            user_id INTEGER,
            q_index INTEGER,
            selected INTEGER,
            is_correct INTEGER,
            PRIMARY KEY(user_id, q_index)
        )
        """)


def load_questions():
    with open(QUESTIONS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    if len(data) != 30:
        raise ValueError("questions.json में ठीक 30 प्रश्न होने चाहिए।")
    for i, q in enumerate(data, start=1):
        if not all(k in q for k in ("question", "options", "answer")):
            raise ValueError(f"प्रश्न {i}: question, options और answer जरूरी हैं।")
        if len(q["options"]) != 4 or q["answer"] not in range(4):
            raise ValueError(f"प्रश्न {i}: चार विकल्प और answer 0 से 3 तक होना चाहिए।")
    return data


def is_admin(update: Update) -> bool:
    return bool(ADMIN_ID and update.effective_user and update.effective_user.id == ADMIN_ID)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "🏛️ *FINAL TOUCH – THE STUDY GROUP*\\n"
        "*MP Assistant Professor Exam 2027*\\n\\n"
        "स्वागत है! टेस्ट देने के लिए /test दबाएँ।\\n"
        "कुल प्रश्न: 30 | समय: 30 मिनट\\n"
        "सही उत्तर: +1 | गलत उत्तर: −0.25\\n"
        "अनुत्तरित प्रश्न: 0 अंक"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    questions = load_questions()
    now = datetime.now(timezone.utc)
    deadline = now + timedelta(minutes=TEST_MINUTES)

    with db() as con:
        old = con.execute("SELECT finished FROM attempts WHERE user_id=?", (user.id,)).fetchone()
        if old and not old["finished"]:
            await update.message.reply_text(
                "आपका एक टेस्ट पहले से चल रहा है। उसी को जारी रखने के लिए /resume दबाएँ।"
            )
            return
        con.execute("DELETE FROM answers WHERE user_id=?", (user.id,))
        con.execute("""
        INSERT OR REPLACE INTO attempts
        (user_id, username, full_name, started_at, deadline, q_index,
         correct, wrong, unanswered, score, finished)
        VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, 0, 0)
        """, (user.id, user.username or "", user.full_name,
              now.isoformat(), deadline.isoformat()))

    await update.message.reply_text(
        "टेस्ट शुरू हो गया है। सभी प्रश्नों के उत्तर ध्यान से दें।\\n"
        "⚠️ टेस्ट शुरू होने के बाद समय 30 मिनट है।"
    )
    context.job_queue.run_once(
        timeout_job, when=TEST_MINUTES * 60, data={"user_id": user.id},
        name=f"timeout-{user.id}"
    )
    await send_question(user.id, context)


async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    with db() as con:
        row = con.execute("SELECT * FROM attempts WHERE user_id=?", (user.id,)).fetchone()
    if not row or row["finished"]:
        await update.message.reply_text("कोई सक्रिय टेस्ट नहीं है। नया टेस्ट शुरू करने के लिए /test दबाएँ।")
        return
    await send_question(user.id, context)


async def send_question(user_id: int, context: ContextTypes.DEFAULT_TYPE):
    questions = load_questions()
    with db() as con:
        row = con.execute("SELECT * FROM attempts WHERE user_id=?", (user_id,)).fetchone()
    if not row or row["finished"]:
        return

    now = datetime.now(timezone.utc)
    deadline = datetime.fromisoformat(row["deadline"])
    if now >= deadline:
        await finish_test(user_id, context, timed_out=True)
        return

    idx = row["q_index"]
    if idx >= len(questions):
        await finish_test(user_id, context)
        return

    q = questions[idx]
    keyboard = [
        [InlineKeyboardButton(f"{chr(65+j)}. {option}", callback_data=f"ans:{idx}:{j}")]
        for j, option in enumerate(q["options"])
    ]
    remaining = max(0, int((deadline - now).total_seconds() // 60))
    text = (
        f"📘 *प्रश्न {idx+1}/30*  |  शेष समय लगभग {remaining} मिनट\\n\\n"
        f"{q['question']}"
    )
    await context.bot.send_message(
        chat_id=user_id, text=text, reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown"
    )


async def answer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    try:
        _, idx_s, choice_s = query.data.split(":")
        idx, choice = int(idx_s), int(choice_s)
    except Exception:
        return

    questions = load_questions()
    if idx >= len(questions):
        return

    with db() as con:
        row = con.execute("SELECT * FROM attempts WHERE user_id=?", (user_id,)).fetchone()
        if not row or row["finished"]:
            await query.edit_message_text("यह टेस्ट समाप्त हो चुका है।")
            return
        deadline = datetime.fromisoformat(row["deadline"])
        if datetime.now(timezone.utc) >= deadline:
            await query.edit_message_text("समय समाप्त हो गया।")
            await finish_test(user_id, context, timed_out=True)
            return
        if idx != row["q_index"]:
            await query.answer("यह प्रश्न पहले ही दर्ज हो चुका है या पुराना है।", show_alert=True)
            return
        existing = con.execute(
            "SELECT 1 FROM answers WHERE user_id=? AND q_index=?", (user_id, idx)
        ).fetchone()
        if existing:
            await query.answer("उत्तर पहले ही दर्ज हो चुका है।", show_alert=True)
            return

        correct = int(choice == questions[idx]["answer"])
        delta = CORRECT_MARKS if correct else -NEGATIVE_MARKS
        con.execute(
            "INSERT INTO answers(user_id,q_index,selected,is_correct) VALUES(?,?,?,?)",
            (user_id, idx, choice, correct)
        )
        con.execute("""
            UPDATE attempts SET q_index=q_index+1,
            correct=correct+?, wrong=wrong+?,
            score=score+? WHERE user_id=?
        """, (correct, 1-correct, delta, user_id))

    await query.edit_message_text("उत्तर दर्ज हो गया।")
    await send_question(user_id, context)


async def finish_test(user_id: int, context: ContextTypes.DEFAULT_TYPE, timed_out=False):
    with db() as con:
        row = con.execute("SELECT * FROM attempts WHERE user_id=?", (user_id,)).fetchone()
        if not row or row["finished"]:
            return
        total = 30
        attempted = row["correct"] + row["wrong"]
        unanswered = total - attempted
        score = round(row["correct"] - 0.25 * row["wrong"], 2)
        con.execute("""
        UPDATE attempts SET unanswered=?, score=?, finished=1 WHERE user_id=?
        """, (unanswered, score, user_id))
        rank = con.execute("""
            SELECT COUNT(*)+1 AS r FROM attempts
            WHERE finished=1 AND score > ?
        """, (score,)).fetchone()["r"]

    status = "⏰ समय समाप्त!" if timed_out else "✅ टेस्ट पूरा हुआ!"
    text = (
        f"{status}\\n\\n"
        "🏛️ *FINAL TOUCH – THE STUDY GROUP*\\n"
        "📊 *आपका परिणाम*\\n"
        f"कुल प्रश्न: 30\\n"
        f"सही उत्तर: {row['correct']}\\n"
        f"गलत उत्तर: {row['wrong']}\\n"
        f"अनुत्तरित: {unanswered}\\n"
        f"नेगेटिव मार्किंग: −{round(0.25*row['wrong'],2)}\\n"
        f"*कुल अंक: {score}/30*\\n"
        f"वर्तमान रैंक: {rank}"
    )
    await context.bot.send_message(chat_id=user_id, text=text, parse_mode="Markdown")


async def results(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("यह कमांड केवल एडमिन के लिए है।")
        return
    with db() as con:
        rows = con.execute("""
        SELECT full_name, username, correct, wrong, unanswered, score
        FROM attempts WHERE finished=1 ORDER BY score DESC, correct DESC LIMIT 50
        """).fetchall()
    if not rows:
        await update.message.reply_text("अभी कोई टेस्ट परिणाम उपलब्ध नहीं है।")
        return
    lines = ["🏆 *FINAL TOUCH – TOP RESULTS*"]
    for i, r in enumerate(rows, 1):
        lines.append(
            f"{i}. {r['full_name']} — *{r['score']}* "
            f"(सही {r['correct']}, गलत {r['wrong']}, छोड़े {r['unanswered']})"
        )
    await update.message.reply_text("\\n".join(lines), parse_mode="Markdown")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start — स्वागत संदेश\\n"
        "/test — नया टेस्ट शुरू करें\\n"
        "/resume — चल रहा टेस्ट जारी रखें\\n"
        "/help — सहायता\\n\\n"
        "एडमिन: /results — परिणाम और रैंकिंग"
    )


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable सेट करें।")
    init_db()
    load_questions()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("test", test))
    app.add_handler(CommandHandler("resume", resume))
    app.add_handler(CommandHandler("results", results))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(answer_callback, pattern=r"^ans:"))
    log.info("Final Touch bot started")
    app.run_polling()


if __name__ == "__main__":
    main()
