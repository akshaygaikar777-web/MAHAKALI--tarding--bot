"""MAHAKALI SUPREME V9 — FULL AUTO AI TRADING + OPTIONS ENGINE + WEB DASHBOARD
Research / Alert / Paper Mode ONLY. No broker connection and no real orders.
"""
import os, asyncio, logging, re, json, threading
from datetime import datetime, time as dtime
from pathlib import Path

import numpy as np
import pytz
import requests
import feedparser
from flask import Flask
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram.ext import ApplicationBuilder, MessageHandler, filters

IST = pytz.timezone('Asia/Kolkata')
TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '').strip()
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '').strip()
GROQ_API_KEY = os.getenv('GROQ_API_KEY', '').strip()
STARTING_CAPITAL = float(os.getenv('STARTING_CAPITAL', '100000'))
RISK_PER_TRADE = float(os.getenv('RISK_PER_TRADE', '0.01'))
MAX_DAILY_LOSS = float(os.getenv('MAX_DAILY_LOSS', '0.03'))
MAX_ACTIVE_TRADES = int(os.getenv('MAX_ACTIVE_TRADES', '3'))
AI_FILTER_ENABLED = os.getenv('AI_FILTER_ENABLED', 'true').lower() in ('1', 'true', 'yes', 'on')
MTF_FILTER_ENABLED = os.getenv('MTF_FILTER_ENABLED', 'true').lower() in ('1', 'true', 'yes', 'on')
STATE_FILE = Path(os.getenv('STATE_FILE', 'mahakali_v9_state.json'))
JOURNAL_FILE = Path(os.getenv('JOURNAL_FILE', 'trade_journal.json'))

SYMBOLS = [x + '.NS' for x in """RELIANCE HDFCBANK ICICIBANK INFY TCS ITC SBIN BHARTIARTL LT AXISBANK KOTAKBANK M&M HINDUNILVR SUNPHARMA MARUTI TITAN BAJFINANCE ADANIENT ADANIPORTS NTPC POWERGRID TATASTEEL JSWSTEEL ONGC COALINDIA WIPRO TECHM HCLTECH ULTRACEMCO NESTLEIND ASIANPAINT CIPLA DRREDDY EICHERMOT GRASIM HEROMOTOCO BAJAJFINSV BRITANNIA APOLLOHOSP DIVISLAB TRENT TATAMOTORS BEL HAL SHRIRAMFIN INDUSINDBK BPCL HINDALCO""".split()]

RSS = [
    'https://news.google.com/rss/search?q=India+stocks+NSE+market&hl=en-IN&gl=IN&ceid=IN:en',
    'https://news.google.com/rss/search?q=NIFTY+stocks+earnings+orders+India&hl=en-IN&gl=IN&ceid=IN:en',
    'https://news.google.com/rss/search?q=India+RBI+Fed+crude+rupee+markets&hl=en-IN&gl=IN&ceid=IN:en'
]

POS = {'order', 'approval', 'profit', 'growth', 'upgrade', 'deal', 'partnership', 'capex', 'dividend', 'buyback', 'record', 'strong', 'wins', 'launch'}
NEG = {'loss', 'downgrade', 'fraud', 'penalty', 'probe', 'investigation', 'default', 'decline', 'weak', 'delay', 'resign', 'cut', 'ban', 'lawsuit', 'warning', 'miss', 'debt'}

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('MahakaliSupremeV9')
lock = threading.RLock()
tg_app = None


def money(val):
    return f"₹{float(val):,.2f}"


def ask_ai(prompt, timeout=20):
    if GEMINI_API_KEY:
        models = ["gemini-flash-latest", "gemini-2.5-flash-lite", "gemini-3-flash-preview"]
        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
            try:
                r = requests.post(
                    url,
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                    timeout=timeout,
                    headers={"Content-Type": "application/json"}
                )
                if r.status_code == 200:
                    return r.json()['candidates'][0]['content']['parts'][0]['text'].strip()
            except Exception:
                continue

    if GROQ_API_KEY:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                json={"model": "llama-3.3-70b-versatile", "messages": [{"role": "user", "content": prompt}], "temperature": 0.4},
                timeout=timeout
            )
            if r.status_code == 200:
                return r.json()["choices"][0]["message"]["content"].strip()
        except Exception as e:
            log.warning("Groq failed: %s", e)

    raise RuntimeError("Sadhya Gemini ani Groq donhi busy aahet. Krupaya thodya velane prayatna kara.")


async def send(text):
    if tg_app and CHAT_ID:
        try:
            await tg_app.bot.send_message(chat_id=CHAT_ID, text=text[:4000], parse_mode='Markdown')
        except Exception:
            try:
                await tg_app.bot.send_message(chat_id=CHAT_ID, text=text[:4000])
            except Exception as e:
                log.warning("Telegram send failed: %s", e)


def fresh_state():
    return {
        'capital': STARTING_CAPITAL,
        'news': [],
        'seen': [],
        'opportunities': [],
        'trades': [],
        'active': {},
        'last_scan': None,
        'daily_pnl': 0.0,
        'daily_date': datetime.now(IST).date().isoformat(),
        'daily_locked': False,
        'auto_enabled': True,
        'monitor_enabled': True,
        'ai_filter_enabled': AI_FILTER_ENABLED,
        'mtf_filter_enabled': MTF_FILTER_ENABLED,
    }


