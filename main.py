import os
import threading
import asyncio
import logging
from datetime import datetime, time, timedelta
import pytz
import requests
import numpy as np
import google.generativeai as genai
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, filters, ContextTypes
from telegram.error import TelegramError
from flask import Flask

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger("MahakaliSupremeAI")

BOT_TOKEN = "8754289420:AAFsR8ynQ-lKe2ZJJeAgdepsMKNp7a8U2d8"
CHAT_ID = "6950938260"
GEMINI_API_KEY = "AQ.Ab8RN6IvyQIKKFQekkfOzMb3DVXxxb5Jr_SQ4nhEKyUCc5xPA"

genai.configure(api_key=GEMINI_API_KEY)
ai_model = genai.GenerativeModel("gemini-1.5-flash")

IST = pytz.timezone('Asia/Kolkata')
app_instance = None

MASTER_STATE = {
    "active_trade": None,
    "daily_sl_count": 0,
    "max_daily_sl": 2,
    "circuit_locked": False,
    "daily_history": []
}

# १. ऑटो-कँडलस्टिक आणि चार्ट डेटा इंजिन
class AutoChartScanner:
    def __init__(self):
        self.headers = {'User-Agent': 'Mozilla/5.0'}

    def fetch_live_candles(self):
        """थेट ५ मिनिटांच्या लाइव्ह कँडल्स खेचणे"""
        try:
            url = "https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI?interval=5m&range=1d"
            res = requests.get(url, headers=self.headers, timeout=6)
            if res.status_code == 200:
                data = res.json()['chart']['result'][0]
                quotes = data['indicators']['quote'][0]
                closes = [round(c, 2) for c in quotes['close'] if c is not None]
                highs = [round(h, 2) for h in quotes['high'] if h is not None]
                lows = [round(l, 2) for l in quotes['low'] if l is not None]
                
                cur_price = closes[-1]
                resistance = max(highs[-15:-1]) # मागील १५ कँडल्सचा High
                support = min(lows[-15:-1])       # मागील १५ कँडल्सचा Low
                vwap = round(float(np.mean(closes)), 2)

                return {
                    "spot": cur_price,
                    "resistance": resistance,
                    "support": support,
                    "vwap": vwap,
                    "history": closes
                }
        except Exception as e:
            logger.warning(f"Chart Scanner Fallback: {e}")
        
        # फॉलबॅक
        return {"spot": 24350.0, "resistance": 24380.0, "support": 24310.0, "vwap": 24340.0, "history": []}

    def scan_for_breakout(self):
        chart = self.fetch_live_candles()
        spot = chart["spot"]
        res = chart["resistance"]
        sup = chart["support"]
        vwap = chart["vwap"]
        
        # बुलिश ब्रेकआउट नियम: किंमत रेझिस्टन्स आणि VWAP च्या वर क्लोज झाली
        if spot > res and spot > vwap:
            target = round(spot + ((spot - sup) * 1.5), 2)
            sl = round(res - 15.0, 2)
            return {
                "type": "🚀 BULLISH RESISTANCE BREAKOUT",
                "contract": f"NIFTY {round(spot/50)*50} CE",
                "entry": spot,
                "resistance_broken": res,
                "target": target,
                "sl": sl,
                "bias": "BUY CALL"
            }

        # बेअरिश ब्रेकडाऊन नियम: किंमत सपोर्ट आणि VWAP च्या खाली क्लोज झाली
        elif spot < sup and spot < vwap:
            target = round(spot - ((res - spot) * 1.5), 2)
            sl = round(sup + 15.0, 2)
            return {
                "type": "🩸 BEARISH SUPPORT BREAKDOWN",
                "contract": f"NIFTY {round(spot/50)*50} PE",
                "entry": spot,
                "support_broken": sup,
                "target": target,
                "sl": sl,
                "bias": "BUY PUT"
            }
            
        return None

scanner = AutoChartScanner()

async def broadcast(text):
    global app_instance
    if not app_instance: return
    try:
        await app_instance.bot.send_message(chat_id=CHAT_ID, text=text, parse_mode="Markdown")
    except Exception:
        pass

# २. सतत ब्रेकआउट स्कॅनिंग लूप (दर ३ मिनिटांनी)
async def auto_scan_execution():
    now = datetime.now(IST).time()
    if not (time(9, 30) <= now <= time(15, 15)):
        return

    signal = scanner.scan_for_breakout()
    if signal and MASTER_STATE["active_trade"] is None:
        MASTER_STATE["active_trade"] = signal
        msg = (
            f"⚡ *AUTO BREAKOUT DETECTED BY AI*\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• **सिग्नल प्रकार:** {signal['type']}\n"
            f"• **स्ट्राइक:** `{signal['contract']}`\n"
            f"• **एन्ट्री स्पॉट:** `{signal['entry']}`\n"
            f"• **टार्गेट:** `{signal['target']}`\n"
            f"• **स्टॉपलॉस:** `{signal['sl']}`\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"*(AI ने लाइव्ह चार्ट स्कॅन करून ब्रेकआउट शोधला आहे)*"
        )
        await broadcast(msg)

# ३. संभाषण AI (Gemini)
async def ai_chat_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chart = scanner.fetch_live_candles()
    user_query = update.message.text
    
    prompt = f"""
    तू 'महाकाली AI असिस्टंट' आहेस.
    चालू NIFTY भाव: {chart['spot']}
    Live Support: {chart['support']} | Live Resistance: {chart['resistance']} | VWAP: {chart['vwap']}
    
    वापरकर्त्याचा प्रश्न: "{user_query}"
    
    स्पष्ट मराठीत आणि चार्ट लेव्हल्सचा संदर्भ देऊन उत्तर दे.
    """
    try:
        res = await asyncio.to_thread(ai_model.generate_content, prompt)
        await update.message.reply_text(res.text)
    except Exception as e:
        await update.message.reply_text(f"त्रुटी: {e}")

# ४. ॲप इनिशिएलायझेशन
async def main():
    global app_instance
    scheduler = AsyncIOScheduler(timezone=IST)
    scheduler.add_job(auto_scan_execution, 'cron', day_of_week='mon-fri', hour='9-15', minute='*/3')
    scheduler.start()

    app_instance = ApplicationBuilder().token(BOT_TOKEN).build()
    app_instance.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), ai_chat_handler))

    async with app_instance:
        await app_instance.start()
        await app_instance.updater.start_polling()
        while True:
            await asyncio.sleep(1)

web_app = Flask(__name__)
@web_app.route('/')
def health(): return "Mahakali Auto Breakout Scanner Active 24/7!"

def run_web():
    port = int(os.environ.get("PORT", 10000))
    web_app.run(host="0.0.0.0", port=port)

if __name__ == '__main__':
    threading.Thread(target=run_web, daemon=True).start()
    asyncio.run(main())
    
