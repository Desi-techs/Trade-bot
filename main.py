import os
import asyncio
import pandas as pd
import mplfinance as mpf
import datetime
from telegram import Bot
from telegram.ext import ApplicationBuilder, CommandHandler

from config import TELEGRAM_TOKEN, OWNER_CHAT_ID, GROUP_CHAT_ID, UPSTOX_API_KEY, UPSTOX_ACCESS_TOKEN

bot = Bot(token=TELEGRAM_TOKEN)
BASE_URL = "https://api-v2.upstox.com"
trades = []
instrument_tokens = {}

# -----------------------------
# Helper Functions
# -----------------------------
async def get_instrument_token(symbol):
    global instrument_tokens
    if not instrument_tokens:
        import requests
        url = f"{BASE_URL}/market/instruments"
        headers = {"apiKey": UPSTOX_API_KEY, "accessToken": UPSTOX_ACCESS_TOKEN}
        r = requests.get(url, headers=headers)
        data = r.json()
        for inst in data.get("instruments", []):
            instrument_tokens[inst["symbol"]] = inst["token"]
    return instrument_tokens.get(symbol)

async def get_candle_data(symbol, interval="1minute", limit=60):
    import requests
    token = await get_instrument_token(symbol)
    if not token:
        raise ValueError(f"Instrument token not found for symbol {symbol}")
    url = f"{BASE_URL}/market/candles?symbol_token={token}&interval={interval}&limit={limit}"
    headers = {"apiKey": UPSTOX_API_KEY, "accessToken": UPSTOX_ACCESS_TOKEN}
    r = requests.get(url, headers=headers)
    r.raise_for_status()
    df = pd.DataFrame(r.json()["data"])
    df['datetime'] = pd.to_datetime(df['datetime'])
    df.set_index('datetime', inplace=True)
    return df

async def fetch_last_price(symbol):
    import requests
    token = await get_instrument_token(symbol)
    if not token:
        return None
    url = f"{BASE_URL}/market/quotes/{token}"
    headers = {"apiKey": UPSTOX_API_KEY, "accessToken": UPSTOX_ACCESS_TOKEN}
    r = requests.get(url, headers=headers)
    data = r.json()
    return data.get("last_price", None)

# -----------------------------
# Technical Analysis
# -----------------------------
def compute_rsi(series, period=14):
    delta = series.diff()
    gain = delta.where(delta > 0, 0)
    loss = -delta.where(delta < 0, 0)
    avg_gain = gain.rolling(period).mean()
    avg_loss = loss.rolling(period).mean()
    rs = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))
    return rsi.iloc[-1]

async def calculate_trade_levels(symbol, trade_type):
    df = await get_candle_data(symbol)
    last_candle = df.iloc[-1]
    high, low, close = last_candle['high'], last_candle['low'], last_candle['close']

    # EMA crossover
    ema_short = df['close'].ewm(span=9).mean().iloc[-1]
    ema_long = df['close'].ewm(span=21).mean().iloc[-1]

    # RSI
    rsi = compute_rsi(df['close'], 14)

    # Base trade levels
    if trade_type == "CALL":
        entry = close + 5
        sl = low - 10
        targets = [entry + 10, entry + 30, entry + 50]
    else:
        entry = close - 5
        sl = high + 10
        targets = [entry - 10, entry - 30, entry - 50]

    # Probability scoring
    prob = 50
    if trade_type == "CALL" and ema_short > ema_long: prob += 15
    if trade_type == "PUT" and ema_short < ema_long: prob += 15
    if trade_type == "CALL" and rsi < 30: prob += 10
    if trade_type == "PUT" and rsi > 70: prob += 10
    prob = min(prob, 95)

    return entry, sl, targets, prob

# -----------------------------
# Chart Generation
# -----------------------------
def generate_trade_chart(symbol, df, trade):
    df_plot = df.iloc[-60:]

    ema_short = df_plot['close'].ewm(span=9).mean()
    ema_long = df_plot['close'].ewm(span=21).mean()

    apds = [
        mpf.make_addplot([trade['entry']]*len(df_plot), color='blue', linestyle='--', width=1),
        mpf.make_addplot([trade['sl']]*len(df_plot), color='red', linestyle='--', width=1)
    ]
    for t in trade['targets']:
        apds.append(mpf.make_addplot([t]*len(df_plot), color='green', linestyle='--', width=1))

    apds.append(mpf.make_addplot(ema_short, color='orange', width=1))
    apds.append(mpf.make_addplot(ema_long, color='purple', width=1))

    os.makedirs("charts", exist_ok=True)
    filename = f"charts/{symbol.replace(':','_')}_{trade['entry']}.png"

    mpf.plot(
        df_plot,
        type='candle',
        style='charles',
        addplot=apds,
        volume=True,
        title=f"{symbol} - {trade['type']} [{trade['status']}]",
        ylabel='Price',
        ylabel_lower='Volume',
        savefig=dict(fname=filename, dpi=150, bbox_inches='tight')
    )

    # Add watermark
    from PIL import Image, ImageDraw, ImageFont
    img = Image.open(filename)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    draw.text((10, 10), "Confidential – Trade Tip", fill=(255,0,0), font=font)
    img.save(filename)

    return filename