def load_state():
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding='utf-8'))
            base = fresh_state()
            base.update(data)
            base['seen'] = set(base.get('seen', []))
            base['auto_enabled'] = True
            return base
        except Exception:
            log.exception('State file unreadable; starting fresh')
    base = fresh_state()
    base['seen'] = set(base['seen'])
    return base


STATE = load_state()


def save_state():
    with lock:
        data = dict(STATE)
        data['seen'] = list(STATE['seen'])[-5000:]
        tmp = STATE_FILE.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(STATE_FILE)


def log_to_journal(trade):
    try:
        journal = json.loads(JOURNAL_FILE.read_text(encoding='utf-8')) if JOURNAL_FILE.exists() else []
        journal.append({
            'time': datetime.now(IST).isoformat(),
            'symbol': trade.get('symbol'),
            'direction': trade.get('direction'),
            'strategy': trade.get('strategy'),
            'score': trade.get('score'),
            'pnl': trade.get('pnl', 0.0),
            'reason': trade.get('reason', ''),
        })
        JOURNAL_FILE.write_text(json.dumps(journal[-500:], ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception as e:
        log.warning("Journal save failed: %s", e)


def reset_day_if_needed():
    today = datetime.now(IST).date().isoformat()
    if STATE['daily_date'] != today:
        STATE['daily_date'] = today
        STATE['daily_pnl'] = 0.0
        STATE['daily_locked'] = False
        save_state()


def market_open():
    now = datetime.now(IST)
    return now.weekday() < 5 and dtime(9, 15) <= now.time() <= dtime(15, 30)


def is_squareoff_time():
    now = datetime.now(IST)
    return now.weekday() < 5 and now.time() >= dtime(15, 15)


def ema(values, period):
    if len(values) < period:
        return None
    alpha = 2 / (period + 1)
    value = float(values[0])
    for x in values[1:]:
        value = alpha * float(x) + (1 - alpha) * value
    return float(value)


def rsi(values, period=14):
    if len(values) < period + 1:
        return None
    dif = np.diff(values)
    gains = np.maximum(dif, 0)
    losses = np.maximum(-dif, 0)
    avg_g = float(np.mean(gains[:period]))
    avg_l = float(np.mean(losses[:period]))
    for i in range(period, len(dif)):
        avg_g = ((period - 1) * avg_g + gains[i]) / period
        avg_l = ((period - 1) * avg_l + losses[i]) / period
    return 100.0 if avg_l == 0 else float(100 - 100 / (1 + avg_g / avg_l))


def atr(highs, lows, closes, period=14):
    if len(closes) < period + 1:
        return None
    tr = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])) for i in range(1, len(closes))]
    return float(np.mean(tr[-period:]))


class Feed:
    headers = {'User-Agent': 'Mozilla/5.0 MahakaliSupremeV9'}

    def get(self, symbol, interval='5m', range_='5d'):
        try:
            url = f'https://query1.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(symbol)}?interval={interval}&range={range_}'
            response = requests.get(url, headers=self.headers, timeout=12)
            response.raise_for_status()
            result = response.json()['chart']['result'][0]
            q = result['indicators']['quote'][0]
            rows = [(c, h, l, v or 0) for c, h, l, v in zip(q['close'], q['high'], q['low'], q['volume']) if c is not None and h is not None and l is not None]
            if len(rows) < 55:
                return None
            closes = [float(x[0]) for x in rows]
            highs = [float(x[1]) for x in rows]
            lows = [float(x[2]) for x in rows]
            vols = [float(x[3]) for x in rows]
            avg_vol = float(np.mean(vols[-21:-1]))
            vol_ratio = vols[-1] / avg_vol if avg_vol > 0 else 0.0
            return {
                'symbol': symbol, 'price': closes[-1], 'high20': max(highs[-21:-1]), 'low20': min(lows[-21:-1]),
                'ema9': ema(closes, 9), 'ema20': ema(closes, 20), 'ema50': ema(closes, 50),
                'rsi': rsi(closes), 'atr': atr(highs, lows, closes), 'volratio': vol_ratio,
                'change': (closes[-1] / closes[-2] - 1) * 100, 'bar_high': highs[-1], 'bar_low': lows[-1],
            }
        except Exception as exc:
            log.warning('Market data failed for %s (%s): %s', symbol, interval, exc)
            return None


feed = Feed()


def get_nifty_regime():
    m = feed.get('^NSEI', interval='15m', range_='10d')
    if not m or None in (m['ema9'], m['ema20'], m['ema50']):
        return 'NEUTRAL', None
    if m['ema9'] > m['ema20'] > m['ema50']:
        return 'BULLISH', m
    if m['ema9'] < m['ema20'] < m['ema50']:
        return 'BEARISH', m
    return 'SIDEWAYS', m


def get_india_vix():
    try:
        import yfinance as yf
        df = yf.download("^INDIAVIX", period="5d", interval="15m", progress=False)
        if df is None or df.empty:
            return None
        if hasattr(df.columns, "levels"):
            df.columns = [c[0] for c in df.columns]
        return round(float(df["Close"].dropna().iloc[-1]), 2)
    except Exception:
        return None


