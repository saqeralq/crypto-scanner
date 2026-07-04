#!/usr/bin/env python3
"""
halal_crypto_scanner.py
-----------------------
Scans the top 100 Binance USDT pairs (by 24h volume) on 1-hour candles,
applies a halal exclusion filter, and pushes at most a handful of
high-probability alerts to your phone via Pushover.

Two signals are checked, on the most recently CLOSED 1H candle:
  1. Volume Spike + RSI Oversold  -> candle volume >= 2x the 20-candle
     average AND RSI(14) <= 35
  2. 1H Breakout                  -> candle closed above the highest high
     of the previous 15 candles, with volume >= 1.5x the 20-candle average

Designed to run once per invocation (schedule it every 15 minutes with
cron / Task Scheduler / GitHub Actions), or continuously with --loop.

Only one dependency: requests   ->   pip install requests
No Binance API key is needed: all endpoints used here are public,
read-only market data.
"""

import sys
import time
import requests

# ============================ CONFIG ============================

# Pushover credentials (see setup guide). Leave as-is to run in
# "dry run" mode, which prints alerts to the terminal instead.
PUSHOVER_USER_KEY = "YOUR_PUSHOVER_USER_KEY"
PUSHOVER_APP_TOKEN = "YOUR_PUSHOVER_APP_TOKEN"

QUOTE = "USDT"            # quote currency for pairs to scan
TOP_N = 100               # how many pairs (by 24h volume) to track
SCAN_INTERVAL_MIN = 15    # how often the script is scheduled to run
MAX_ALERTS_PER_SCAN = 4   # hard cap so your phone never gets spammed

# --- Signal 1: Volume Spike + RSI Oversold ---
RSI_PERIOD = 14
RSI_OVERSOLD = 35.0       # RSI at or below this = oversold
VOL_AVG_PERIOD = 20       # candles used for the average-volume baseline
VOL_SPIKE_MULT = 2.0      # candle volume must be >= this x average

# --- Signal 2: Breakout ---
BREAKOUT_LOOKBACK = 15    # resistance = highest high of the last N candles
BREAKOUT_VOL_MULT = 1.5   # confirming volume must be >= this x average

# --- Stop-loss suggestion ---
STOP_SWING_LOOKBACK = 10  # look for the swing low over the last N candles
STOP_FALLBACK_PCT = 0.025 # fallback: 2.5% below entry if the swing low
                          # is too far away (or above entry)

# ======================= EXCLUSION LISTS ========================
# These are BASE assets (the part before USDT). Edit freely.
# The filter is a starting point that reflects common halal screens;
# the final judgement on any specific token is yours.

STABLECOINS = {
    "USDT", "USDC", "BUSD", "DAI", "TUSD", "FDUSD", "USDP", "PAX",
    "UST", "USTC", "GUSD", "EUR", "AEUR", "EURI", "USDE", "USD1", "XUSD",
}

GAMBLING_LINKED = {
    "FUN",   # FunFair - casino platform
    "WIN",   # WINkLink - gaming/gambling ecosystem on TRON
}

# DeFi tokens tied to lending/borrowing (riba) or governance of
# interest-bearing protocols. AAVE and DYDX flagged per your earlier screens.
DEFI_LENDING_GOVERNANCE = {
    "AAVE", "COMP", "MKR", "DYDX", "UNI", "SUSHI", "CRV", "CVX",
    "CAKE", "1INCH", "LDO", "PENDLE", "KAVA", "XVS", "JST", "ALPACA",
    "MORPHO", "ENA",
}

# Staking/interest-bearing wrappers and yield derivatives.
INTEREST_OR_YIELD_DERIVATIVES = {
    "BETH", "WBETH", "ETHFI", "SSV",
}

# Add anything else you personally exclude here.
EXTRA_EXCLUSIONS = set()

# Binance leveraged tokens carry these suffixes; always skipped.
LEVERAGED_SUFFIXES = ("UP", "DOWN", "BULL", "BEAR")

