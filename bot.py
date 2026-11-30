
import os
import io
import re
import json
import time
import html
import base64
import logging
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from PIL import Image, ImageDraw

# ============================================================
# SMC SNIPER BOT 2.0
# Render deployment - alerts only, no automatic trading
# ============================================================

# REQUIRED ENVIRONMENT VARIABLES
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()
TWELVEDATA_KEY = os.getenv("TWELVEDATA_KEY", "").strip()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()

# CONFIGURATION
PAIRS = [
    p.strip() for p in os.getenv(
        "PAIRS", "XAU/USD,USD/JPY,GBP/JPY,EUR/USD"
    ).split(",") if p.strip()
]

SCAN_INTERVAL = int(os.getenv("SCAN_INTERVAL", "900"))
API_DELAY = float(os.getenv("API_DELAY", "1.5"))
WAT_OFFSET = int(os.getenv("WAT_OFFSET", "1"))
CANDLE_COUNT = int(os.getenv("CANDLE_COUNT", "300"))
MAX_AI_TOKENS = int(os.getenv("MAX_AI_TOKENS", "450"))
MIN_RR = float(os.getenv("MIN_RR", "2.0"))
MAX_ENTRY_DISTANCE_PCT = float(
    os.getenv("MAX_ENTRY_DISTANCE_PCT", "0.003")
)

GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL", "gemini-3.8-flash"
).strip()

GROQ_MODEL = os.getenv(
    "GROQ_MODEL", "qwen/qwen3.8-27b"
).strip()

OPENROUTER_MODEL = os.getenv(
    "OPENROUTER_MODEL", ""
).strip()

TWELVEDATA_URL = "https://api.twelvedata.com/time_series"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "SMC-Sniper-Bot/2.0"
})

last_signal = {}
last_openrouter_model = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

log = logging.getLogger("smc-sniper")


# ============================================================
# WEB SERVER
# ============================================================

class HealthHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        body = b"SMC Sniper Bot is running"
        self.send_response(200)
        self.send_header(
            "Content-Type", "text/plain; charset=utf-8"
        )
        self.send_header(
            "Content-Length", str(len(body))
        )
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_args):
        return


def run_web_server():
    port = int(os.getenv("PORT", "8080"))
    server = ThreadingHTTPServer(
        ("0.0.0.0", port), HealthHandler
    )
    log.info("Health server listening on port %s", port)
    server.serve_forever()


# ============================================================
# CONFIGURATION CHECK
# ============================================================

def check_config():

    missing = []

    for key, value in (
        ("BOT_TOKEN", BOT_TOKEN),
        ("CHAT_ID", CHAT_ID),
        ("TWELVEDATA_KEY", TWELVEDATA_KEY)
    ):
        if not value:
            missing.append(key)

    if missing:
        raise RuntimeError(
            "Missing Render variables: " + ", ".join(missing)
        )

    if not any((
        GEMINI_API_KEY,
        GROQ_API_KEY,
        OPENROUTER_API_KEY
    )):
        raise RuntimeError(
            "Add at least one AI API key."
        )


# ============================================================
# TELEGRAM
# ============================================================

def send_telegram(message):

    if not BOT_TOKEN or not CHAT_ID:
        return False

    url = (
        f"https://api.telegram.org/bot"
        f"{BOT_TOKEN}/sendMessage"
    )

    try:
        response = SESSION.post(
            url,
            json={
                "chat_id": CHAT_ID,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            },
            timeout=20
        )

        data = response.json()

        if not response.ok or not data.get("ok"):
            log.error(
                "Telegram message failed: %s", data
            )
            return False

        return True

    except Exception as exc:
        log.exception(
            "Telegram exception: %s", exc
        )
        return False


def send_telegram_photo(image_bytes, caption):

    if not image_bytes:
        return False

    url = (
        f"https://api.telegram.org/bot"
        f"{BOT_TOKEN}/sendPhoto"
    )

    try:
        response = SESSION.post(
            url,
            data={
                "chat_id": CHAT_ID,
                "caption": caption,
                "parse_mode": "HTML"
            },
            files={
                "photo": (
                    "smc-chart.png",
                    image_bytes,
                    "image/png"
                )
            },
            timeout=35
        )

        data = response.json()

        if not response.ok or not data.get("ok"):
            log.error(
                "Telegram photo failed: %s", data
            )
            return False

        return True

    except Exception as exc:
        log.exception(
            "Telegram photo exception: %s", exc
        )
        return False


