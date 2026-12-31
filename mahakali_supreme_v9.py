"""MAHAKALI SUPREME V9 - Multi-Timeframe + Hybrid AI Filter + Live Exit Monitor.
Research/alert/paper mode ONLY. No broker connection and no real orders.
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
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

IST = pytz.timezone('Asia/Kolkata')
TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '').strip()
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '').strip()
AI_URL = os.getenv('AI_URL', 'https://text.pollinations.ai/').strip()
STARTING_CAPITAL = float(os.getenv('STARTING_CAPITAL', '100000'))
RISK_PER_TRADE = float(os.getenv('RISK_PER_TRADE', '0.01'))
MAX_DAILY_LOSS = float(os.getenv('MAX_DAILY_LOSS', '0.03'))
MAX_ACTIVE_TRADES = int(os.getenv('MAX_ACTIVE_TRADES', '3'))
AI_FILTER_ENABLED = os.getenv('AI_FILTER_ENABLED', 'true').lower() in ('1', 'true', 'yes', 'on')
MTF_FILTER_ENABLED = os.getenv('MTF_FILTER_ENABLED', 'true').lower() in ('1', 'true', 'yes', 'on')
STATE_FILE = Path(os.getenv('STATE_FILE', 'mahakali_v9_state.json'))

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


def ask_ai(prompt, timeout=20):
    # 1. Pahile Gemini try kar
    if GEMINI_API_KEY:
        models_to_try = [
            "gemini-flash-latest",
            "gemini-2.5-flash-lite",
            "gemini-3-flash-preview",
        ]
        for model in models_to_try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
            try:
                r = requests.post(
                    url,
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                    timeout=timeout,
                    headers={"Content-Type": "application/json"}
                )
                if r.status_code == 200:
                    data = r.json()
                    return data['candidates'][0]['content']['parts'][0]['text'].strip()
            except Exception:
                continue

    # 2. Gemini busy aslyas direct Groq (Superfast + High Free Limit)
    groq_key = os.getenv('GROQ_API_KEY', '').strip()
    if groq_key:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {groq_key}",
                    "Content-Type": "application/json"
                },
                json={
                    "model": "llama-3.3-70b-versatile",
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.4
                },
                timeout=timeout
            )
            if r.status_code == 200:
                return r.json()["choices"][0]["message"]["content"].strip()
        except Exception as e:
            log.warning("Groq failed: %s", e)

    raise RuntimeError("Sadhya Gemini ani Groq donhi busy aahet. Krupaya thodya velane prayatna kara.")
    

def get_index_options_summary(symbol="^NSEI", name="NIFTY", step=50):
  """Yahoo Finance वापरून Nifty/BankNifty/Sensex/FinNifty साठी Confluence Score आणि CE/PE कल देतो."""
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

    # Indicators
    ema9 = float(close.ewm(span=9, adjust=False).mean().iloc[-1])
    ema21 = float(close.ewm(span=21, adjust=False).mean().iloc[-1])
    ema50 = float(close.ewm(span=50, adjust=False).mean().iloc[-1])

    delta = close.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, float("nan"))
    rsi_series = 100 - (100 / (1 + rs))
    rsi = (
        round(float(rsi_series.iloc[-1]), 1)
        if not rsi_series.dropna().empty
        else 50.0
    )

    recent_high = round(float(high.tail(20).max()), 2)
    recent_low = round(float(low.tail(20).min()), 2)
    prev_close = float(close.iloc[-2])

    # Confluence Score (Bullish vs Bearish)
    bull_score = 0
    bear_score = 0

    if ema9 > ema21:
      bull_score += 25
    else:
      bear_score += 25

    if spot > ema50:
      bull_score += 20
    else:
      bear_score += 20

    if 55 <= rsi < 70:
      bull_score += 25
    elif 30 < rsi <= 45:
      bear_score += 25

    if spot > prev_close:
      bull_score += 15
    else:
      bear_score += 15

    if spot >= (recent_low + (recent_high - recent_low) * 0.6):
      bull_score += 15
    elif spot <= (recent_low + (recent_high - recent_low) * 0.4):
      bear_score += 15

    # Final Signal
    if rsi >= 70:
      bias = "OVERBOUGHT ⚠️ (नवीन CE टाळा, Profit Book करा)"
      plan = f"Resistance: {recent_high}"
      score_txt = f"Bullish Strength: {bull_score}/100"
    elif rsi <= 30:
      bias = "OVERSOLD ⚠️ (नवीन PE टाळा, Bounce ची शक्यता)"
      plan = f"Support: {recent_low}"
      score_txt = f"Bearish Strength: {bear_score}/100"
    elif bull_score >= 75:
      bias = f"STRONG BULLISH 🟢 ({atm_strike} CE साठी अनुकूल)"
      plan = f"स्टॉपलॉस: {recent_low} च्या खाली | लक्ष: {recent_high}"
      score_txt = f"Confluence Score: {bull_score}/100"
    elif bear_score >= 75:
      bias = f"STRONG BEARISH 🔴 ({atm_strike} PE साठी अनुकूल)"
      plan = f"स्टॉपलॉस: {recent_high} च्या वर | लक्ष: {recent_low}"
      score_txt = f"Confluence Score: {bear_score}/100"
    else:
      bias = "SIDEWAYS ⚪ (ट्रेड टाळा / Wait & Watch)"
      plan = "Theta Decay मुळे सध्या ऑप्शन बाइंग जोखमीचे आहे."
      score_txt = f"Bull: {bull_score} | Bear: {bear_score}"

    return (
        f"📊 *{name} OPTIONS (15m)*\n"
        f"• Spot: *{spot}* | ATM: *{atm_strike}*\n"
        f"• Sup: *{recent_low}* | Res: *{recent_high}*\n"
        f"• RSI: *{rsi}* | EMA9/21: *{round(ema9,1)}* / *{round(ema21,1)}*\n"
        f"• {score_txt}\n"
        f"• कल: *{bias}*\n"
        f"• सल्ला: {plan}"
    )
  except Exception as e:
    return f"⚠️ {name} डेटा एरर: {str(e)}"
      
        
        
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
        'auto_enabled': False,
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
    return False, f"15m conflict ({'EMA9>EMA20' if m15['ema9'] > m15['ema20'] else 'EMA9<EMA20'})"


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
    except Exception as exc:
        log.warning('AI filter unavailable: %s', exc)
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
    if m['ema9'] > m['ema20']:
        score += 15; reasons.append('EMA9>EMA20')
    else:
        score -= 15; reasons.append('EMA9<EMA20')
    if m['ema20'] > m['ema50']:
        score += 15; reasons.append('EMA20>EMA50')
    else:
        score -= 15; reasons.append('EMA20<EMA50')
    if m['rsi'] is not None and 52 <= m['rsi'] <= 68:
        score += 10; reasons.append('RSI+')
    elif m['rsi'] is not None and 32 <= m['rsi'] <= 45:
        score -= 10; reasons.append('RSI-')
    breakout = m['price'] > m['high20']
    breakdown = m['price'] < m['low20']
    if breakout:
        score += 30; reasons.append('20-bar breakout')
    if breakdown:
        score -= 30; reasons.append('20-bar breakdown')
    if m['volratio'] >= 1.5:
        score += 20 if score >= 0 else -20; reasons.append('Volume OK')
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
        atr_value, direction, price = float(m.get('atr') or 0), trade['direction'], float(m['price'])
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
            if trade['break_even'] and atr_value > 0:
                trailing = trade['best_price'] - atr_value
                if trailing > float(trade['stop']):
                    trade['stop'] = round(trailing, 2); changed = True
            if float(m['bar_low']) <= float(trade['stop']):
                exit_price, reason = float(trade['stop']), 'TRAILING / STOP LOSS'
            elif float(m['bar_high']) >= float(trade['target']):
                exit_price, reason = float(trade['target']), 'TARGET'
        else:
            trade['best_price'] = min(float(trade['best_price']), float(m['bar_low']))
            risk = float(trade.get('initial_stop', old_stop)) - entry
            if risk > 0 and trade['best_price'] <= entry - risk and not trade['break_even']:
                trade['stop'] = min(float(trade['stop']), entry)
                trade['break_even'] = True; changed = True
                if not trade['be_alerted']:
                    trade['be_alerted'] = True; be_events.append(dict(trade))
            if trade['break_even'] and atr_value > 0:
                trailing = trade['best_price'] + atr_value
                if trailing < float(trade['stop']):
                    trade['stop'] = round(trailing, 2); changed = True
            if float(m['bar_high']) >= float(trade['stop']):
                exit_price, reason = float(trade['stop']), 'TRAILING / STOP LOSS'
            elif float(m['bar_low']) <= float(trade['target']):
                exit_price, reason = float(trade['target']), 'TARGET'
        if exit_price is None:
            continue
        points = exit_price - entry if direction == 'BUY' else entry - exit_price
        pnl = round(points * trade['quantity'], 2)
        trade.update({'status': 'CLOSED', 'exit': round(exit_price, 2), 'closed_at': datetime.now(IST).isoformat(), 'reason': reason, 'pnl': pnl})
        STATE['capital'] = round(STATE['capital'] + pnl, 2)
        STATE['daily_pnl'] = round(STATE['daily_pnl'] + pnl, 2)
        STATE['trades'].append(trade)
        del STATE['active'][symbol]
        closed.append(trade); changed = True
    if STATE['daily_pnl'] <= -STARTING_CAPITAL * MAX_DAILY_LOSS:
        STATE['daily_locked'] = True
    if changed or closed:
        save_state()
    return closed, be_events


def monitor_active_trades():
    if not STATE.get('active') or not market_open():
        return [], []
    markets = {}
    for symbol in list(STATE['active'].keys()):
        m = feed.get(symbol)
        if m:
            markets[symbol] = m
    return update_paper_trades(markets, force_squareoff=is_squareoff_time())


def scan():
    new_news = news_scan()
    nifty_regime, _ = get_nifty_regime()
    markets, opportunities = {}, []
    for symbol in SYMBOLS:
        m = feed.get(symbol)
        if not m:
            continue
        markets[symbol] = m
        tech = analyze(m)
        relevant = [n for n in new_news if symbol in n['symbols']]
        positive = any(n['sentiment'] == 'POSITIVE' and n['impact'] != 'LOW' for n in relevant)
        negative = any(n['sentiment'] == 'NEGATIVE' and n['impact'] != 'LOW' for n in relevant)
        strategies = []
        if positive and tech['breakout'] and m['volratio'] >= 1.2:
            strategies.append(('NEWS_BREAKOUT', min(95, tech['score'] + 15)))
        if negative and tech['breakdown'] and m['volratio'] >= 1.2:
            strategies.append(('NEWS_BREAKDOWN', min(95, tech['score'] + 15)))
        if tech['score'] >= 55:
            strategies.append(('MOMENTUM', tech['score']))
        if strategies:
            opportunities.append({'symbol': symbol, 'market': m, 'technical': tech, 'news': relevant, 'strategies': strategies, 'nifty_regime': nifty_regime})

    closed, be_events = update_paper_trades(markets, force_squareoff=is_squareoff_time())
    opened, skipped = [], []
    if market_open() and not is_squareoff_time() and not STATE['daily_locked']:
        for item in opportunities:
            if len(STATE['active']) >= MAX_ACTIVE_TRADES:
                break
            sym, tech = item['symbol'], item['technical']
            best_strat, best_score = max(item['strategies'], key=lambda x: x[1])
            if best_score < 60 or sym in STATE['active']:
                continue
            mtf_ok, mtf_note = check_mtf_confirmation(sym, tech['bias'])
            if not mtf_ok:
                skipped.append(f"{sym}: {mtf_note}"); continue
            ai_ok, ai_note = ai_second_opinion(item, nifty_regime)
            if not ai_ok:
                skipped.append(f"{sym}: AI SKIP - {ai_note}"); continue
            if STATE.get('auto_enabled', False):
                tr = open_paper_trade(sym, item['market'], tech, best_strat, ai_note=ai_note, mtf_note=mtf_note)
                if tr:
                    opened.append(tr)

    STATE['last_scan'] = {
        'time': datetime.now(IST).strftime('%H:%M IST'), 'nifty_regime': nifty_regime,
        'opportunities_count': len(opportunities),
        'top': [f"{o['symbol']} ({o['technical']['bias']} {o['technical']['score']})" for o in opportunities[:5]],
        'skipped': skipped[:5],
    }
    STATE['opportunities'] = opportunities[:10]
    save_state()
    return new_news, opportunities, opened, closed, be_events, skipped, nifty_regime


def money(x):
    return f"₹{x:,.2f}"


tg_app = None


async def send(text):
    if tg_app and CHAT_ID:
        try:
            await tg_app.bot.send_message(chat_id=CHAT_ID, text=text[:4000])
        except Exception as e:
            log.warning('Telegram send failed: %s', e)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🔱 MAHAKALI SUPREME V9 तयार आहे (Paper Mode ONLY).\nकमांड्स: /status /scan /ai_on /ai_off /mtf_on /mtf_off /auto_on /auto_off\nकिंवा थेट मराठीत प्रश्न विचारा!")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_day_if_needed()
    active_txt = "\n".join(f"• {t['symbol']} {t['direction']} | Entry: ₹{t['entry']} | SL: ₹{t['stop']} | T: ₹{t['target']}" for t in STATE['active'].values()) or "कोणताही चालू ट्रेड नाही."
    await update.message.reply_text(
        f"📊 स्थिती (Paper Mode)\nभांडवल: {money(STATE['capital'])}\nआजचा PnL: {money(STATE['daily_pnl'])}\n"
        f"Daily Lock: {'ON' if STATE['daily_locked'] else 'OFF'}\nAuto Trade: {'ON' if STATE['auto_enabled'] else 'OFF'}\n"
        f"AI Filter: {'ON' if STATE['ai_filter_enabled'] else 'OFF'} ({'Gemini' if GEMINI_API_KEY else 'Pollinations'})\n"
        f"MTF Filter: {'ON' if STATE['mtf_filter_enabled'] else 'OFF'}\n\nचालू ट्रेड्स ({len(STATE['active'])}):\n{active_txt}"
    )


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🔍 मार्केट स्कॅन सुरू आहे...")
    new_news, opps, opened, closed, be_events, skipped, regime = await asyncio.to_thread(scan)
    top_txt = "\n".join(f"• {o['symbol']} {o['technical']['bias']} ({o['technical']['score']}/100)" for o in opps[:5]) or "सध्या कोणताही स्ट्रॉंग सेटअप नाही."
    await update.message.reply_text(f"✅ स्कॅन पूर्ण | NIFTY 15m: {regime}\nनवीन बातम्या: {len(new_news)}\nटॉप संधी ({len(opps)}):\n{top_txt}")


async def cmd_ai_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE['ai_filter_enabled'] = True; save_state()
    await update.message.reply_text("🧠 Hybrid AI Filter: ON")


async def cmd_ai_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE['ai_filter_enabled'] = False; save_state()
    await update.message.reply_text("🧠 Hybrid AI Filter: OFF")


async def cmd_mtf_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE['mtf_filter_enabled'] = True; save_state()
    await update.message.reply_text("⏱ 15m MTF Filter: ON")


async def cmd_mtf_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE['mtf_filter_enabled'] = False; save_state()
    await update.message.reply_text("⏱ 15m MTF Filter: OFF")


async def cmd_auto_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE['auto_enabled'] = True; save_state()
    await update.message.reply_text("🤖 Auto Paper Trading: ON")


async def cmd_auto_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE['auto_enabled'] = False; save_state()
    await update.message.reply_text("🤖 Auto Paper Trading: OFF")


async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    latest = STATE.get('last_scan') or {}
    user_msg = update.message.text or ""
    prompt = f"तू Mahakali Supreme V9 आहेस. मराठीत थोडक्यात व अचूक उत्तर दे.\nमार्केट डेटा: {latest}\nप्रश्न: {user_msg}"
    try:
        answer = await asyncio.to_thread(ask_ai, prompt, 25)
    except Exception as e:
        answer = f"AI उत्तर सध्या उपलब्ध नाही. (कारण: {str(e)[:150]})"
    await update.message.reply_text(answer[:4000])


web = Flask(__name__)


@web.route('/')
def health():
    return 'Mahakali Supreme V9 is running - MTF + AI + Live Exit Monitor'


def run_web():
    web.run(host='0.0.0.0', port=int(os.getenv('PORT', '10000')))


async def monitor_cycle():
    try:
        closed, be_events = await asyncio.to_thread(monitor_active_trades)
        for t in be_events:
            await send(f"🔒 BREAK-EVEN LOCKED (+1R)\n{t['symbol']} {t['direction']}\nSL आता Entry (₹{t['entry']}) वर लॉक केला आहे.")
        for trade in closed:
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
            await send(f"🚀 NEW PAPER TRADE ({t['strategy']})\n{t['symbol']} {t['direction']} | Qty: {t['quantity']}\nEntry: ₹{t['entry']} | SL: ₹{t['stop']} | Target: ₹{t['target']}\nAI: {t.get('ai_note', '')}")
        for t in be_events:
            await send(f"🔒 BREAK-EVEN LOCKED (+1R): {t['symbol']} SL @ ₹{t['entry']}")
        for trade in closed:
            icon = '✅' if trade['pnl'] > 0 else '❌'
            await send(f"{icon} PAPER TRADE CLOSED ({trade['reason']})\n{trade['symbol']} {trade['direction']} | PnL: {money(trade['pnl'])}")
    except Exception as e:
        log.warning('Scan cycle failed: %s', e)

async def cmd_options(update, context):
    await update.message.reply_text("⏳ Nifty Option Chain स्कॅन सुरू आहे...")
    res = get_nifty_options_summary()
    await update.message.reply_text(res)
    
def main():
    global tg_app
    threading.Thread(target=run_web, daemon=True).start()
    if not TOKEN:
        raise RuntimeError('TELEGRAM_BOT_TOKEN is missing!')
    tg_app = ApplicationBuilder().token(TOKEN).build()
    tg_app.add_handler(CommandHandler('start', cmd_start))
    tg_app.add_handler(CommandHandler('status', cmd_status))
    tg_app.add_handler(CommandHandler('scan', cmd_scan))
    tg_app.add_handler(CommandHandler('ai_on', cmd_ai_on))
    tg_app.add_handler(CommandHandler('ai_off', cmd_ai_off))
    tg_app.add_handler(CommandHandler('mtf_on', cmd_mtf_on))
    tg_app.add_handler(CommandHandler('mtf_off', cmd_mtf_off))
    tg_app.add_handler(CommandHandler('auto_on', cmd_auto_on))
    tg_app.add_handler(CommandHandler('auto_off', cmd_auto_off))
    tg_app.add_handler(CommandHandler('options', cmd_options))

    tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))
    scheduler = AsyncIOScheduler(timezone=IST)
    scheduler.add_job(monitor_cycle, 'interval', seconds=60)
    scheduler.add_job(scan_cycle, 'interval', minutes=5)

   
       
       
    async def post_init(app):
        scheduler.start()
        await send("🔱 Mahakali Supreme V9 Live! MTF + Hybrid AI + Live Exit Monitor चालू.")

    tg_app.post_init = post_init
    asyncio.set_event_loop(asyncio.new_event_loop())
    tg_app.run_polling(drop_pending_updates=True)
    

if __name__ == '__main__':
    main()