# -----------------------------
# Post or Update Trade
# -----------------------------
async def post_or_update_trade(trade, chat_id, last_price=None):
    try:
        if trade.get("message_id"):
            try:
                await bot.delete_message(chat_id=chat_id, message_id=trade["message_id"])
            except: pass

        df = await get_candle_data(trade["symbol"])
        chart_path = generate_trade_chart(trade["symbol"], df, trade)

        price_emoji = "🔄"
        if last_price:
            if last_price > trade["entry"]: price_emoji = "⬆️"
            elif last_price < trade["entry"]: price_emoji = "⬇️"

        recovery_text = " ⚡ *Recovery Trade*" if trade.get("recovery") else ""
        targets_text = "\n".join([f"{i+1}. *{t}*" for i, t in enumerate(trade["targets"])])

        caption = (
            f"📈 *{trade['type']} Trade*{recovery_text} for {trade['symbol']}\n"
            f"💰 Entry: *{trade['entry']}*\n"
            f"❌ SL: *{trade['sl']}*\n"
            f"🎯 Targets:\n{targets_text}\n"
            f"🔄 Current Price: *{last_price if last_price else 'N/A'}* {price_emoji}\n"
            f"🟢 Status: *{trade['status']}*\n"
            f"📊 Probability: *{trade.get('probability', 'N/A')}%*"
        )

        msg = await bot.send_photo(chat_id=chat_id, photo=open(chart_path, 'rb'), caption=caption, parse_mode="Markdown")
        trade["message_id"] = msg.message_id
        os.remove(chart_path)
    except Exception as e:
        print(f"[ERROR] Failed to post/update trade: {e}")

# -----------------------------
# Live Price Monitoring
# -----------------------------
async def live_price_monitor(trade, chat_id, interval=5):
    while trade["status"] == "RUNNING ⏳":
        last_price = await fetch_last_price(trade["symbol"])
        if last_price is None:
            await asyncio.sleep(interval)
            continue

        if last_price <= trade["sl"]:
            trade["status"] = "STOP LOSS HIT ❌"
            if not trade.get("recovery"):
                entry, sl, targets, prob = await calculate_trade_levels(trade["symbol"], trade["type"])
                recovery_trade = {
                    "symbol": trade["symbol"],
                    "type": trade["type"],
                    "entry": entry,
                    "sl": sl,
                    "targets": targets,
                    "status": "RUNNING ⏳",
                    "message_id": None,
                    "probability": prob,
                    "recovery": True
                }
                trades.append(recovery_trade)
                asyncio.create_task(live_price_monitor(recovery_trade, chat_id))
        elif last_price >= max(trade["targets"]):
            trade["status"] = "TARGET ACHIEVED ✅"
        elif last_price < trade["entry"] - 20 or last_price > trade["entry"] + 20:
            trade["status"] = "CANCELLED ❌"

        await post_or_update_trade(trade, chat_id, last_price)
        await asyncio.sleep(interval)

# -----------------------------
# Generate Trades
# -----------------------------
async def generate_trades(symbols, types):
    trade_list = []
    for sym in symbols:
        for t_type in types:
            for _ in range(2):
                entry, sl, targets, prob = await calculate_trade_levels(sym, t_type)
                trade_list.append({
                    "symbol": sym,
                    "type": t_type,
                    "entry": entry,
                    "sl": sl,
                    "targets": targets,
                    "status": "RUNNING ⏳",
                    "message_id": None,
                    "probability": prob,
                    "recovery": False
                })
    return trade_list

# -----------------------------
# Pre-market Scheduler (6 PM)
# -----------------------------
async def pre_market_scheduler():
    symbols = ["BSE:SENSEX", "NSE:NIFTY50", "NSE:BANKNIFTY", "NSE:FINNIFTY", "NSE:MIDCAPNIFTY", "NSE:BANKEX"]
    while True:
        now = datetime.datetime.now()
        if now.hour == 18 and now.minute == 0:
            trades_today = await generate_trades(symbols, ["CALL", "PUT"])
            for trade in trades_today:
                trades.append(trade)
                asyncio.create_task(post_or_update_trade(trade, GROUP_CHAT_ID))
                asyncio.create_task(live_price_monitor(trade, GROUP_CHAT_ID))
            await asyncio.sleep(60)
        else:
            await asyncio.sleep(10)

# -----------------------------
# Intraday Market Trades
# -----------------------------
async def intraday_market_trades():
    symbols = ["BSE:SENSEX", "NSE:NIFTY50", "NSE:BANKNIFTY", "NSE:FINNIFTY", "NSE:MIDCAPNIFTY", "NSE:BANKEX"]
    while True:
        now = datetime.datetime.now()
        if 9 <= now.hour < 15:
            types = ["CALL", "PUT"]
            new_trades = await generate_trades(symbols, types)
            for t in new_trades:
                trades.append(t)
                asyncio.create_task(post_or_update_trade(t, GROUP_CHAT_ID))
                asyncio.create_task(live_price_monitor(t, GROUP_CHAT_ID))
            await asyncio.sleep(120)
        else:
            await asyncio.sleep(300)

# -----------------------------
# /start Command
# -----------------------------
async def start_command(update, context):
    chat_id = update.effective_chat.id
    if chat_id != OWNER_CHAT_ID:
        return
    await context.bot.send_message(chat_id=chat_id, text="🟢 Resending analysis trades...")
    for t in trades:
        if t.get("message_id"):
            try: await bot.delete_message(chat_id=GROUP_CHAT_ID, message_id=t["message_id"])
            except: pass
    for trade in trades:
        asyncio.create_task(post_or_update_trade(trade, GROUP_CHAT_ID))
        asyncio.create_task(live_price_monitor(trade, GROUP_CHAT_ID))
    await context.bot.send_message(chat_id=chat_id, text="✅ Analysis trades resent successfully!")

# -----------------------------
# Main
# -----------------------------
async def main():
    application = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    application.add_handler(CommandHandler("start", start_command))
    asyncio.create_task(pre_market_scheduler())
    asyncio.create_task(intraday_market_trades())
    print("Bot started and running... 🚀")
    await application.run_polling()

if __name__ == "__main__":
    asyncio.run(main())
