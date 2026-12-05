import os
import logging
import sqlite3
from datetime import datetime, timezone

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters
)

TOKEN = os.getenv("BOT_TOKEN")
DB_PATH = os.getenv("DB_PATH", "otc_hunter.db")
PAIRS = ["EURUSD-OTC", "GBPUSD-OTC", "USDJPY-OTC", "AUDUSD-OTC", "USDCHF-OTC"]

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
log = logging.getLogger("otc-candle-hunter")

# In-memory conversation state. The trade history itself is stored in SQLite.
user_state = {}
pending_trades = {}

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            pair TEXT NOT NULL,
            direction TEXT NOT NULL,
            pattern TEXT NOT NULL,
            result TEXT,
            created_at TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn

def parse_candle(line):
    parts = [x.strip() for x in line.replace(";", ",").split(",")]
    if len(parts) != 4:
        raise ValueError("هر کندل باید دقیقاً ۴ عدد داشته باشد: Open,High,Low,Close")
    o, h, l, c = map(float, parts)
    if min(o, h, l, c) <= 0 or h < max(o, c) or l > min(o, c) or h < l:
        raise ValueError("اعداد OHLC معتبر نیستند؛ High باید بالاترین و Low پایین‌ترین قیمت باشد.")
    return {"o": o, "h": h, "l": l, "c": c}

def candle_parts(x):
    body = abs(x["c"] - x["o"])
    rng = max(x["h"] - x["l"], 1e-12)
    upper = x["h"] - max(x["o"], x["c"])
    lower = min(x["o"], x["c"]) - x["l"]
    return body, rng, upper, lower

def analyze(candles):
    a, b, c = candles
    body_a, range_a, _, _ = candle_parts(a)
    body_b, range_b, _, _ = candle_parts(b)
    body_c, range_c, upper_c, lower_c = candle_parts(c)

    if body_c / range_c < 0.10:
        return ("NO TRADE", "کندل سوم دوجی/بدنه بسیار کوچک است؛ جهت قابل اتکا نیست.", 0)

    # Bullish / bearish engulfing on candles 2 and 3
    b_bear = b["c"] < b["o"]
    b_bull = b["c"] > b["o"]
    c_bull = c["c"] > c["o"]
    c_bear = c["c"] < c["o"]

    if b_bear and c_bull and c["o"] <= b["c"] and c["c"] >= b["o"] and body_c > body_b:
        return ("CALL", "پوشای صعودی (Bullish Engulfing) در دو کندل آخر", 82)
    if b_bull and c_bear and c["o"] >= b["c"] and c["c"] <= b["o"] and body_c > body_b:
        return ("PUT", "پوشای نزولی (Bearish Engulfing) در دو کندل آخر", 82)

    # Pin-bar rejection at candle 3
    if lower_c >= body_c * 2 and upper_c <= max(body_c, range_c * 0.12) and c_bull:
        return ("CALL", "پین‌بار با سایه پایینی بلند؛ احتمال رد قیمت از پایین", 72)
    if upper_c >= body_c * 2 and lower_c <= max(body_c, range_c * 0.12) and c_bear:
        return ("PUT", "پین‌بار با سایه بالایی بلند؛ احتمال رد قیمت از بالا", 72)

    # Three-candle morning/evening star (simplified)
    small_middle = body_b <= max(body_a, body_c) * 0.55
    if b_bear and small_middle and c_bull and c["c"] > (a["o"] + a["c"]) / 2:
        return ("CALL", "الگوی سه‌کندلی شبیه ستاره صبحگاهی؛ تأیید محدود", 68)
    if b_bull and small_middle and c_bear and c["c"] < (a["o"] + a["c"]) / 2:
        return ("PUT", "الگوی سه‌کندلی شبیه ستاره شامگاهی؛ تأیید محدود", 68)

    return ("NO TRADE", "الگوی مشخص و تأییدشده‌ای در سه کندل دیده نشد.", 0)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("📊 دریافت سیگنال", callback_data="signal")],
        [InlineKeyboardButton("📈 آمار معاملات", callback_data="stats")],
        [InlineKeyboardButton("ℹ️ راهنما", callback_data="help")]
    ]
    await update.message.reply_text(
        "🤖 OTC Candle Hunter آماده است.\n\n"
        "برای تحلیل، داده OHLC سه کندل بسته‌شده را وارد می‌کنی. "
        "ربات به حساب Pocket Option وصل نیست و قیمت زنده را خودش دریافت نمی‌کند.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "راهنمای ورود داده:\n"
        "۱) /signal یا دکمه دریافت سیگنال را بزن.\n"
        "۲) جفت‌ارز OTC را انتخاب کن.\n"
        "۳) سه کندل بسته‌شده را از قدیمی به جدید، هرکدام در یک خط بفرست.\n\n"
        "قالب هر خط:\n"
        "Open,High,Low,Close\n\n"
        "مثال فرضی:\n"
        "1.1000,1.1010,1.0990,1.0995\n"
        "1.0995,1.1000,1.0980,1.0985\n"
        "1.0985,1.1015,1.0980,1.1010\n\n"
        "اعداد بالا صرفاً نمونه‌اند، قیمت واقعی نیستند."
    )

async def signal_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [[InlineKeyboardButton(p, callback_data=f"pair:{p}")] for p in PAIRS]
    await update.message.reply_text("جفت‌ارز OTC را انتخاب کن:", reply_markup=InlineKeyboardMarkup(keyboard))

