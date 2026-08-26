import os
import threading
import asyncio
import logging
from datetime import datetime
import pytz
import requests
import google.generativeai as genai
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, filters, ContextTypes
from flask import Flask
# 1. Logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger("MahakaliSupremeAI")
# 2. Config Keys
BOT_TOKEN = "8754289420:AAFsR8ynQ-lKe2ZJJeAgdepsMKNp7a8U2d8"
CHAT_ID = "6950938260"

# तुमच्या स्क्रीनवरील API Key
GEMINI_API_KEY = "AQ.Ab8RN6IvyQIKKFQekkfOzMb3DVXxxb5Jr_SQ4nhEKyUCc5xPA"

genai.configure(api_key=GEMINI_API_KEY)
ai_model = genai.GenerativeModel("gemini-1.5-flash")

IST = pytz.timezone('Asia/Kolkata')
app_instance = None

# 3. Live Data Engine
class HybridDataEngine:
    def __init__(self):
        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        }

    def fetch_live_nifty(self):
        try:
            url = "https://www.google.com/finance/quote/NIFTY_50:INDEXNSE"
            res = requests.get(url, headers=self.headers, timeout=6)
            if res.status_code == 200:
                text = res.text
                if 'data-last-price="' in text:
                    return float(text.split('data-last-price="')[1].split('"')[0].replace(',', ''))
                elif 'class="YMlKec fxKbKc">' in text:
                    return float(text.split('class="YMlKec fxKbKc">')[1].split('<')[0].replace('₹', '').replace(',', '').strip())
        except Exception:
            pass
        return 24350.0

data_engine = HybridDataEngine()

# 4. AI Chat Handler
async def ai_chat_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_query = update.message.text
    live_price = await asyncio.to_thread(data_engine.fetch_live_nifty)
    now_time = datetime.now(IST).strftime('%I:%M %p')

    prompt = f"""
    तू 'महाकाली AI ट्रेडिंग असिस्टंट' आहेस. 
    सध्याची वेळ: {now_time}
    चालू NIFTY 50 चा लाईव्ह भाव: {live_price}
    
    वापरकर्त्याचा प्रश्न: "{user_query}"
    
    सूचना:
    1. वापरकर्त्याला सोप्या, स्पष्ट मराठीत उत्तर दे.
    2. तू एक अनुभवी प्रो-ट्रेडर आणि फायनान्शिअल AI असल्यासारखे स्पष्ट विश्लेषण कर.
    3. चालू निफ्टी भाव ({live_price}) लक्षात घेऊन ट्रेंड समजावून सांग.
    4. उत्तर मैत्रीपूर्ण आणि टोकदार ठेव.
    """

    try:
        response = await asyncio.to_thread(ai_model.generate_content, prompt)
        reply_text = response.text
    except Exception as e:
        reply_text = f"क्षमस्व, AI रिस्पॉन्स मिळण्यात अडचण आली: {e}"

    await update.message.reply_text(reply_text)

# 5. Start Command
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "🚀 *MAHAKALI AI TRADING BOT ACTIVE*\n\n"
        "मी आता पूर्णपणे *स्मार्ट AI* झालो आहे!\n"
        "तुम्ही मला मार्केटबद्दल किंवा इतर कोणताही प्रश्न थेट मराठीत विचारू शकता."
    )
    await update.message.reply_text(msg, parse_mode="Markdown")

# 6. Main Runner
async def main():
    global app_instance
    app_instance = ApplicationBuilder().token(BOT_TOKEN).build()
    
    app_instance.add_handler(CommandHandler("start", start_command))
    app_instance.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), ai_chat_handler))

    logger.info("Mahakali AI Bot is running.")
    async with app_instance:
        await app_instance.start()
        await app_instance.updater.start_polling()
        while True:
            await asyncio.sleep(1)

# 7. Keep-Alive Flask Server
web_app = Flask(__name__)

@web_app.route('/')
def health():
    return "Mahakali AI Conversational Engine is LIVE 24/7!"

def run_web():
    port = int(os.environ.get("PORT", 10000))
    web_app.run(host="0.0.0.0", port=port)

if __name__ == '__main__':
    threading.Thread(target=run_web, daemon=True).start()
    asyncio.run(main())
    
