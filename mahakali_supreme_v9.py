"""MAHAKALI SUPREME V9 - Multi-Timeframe + Hybrid AI Filter + Live Exit Monitor.
Research/alert/paper mode ONLY. No broker connection and no real orders.

Install: pip install python-telegram-bot apscheduler flask requests numpy pytz feedparser
Required env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Optional env:
  STARTING_CAPITAL=100000
  RISK_PER_TRADE=0.01
  MAX_DAILY_LOSS=0.03
  MAX_ACTIVE_TRADES=3
  AI_FILTER_ENABLED=true
  MTF_FILTER_ENABLED=true
  AUTO_SQUAREOFF_TIME=15:15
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
            log.exception('State file unreadable; starting with fresh paper journal')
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
    return float(_ema_all(values, period))


def _ema_all(values, period):
    alpha = 2 / (period + 1)
    value = float(values[0])
    for x in values[1:]:
        value = alpha * float(x) + (1 - alpha) * value
    return value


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
            rows = [
                (c, h, l, v or 0)
                for c, h, l, v in zip(q['close'], q['high'], q['low'], q['volume'])
                if c is not None and h is not None and l is not None
            ]
            if len(rows) < 55:
                return None
            closes = [float(x[0]) for x in rows]
            highs = [float(x[1]) for x in rows]
            lows = [float(x[2]) for x in rows]
            vols = [float(x[3]) for x in rows]
            avg_vol = float(np.mean(vols[-21:-1]))
            vol_ratio = vols[-1] / avg_vol if avg_vol > 0 else 0.0
            return {
                'symbol': symbol,
                'price': closes[-1],
                'high20': max(highs[-21:-1]),
                'low20': min(lows[-21:-1]),
                'ema9': ema(closes, 9),
                'ema20': ema(closes, 20),
                'ema50': ema(closes, 50),
                'rsi': rsi(closes),
                'atr': atr(highs, lows, closes),
                'volratio': vol_ratio,
                'change': (closes[-1] / closes[-2] - 1) * 100,
                'bar_high': highs[-1],
                'bar_low': lows[-1],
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
    """Confirm 5m signal with 15m trend."""
    if not STATE.get('mtf_filter_enabled', True):
        return True, 'MTF OFF'
    m15 = feed.get(symbol, interval='15m', range_='10d')
    if not m15 or m15['ema9'] is None or m15['ema20'] is None:
        return True, '15m N/A (allowed)'
    if bias == 'BULLISH' and m15['ema9'] >= m15['ema20']:
        return True, '15m BULLISH confirmed'
    if bias == 'BEARISH' and m15['ema9'] <= m15['ema20']:
        return True, '15m BEARISH confirmed'
    return False, f"15m conflict ({'EMA9>EMA20' if m15['ema9'] > m15['ema20'] else 'EMA9<EMA20'})"


def ai_second_opinion(item, nifty_regime):
    """Hybrid AI filter: asks external AI to approve or skip high-score setups."""
    if not STATE.get('ai_filter_enabled', True):
        return True, 'AI filter OFF'
    m = item['market']
    t = item['technical']
    news_txt = '; '.join(f"{n['sentiment']}: {n['title'][:80]}" for n in item['news'][:2]) or 'No direct news'
    prompt = (
        f"You are an intraday NSE risk filter. Evaluate this paper trade setup briefly.\n"
        f"NIFTY 15m Regime: {nifty_regime}\n"
        f"Stock: {item['symbol']} | Signal: {t['bias']} | Score: {t['score']}/100\n"
        f"Price: {m['price']:.2f} | RSI: {round(m['rsi'], 1) if m['rsi'] else 'NA'} | "
        f"VolRatio: {m['volratio']:.2f}x | ATR: {m['atr']:.2f}\n"
        f"Reasons: {', '.join(t['reasons'])}\n"
        f"News: {news_txt}\n"
        f"Reply strictly starting with APPROVE or SKIP followed by a 1-line Marathi reason."
    )
    try:
        res = requests.post(
            AI_URL,
            json={'messages': [{'role': 'user', 'content': prompt}], 'model': 'openai', 'jsonMode': False},
            timeout=15,
            headers={'Content-Type': 'application/json'}
        )
        if res.status_code == 200 and res.text.strip():
            txt = res.text.strip()
            approved = not txt.upper().startswith('SKIP')
            return approved, txt[:200]
    except Exception as exc:
        log.warning('AI filter unavailable: %s', exc)
    return True, 'AI unavailable (rule-based fallback)'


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
                item = {
                    'title': title,
                    'link': getattr(entry, 'link', ''),
                    'sentiment': sentiment,
                    'impact': impact,
                    'symbols': mapped,
                    'published': getattr(entry, 'published', '')
                }
                fresh.append(item)
                STATE['news'].append(item)
        except Exception as exc:
            log.warning('News feed failed: %s', exc)
    STATE['news'] = STATE['news'][-1000:]
    return fresh


def analyze(m):
    score = 0
    reasons = []
    if m['ema9'] > m['ema20']:
        score += 15; reasons.append('EMA 9 > EMA 20')
    else:
        score -= 15; reasons.append('EMA 9 < EMA 20')
    if m['ema20'] > m['ema50']:
        score += 15; reasons.append('EMA 20 > EMA 50')
    else:
        score -= 15; reasons.append('EMA 20 < EMA 50')
    if m['rsi'] is not None and 52 <= m['rsi'] <= 68:
        score += 10; reasons.append('RSI momentum positive')
    elif m['rsi'] is not None and 32 <= m['rsi'] <= 45:
        score -= 10; reasons.append('RSI momentum weak')
    breakout = m['price'] > m['high20']
    breakdown = m['price'] < m['low20']
    if breakout:
        score += 30; reasons.append('20-bar breakout')
    if breakdown:
        score -= 30; reasons.append('20-bar breakdown')
    if m['volratio'] >= 1.5:
        score += 20 if score >= 0 else -20; reasons.append('Volume confirmation')
    bias = 'BULLISH' if score >= 55 else 'BEARISH' if score <= -55 else 'NEUTRAL'
    return {
        'raw': score,
        'score': min(100, abs(score)),
        'bias': bias,
        'breakout': breakout,
        'breakdown': breakdown,
        'reasons': reasons
    }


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
    qty = int(risk_cash / distance) if distance else 0
    max_notional = float(STATE['capital']) * 0.25
    qty = min(qty, int(max_notional / entry)) if entry > 0 else 0
    if qty < 1:
        return None
    trade = {
        'id': f"{symbol}-{datetime.now(IST).strftime('%Y%m%d%H%M%S')}",
        'symbol': symbol,
        'direction': direction,
        'strategy': strategy,
        'entry': round(entry, 2),
        'stop': round(stop, 2),
        'initial_stop': round(stop, 2),
        'target': round(target, 2),
        'quantity': qty,
        'risk_cash': round(qty * distance, 2),
        'best_price': round(entry, 2),
        'break_even': False,
        'be_alerted': False,
        'opened_at': datetime.now(IST).isoformat(),
        'status': 'OPEN',
        'score': tech['score'],
        'ai_note': ai_note,
        'mtf_note': mtf_note,
    }
    STATE['active'][symbol] = trade
    save_state()
    return trade


def update_paper_trades(market_data, force_squareoff=False):
    reset_day_if_needed()
    closed = []
    be_events = []
    changed = False

    for symbol, trade in list(STATE['active'].items()):
        m = market_data.get(symbol)
        if not m:
            continue

        entry = float(trade['entry'])
        old_stop = float(trade['stop'])
        atr_value = float(m.get('atr') or 0)
        direction = trade['direction']
        price = float(m['price'])

        trade.setdefault('best_price', entry)
        trade.setdefault('break_even', False)
        trade.setdefault('be_alerted', False)

        exit_price = None
        reason = None

        if force_squareoff:
            exit_price = price
            reason = 'AUTO SQUARE-OFF (3:15 PM)'
        elif direction == 'BUY':
            trade['best_price'] = max(float(trade['best_price']), float(m['bar_high']))
            risk = entry - float(trade.get('initial_stop', old_stop))
            if risk > 0 and trade['best_price'] >= entry + risk and not trade['break_even']:
                trade['stop'] = max(float(trade['stop']), entry)
                trade['break_even'] = True
                changed = True
                if not trade['be_alerted']:
                    trade['be_alerted'] = True
                    be_events.append(dict(trade))
            if trade['break_even'] and atr_value > 0:
                trailing = trade['best_price'] - atr_value
                if trailing > float(trade['stop']):
                    trade['stop'] = round(trailing, 2)
                    changed = True
            if float(m['bar_low']) <= float(trade['stop']):
                exit_price = float(trade['stop'])
                reason = 'TRAILING / STOP LOSS'
            elif float(m['bar_high']) >= float(trade['target']):
                exit_price = float(trade['target'])
                reason = 'TARGET'
        else:
            trade['best_price'] = min(float(trade['best_price']), float(m['bar_low']))
            risk = float(trade.get('initial_stop', old_stop)) - entry
            if risk > 0 and trade['best_price'] <= entry - risk and not trade['break_even']:
                trade['stop'] = min(float(trade['stop']), entry)
                trade['break_even'] = True
                changed = True
                if not trade['be_alerted']:
                    trade['be_alerted'] = True
                    be_events.append(dict(trade))
            if trade['break_even'] and atr_value > 0:
                trailing = trade['best_price'] + atr_value
                if trailing < float(trade['stop']):
                    trade['stop'] = round(trailing, 2)
                    changed = True
            if float(m['bar_high']) >= float(trade['stop']):
                exit_price = float(trade['stop'])
                reason = 'TRAILING / STOP LOSS'
            elif float(m['bar_low']) <= float(trade['target']):
                exit_price = float(trade['target'])
                reason = 'TARGET'

        if exit_price is None:
            continue

        points = exit_price - entry if direction == 'BUY' else entry - exit_price
        pnl = round(points * trade['quantity'], 2)
        trade.update({
            'status': 'CLOSED',
            'exit': round(exit_price, 2),
            'closed_at': datetime.now(IST).isoformat(),
            'reason': reason,
            'pnl': pnl
        })
        STATE['capital'] = round(STATE['capital'] + pnl, 2)
        STATE['daily_pnl'] = round(STATE['daily_pnl'] + pnl, 2)
        STATE['trades'].append(trade)
        del STATE['active'][symbol]
        closed.append(trade)
        changed = True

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
        market = feed.get(symbol)
        if market:
            markets[symbol] = market
    return update_paper_trades(markets, force_squareoff=is_squareoff_time())


def scan():
    new_news = news_scan()
    nifty_regime, _ = get_nifty_regime()
    markets = {}
    opportunities = []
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
            opportunities.append({
                'symbol': symbol,
                'market': m,
                'technical': tech,
                'news': relevant,
                'strategies': strategies,
                'nifty_regime': nifty_regime,
            })

    closed, be_events = update_paper_trades(markets, force_squareoff=is_squareoff_time())
    opened = []
    skipped = []

    if market_open() and not is_squareoff_time() and not STATE['daily_locked']:
        for item in opportunities:
            if len(STATE['active']) >= MAX_ACTIVE_TRADES:
                              break
            if item['technical']['score'] < 65:
                continue
            bias = item['technical']['bias']
            # Smart Market Regime check
            if nifty_regime == 'BEARISH' and bias == 'BULLISH':
                skipped.append((item['symbol'], 'NIFTY Bearish regime'))
                continue
            if nifty_regime == 'BULLISH' and bias == 'BEARISH':
                skipped.append((item['symbol'], 'NIFTY Bullish regime'))
                continue
            # Multi-Timeframe 15m check
            mtf_ok, mtf_note = check_mtf_confirmation(item['symbol'], bias)
            if not mtf_ok:
                skipped.append((item['symbol'], mtf_note))
                continue
            # Hybrid AI Second-Opinion check
            ai_ok, ai_note = ai_second_opinion(item, nifty_regime)
            if not ai_ok:
                skipped.append((item['symbol'], f'AI SKIP: {ai_note}'))
                continue
            trade = open_paper_trade(item['symbol'], item['market'], item['technical'], item['strategies'][0][0], ai_note, mtf_note)
            if trade:
                opened.append(trade)

    STATE['opportunities'] = (STATE['opportunities'] + opportunities)[-1000:]
    STATE['last_scan'] = {
        'new': new_news,
        'opportunities': opportunities,
        'closed': closed,
        'opened': opened,
        'be_events': be_events,
        'skipped': skipped,
        'nifty_regime': nifty_regime,
    }
    save_state()
    return STATE['last_scan']


def money(x):
    return f'₹{x:,.2f}'


def fmt(item):
    m = item['market']
    t = item['technical']
    news = '\n'.join('• ' + n['sentiment'] + '/' + n['impact'] + ': ' + n['title'][:120] for n in item['news'][:2]) or '• थेट कंपनीची बातमी सापडली नाही'
    strategies = '\n'.join(f'• {name}: {score}/100' for name, score in item['strategies'])
    return (
        f"🎯 MAHAKALI SUPREME V9 SIGNAL\n"
        f"शेअर: {item['symbol']} | भाव: ₹{m['price']:.2f}\n"
        f"कल: {t['bias']} | NIFTY: {item.get('nifty_regime', 'NA')}\n"
        f"स्कोअर: {t['score']}/100 (हा win-probability नाही)\n"
        f"RSI: {m['rsi'] and round(m['rsi'], 1)} | Volume: {m['volratio']:.2f}x | ATR: {m['atr']:.2f}\n"
        f"कारणे: {', '.join(t['reasons'])}\n\nबातम्या:\n{news}\n\nरणनीती:\n{strategies}\n"
        "⚠️ फक्त Paper signal; प्रत्यक्ष ऑर्डर नाही."
    )


def stats_text():
    trades = STATE['trades']
    wins = sum(1 for t in trades if t.get('pnl', 0) > 0)
    losses = sum(1 for t in trades if t.get('pnl', 0) < 0)
    total = len(trades)
    winrate = (wins / total * 100) if total else 0
    gross_win = sum(t.get('pnl', 0) for t in trades if t.get('pnl', 0) > 0)
    gross_loss = abs(sum(t.get('pnl', 0) for t in trades if t.get('pnl', 0) < 0))
    pf = (gross_win / gross_loss) if gross_loss else (float('inf') if gross_win else 0)
    return (
        f"📊 MAHAKALI SUPREME V9 STATS\n"
        f"बंद ट्रेड: {total} | जिंकले: {wins} | हरले: {losses}\n"
        f"Win rate: {winrate:.1f}% | Profit factor: {'∞' if pf == float('inf') else f'{pf:.2f}'}\n"
        f"एकूण P/L: {money(STATE['capital'] - STARTING_CAPITAL)}\n"
        f"सध्याचे Paper capital: {money(STATE['capital'])}\n"
        f"आजचा P/L: {money(STATE['daily_pnl'])} | चालू ट्रेड: {len(STATE['active'])}\n"
        f"Daily lock: {'ON' if STATE['daily_locked'] else 'OFF'}"
    )


def market_brain_report():
    try:
        regime, m = get_nifty_regime()
        if not m:
            return "🧠 Market Brain: NIFTY डेटा सध्या उपलब्ध नाही."
        volatility = (m['atr'] / m['price'] * 100) if m['atr'] and m['price'] else 0
        return (
            f"🧠 MAHAKALI SUPREME V9 MARKET BRAIN\n"
            f"NIFTY (15m): {m['price']:.2f}\n"
            f"Market regime: {regime}\n"
            f"RSI: {m['rsi']:.1f} | ATR/price: {volatility:.2f}% | Vol: {m['volratio']:.2f}x\n"
            "हा तांत्रिक snapshot आहे; prediction किंवा buy/sell हमी नाही."
        )
    except Exception as exc:
        log.warning('Market brain failed: %s', exc)
        return "🧠 Market Brain ला सध्या डेटा मिळत नाही."


app = None


async def send(message):
    if app and CHAT_ID:
        try:
            await app.bot.send_message(chat_id=CHAT_ID, text=message)
        except Exception:
            log.exception('Telegram send failed')


async def start(update, context):
    await update.message.reply_text(
        '🚀 MAHAKALI SUPREME V9 ACTIVE\n'
        'Multi-Timeframe (5m+15m) + Hybrid AI Filter + Live Exit Monitor + 3:15 PM Auto Square-off\n'
        '/scan /brain /paper /stats /capital /status /auto_on /auto_off /ai_on /ai_off\n'
        'फक्त Paper Trading; प्रत्यक्ष ऑर्डर नाहीत.'
    )


async def scan_cmd(update, context):
    await update.message.reply_text('🔍 Supreme V9 स्कॅन सुरू आहे...')
    result = await asyncio.to_thread(scan)
    await update.message.reply_text(
        f"✅ स्कॅन पूर्ण (NIFTY: {result['nifty_regime']})\n"
        f"संधी: {len(result['opportunities'])} | नवीन Paper Trades: {len(result['opened'])} | "
        f"बंद: {len(result['closed'])} | Filter ने थांबवले: {len(result['skipped'])}"
    )
    for item in result['opportunities'][:4]:
        await update.message.reply_text(fmt(item))


async def brain_cmd(update, context):
    await update.message.reply_text(await asyncio.to_thread(market_brain_report))


async def stats_cmd(update, context):
    await update.message.reply_text(stats_text())


async def capital_cmd(update, context):
    await update.message.reply_text(
        f"Starting capital: {money(STARTING_CAPITAL)}\n"
        f"Current paper capital: {money(STATE['capital'])}\n"
        f"आजचा P/L: {money(STATE['daily_pnl'])}"
    )


async def paper_cmd(update, context):
    active = list(STATE['active'].values())
    if not active:
        await update.message.reply_text('सध्या active paper trade नाही.')
        return
    for t in active:
        await update.message.reply_text(
            f"{t['symbol']} {t['direction']}\n"
            f"Entry ₹{t['entry']} | SL ₹{t['stop']} | Target ₹{t['target']}\n"
            f"Qty {t['quantity']} | Risk {money(t['risk_cash'])}\n"
            f"MTF: {t.get('mtf_note', '-')} | BE: {'ON' if t.get('break_even') else 'OFF'}"
        )


async def auto_on_cmd(update, context):
    STATE['auto_enabled'] = True
    save_state()
    await update.message.reply_text('🤖 Autonomous V9 ON. दर 10 मिनिटांनी scan + दर 1 मिनिटांनी Live Exit monitor चालेल.')


async def auto_off_cmd(update, context):
    STATE['auto_enabled'] = False
    save_state()
    await update.message.reply_text('⏸️ नवीन automatic entries बंद. चालू Paper Trades चा Live Exit monitor सुरू राहील.')


async def ai_on_cmd(update, context):
    STATE['ai_filter_enabled'] = True
    save_state()
    await update.message.reply_text('🧠 Hybrid AI Second-Opinion Filter: ON')


async def ai_off_cmd(update, context):
    STATE['ai_filter_enabled'] = False
    save_state()
    await update.message.reply_text('⚙️ Hybrid AI Filter: OFF (फक्त नियम-आधारित चालेल)')


async def status_cmd(update, context):
    await update.message.reply_text(
        f"📊 MAHAKALI SUPREME V9\n"
        f"Autonomous: {'ON' if STATE.get('auto_enabled', False) else 'OFF'}\n"
        f"AI Filter: {'ON' if STATE.get('ai_filter_enabled', True) else 'OFF'}\n"
        f"15m MTF Filter: {'ON' if STATE.get('mtf_filter_enabled', True) else 'OFF'}\n"
        f"Active trades: {len(STATE['active'])} | Capital: {money(STATE['capital'])}\n"
        f"Market: {'OPEN' if market_open() else 'CLOSED'}\n"
        "Mode: PAPER ONLY (No Real Orders)"
    )


async def chat(update, context):
    latest = STATE.get('last_scan') or {}
    user_msg = update.message.text or ""
    prompt = f"तू Mahakali Supreme V9 आहेस. मराठीत थोडक्यात उत्तर दे.\nमार्केट डेटा: {latest}\nप्रश्न: {user_msg}"
    try:
        res = await asyncio.to_thread(
            requests.post,
            AI_URL,
            json={'messages': [{'role': 'user', 'content': prompt}]},
            timeout=25,
            headers={'Content-Type': 'application/json'}
        )
        if res.status_code == 200:
            answer = res.text.strip()
        else:
            answer = f"AI Error ({res.status_code}): {res.text[:200]}"
    except Exception as e:
        answer = f"AI उत्तर सध्या उपलब्ध नाही. (कारण: {str(e)[:150]})"
    await update.message.reply_text(answer[:4000])
  

web = Flask(__name__)


@web.route('/')
def health():
    return 'Mahakali Supreme V9 is running - MTF + HYBRID AI + LIVE EXIT MONITOR (PAPER ONLY)', 200


def run_web():
    web.run(host='0.0.0.0', port=int(os.getenv('PORT', '10000')))


async def monitor_cycle():
    try:
        closed, be_events = await asyncio.to_thread(monitor_active_trades)
        for t in be_events:
            await send(
                f"🔒 BREAK-EVEN LOCKED (+1R)\n{t['symbol']} {t['direction']}\n"
                f"SL आता Entry (₹{t['entry']}) वर सेट केला आहे. आता तोटा होण्याची शक्यता नाही."
            )
        for trade in closed:
            icon = '✅' if trade['pnl'] > 0 else '🛑'
            await send(
                f"{icon} PAPER TRADE CLOSED (LIVE MONITOR)\n"
                f"{trade['symbol']} {trade['direction']} | {trade['reason']}\n"
                f"Entry: ₹{trade['entry']} → Exit: ₹{trade['exit']}\n"
                f"P/L: {money(trade['pnl'])}\n{stats_text()}"
            )
    except Exception:
        log.exception('Monitor cycle failed')


async def scheduled_cycle():
    try:
        if not STATE.get('auto_enabled', False) or not market_open():
            return
        result = await asyncio.to_thread(scan)
        for trade in result['opened'][:5]:
            await send(
                f"🧪 PAPER TRADE OPEN (V9)\n"
                f"{trade['symbol']} {trade['direction']}\n"
                f"Entry ₹{trade['entry']} | SL ₹{trade['stop']} | Target ₹{trade['target']}\n"
                f"Qty {trade['quantity']} | Risk {money(trade['risk_cash'])}\n"
                f"MTF: {trade.get('mtf_note', '-')}\nAI: {trade.get('ai_note', '-')}\n"
                "प्रत्यक्ष ऑर्डर नाही."
            )
        for t in result.get('be_events', []):
            await send(f"🔒 BREAK-EVEN LOCKED: {t['symbol']} SL → ₹{t['entry']}")
        for trade in result['closed']:
            icon = '✅' if trade['pnl'] > 0 else '🛑'
            await send(
                f"{icon} PAPER TRADE CLOSED\n{trade['symbol']} {trade['reason']}\n"
                f"P/L: {money(trade['pnl'])}\n{stats_text()}"
            )
    except Exception:
        log.exception('Scheduled scan failed')


async def main():
    global app
    if not TOKEN or not CHAT_ID:
        raise RuntimeError('Render Environment मध्ये TELEGRAM_BOT_TOKEN आणि TELEGRAM_CHAT_ID सेट करा.')
    app = ApplicationBuilder().token(TOKEN).build()
    for command, handler in [
        ('start', start), ('scan', scan_cmd), ('brain', brain_cmd),
        ('stats', stats_cmd), ('capital', capital_cmd), ('paper', paper_cmd),
        ('status', status_cmd), ('auto_on', auto_on_cmd), ('auto_off', auto_off_cmd),
        ('ai_on', ai_on_cmd), ('ai_off', ai_off_cmd),
    ]:
        app.add_handler(CommandHandler(command, handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))
    scheduler = AsyncIOScheduler(timezone=IST)
    scheduler.add_job(monitor_cycle, 'interval', minutes=1, max_instances=1, coalesce=True)
    scheduler.add_job(scheduled_cycle, 'interval', minutes=10, max_instances=1, coalesce=True)
    scheduler.start()
    async with app:
        await app.start()
        await app.updater.start_polling()
        log.info('Mahakali Supreme V9 started')
        try:
            while True:
                await asyncio.sleep(1)
        finally:
            scheduler.shutdown(wait=False)
            await app.updater.stop()
            await app.stop()


if __name__ == '__main__':
    threading.Thread(target=run_web, daemon=True).start()
    asyncio.run(main())
    