# ============================================================
# MARKET DATA
# ============================================================

def parse_candle_time(value):

    dt = datetime.fromisoformat(
        value.replace("Z", "+00:00")
    )

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt.astimezone(timezone.utc)


def get_candles(symbol, interval):

    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": CANDLE_COUNT,
        "apikey": TWELVEDATA_KEY,
        "timezone": "UTC",
        "order": "ASC"
    }

    try:
        response = SESSION.get(
            TWELVEDATA_URL,
            params=params,
            timeout=25
        )

        data = response.json()

        if not response.ok or "values" not in data:
            log.error(
                "Twelve Data error %s %s: %s",
                symbol,
                interval,
                data.get("message", data)
            )
            return []

        return sorted(
            data["values"],
            key=lambda c: c["datetime"]
        )

    except Exception as exc:
        log.exception(
            "Candle fetch failed %s: %s",
            symbol,
            exc
        )
        return []


def keep_closed_candles(candles, minutes):

    now = datetime.now(timezone.utc)
    result = []

    for candle in candles:

        try:
            opened = parse_candle_time(
                candle["datetime"]
            )

            if opened + timedelta(
                minutes=minutes
            ) <= now:
                result.append(candle)

        except (ValueError, KeyError, TypeError):
            continue

    return result


# ============================================================
# INDICATORS
# ============================================================

def ema(values, period):

    if len(values) < period:
        return None

    multiplier = 2.0 / (period + 1.0)

    current = sum(values[:period]) / period

    for value in values[period:]:
        current = (
            (value - current) * multiplier
            + current
        )

    return current


def get_1h_trend(candles):

    closes = [
        float(c["close"]) for c in candles
    ]

    fast = ema(closes, 20)
    slow = ema(closes, 50)

    if fast is None or slow is None:
        return "UNKNOWN", fast, slow

    if fast > slow:
        return "BULLISH", fast, slow

    if fast < slow:
        return "BEARISH", fast, slow

    return "RANGING", fast, slow


def get_atr(candles, period=14):

    if len(candles) < period + 1:
        return None

    trs = []

    for i in range(1, len(candles)):

        high = float(candles[i]["high"])
        low = float(candles[i]["low"])
        previous = float(candles[i - 1]["close"])

        trs.append(max(
            high - low,
            abs(high - previous),
            abs(low - previous)
        ))

    return sum(trs[-period:]) / period


# ============================================================
# SMC SESSION AND LIQUIDITY
# ============================================================

def get_asian_range(candles, session_date):

    highs = []
    lows = []

    for candle in candles:

        try:
            dt = parse_candle_time(
                candle["datetime"]
            )

            if (
                dt.date() == session_date
                and 0 <= dt.hour < 8
            ):
                highs.append(float(candle["high"]))
                lows.append(float(candle["low"]))

        except (ValueError, KeyError, TypeError):
            continue

    if not highs:
        return None, None

    return max(highs), min(lows)


def find_recent_sweep(
    candles,
    asian_high,
    asian_low,
    lookback=8
):

    if asian_high is None or asian_low is None:
        return None

    candidates = candles[-lookback:]

    for candle in reversed(candidates):

        try:
            dt = parse_candle_time(
                candle["datetime"]
            )

            if dt.hour < 8:
                continue

            o = float(candle["open"])
            h = float(candle["high"])
            l = float(candle["low"])
            close = float(candle["close"])

            if (
                h > asian_high
                and close < asian_high
                and close < o
            ):
                return {
                    "type": "BEARISH_SWEEP",
                    "time": candle["datetime"],
                    "extreme": h
                }

            if (
                l < asian_low
                and close > asian_low
                and close > o
            ):
                return {
                    "type": "BULLISH_SWEEP",
                    "time": candle["datetime"],
                    "extreme": l
                }

        except (ValueError, KeyError, TypeError):
            continue

    return None


# ============================================================
# MARKET STRUCTURE
# ============================================================

