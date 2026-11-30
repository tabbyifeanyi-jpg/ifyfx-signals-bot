import os
import time
import json
import requests
import threading
import io
import base64
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime, timezone
from PIL import Image, ImageDraw

# ===== CONFIG =====
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
TWELVEDATA_KEY = os.getenv("TWELVEDATA_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY") # New key

# 4 High-Probability SMC Pairs
PAIRS = ["XAU/USD", "USD/JPY", "GBP/JPY", "EUR/USD"]

WAT_OFFSET = 1
SCAN_INTERVAL = 15 * 60
API_DELAY = 8
last_update_id = 0
last_signal = {} 

# --- UPDATED MODEL IDS ---
GEMINI_MODEL = "gemini-3.8-flash"
GROQ_MODEL = "qwen/qwen3.8-27b"
OPENROUTER_MODEL = "google/gemma-3-27b-it:free" # New model

def log(msg):
    print(msg, flush=True)
    sys.stdout.flush()

# ===== WEB SERVER =====
class SimpleHTTPRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

def run_web_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(('0.0.0.0', port), SimpleHTTPRequestHandler)
    server.serve_forever()

# ===== TELEGRAM =====
def send_telegram(text):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"}, timeout=15)
        return r.json().get("ok", False)
    except: return False

def send_telegram_photo(image_bytes, caption):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    try:
        files = {"photo": ("chart.png", image_bytes, "image/png")}
        data = {"chat_id": CHAT_ID, "caption": caption, "parse_mode": "HTML"}
        r = requests.post(url, files=files, data=data, timeout=30)
        return r.json().get("ok", False)
    except: return False

# ===== DATA & INDICATORS =====
def get_candles(symbol, interval, outputsize=100):
    url = "https://api.twelvedata.com/time_series"
    params = {"symbol": symbol, "interval": interval, "outputsize": outputsize, "apikey": TWELVEDATA_KEY}
    try:
        r = requests.get(url, params=params, timeout=20)
        data = r.json()
        if "values" not in data: 
            log(f"  ❌ API FAIL {symbol} {interval}: {data.get('message', 'Unknown')}")
            return []
        return list(reversed(data["values"]))
    except Exception as e: 
        log(f"  ❌ API EXCEPTION {symbol}: {e}")
        return []

def get_1h_trend(closes_1h):
    if len(closes_1h) < 50: return "UNKNOWN"
    ema20 = sum(closes_1h[-20:]) / 20
    ema50 = sum(closes_1h[-50:]) / 50
    if ema20 > ema50: return "BULLISH"
    if ema20 < ema50: return "BEARISH"
    return "RANGING"

def get_asian_high_low(candles_15m):
    asian_highs, asian_lows = [], []
    for c in candles_15m:
        try:
            dt = datetime.fromisoformat(c["datetime"]).replace(tzinfo=timezone.utc)
            if 0 <= dt.hour < 8:
                asian_highs.append(float(c["high"]))
                asian_lows.append(float(c["low"]))
        except: continue
    if not asian_highs or not asian_lows: return None, None
    return max(asian_highs), min(asian_lows)

def check_sweep(candles_15m, asian_high, asian_low):
    if not asian_high or not asian_low: return None, None
    for i in range(-8, 0): 
        c = candles_15m[i]
        h, l, cl, o = float(c["high"]), float(c["low"]), float(c["close"]), float(c["open"])
        if h > asian_high and cl < asian_high and cl < o: return "BEARISH_SWEEP", c["datetime"]
        if l < asian_low and cl > asian_low and cl > o: return "BULLISH_SWEEP", c["datetime"]
    return None, None

# ===== CHART GENERATOR =====
def generate_chart(candles):
    if not candles: return None
    last_50 = candles[-50:]
    width, height = 800, 500
    img = Image.new('RGB', (width, height), color='#1a1a1a')
    draw = ImageDraw.Draw(img)
    highs = [float(c["high"]) for c in last_50]
    lows = [float(c["low"]) for c in last_50]
    max_p, min_p = max(highs), min(lows)
    price_range = max_p - min_p if max_p != min_p else 1
    margin = 50
    chart_h = height - (margin * 2)
    chart_w = width - (margin * 2)
    candle_w = chart_w / len(last_50)
    
    def get_y(price): return height - margin - ((price - min_p) / price_range * chart_h)
    
    for i, c in enumerate(last_50):
        o, h, l, cl = float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])
        x = margin + (i * candle_w)
        color = '#26a69a' if cl >= o else '#ef5350'
        draw.line([(x, get_y(h)), (x, get_y(l))], fill=color, width=2)
        body_top = get_y(max(o, cl))
        body_bot = get_y(min(o, cl))
        draw.rectangle([(x - candle_w/3, body_top), (x + candle_w/3, body_bot)], fill=color)
        
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return buf.read()