def calculate_adx(high, low, close, period=14):
    try:
        import pandas as pd
        tr1 = high - low
        tr2 = (high - close.shift(1)).abs()
        tr3 = (low - close.shift(1)).abs()
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        up_move = high.diff()
        down_move = -low.diff()
        plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
        minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)
        atr_val = tr.rolling(period).mean()
        plus_di = 100 * (plus_dm.rolling(period).mean() / atr_val.replace(0, float("nan")))
        minus_di = 100 * (minus_dm.rolling(period).mean() / atr_val.replace(0, float("nan")))
        dx = (abs(plus_di - minus_di) / (plus_di + minus_di).replace(0, float("nan"))) * 100
        adx = dx.rolling(period).mean().dropna()
        return round(float(adx.iloc[-1]), 1) if not adx.empty else 20.0
    except Exception:
        return 20.0


def get_expiry_warning(name):
    now = datetime.now(IST)
    wd = now.weekday()
    expiry_days = {"FINNIFTY": 1, "BANKNIFTY": 2, "NIFTY": 3, "SENSEX": 4}
    if expiry_days.get(name) == wd:
        if now.time() >= dtime(13, 30):
            return "⚠️ *आज EXPIRY (दुपारनंतर):* Theta Decay खूप वेगाने होईल — नवीन ऑप्शन बाइंग टाळा!"
        return "ℹ️ *आज EXPIRY DAY आहे:* स्टॉपलॉस कडक ठेवा."
    return ""


def get_multi_index_confirmation(target_name, bias):
    if bias not in ('BULLISH', 'BEARISH'):
        return True, "Neutral"
    peers = {
        "NIFTY": ("^NSEBANK", "NIFTY_FIN_SERVICE.NS"),
        "BANKNIFTY": ("^NSEI", "NIFTY_FIN_SERVICE.NS"),
        "FINNIFTY": ("^NSEI", "^NSEBANK"),
        "SENSEX": ("^NSEI", "^NSEBANK"),
    }
    check_syms = peers.get(target_name, ("^NSEI", "^NSEBANK"))
    aligned = 0
    for sym in check_syms:
        m = feed.get(sym, interval='15m', range_='10d')
        if not m or m.get('ema9') is None or m.get('ema20') is None:
            continue
        if bias == 'BULLISH' and m['ema9'] >= m['ema20']:
            aligned += 1
        elif bias == 'BEARISH' and m['ema9'] <= m['ema20']:
            aligned += 1
    if aligned == len(check_syms):
        return True, "High Conviction ✅ (सर्व इंडेक्स एकाच दिशेला)"
    elif aligned >= 1:
        return True, "Moderate (अंशतः कन्फर्मेशन)"
    return False, "Trap Alert ⚠️ (इतर इंडेक्स उलट्या दिशेला)"


def select_option_strategy(name, atm, step, bull_score, bear_score, adx, vix, rsi_val):
    if vix is not None and vix >= 22:
        if adx < 22:
            return "Long Strangle (High Vol)", f"Buy {atm + step*2} CE + Buy {atm - step*2} PE", "दोन्ही बाजूंनी मोठी मूव्हमेंट अपेक्षित."
        if bull_score >= 70:
            return "Bull Call Spread (Safe Bullish)", f"Buy {atm} CE + Sell {atm + step*2} CE", "High VIX मुळे Spread सुरक्षित."
        if bear_score >= 70:
            return "Bear Put Spread (Safe Bearish)", f"Buy {atm} PE + Sell {atm - step*2} PE", "High VIX मुळे Spread सुरक्षित."
    if adx < 20:
        return "Iron Condor (Sideways)", f"Sell {atm + step*2} CE / Buy {atm + step*4} CE & Sell {atm - step*2} PE / Buy {atm - step*4} PE", "मार्केट एकाच रेंजमध्ये आहे — ऑप्शन बाइंग टाळा."
    if rsi_val >= 70:
        return "Bear Call Spread (Profit Booking)", f"Sell {atm + step} CE + Buy {atm + step*3} CE", "Overbought — नवीन CE टाळा."
    if rsi_val <= 30:
        return "Bull Put Spread (Bounce Setup)", f"Sell {atm - step} PE + Buy {atm - step*3} PE", "Oversold — नवीन PE टाळा."
    if bull_score >= 75 and adx >= 25:
        return "Long Call (Aggressive Bullish)", f"Buy {atm} CE", "मजबूत ट्रेंड + Confluence Score."
    if bull_score >= 65:
        return "Bull Call Spread (Moderate Bullish)", f"Buy {atm} CE + Sell {atm + step*2} CE", "कमी खर्चाचा सुरक्षित पर्याय."
    if bear_score >= 75 and adx >= 25:
        return "Long Put (Aggressive Bearish)", f"Buy {atm} PE", "मजबूत मंदी + Confluence Score."
    if bear_score >= 65:
        return "Bear Put Spread (Moderate Bearish)", f"Buy {atm} PE + Sell {atm - step*2} PE", "कमी खर्चाचा सुरक्षित पर्याय."
    return "No Trade / Wait & Watch", "सध्या कोणतीही स्ट्राइक घेऊ नका", "स्पष्ट ट्रेंड नाही, Theta Decay चा धोका."