EXCLUDED_BASES = (
    STABLECOINS | GAMBLING_LINKED | DEFI_LENDING_GOVERNANCE
    | INTEREST_OR_YIELD_DERIVATIVES | EXTRA_EXCLUSIONS
)

# Main API first, then Binance's dedicated public market-data mirror.
# The mirror serves identical endpoints and often works when the main
# domain is slow, rate-limited, or blocked by an ISP.
BINANCE_HOSTS = [
    "https://api.binance.com",
    "https://data-api.binance.vision",
]

# ============================ HELPERS ===========================

def fetch_json(path, params=None):
    """One place for all HTTP calls. Tries each host twice with a short
    backoff, so one flaky connection or a blocked domain can't kill the
    scan - it just falls through to the mirror."""
    last_err = None
    for attempt in range(2):
        for host in BINANCE_HOSTS:
            try:
                r = requests.get(host + path, params=params, timeout=20)
                r.raise_for_status()
                return r.json()
            except requests.exceptions.RequestException as e:
                last_err = e
        time.sleep(2 * (attempt + 1))  # brief backoff before round two
    raise last_err


def get_top_symbols():
    """Top N USDT pairs by 24h quote volume, after halal filtering."""
    tickers = fetch_json("/api/v3/ticker/24hr")
    candidates = []
    for t in tickers:
        sym = t["symbol"]
        if not sym.endswith(QUOTE):
            continue
        base = sym[: -len(QUOTE)]
        if base in EXCLUDED_BASES:
            continue
        # Skip leveraged tokens like BTCUP / ETHDOWN.
        if any(base.endswith(sfx) for sfx in LEVERAGED_SUFFIXES):
            continue
        try:
            qv = float(t["quoteVolume"])
        except (KeyError, ValueError):
            continue
        if qv > 0:
            candidates.append((sym, qv))
    candidates.sort(key=lambda x: x[1], reverse=True)
    return [sym for sym, _ in candidates[:TOP_N]]


def rsi(closes, period=RSI_PERIOD):
    """Wilder-smoothed RSI, matching what TradingView/Binance display."""
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_gain, avg_loss = gains / period, losses / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(d, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0.0)) / period
    if avg_loss == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def evaluate(symbol):
    """Fetch 1H candles for one pair and return an alert dict, or None.

    We evaluate the most recently CLOSED candle only, and only if it
    closed within the last scan interval. Because the script runs every
    15 minutes but candles are hourly, this guarantees each signal can
    fire at most once - stateless de-duplication, no database needed.
    """
    kl = fetch_json("/api/v3/klines",
                    {"symbol": symbol, "interval": "1h", "limit": 60})
    now_ms = int(time.time() * 1000)

    # Drop the still-forming candle (its close time is in the future).
    closed = [k for k in kl if int(k[6]) <= now_ms]
    if len(closed) < VOL_AVG_PERIOD + BREAKOUT_LOOKBACK + 2:
        return None  # not enough history (e.g. a very new listing)

    last = closed[-1]
    # Freshness gate: skip if this candle already triggered a previous scan.
    grace_ms = 60_000  # 1 minute of slack for scheduler drift
    if now_ms - int(last[6]) > SCAN_INTERVAL_MIN * 60_000 + grace_ms:
        return None

    closes = [float(k[4]) for k in closed]
    vols = [float(k[5]) for k in closed]
    price = closes[-1]

    # Baseline volume = average of the 20 candles BEFORE the signal candle,
    # so the spike itself doesn't inflate its own baseline.
    vol_avg = sum(vols[-(VOL_AVG_PERIOD + 1):-1]) / VOL_AVG_PERIOD
    if vol_avg <= 0:
        return None
    vol_ratio = vols[-1] / vol_avg

    signals = []

    r = rsi(closes)
    if r is not None and vol_ratio >= VOL_SPIKE_MULT and r <= RSI_OVERSOLD:
        signals.append(f"Volume Spike + RSI Oversold (RSI {r:.0f}, vol {vol_ratio:.1f}x)")

    # Resistance = highest high of the candles before the signal candle.
    resistance = max(float(k[2]) for k in closed[-(BREAKOUT_LOOKBACK + 1):-1])
    if price > resistance and vol_ratio >= BREAKOUT_VOL_MULT:
        signals.append(f"1H Breakout above {fmt(resistance)} (vol {vol_ratio:.1f}x)")

    if not signals:
        return None

    # Suggested stop: recent swing low if it sits sensibly below entry,
    # otherwise a plain 2.5% below entry.
    swing_low = min(float(k[3]) for k in closed[-STOP_SWING_LOOKBACK:])
    if price * 0.90 <= swing_low < price:
        stop = swing_low
    else:
        stop = price * (1 - STOP_FALLBACK_PCT)

    base = symbol[: -len(QUOTE)]
    return {
        "pair": f"{base}/{QUOTE}",
        "signals": signals,
        "price": price,
        "entry": price,
        "stop": stop,
        "stop_pct": (stop / price - 1) * 100,
        "url": f"https://www.binance.com/en/trade/{base}_{QUOTE}",
        "strength": vol_ratio,  # used to rank alerts if there are many
    }