def find_swings(candles, left=2, right=2):

    highs = []
    lows = []

    for i in range(
        left, len(candles) - right
    ):

        high = float(candles[i]["high"])
        low = float(candles[i]["low"])

        if (
            all(
                high > float(candles[j]["high"])
                for j in range(i-left, i)
            )
            and
            all(
                high >= float(candles[j]["high"])
                for j in range(i+1, i+right+1)
            )
        ):
            highs.append((i, high))

        if (
            all(
                low < float(candles[j]["low"])
                for j in range(i-left, i)
            )
            and
            all(
                low <= float(candles[j]["low"])
                for j in range(i+1, i+right+1)
            )
        ):
            lows.append((i, low))

    return highs, lows


def detect_structure(candles, sweep_type):

    if len(candles) < 15:
        return None

    recent = candles[-60:]
    highs, lows = find_swings(recent)

    recent_close = float(
        candles[-1]["close"]
    )

    if sweep_type == "BULLISH_SWEEP":

        prior = [
            price for idx, price in highs
            if idx < len(recent) - 3
        ]

        if prior and recent_close > prior[-1]:
            return {
                "type": "BULLISH_BOS_OR_CHOCH",
                "level": prior[-1]
            }

    else:

        prior = [
            price for idx, price in lows
            if idx < len(recent) - 3
        ]

        if prior and recent_close < prior[-1]:
            return {
                "type": "BEARISH_BOS_OR_CHOCH",
                "level": prior[-1]
            }

    return None


# ============================================================
# FAIR VALUE GAP
# ============================================================

def detect_fvg(candles, direction):

    start = max(2, len(candles) - 30)

    for i in range(
        len(candles) - 1,
        start - 1,
        -1
    ):

        a = candles[i - 2]
        c = candles[i]

        if direction == "BUY":

            lower = float(a["high"])
            upper = float(c["low"])

            if upper > lower:
                return {
                    "low": lower,
                    "high": upper,
                    "mid": (lower + upper) / 2
                }

        else:

            lower = float(c["high"])
            upper = float(a["low"])

            if upper > lower:
                return {
                    "low": lower,
                    "high": upper,
                    "mid": (lower + upper) / 2
                }

    return None


# ============================================================
# ORDER BLOCK
# ============================================================

def detect_order_block(candles, direction):

    for i in range(
        len(candles) - 2,
        max(2, len(candles) - 25),
        -1
    ):

        previous = candles[i - 1]
        impulse = candles[i]

        o = float(impulse["open"])
        close = float(impulse["close"])

        candle_range = max(
            float(impulse["high"])
            - float(impulse["low"]),
            1e-9
        )

        body_ratio = (
            abs(close - o) / candle_range
        )

        if body_ratio < 0.65:
            continue

        prev_o = float(previous["open"])
        prev_c = float(previous["close"])

        if (
            direction == "BUY"
            and prev_c < prev_o
            and close > o
        ):
            return {
                "low": float(previous["low"]),
                "high": float(previous["high"])
            }

        if (
            direction == "SELL"
            and prev_c > prev_o
            and close < o
        ):
            return {
                "low": float(previous["low"]),
                "high": float(previous["high"])
            }

    return None


# ============================================================
# SETUP FILTER
# ============================================================

def build_setup(
    c15,
    trend,
    sweep,
    asian_high,
    asian_low
):

    direction = (
        "BUY"
        if sweep["type"] == "BULLISH_SWEEP"
        else "SELL"
    )

    structure = detect_structure(
        c15, sweep["type"]
    )

    fvg = detect_fvg(c15, direction)

    order_block = detect_order_block(
        c15, direction
    )

    atr = get_atr(c15)

    if not structure:
        return None, "No confirmed swing break"

    if not fvg and not order_block:
        return None, "No recent FVG or Order Block"

    if (
        direction == "BUY"
        and trend != "BULLISH"
    ):
        return None, "BUY conflicts with 1H trend"

    if (
        direction == "SELL"
        and trend != "BEARISH"
    ):
        return None, "SELL conflicts with 1H trend"

    if atr is None or atr <= 0:
        return None, "ATR unavailable"

    return {
        "direction": direction,
        "sweep": sweep,
        "structure": structure,
        "fvg": fvg,
        "order_block": order_block,
        "atr": atr,
        "asian_high": asian_high,
        "asian_low": asian_low,
        "trend": trend,
        "price": float(c15[-1]["close"])
    }, None