def get_index_options_summary(symbol="^NSEI", name="NIFTY", step=50):
    try:
        import yfinance as yf
        df = yf.download(symbol, period="5d", interval="15m", progress=False)
        if df is None or df.empty:
            return f"⚠️ सध्या {name} डेटा उपलब्ध नाही."
        if hasattr(df.columns, "levels"):
            df.columns = [c[0] for c in df.columns]

        close = df["Close"].dropna()
        high = df["High"].dropna()
        low = df["Low"].dropna()
        spot = round(float(close.iloc[-1]), 2)
        atm_strike = round(spot / step) * step

        ema9 = float(close.ewm(span=9, adjust=False).mean().iloc[-1])
        ema21 = float(close.ewm(span=21, adjust=False).mean().iloc[-1])
        ema50 = float(close.ewm(span=50, adjust=False).mean().iloc[-1])

        delta = close.diff()
        gain = delta.clip(lower=0).rolling(14).mean()
        loss = (-delta.clip(upper=0)).rolling(14).mean()
        rs = gain / loss.replace(0, float("nan"))
        rsi_series = 100 - (100 / (1 + rs))
        rsi_val = round(float(rsi_series.iloc[-1]), 1) if not rsi_series.dropna().empty else 50.0

        adx = calculate_adx(high, low, close, 14)
        vix = get_india_vix()
        expiry_note = get_expiry_warning(name)
        recent_high = round(float(high.tail(20).max()), 2)
        recent_low = round(float(low.tail(20).min()), 2)
        prev_close = float(close.iloc[-2])

        bull_score, bear_score = 0, 0
        if ema9 > ema21: bull_score += 25
        else: bear_score += 25
        if spot > ema50: bull_score += 20
        else: bear_score += 20
        if 55 <= rsi_val < 70: bull_score += 25
        elif 30 < rsi_val <= 45: bear_score += 25
        if spot > prev_close: bull_score += 15
        else: bear_score += 15
        if spot >= (recent_low + (recent_high - recent_low) * 0.6): bull_score += 15
        elif spot <= (recent_low + (recent_high - recent_low) * 0.4): bear_score += 15

        strat_name, strat_strikes, strat_reason = select_option_strategy(
            name, atm_strike, step, bull_score, bear_score, adx, vix, rsi_val
        )
        overall_bias = 'BULLISH' if bull_score >= 70 else 'BEARISH' if bear_score >= 70 else 'NEUTRAL'
        _, corr_note = get_multi_index_confirmation(name, overall_bias)
        vix_txt = f"{vix}" if vix is not None else "N/A"

        msg = (
            f"📊 *{name} OPTIONS (15m)*\n"
            f"• Spot: *{spot}* | ATM: *{atm_strike}*\n"
            f"• Sup: *{recent_low}* | Res: *{recent_high}*\n"
            f"• RSI: *{rsi_val}* | ADX: *{adx}* | VIX: *{vix_txt}*\n"
            f"• Score — Bull: *{bull_score}* | Bear: *{bear_score}*\n"
            f"• 🔗 *Correlation:* {corr_note}\n"
            f"• 🎯 *बेस्ट स्ट्रॅटेजी:* {strat_name}\n"
            f"• 📌 *Strikes:* `{strat_strikes}`\n"
            f"• 💡 *कारण:* {strat_reason}"
        )
        if expiry_note:
            msg += f"\n{expiry_note}"
        return msg
    except Exception as e:
        return f"⚠️ {name} डेटा एरर: {str(e)}"


def check_mtf_confirmation(symbol, bias):
    if not STATE.get('mtf_filter_enabled', True):
        return True, 'MTF OFF'
    m15 = feed.get(symbol, interval='15m', range_='10d')
    if not m15 or m15['ema9'] is None or m15['ema20'] is None:
        return True, '15m N/A'
    if bias == 'BULLISH' and m15['ema9'] >= m15['ema20']:
        return True, '15m BULLISH'
    if bias == 'BEARISH' and m15['ema9'] <= m15['ema20']:
        return True, '15m BEARISH'
    return False, "15m conflict"


def ai_second_opinion(item, nifty_regime):
    if not STATE.get('ai_filter_enabled', True):
        return True, 'AI filter OFF'
    m, t = item['market'], item['technical']
    news_txt = '; '.join(f"{n['sentiment']}: {n['title'][:80]}" for n in item['news'][:2]) or 'No direct news'
    prompt = (
        f"Intraday NSE risk filter. NIFTY 15m: {nifty_regime}. Stock: {item['symbol']} {t['bias']} Score:{t['score']}/100. "
        f"Price:{m['price']:.2f} RSI:{round(m['rsi'],1) if m['rsi'] else 'NA'} Vol:{m['volratio']:.2f}x. "
        f"News: {news_txt}. Reply starting with APPROVE or SKIP + 1-line Marathi reason."
    )
    try:
        txt = ask_ai(prompt, timeout=18)
        return (not txt.upper().startswith('SKIP')), txt[:200]
    except Exception:
        return True, 'AI unavailable (fallback)'