# ===== AI VISION ENGINES =====
def ask_gemini_vision(pair, context, sweep_type, image_bytes):
    b64_image = base64.b64encode(image_bytes).decode('utf-8')
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    
    prompt = f"""
    You are an elite Smart Money Concepts (SMC) trader. 
    Context: {context}
    Sweep Type: {sweep_type}
    
    Analyze the attached 15m chart. You must look for:
    1. CHoCH (Change of Character) or BOS (Break of Structure) confirming the sweep.
    2. An active FVG (Fair Value Gap) or Order Block.
    3. A clear rejection wick.
    
    If the setup is NOT perfect, return exactly: {{"signal": "NO TRADE"}}
    
    If it is a high-probability A+ setup, return ONLY a valid JSON object with:
    {{
      "signal": "BUY" or "SELL",
      "entry": "exact price",
      "sl": "exact price",
      "tp": "exact price",
      "rr": "e.g., 1:2.5",
      "reasoning": "Short SMC explanation (max 2 sentences)"
    }}
    """
    
    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "image/png", "data": b64_image}}
            ]
        }],
        "generationConfig": {"response_mime_type": "application/json"}
    }
    
    try:
        r = requests.post(url, json=payload, timeout=30)
        res = r.json()
        if "candidates" not in res: 
            log(f"  ❌ Gemini Error: {res}")
            return None
        return res['candidates'][0]['content']['parts'][0]['text'].strip()
    except Exception as e:
        log(f"  ❌ Gemini Exception: {e}")
        return None

def ask_groq_vision(pair, context, sweep_type, image_bytes):
    b64_image = base64.b64encode(image_bytes).decode('utf-8')
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
    
    prompt = f"""
    You are an elite SMC trader. Context: {context} | Sweep: {sweep_type}.
    Look at the 15m chart. Look for CHoCH, FVG, Order Block, Rejection Wick.
    If setup is not perfect, return {{"signal": "NO TRADE"}}.
    If perfect, return JSON only: {{"signal": "BUY/SELL", "entry": "price", "sl": "price", "tp": "price", "rr": "1:2", "reasoning": "SMC logic"}}
    """
    
    payload = {
        "model": GROQ_MODEL,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt}, 
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_image}"}}
        ]}],
        "response_format": {"type": "json_object"},
        "max_tokens": 300
    }
    
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=30)
        res = r.json()
        if "choices" not in res: 
            log(f"  ❌ Groq Error: {res}")
            return None
        return res['choices'][0]['message']['content'].strip()
    except Exception as e: 
        log(f"  ❌ Groq Exception: {e}")
        return None

def ask_openrouter_vision(pair, context, sweep_type, image_bytes):
    b64_image = base64.b64encode(image_bytes).decode('utf-8')
    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://render.com", # Optional, for OpenRouter rankings
        "X-Title": "SMC Sniper Bot" # Optional, for OpenRouter rankings
    }
    
    prompt = f"""
    You are an elite Smart Money Concepts (SMC) trader. 
    Context: {context}
    Sweep Type: {sweep_type}
    
    Analyze the attached 15m chart. You must look for:
    1. CHoCH (Change of Character) or BOS (Break of Structure) confirming the sweep.
    2. An active FVG (Fair Value Gap) or Order Block.
    3. A clear rejection wick.
    
    If the setup is NOT perfect, return exactly: {{"signal": "NO TRADE"}}
    
    If it is a high-probability A+ setup, return ONLY a valid JSON object with:
    {{
      "signal": "BUY" or "SELL",
      "entry": "exact price",
      "sl": "exact price",
      "tp": "exact price",
      "rr": "e.g., 1:2.5",
      "reasoning": "Short SMC explanation (max 2 sentences)"
    }}
    """
    
    payload = {
        "model": OPENROUTER_MODEL,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt}, 
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_image}"}}
        ]}],
        "response_format": {"type": "json_object"},
        "max_tokens": 300
    }
    
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=30)
        res = r.json()
        if "choices" not in res: 
            log(f"  ❌ OpenRouter Error: {res}")
            return None
        return res['choices'][0]['message']['content'].strip()
    except Exception as e: 
        log(f"  ❌ OpenRouter Exception: {e}")
        return None