# ============================================================
# CHART GENERATOR
# ============================================================

def generate_chart(candles, setup=None):

    if not candles:
        return None

    rows = candles[-60:]

    width = 1000
    height = 620
    margin = 65

    image = Image.new(
        "RGB",
        (width, height),
        "#111827"
    )

    draw = ImageDraw.Draw(image)

    highs = [
        float(c["high"]) for c in rows
    ]

    lows = [
        float(c["low"]) for c in rows
    ]

    max_price = max(highs)
    min_price = min(lows)

    padding = (
        (max_price - min_price) * 0.08
        or max_price * 0.001
    )

    max_price += padding
    min_price -= padding

    price_range = max(
        max_price - min_price,
        1e-9
    )

    chart_height = height - 2 * margin
    chart_width = width - 2 * margin

    candle_width = chart_width / len(rows)

    def get_y(price):
        return (
            height - margin
            - (
                (price - min_price)
                / price_range
                * chart_height
            )
        )

    for grid in range(5):

        yy = margin + grid * chart_height / 4

        draw.line(
            (margin, yy, width - margin, yy),
            fill="#263244",
            width=1
        )

        label = (
            max_price
            - grid * price_range / 4
        )

        draw.text(
            (8, yy - 7),
            f"{label:.5f}",
            fill="#cbd5e1"
        )

    for i, candle in enumerate(rows):

        o, h, l, c = (
            float(candle[k])
            for k in (
                "open", "high", "low", "close"
            )
        )

        x = (
            margin
            + i * candle_width
            + candle_width / 2
        )

        color = (
            "#22c55e"
            if c >= o
            else "#ef4444"
        )

        draw.line(
            (x, get_y(h), x, get_y(l)),
            fill=color,
            width=2
        )

        top, bottom = sorted(
            (get_y(o), get_y(c))
        )

        draw.rectangle(
            (
                x - max(2, candle_width * 0.28),
                top,
                x + max(2, candle_width * 0.28),
                max(top + 1, bottom)
            ),
            fill=color
        )

    if setup:

        for key, color, label in (
            ("asian_high", "#f59e0b", "Asian High"),
            ("asian_low", "#f59e0b", "Asian Low")
        ):

            value = setup.get(key)

            if value is not None:

                yy = get_y(value)

                draw.line(
                    (margin, yy, width - margin, yy),
                    fill=color,
                    width=2
                )

                draw.text(
                    (width - 145, yy - 16),
                    f"{label}: {value:.5f}",
                    fill=color
                )

    draw.text(
        (margin, 18),
        "SMC SNIPER | 15M | Market Analysis",
        fill="#e5e7eb"
    )

    output = io.BytesIO()

    image.save(
        output,
        format="PNG",
        optimize=True
    )

    return output.getvalue()


# ============================================================
# AI PROMPT
# ============================================================

def make_ai_prompt(pair, setup):

    return f"""
You are a cautious Smart Money Concepts chart reviewer.

PAIR: {pair}
15m price: {setup['price']}
1H trend: {setup['trend']}
Sweep: {setup['sweep']['type']}
Sweep time: {setup['sweep']['time']}

Asian high: {setup['asian_high']}
Asian low: {setup['asian_low']}

Structure: {setup['structure']}
FVG: {setup['fvg']}
Order Block: {setup['order_block']}
ATR: {setup['atr']}

Inspect the attached 15-minute chart.

Look for:
1. CHoCH or BOS confirmation.
2. Fair Value Gap.
3. Order Block.
4. Displacement.
5. Rejection.
6. Whether the setup agrees with the 1H trend.

Do not invent patterns.

If uncertain, return:
{{"signal":"NO TRADE","reasoning":"..."}}.

If confirmed, return ONLY JSON:

{{
"signal":"BUY or SELL",
"entry":number,
"sl":number,
"tp":number,
"confidence":70-100,
"reasoning":"Maximum two short sentences"
}}

Minimum reward-to-risk: {MIN_RR}:1.

Never guarantee a profitable trade.
"""


def extract_json(text):

    if not isinstance(text, str):
        raise ValueError("AI response is not text")

    cleaned = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        text.strip(),
        flags=re.IGNORECASE
    )

    start = cleaned.find("{")
    end = cleaned.rfind("}")

    if start < 0 or end <= start:
        raise ValueError("No JSON object found")

    return json.loads(
        cleaned[start:end + 1]
    )