def news_scan():
    fresh = []
    for url in RSS:
        try:
            parsed = feedparser.parse(url)
            for entry in parsed.entries[:30]:
                title = getattr(entry, 'title', '').strip()
                key = re.sub(r'\s+', ' ', title.lower())
                if not title or key in STATE['seen']:
                    continue
                STATE['seen'].add(key)
                low = title.lower()
                p = sum(word in low for word in POS)
                n = sum(word in low for word in NEG)
                sentiment = 'POSITIVE' if p > n else 'NEGATIVE' if n > p else 'NEUTRAL'
                impact = 'HIGH' if abs(p - n) >= 2 or any(x in low for x in ['rbi', 'fed', 'war', 'tariff', 'oil', 'crude', 'rupee', 'inflation', 'cpi']) else 'MEDIUM' if p != n else 'LOW'
                mapped = [s for s in SYMBOLS if re.search(r'\b' + re.escape(s[:-3].replace('&', '')) + r'\b', low)]
                item = {'title': title, 'link': getattr(entry, 'link', ''), 'sentiment': sentiment, 'impact': impact, 'symbols': mapped, 'published': getattr(entry, 'published', '')}
                fresh.append(item)
                STATE['news'].append(item)
        except Exception as exc:
            log.warning('News feed failed: %s', exc)
    STATE['news'] = STATE['news'][-1000:]
    return fresh


def analyze(m):
    score, reasons = 0, []
    if m['ema9'] > m['ema20']: score += 15; reasons.append('EMA9>EMA20')
    else: score -= 15; reasons.append('EMA9<EMA20')
    if m['ema20'] > m['ema50']: score += 15; reasons.append('EMA20>EMA50')
    else: score -= 15; reasons.append('EMA20<EMA50')
    if m['rsi'] is not None and 52 <= m['rsi'] <= 68: score += 10; reasons.append('RSI+')
    elif m['rsi'] is not None and 32 <= m['rsi'] <= 45: score -= 10; reasons.append('RSI-')
    breakout, breakdown = m['price'] > m['high20'], m['price'] < m['low20']
    if breakout: score += 30; reasons.append('20-bar breakout')
    if breakdown: score -= 30; reasons.append('20-bar breakdown')
    if m['volratio'] >= 1.5: score += 20 if score >= 0 else -20; reasons.append('Volume OK')
    bias = 'BULLISH' if score >= 55 else 'BEARISH' if score <= -55 else 'NEUTRAL'
    return {'raw': score, 'score': min(100, abs(score)), 'bias': bias, 'breakout': breakout, 'breakdown': breakdown, 'reasons': reasons}


def open_paper_trade(symbol, market, tech, strategy, ai_note='', mtf_note=''):
    reset_day_if_needed()
    if STATE['daily_locked'] or symbol in STATE['active'] or not market['atr'] or market['atr'] <= 0:
        return None
    direction = 'BUY' if tech['bias'] == 'BULLISH' else 'SELL' if tech['bias'] == 'BEARISH' else None
    if not direction:
        return None
    entry = float(market['price'])
    distance = max(float(market['atr']) * 1.5, entry * 0.003)
    stop = entry - distance if direction == 'BUY' else entry + distance
    target = entry + 2 * distance if direction == 'BUY' else entry - 2 * distance
    risk_cash = max(0, float(STATE['capital'])) * RISK_PER_TRADE
    qty = min(int(risk_cash / distance), int((float(STATE['capital']) * 0.25) / entry)) if distance and entry > 0 else 0
    if qty < 1:
        return None
    trade = {
        'id': f"{symbol}-{datetime.now(IST).strftime('%Y%m%d%H%M%S')}",
        'symbol': symbol, 'direction': direction, 'strategy': strategy,
        'entry': round(entry, 2), 'stop': round(stop, 2), 'initial_stop': round(stop, 2),
        'target': round(target, 2), 'quantity': qty, 'risk_cash': round(qty * distance, 2),
        'best_price': round(entry, 2), 'break_even': False, 'be_alerted': False,
        'opened_at': datetime.now(IST).isoformat(), 'status': 'OPEN', 'score': tech['score'],
        'ai_note': ai_note, 'mtf_note': mtf_note,
    }
    STATE['active'][symbol] = trade
    save_state()
    return trade