# ===== SANITY CHECK =====
def validate_trade(trade, current_price):
    try:
        sig = trade.get("signal", "").upper()
        if sig not in ["BUY", "SELL"]: return False
        
        entry = float(trade["entry"])
        sl = float(trade["sl"])
        tp = float(trade["tp"])
        
        if abs(entry - current_price) / current_price > 0.01: 
            log(f"  ⚠️ Blocked: AI entry {entry} too far from actual {current_price}")
            return False
            
        if sig == "BUY" and (sl >= entry or tp <= entry): return False
        if sig == "SELL" and (sl <= entry or tp >= entry): return False
        
        return True
    except:
        return False

# ===== MAIN LOOP =====
def main_loop():
    log("=== SMC SNIPER BOT STARTED ===")
    send_telegram("👁️ <b>SMC Sniper Bot ONLINE</b>\n\nActive Pairs: Gold, UJ, GJ, EU\nStrategy: 1H Trend + 15M SMC Sniper.")
    
    while True:
        try:
            now = datetime.now(timezone.utc)
            wat = (now.hour + WAT_OFFSET) % 24
            log(f"[{wat:02d}:{now.minute:02d} WAT] Scanning SMC Pairs...")

            for pair in PAIRS:
                c15 = get_candles(pair, "15min", 100); time.sleep(API_DELAY)
                c1h = get_candles(pair, "1h", 100); time.sleep(API_DELAY)
                
                if not c15 or not c1h: continue
                
                closes_1h = [float(c["close"]) for c in c1h]
                trend_1h = get_1h_trend(closes_1h)
                price = float(c15[-1]["close"])
                
                asian_high, asian_low = get_asian_high_low(c15)
                sweep, sweep_time = check_sweep(c15, asian_high, asian_low)
                
                if sweep:
                    if last_signal.get(pair) == sweep_time:
                        continue
                        
                    if (sweep == "BULLISH_SWEEP" and trend_1h == "BEARISH") or \
                       (sweep == "BEARISH_SWEEP" and trend_1h == "BULLISH"):
                        log(f"  ⏭ {pair}: Sweep found but opposes 1H trend ({trend_1h}).")
                        continue
                        
                    log(f"  🎯 {pair} {sweep} ALIGNED WITH 1H TREND! Calling AI...")
                    chart_image = generate_chart(c15)
                    
                    if chart_image:
                        context = f"Pair: {pair} | Current Price: {price} | 1H Trend: {trend_1h} | Asian High: {asian_high:.5f} | Asian Low: {asian_low:.5f}"
                        
                        # --- FALLBACK CHAIN: Gemini -> Groq -> OpenRouter ---
                        ai_response = ask_gemini_vision(pair, context, sweep, chart_image)
                        if not ai_response:
                            log("  ⚠️ Gemini failed. Switching to Groq...")
                            ai_response = ask_groq_vision(pair, context, sweep, chart_image)
                            if not ai_response:
                                log("  ⚠️ Groq failed. Switching to OpenRouter...")
                                ai_response = ask_openrouter_vision(pair, context, sweep, chart_image)
                            
                        if not ai_response:
                            log("  ❌ All 3 AI engines failed.")
                            continue
                            
                        try:
                            clean_json = ai_response.replace("```json", "").replace("```", "").strip()
                            trade = json.loads(clean_json)
                            
                            if trade.get("signal", "").upper() == "NO TRADE":
                                log(f"  ⏭ {pair}: AI rejected setup (NO TRADE).")
                            else:
                                if validate_trade(trade, price):
                                    caption = f"🎯 <b>SMC SNIPER: {trade['signal']} {pair}</b>\n"
                                    caption += f"🚨 <i>{sweep.replace('_', ' ').title()}</i> | Trend: {trend_1h}\n"
                                    caption += f"📍 Entry: {trade['entry']} | 🛑 SL: {trade['sl']} | 🎯 TP: {trade['tp']}\n"
                                    caption += f"⚖️ R:R: {trade['rr']}\n"
                                    caption += f"━━━━━━━━━━━━━━━━━━━━\n🧠 <b>SMC Logic:</b> {trade['reasoning']}"
                                    
                                    if send_telegram_photo(chart_image, caption):
                                        log(f"  ✅ SENT: {pair} {trade['signal']}")
                                        last_signal[pair] = sweep_time
                                else:
                                    log(f"  ⚠️ {pair}: Trade failed sanity check.")
                                    
                        except Exception as e:
                            log(f"  ⚠️ Parse error: {ai_response}")
            
            time.sleep(SCAN_INTERVAL)
        except Exception as e:
            log(f"Loop Error: {e}")
            time.sleep(60)

if __name__ == "__main__":
    threading.Thread(target=run_web_server, daemon=True).start()
    main_loop()