# ============================================================
# GEMINI VISION
# ============================================================

def ai_gemini(prompt, image_bytes):

    if not GEMINI_API_KEY:
        raise RuntimeError("Gemini key missing")

    encoded = base64.b64encode(
        image_bytes
    ).decode("ascii")

    url = (
        f"{GEMINI_BASE}/{GEMINI_MODEL}"
        ":generateContent"
    )

    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {
                    "inline_data": {
                        "mime_type": "image/png",
                        "data": encoded
                    }
                }
            ]
        }],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": MAX_AI_TOKENS,
            "responseMimeType": "application/json"
        }
    }

    response = SESSION.post(
        url,
        params={"key": GEMINI_API_KEY},
        json=payload,
        timeout=45
    )

    data = response.json()

    if not response.ok:
        raise RuntimeError(
            f"Gemini HTTP {response.status_code}: {data}"
        )

    try:
        return data["candidates"][0][
            "content"
        ]["parts"][0]["text"]

    except (KeyError, IndexError, TypeError):
        raise RuntimeError(
            f"Gemini returned no usable response: {data}"
        )


# ============================================================
# GROQ / OPENROUTER VISION
# ============================================================

def ai_openai_compatible(
    provider,
    url,
    key,
    model,
    prompt,
    image_bytes,
    extra_headers=None
):

    if not key:
        raise RuntimeError(
            f"{provider} key missing"
        )

    encoded = base64.b64encode(
        image_bytes
    ).decode("ascii")

    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json"
    }

    if extra_headers:
        headers.update(extra_headers)

    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": (
                            "data:image/png;base64,"
                            + encoded
                        )
                    }
                }
            ]
        }],
        "response_format": {
            "type": "json_object"
        },
        "temperature": 0.1,
        "max_tokens": MAX_AI_TOKENS
    }

    response = SESSION.post(
        url,
        headers=headers,
        json=payload,
        timeout=50
    )

    data = response.json()

    if not response.ok:
        raise RuntimeError(
            f"{provider} HTTP {response.status_code}: {data}"
        )

    try:
        return data["choices"][0][
            "message"
        ]["content"]

    except (KeyError, IndexError, TypeError):
        raise RuntimeError(
            f"{provider} returned no usable response: {data}"
        )


# ============================================================
# OPENROUTER FREE VISION MODEL DISCOVERY
# ============================================================

def discover_openrouter_free_vision_model():

    global last_openrouter_model

    if OPENROUTER_MODEL:
        return OPENROUTER_MODEL

    if last_openrouter_model:
        return last_openrouter_model

    if not OPENROUTER_API_KEY:
        raise RuntimeError(
            "OpenRouter key missing"
        )

    response = SESSION.get(
        OPENROUTER_MODELS_URL,
        params={
            "input_modalities": "image",
            "max_price": 0
        },
        timeout=25
    )

    response.raise_for_status()

    models = response.json().get("data", [])

    candidates = []

    for model in models:

        model_id = model.get("id", "")

        architecture = (
            model.get("architecture", {}) or {}
        )

        modalities = (
            architecture.get("input_modalities", [])
            or []
        )

        pricing = model.get("pricing", {}) or {}

        is_free = (
            model_id.endswith(":free")
            or (
                str(pricing.get("prompt", "1"))
                in ("0", "0.0", "0.000000")
                and
                str(pricing.get("completion", "1"))
                in ("0", "0.0", "0.000000")
            )
        )

        if "image" in modalities and is_free:
            candidates.append(model_id)

    if not candidates:
        raise RuntimeError(
            "No free vision model currently listed by OpenRouter."
        )

    candidates.sort(
        key=lambda value: (
            0 if "gemma" in value.lower() else 1,
            value
        )
    )

    last_openrouter_model = candidates[0]

    log.info(
        "Selected OpenRouter model: %s",
        last_openrouter_model
    )

    return last_openrouter_model


# ============================================================
# THREE-ENGINE FALLBACK
# ============================================================