def update_paper_trades(market_data, force_squareoff=False):
    reset_day_if_needed()
    closed, be_events, changed = [], [], False
    for symbol, trade in list(STATE['active'].items()):
        m = market_data.get(symbol)
        if not m:
            continue
        entry, old_stop = float(trade['entry']), float(trade['stop'])
        atr_val, direction, price = float(m.get('atr') or 0), trade['direction'], float(m['price'])
        trade.setdefault('best_price', entry)
        trade.setdefault('break_even', False)
        trade.setdefault('be_alerted', False)
        exit_price, reason = None, None
        if force_squareoff:
            exit_price, reason = price, 'AUTO SQUARE-OFF (3:15 PM)'
        elif direction == 'BUY':
            trade['best_price'] = max(float(trade['best_price']), float(m['bar_high']))
            risk = entry - float(trade.get('initial_stop', old_stop))
            if risk > 0 and trade['best_price'] >= entry + risk and not trade['break_even']:
                trade['stop'] = max(float(trade['stop']), entry)
                trade['break_even'] = True; changed = True
                if not trade['be_alerted']:
                    trade['be_alerted'] = True; be_events.append(dict(trade))
            if trade['break_even'] and atr_val > 0:
                trailing = trade['best_price'] - atr_val
                if trailing > float(trade['stop']):
                    trade['stop'] = round(trailing, 2); changed = True
            if float(m['bar_low']) <= float(trade['stop']): exit_price, reason = float(trade['stop']), 'TRAILING / STOP LOSS'
            elif float(m['bar_high']) >= float(trade['target']): exit_price, reason = float(trade['target']), 'TARGET'
        else:
            trade['best_price'] = min(float(trade['best_price']), float(m['bar_low']))
            risk = float(trade.get('initial_stop', old_stop)) - entry
            if risk > 0 and trade['best_price'] <= entry - risk and not trade['break_even']:
                trade['stop'] = min(float(trade['stop']), entry)
                trade['break_even'] = True; changed = True
                if not trade['be_alerted']:
                    trade['be_alerted'] = True; be_events.append(dict(trade))
            if trade['break_even'] and atr_val > 0:
                trailing = trade['best_price'] + atr_val
                if trailing < float(trade['stop']):
                    trade['stop'] = round(trailing, 2); changed = True
            if float(m['bar_high']) >= float(trade['stop']): exit_price, reason = float(trade['stop']), 'TRAILING / STOP LOSS'
            elif float(m['bar_low']) <= float(trade['target']): exit_price, reason = float(trade['target']), 'TARGET'

        if exit_price is not None:
            qty = int(trade['quantity'])
            pnl = (exit_price - entry) * qty if direction == 'BUY' else (entry - exit_price) * qty
            trade['exit'] = round(exit_price, 2)
            trade['pnl'] = round(pnl, 2)
            trade['reason'] = reason
            trade['closed_at'] = datetime.now(IST).isoformat()
            trade['status'] = 'CLOSED'
            STATE['capital'] = round(float(STATE['capital']) + pnl, 2)
            STATE['daily_pnl'] = round(float(STATE['daily_pnl']) + pnl, 2)
            if STATE['daily_pnl'] <= -(STARTING_CAPITAL * MAX_DAILY_LOSS):
                STATE['daily_locked'] = True
            STATE['trades'].append(trade)
            del STATE['active'][symbol]
            closed.append(trade)
            changed = True
    if changed:
        save_state()
    return closed, be_events


def monitor_active_trades():
    if not STATE['active']:
        return [], []
    md = {}
    for sym in list(STATE['active'].keys()):
        m = feed.get(sym, interval='5m', range_='5d')
        if m:
            md[sym] = m
    return update_paper_trades(md, force_squareoff=is_squareoff_time())


def scan():
    reset_day_if_needed()
    new_news = news_scan()
    regime, _ = get_nifty_regime()
    md, opps = {}, []
    for sym in SYMBOLS:
        m = feed.get(sym, interval='5m', range_='5d')
        if not m:
            continue
        md[sym] = m
        tech = analyze(m)
        if tech['bias'] != 'NEUTRAL':
            rel_news = [n for n in STATE['news'][-200:] if sym in n.get('symbols', [])]
            opps.append({'symbol': sym, 'market': m, 'technical': tech, 'news': rel_news})
    opps.sort(key=lambda x: x['technical']['score'], reverse=True)
    STATE['opportunities'] = opps[:20]
    STATE['last_scan'] = {
        'time': datetime.now(IST).strftime('%H:%M IST'),
        'regime': regime,
        'top': [{'symbol': o['symbol'], 'bias': o['technical']['bias'], 'score': o['technical']['score']} for o in opps[:5]],
        'total_opps': len(opps),
    }
    closed, be_events = update_paper_trades(md, force_squareoff=is_squareoff_time())
    opened = []
    if STATE.get('auto_enabled') and not STATE['daily_locked'] and not is_squareoff_time():
        for item in opps[:10]:
            if len(STATE['active']) >= MAX_ACTIVE_TRADES:
                break
            sym = item['symbol']
            if sym in STATE['active'] or item['technical']['score'] < 65:
                continue
            ok_mtf, mtf_note = check_mtf_confirmation(sym, item['technical']['bias'])
            if not ok_mtf:
                continue
            ok_ai, ai_note = ai_second_opinion(item, regime)
            if not ok_ai:
                continue
            t = open_paper_trade(sym, item['market'], item['technical'], 'AUTO V9', ai_note, mtf_note)
            if t:
                opened.append(t)
    save_state()
    return new_news, opps, opened, closed, be_events, [], regime


async def chat(update, context):
    latest = STATE.get('last_scan') or {}
    user_msg = update.message.text or ""
    prompt = f"तू Mahakali Supreme V9 आहेस. मराठीत थोडक्यात व अचूक उत्तर दे.\nमार्केट डेटा: {latest}\nप्रश्न: {user_msg}"
    try:
        answer = await asyncio.to_thread(ask_ai, prompt, 25)
    except Exception as e:
        answer = f"AI उत्तर सध्या उपलब्ध नाही. ({str(e)[:120]})"
    await update.message.reply_text(answer[:4000])


async def monitor_cycle():
    try:
        closed, be_events = await asyncio.to_thread(monitor_active_trades)
        for t in be_events:
            await send(f"🔒 BREAK-EVEN LOCKED (+1R)\n{t['symbol']} {t['direction']}\nSL आता Entry (₹{t['entry']}) वर लॉक केला आहे.")
        for trade in closed:
            log_to_journal(trade)
            icon = '✅' if trade['pnl'] > 0 else '❌'
            await send(f"{icon} PAPER TRADE CLOSED ({trade['reason']})\n{trade['symbol']} {trade['direction']}\nEntry: ₹{trade['entry']} → Exit: ₹{trade['exit']}\nPnL: {money(trade['pnl'])}\nनवीन भांडवल: {money(STATE['capital'])}")
    except Exception as e:
        log.warning('Monitor cycle failed: %s', e)