def fmt(x):
    """Sensible decimal places whether the coin trades at $60,000 or $0.004."""
    if x >= 1000:
        return f"${x:,.0f}"
    if x >= 1:
        return f"${x:,.2f}"
    return f"${x:.6f}".rstrip("0")


def send_alert(a):
    title = f"🚨 {a['pair']} — {a['signals'][0].split(' (')[0]}"
    body = (
        "\n".join(a["signals"]) + "\n"
        f"Price: {fmt(a['price'])}\n"
        f"Entry: ~{fmt(a['entry'])}\n"
        f"Stop-Loss: {fmt(a['stop'])} ({a['stop_pct']:.1f}%)"
    )
    if PUSHOVER_USER_KEY.startswith("YOUR_"):
        # Dry-run mode: no credentials yet, print instead of pushing.
        print(f"[DRY RUN] {title}\n{body}\n📊 {a['url']}\n")
        return
    resp = requests.post(
        "https://api.pushover.net/1/messages.json",
        data={
            "token": PUSHOVER_APP_TOKEN,
            "user": PUSHOVER_USER_KEY,
            "title": title,
            "message": body,
            "url": a["url"],
            "url_title": "📊 Open Binance chart",
        },
        timeout=15,
    )
    if resp.status_code != 200:
        print(f"Pushover error {resp.status_code}: {resp.text}", file=sys.stderr)


# ============================= MAIN =============================

def run_scan():
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{started}] Scan started...")
    try:
        symbols = get_top_symbols()
    except Exception as e:
        print(f"Could not fetch symbol list: {e}", file=sys.stderr)
        return

    alerts = []
    for i, sym in enumerate(symbols, 1):
        if i % 20 == 0:
            print(f"  ...{i}/{len(symbols)} pairs checked")  # heartbeat
        try:
            a = evaluate(sym)
            if a:
                alerts.append(a)
        except Exception as e:
            # One bad pair (delisted, weird data) shouldn't kill the scan.
            print(f"  skipped {sym}: {e}", file=sys.stderr)
        time.sleep(0.12)  # stay well under Binance's public rate limits

    # Strongest signals first, hard cap so alerts stay scarce and meaningful.
    alerts.sort(key=lambda a: a["strength"], reverse=True)
    for a in alerts[:MAX_ALERTS_PER_SCAN]:
        send_alert(a)

    print(f"[{started}] Scan done: {len(symbols)} pairs, "
          f"{len(alerts)} signal(s), {min(len(alerts), MAX_ALERTS_PER_SCAN)} sent.")


if __name__ == "__main__":
    if "--loop" in sys.argv:
        # For platforms that prefer one long-running process.
        while True:
            run_scan()
            time.sleep(SCAN_INTERVAL_MIN * 60)
    else:
        run_scan()  # single pass - let cron/Task Scheduler do the timing