def call_ai_chain(pair, setup, chart):

    prompt = make_ai_prompt(pair, setup)

    providers = []

    if GEMINI_API_KEY:

        providers.append((
            "Gemini",
            lambda: ai_gemini(prompt, chart)
        ))

    if GROQ_API_KEY:

        providers.append((
            "Groq",
            lambda: ai_openai_compatible(
                "Groq",
                GROQ_URL,
                GROQ_API_KEY,
                GROQ_MODEL,
                prompt,
                chart
            )
        ))

    if OPENROUTER_API_KEY:

        providers.append((
            "OpenRouter",
            lambda: ai_openai_compatible(
                "OpenRouter",
                OPENROUTER_URL,
                OPENROUTER_API_KEY,
                discover_openrouter_free_vision_model(),
                prompt,
                chart,
                {
                    "HTTP-Referer": "https://render.com",
                    "X-Title": "SMC Sniper Bot"
                }
            )
        ))

    for name, call in providers:

        try:

            log.info(
                "Requesting %s analysis for %s",
                name,
                pair
            )

            raw = call()

            parsed = extract_json(raw)

            if (
                not isinstance(parsed, dict)
                or not parsed.get("signal")
            ):
                raise ValueError(
                    "AI JSON missing signal"
                )

            log.info(
                "%s returned valid JSON for %s",
                name,
                pair
            )

            return parsed, name

        except Exception as exc:

            log.warning(
                "%s failed for %s: %s",
                name,
                pair,
                exc
            )

    return None, None


# ============================================================
# INDEPENDENT TRADE VALIDATION
# ============================================================

def validate_trade(trade, setup):

    try:

        signal = str(
            trade.get("signal", "")
        ).upper().strip()

        if signal == "NO TRADE":
            return None, "AI rejected setup"

        if signal not in ("BUY", "SELL"):
            return None, "Unknown signal"

        if signal != setup["direction"]:
            return None, "Direction conflicts with sweep"

        entry = float(trade["entry"])
        sl = float(trade["sl"])
        tp = float(trade["tp"])

        current = float(setup["price"])
        atr = float(setup["atr"])

        if min(entry, sl, tp) <= 0:
            return None, "Invalid price"

        if (
            abs(entry - current) / current
            > MAX_ENTRY_DISTANCE_PCT
        ):
            return None, "Entry too far from current price"

        if abs(entry - current) > max(
            atr * 1.5,
            current * 0.0005
        ):
            return None, "Entry too far relative to ATR"

        if signal == "BUY":

            if not (sl < entry < tp):
                return None, "Invalid BUY price structure"

        else:

            if not (tp < entry < sl):
                return None, "Invalid SELL price structure"

        risk = abs(entry - sl)
        reward = abs(tp - entry)

        if risk <= 0:
            return None, "Zero stop-loss distance"

        rr = reward / risk

        if rr < MIN_RR:
            return None, (
                f"R:R {rr:.2f} below minimum {MIN_RR}"
            )

        if risk < atr * 0.15:
            return None, "Stop loss too tight"

        confidence = int(
            float(trade.get("confidence", 0))
        )

        if confidence < 70:
            return None, "Confidence below 70"

        return {
            "signal": signal,
            "entry": entry,
            "sl": sl,
            "tp": tp,
            "rr": rr,
            "confidence": confidence,
            "reasoning": str(
                trade.get(
                    "reasoning",
                    "SMC conditions detected"
                )
            )[:500]
        }, None

    except (KeyError, TypeError, ValueError) as exc:

        return None, f"Invalid trade fields: {exc}"


# ============================================================
# SCAN ONE PAIR
# ============================================================