async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    conn = db()
    total, wins, losses = conn.execute(
        "SELECT COUNT(*), SUM(result='WIN'), SUM(result='LOSS') FROM trades WHERE user_id=? AND result IS NOT NULL",
        (user_id,)
    ).fetchone()
    conn.close()
    wins, losses = wins or 0, losses or 0
    decided = wins + losses
    rate = (wins / decided * 100) if decided else 0
    await update.message.reply_text(
        f"📊 آمار ثبت‌شده شما\n"
        f"کل نتایج تعیین‌شده: {decided}\n"
        f"برد: {wins}\nباخت: {losses}\n"
        f"درصد برد: {rate:.1f}%\n\n"
        "این آمار فقط بر اساس نتایجی است که خودت ثبت می‌کنی."
    )

async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data

    if data == "signal":
        keyboard = [[InlineKeyboardButton(p, callback_data=f"pair:{p}")] for p in PAIRS]
        await q.edit_message_text("جفت‌ارز OTC را انتخاب کن:", reply_markup=InlineKeyboardMarkup(keyboard))
    elif data == "stats":
        user_id = q.from_user.id
        conn = db()
        total, wins, losses = conn.execute(
            "SELECT COUNT(*), SUM(result='WIN'), SUM(result='LOSS') FROM trades WHERE user_id=? AND result IS NOT NULL",
            (user_id,)
        ).fetchone()
        conn.close()
        wins, losses = wins or 0, losses or 0
        decided = wins + losses
        rate = wins / decided * 100 if decided else 0
        await q.edit_message_text(
            f"📊 آمار شما\nکل نتایج: {decided}\nبرد: {wins}\nباخت: {losses}\nدرصد برد: {rate:.1f}%"
        )
    elif data == "help":
        await q.edit_message_text(
            "سه کندل بسته‌شده را از قدیمی به جدید وارد کن.\n"
            "هر خط: Open,High,Low,Close\n"
            "مثال: 1.1000,1.1010,1.0990,1.0995\n"
            "ربات به قیمت زنده Pocket Option دسترسی ندارد."
        )
    elif data.startswith("pair:"):
        pair = data.split(":", 1)[1]
        user_state[q.from_user.id] = {"pair": pair}
        await q.edit_message_text(
            f"انتخاب شد: {pair}\n\n"
            "حالا OHLC سه کندل بسته‌شده را از قدیمی به جدید بفرست؛ هر کندل در یک خط.\n"
            "قالب: Open,High,Low,Close\n\n"
            "مثال فرضی:\n1.1000,1.1010,1.0990,1.0995\n1.0995,1.1000,1.0980,1.0985\n1.0985,1.1015,1.0980,1.1010"
        )
    elif data.startswith("result:"):
        _, trade_id, result = data.split(":")
        conn = db()
        conn.execute("UPDATE trades SET result=? WHERE id=? AND user_id=? AND result IS NULL",
                     (result, int(trade_id), q.from_user.id))
        conn.commit()
        conn.close()
        await q.edit_message_text("نتیجه معامله ثبت شد: " + ("✅ برد" if result == "WIN" else "❌ باخت"))

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    state = user_state.get(user_id)
    if not state:
        await update.message.reply_text("برای شروع /signal را بزن.")
        return

    lines = [x.strip() for x in update.message.text.strip().splitlines() if x.strip()]
    if len(lines) != 3:
        await update.message.reply_text("لطفاً دقیقاً ۳ خط بفرست؛ هر خط یک کندل با قالب Open,High,Low,Close.")
        return

    try:
        candles = [parse_candle(line) for line in lines]
    except Exception as e:
        await update.message.reply_text(f"فرمت ورودی مشکل دارد: {e}\nلطفاً دوباره هر سه کندل را وارد کن.")
        return

    pair = state["pair"]
    direction, pattern, score = analyze(candles)
    del user_state[user_id]

    if direction == "NO TRADE":
        await update.message.reply_text(
            f"🔎 {pair}\n"
            f"نتیجه: ⛔ NO TRADE\n"
            f"دلیل: {pattern}\n\n"
            "برای تحلیل جدید /signal را بزن."
        )
        return

    conn = db()
    cur = conn.execute(
        "INSERT INTO trades(user_id,pair,direction,pattern,created_at) VALUES(?,?,?,?,?)",
        (user_id, pair, direction, pattern, datetime.now(timezone.utc).isoformat())
    )
    trade_id = cur.lastrowid
    conn.commit()
    conn.close()

    callput = "🟢 CALL" if direction == "CALL" else "🔴 PUT"
    keyboard = [[
        InlineKeyboardButton("✅ برد", callback_data=f"result:{trade_id}:WIN"),
        InlineKeyboardButton("❌ باخت", callback_data=f"result:{trade_id}:LOSS")
    ]]
    await update.message.reply_text(
        f"🔔 سیگنال آزمایشی\n"
        f"جفت‌ارز: {pair}\n"
        f"جهت: {callput}\n"
        f"الگو: {pattern}\n"
        f"امتیاز داخلی الگو: {score}/100\n\n"
        "این امتیاز احتمال بردِ اثبات‌شده نیست. قبل از استفاده واقعی، روی داده‌های تاریخی و حساب دمو آزمایش کن.\n"
        "پس از مشخص شدن نتیجه، برد یا باخت را ثبت کن.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_state.pop(update.effective_user.id, None)
    await update.message.reply_text("فرآیند لغو شد.")

def main():
    if not TOKEN:
        raise RuntimeError("متغیر BOT_TOKEN تنظیم نشده است.")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("signal", signal_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    log.info("OTC Candle Hunter starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