async def scan_cycle():
    if not market_open():
        return
    try:
        _, _, opened, closed, be_events, _, _ = await asyncio.to_thread(scan)
        for t in opened:
            await send(f"🚀 *NEW AUTO PAPER TRADE ({t['strategy']})*\n{t['symbol']} {t['direction']} | Qty: {t['quantity']}\nEntry: ₹{t['entry']} | SL: ₹{t['stop']} | Target: ₹{t['target']}\nAI: {t.get('ai_note', '')}")
        for t in be_events:
            await send(f"🔒 BREAK-EVEN LOCKED (+1R): {t['symbol']} SL @ ₹{t['entry']}")
        for trade in closed:
            log_to_journal(trade)
            icon = '✅' if trade['pnl'] > 0 else '❌'
            await send(f"{icon} PAPER TRADE CLOSED ({trade['reason']})\n{trade['symbol']} {trade['direction']} | PnL: {money(trade['pnl'])}")
    except Exception as e:
        log.warning('Scan cycle failed: %s', e)


async def options_auto_cycle():
    if not market_open():
        return
    indices = [
        ('^NSEI', 'NIFTY', 50),
        ('^NSEBANK', 'BANKNIFTY', 100),
        ('^BSESN', 'SENSEX', 100),
        ('NIFTY_FIN_SERVICE.NS', 'FINNIFTY', 50),
    ]
    for symbol, name, step in indices:
        try:
            res = await asyncio.to_thread(get_index_options_summary, symbol, name, step)
            if 'Aggressive' in res or 'Spread' in res or 'Long Strangle' in res:
                await send(f"🔥 *ऑटो ऑप्शन सिग्नल सापडला!*\n\n{res}")
        except Exception as e:
            log.warning('Auto option scan failed for %s: %s', name, e)


async def daily_summary_cycle():
    reset_day_if_needed()
    active_txt = "\n".join(f"• {t['symbol']} {t['direction']} | Entry: ₹{t['entry']} | SL: ₹{t['stop']}" for t in STATE['active'].values()) or "कोणताही चालू ट्रेड नाही."
    await send(f"📋 *आजचा फायनल ऑटो रिपोर्ट ({STATE['daily_date']})*\n• भांडवल: {money(STATE['capital'])}\n• आजचा PnL: {money(STATE['daily_pnl'])}\n• चालू ट्रेड्स ({len(STATE['active'])}):\n{active_txt}")


async def weekly_ai_audit_cycle():
    try:
        if not JOURNAL_FILE.exists():
            return
        journal = json.loads(JOURNAL_FILE.read_text(encoding='utf-8'))
        if not journal:
            return
        prompt = f"तू Mahakali Supreme V9 चा Trading Auditor आहेस. खालील ट्रेड्सचे विश्लेषण करून मराठीत ४-५ बुलेट्समध्ये सांग की कोणती स्ट्रॅटेजी चांगली चालली आणि काय सुधारावे:\n{json.dumps(journal[-30:], ensure_ascii=False)}"
        report = await asyncio.to_thread(ask_ai, prompt, 25)
        await send(f"🧠 *वीकली AI ऑडिट रिपोर्ट*\n\n{report[:3500]}")
    except Exception as e:
        log.warning("Weekly AI audit failed: %s", e)


web = Flask(__name__)