def scan_pair(pair):

    c15_raw = get_candles(pair, "15min")

    time.sleep(API_DELAY)

    c1h_raw = get_candles(pair, "1h")

    time.sleep(API_DELAY)

    c15 = keep_closed_candles(c15_raw, 15)
    c1h = keep_closed_candles(c1h_raw, 60)

    if len(c15) < 70 or len(c1h) < 55:

        log.warning(
            "%s: Not enough closed candles. 15m=%s 1h=%s",
            pair,
            len(c15),
            len(c1h)
        )

        return

    trend, ema20_value, ema50_value = (
        get_1h_trend(c1h)
    )

    if trend == "UNKNOWN":
        return

    today_utc = datetime.now(
        timezone.utc
    ).date()

    asian_high, asian_low = get_asian_range(
        c15,
        today_utc
    )

    if asian_high is None:

        log.info(
            "%s: Asian range not available yet",
            pair
        )

        return

    sweep = find_recent_sweep(
        c15,
        asian_high,
        asian_low
    )

    if not sweep:

        log.info(
            "%s: No recent liquidity sweep",
            pair
        )

        return

    if last_signal.get(pair) == sweep["time"]:

        log.info(
            "%s: Sweep already alerted",
            pair
        )

        return

    setup, reason = build_setup(
        c15,
        trend,
        sweep,
        asian_high,
        asian_low
    )

    if not setup:

        log.info(
            "%s: Filtered out: %s",
            pair,
            reason
        )

        return

    log.info(
        "%s: Candidate %s setup",
        pair,
        setup["direction"]
    )

    chart = generate_chart(c15, setup)

    if not chart:
        return

    trade, provider = call_ai_chain(
        pair,
        setup,
        chart
    )

    if not trade:

        log.error(
            "%s: All AI providers failed",
            pair
        )

        send_telegram(
            "⚠️ <b>SMC bot:</b> AI analysis unavailable for "
            + html.escape(pair)
            + ". No trade alert sent."
        )

        return

    validated, reject_reason = validate_trade(
        trade,
        setup
    )

    if not validated:

        log.info(
            "%s: Trade rejected: %s",
            pair,
            reject_reason
        )

        return

    digits = (
        3 if "JPY" in pair
        else 2 if "XAU" in pair
        else 5
    )

    caption = (
        f"🎯 <b>SMC SNIPER: "
        f"{validated['signal']} "
        f"{html.escape(pair)}</b>\n"
        f"🕒 Sweep: "
        f"{html.escape(sweep['time'])} UTC\n"
        f"📈 1H trend: {trend} (EMA20/EMA50)\n"
        f"📍 Entry: <code>"
        f"{validated['entry']:.{digits}f}</code>\n"
        f"🛑 SL: <code>"
        f"{validated['sl']:.{digits}f}</code>\n"
        f"🎯 TP: <code>"
        f"{validated['tp']:.{digits}f}</code>\n"
        f"⚖️ R:R: 1:{validated['rr']:.2f}\n"
        f"🧠 Confidence: "
        f"{validated['confidence']}/100\n"
        f"🤖 Reviewed by: "
        f"{html.escape(provider)}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"<b>SMC reasoning:</b> "
        f"{html.escape(validated['reasoning'])}\n\n"
        f"<i>Analysis only. Not a guaranteed signal "
        f"or financial advice. Confirm spread, execution "
        f"and risk before trading.</i>"
    )

    if send_telegram_photo(chart, caption):

        last_signal[pair] = sweep["time"]

        log.info(
            "Telegram alert sent: %s %s",
            pair,
            validated["signal"]
        )


# ============================================================
# MAIN LOOP
# ============================================================

def main_loop():

    check_config()

    log.info(
        "SMC SNIPER BOT STARTED | Pairs=%s | Scan=%ss",
        ",".join(PAIRS),
        SCAN_INTERVAL
    )

    send_telegram(
        "👁️ <b>SMC Sniper Bot ONLINE</b>\n\n"
        f"Pairs: {html.escape(', '.join(PAIRS))}\n"
        "Strategy: 1H EMA trend + 15M Asian sweep "
        "+ structure/FVG/OB filters.\n"
        "Mode: Alerts only. No automatic order execution."
    )

    while True:

        started = time.time()

        now = datetime.now(timezone.utc)

        wat = now + timedelta(
            hours=WAT_OFFSET
        )

        log.info(
            "[%s WAT] Starting market scan",
            wat.strftime("%H:%M")
        )

        for pair in PAIRS:

            try:
                scan_pair(pair)

            except Exception as exc:

                log.exception(
                    "Scan error for %s: %s",
                    pair,
                    exc
                )

            time.sleep(API_DELAY)

        elapsed = time.time() - started

        wait = max(
            10,
            SCAN_INTERVAL - elapsed
        )

        log.info(
            "Scan complete in %.1fs. Sleeping %.1fs",
            elapsed,
            wait
        )

        time.sleep(wait)


# ============================================================
# START
# ============================================================

if __name__ == "__main__":

    threading.Thread(
        target=run_web_server,
        daemon=True
    ).start()

    main_loop()