@web.route('/')
def dashboard():
    reset_day_if_needed()
    capital = STATE.get('capital', STARTING_CAPITAL)
    pnl = STATE.get('daily_pnl', 0.0)
    pnl_color = '#00e676' if pnl >= 0 else '#ff5252'
    auto_txt = 'ON' if STATE.get('auto_enabled') else 'OFF'
    ai_txt = 'ON' if STATE.get('ai_filter_enabled') else 'OFF'
    mtf_txt = 'ON' if STATE.get('mtf_filter_enabled') else 'OFF'
    last_scan = STATE.get('last_scan') or {}
    regime = last_scan.get('regime', 'N/A') if isinstance(last_scan, dict) else 'N/A'

    active_rows = "".join(
        f"""<div class="card trade-card"><div class="row"><span class="sym">{t.get('symbol')}</span><span class="badge" style="background:{'#00e676' if t.get('direction')=='BUY' else '#ff5252'}22;color:{'#00e676' if t.get('direction')=='BUY' else '#ff5252'};">{t.get('direction')}</span></div><div class="details"><div>Entry: <b>₹{t.get('entry')}</b></div><div>SL: <b>₹{t.get('stop')}</b></div><div>Target: <b>₹{t.get('target')}</b></div><div>Qty: <b>{t.get('quantity')}</b></div></div></div>"""
        for t in STATE.get('active', {}).values()
    ) or '<div class="empty">सध्या कोणताही चालू ट्रेड नाही.</div>'

    opps_rows = "".join(
        f"""<div class="opp-row"><span>{o.get('symbol','').replace('.NS','')}</span><span style="color:{'#00e676' if o.get('technical',{}).get('bias')=='BULLISH' else '#ff5252'};font-weight:bold;">{o.get('technical',{}).get('bias')} ({o.get('technical',{}).get('score',0)}/100)</span></div>"""
        for o in STATE.get('opportunities', [])[:6]
    ) or '<div class="empty">पुढच्या स्कॅनची वाट पाहत आहे...</div>'

    now_str = datetime.now(IST).strftime('%d %b %Y, %I:%M %p IST')
    return f"""<!DOCTYPE html><html lang="mr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><meta http-equiv="refresh" content="30"><title>Mahakali Supreme V9</title><style>*{{box-sizing:border-box;margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif}}body{{background:#0d1117;color:#e6edf3;padding:14px;max-width:480px;margin:auto}}.header{{margin-bottom:14px}}.title{{font-size:19px;font-weight:700;color:#ffd700}}.sub{{font-size:11px;color:#8b949e}}.live-dot{{height:9px;width:9px;background:#00e676;border-radius:50%;display:inline-block;margin-right:5px;box-shadow:0 0 8px #00e676}}.grid{{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:12px}}.card{{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:12px}}.label{{font-size:11px;color:#8b949e;margin-bottom:4px}}.val{{font-size:18px;font-weight:700}}.status-bar{{display:flex;justify-content:space-between;background:#161b22;border:1px solid #30363d;border-radius:10px;padding:10px 12px;font-size:12px;margin-bottom:14px}}.sec-title{{font-size:14px;font-weight:600;margin:14px 0 8px;color:#c9d1d9}}.trade-card{{margin-bottom:8px}}.row{{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}}.sym{{font-weight:700;font-size:15px}}.badge{{padding:2px 8px;border-radius:6px;font-size:11px;font-weight:700}}.details{{display:grid;grid-template-columns:1fr 1fr;gap:6px;font-size:12px;color:#8b949e}}.details b{{color:#e6edf3}}.opp-row{{display:flex;justify-content:space-between;padding:9px 12px;background:#161b22;border:1px solid #30363d;border-radius:8px;margin-bottom:6px;font-size:13px}}.empty{{text-align:center;color:#8b949e;font-size:12px;padding:14px;background:#161b22;border-radius:10px;border:1px dashed #30363d}}.footer{{text-align:center;font-size:11px;color:#6e7681;margin-top:16px}}</style></head><body><div class="header"><div class="title">🔱 Mahakali Supreme V9</div><div class="sub"><span class="live-dot"></span>Full Auto Mode • {now_str}</div></div><div class="grid"><div class="card"><div class="label">Paper भांडवल</div><div class="val">₹{capital:,.2f}</div></div><div class="card"><div class="label">आजचा PnL</div><div class="val" style="color:{pnl_color};">₹{pnl:,.2f}</div></div></div><div class="status-bar"><div>Auto: <b style="color:#00e676;">{auto_txt}</b></div><div>AI: <b>{ai_txt}</b></div><div>MTF: <b>{mtf_txt}</b></div><div>NIFTY: <b>{regime}</b></div></div><div class="sec-title">चालू पेपर ट्रेड्स ({len(STATE.get('active', {}))})</div>{active_rows}<div class="sec-title">टॉप स्टॉक्स संधी</div>{opps_rows}<div class="footer">दर ३० सेकंदांनी ऑटो-रिफ्रेश • Paper Trading Only</div></body></html>"""


def run_web():
    web.run(host='0.0.0.0', port=int(os.getenv('PORT', '10000')))


def main():
    global tg_app
    threading.Thread(target=run_web, daemon=True).start()
    if not TOKEN:
        raise RuntimeError('TELEGRAM_BOT_TOKEN is missing!')
    tg_app = ApplicationBuilder().token(TOKEN).build()
    tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))

    scheduler = AsyncIOScheduler(timezone=IST)
    scheduler.add_job(monitor_cycle, 'interval', seconds=60)
    scheduler.add_job(scan_cycle, 'interval', minutes=5)
    scheduler.add_job(options_auto_cycle, 'interval', minutes=15)
    scheduler.add_job(daily_summary_cycle, 'cron', day_of_week='mon-fri', hour=15, minute=20)
    scheduler.add_job(weekly_ai_audit_cycle, 'cron', day_of_week='fri', hour=15, minute=45)

    async def post_init(app):
        scheduler.start()
        await send(
            "🔱 *Mahakali Supreme V9 — FULL AUTO MODE चालू!*\n"
            "• स्टॉक्स स्कॅन + ऑटो पेपर ट्रेड: दर ५ मिनिटांनी\n"
            "• ऑप्शन अलर्ट्स (VIX + ADX + Strategy + Correlation): दर १५ मिनिटांनी\n"
            "• SL / Target मॉनिटर: दर १ मिनिटांनी\n"
            "• डेली रिपोर्ट: दुपारी ३:२० | वीकली AI ऑडिट: शुक्रवारी ३:४५ वा."
        )
        if market_open():
            await scan_cycle()
            await options_auto_cycle()

    tg_app.post_init = post_init
    asyncio.set_event_loop(asyncio.new_event_loop())
    tg_app.run_polling(drop_pending_updates=True)


if __name__ == '__main__':
    main()
    
