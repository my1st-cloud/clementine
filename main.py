import os
import time
import requests
from datetime import datetime

# ── CONFIG ────────────────────────────────────────────────────────────────────
TELEGRAM_TOKEN    = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID  = os.environ.get("TELEGRAM_CHAT_ID", "")
TOP_GAINERS_COUNT = 30
MIN_GAIN_24H      = 15.0
MIN_IMBALANCE     = 60.0
RSI_LONG_MIN      = 45.0
RSI_LONG_MAX      = 80.0
RSI_SHORT_MIN     = 20.0
RSI_SHORT_MAX     = 55.0
VOLUME_SURGE_MULT = 1.2
MIN_VOLUME_USDT   = 5_000_000

# ── TELEGRAM ──────────────────────────────────────────────────────────────────
def send_telegram(message: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TELEGRAM] Not configured — printing only")
        print(message)
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message,
                  "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=10
        )
        if r.status_code != 200:
            print(f"[TELEGRAM ERROR] {r.text}")
    except Exception as e:
        print(f"[TELEGRAM EXCEPTION] {e}")

# ── BYBIT API ─────────────────────────────────────────────────────────────────
BASE = "https://api.bybit.com"

def get_candidates():
    """Fetch top gainers and losers from Bybit linear perpetuals."""
    try:
        r = requests.get(
            f"{BASE}/v5/market/tickers",
            params={"category": "linear"},
            timeout=10
        )
        r.raise_for_status()
        data = r.json()
        if data.get("retCode") != 0:
            print(f"[BYBIT ERROR] {data.get('retMsg')}")
            return [], []

        tickers = data["result"]["list"]
        usdt = [
            t for t in tickers
            if t["symbol"].endswith("USDT")
            and float(t.get("turnover24h", 0)) >= MIN_VOLUME_USDT
            and t.get("price24hPcnt") not in (None, "", "0")
        ]

        gainers = sorted(
            [t for t in usdt if float(t["price24hPcnt"]) * 100 >= MIN_GAIN_24H],
            key=lambda x: float(x["price24hPcnt"]), reverse=True
        )[:TOP_GAINERS_COUNT]

        losers = sorted(
            [t for t in usdt if float(t["price24hPcnt"]) * 100 <= -MIN_GAIN_24H],
            key=lambda x: float(x["price24hPcnt"])
        )[:TOP_GAINERS_COUNT]

        return gainers, losers
    except Exception as e:
        print(f"[BYBIT ERROR] get_candidates: {e}")
        return [], []

def get_order_book(symbol: str):
    """Get order book bid/ask imbalance from Bybit."""
    try:
        r = requests.get(
            f"{BASE}/v5/market/orderbook",
            params={"category": "linear", "symbol": symbol, "limit": 50},
            timeout=10
        )
        r.raise_for_status()
        data = r.json()
        if data.get("retCode") != 0:
            return None
        ob = data["result"]
        bid_vol = sum(float(b[1]) for b in ob["b"])
        ask_vol = sum(float(a[1]) for a in ob["a"])
        total = bid_vol + ask_vol
        if total == 0:
            return None
        return {"bid_pct": bid_vol / total * 100, "ask_pct": ask_vol / total * 100}
    except Exception as e:
        print(f"[BYBIT ERROR] get_order_book {symbol}: {e}")
        return None

def get_klines(symbol: str, interval="15", limit=50):
    """Fetch klines for RSI and volume from Bybit."""
    try:
        r = requests.get(
            f"{BASE}/v5/market/kline",
            params={"category": "linear", "symbol": symbol,
                    "interval": interval, "limit": limit},
            timeout=10
        )
        r.raise_for_status()
        data = r.json()
        if data.get("retCode") != 0:
            return None, None
        # Bybit returns [startTime, open, high, low, close, volume, turnover]
        klines = data["result"]["list"]
        closes  = [float(k[4]) for k in klines]
        volumes = [float(k[5]) for k in klines]
        return closes, volumes
    except Exception as e:
        print(f"[BYBIT ERROR] get_klines {symbol}: {e}")
        return None, None

def calc_rsi(closes: list, period=6):
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, period + 1):
        change = closes[-i] - closes[-(i + 1)]
        gains.append(change if change >= 0 else 0)
        losses.append(abs(change) if change < 0 else 0)
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    return 100 - (100 / (1 + avg_gain / avg_loss))

def check_volume_surge(volumes: list):
    if not volumes or len(volumes) < 10:
        return False, 0, 0
    avg = sum(volumes[-11:-1]) / 10
    cur = volumes[-1]
    return (cur / avg >= VOLUME_SURGE_MULT if avg > 0 else False), cur, avg

# ── RSI LABELS ────────────────────────────────────────────────────────────────
def rsi_label(rsi: float, direction: str) -> str:
    if direction == "LONG":
        if rsi <= 65:  return f"{rsi:.1f} ✅ Ideal"
        if rsi <= 75:  return f"{rsi:.1f} ⚡ Elevated — watch TP"
        return             f"{rsi:.1f} ⚠️ High — tighten TP"
    else:
        if rsi >= 35:  return f"{rsi:.1f} ✅ Ideal"
        if rsi >= 25:  return f"{rsi:.1f} ⚡ Elevated — watch TP"
        return             f"{rsi:.1f} ⚠️ Low — tighten TP"

def setup_quality(rsi: float, direction: str) -> str:
    if direction == "LONG":
        if rsi <= 65:  return "🔥 HIGH QUALITY SETUP"
        if rsi <= 75:  return "✅ GOOD SETUP"
        return             "⚠️ LATE ENTRY — USE TIGHTER TP"
    else:
        if rsi >= 35:  return "🔥 HIGH QUALITY SETUP"
        if rsi >= 25:  return "✅ GOOD SETUP"
        return             "⚠️ LATE ENTRY — USE TIGHTER TP"

# ── ALERT BUILDER ─────────────────────────────────────────────────────────────
def build_alert(asset: dict, direction: str, now: str) -> str:
    emoji     = "🟢" if direction == "LONG" else "🔴"
    wall      = f"Ask {asset['ask_pct']:.1f}%" if direction == "LONG" else f"Bid {asset['bid_pct']:.1f}%"
    wall_note = "sell wall above = liquidity target ↑" if direction == "LONG" else "buy wall below = liquidity target ↓"
    action    = "Look for LONG entry" if direction == "LONG" else "Look for SHORT entry"
    return (
        f"🚨 <b>{direction} SETUP {emoji} — {asset['symbol']}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"💰 Price: <b>${asset['price']}</b>\n"
        f"📈 24h Change: <b>{asset['gain']:+.2f}%</b>\n"
        f"📊 Order Book: <b>{wall}</b>\n"
        f"    └ {wall_note}\n"
        f"⚡ RSI(6): <b>{rsi_label(asset['rsi'], direction)}</b>\n"
        f"🔊 Volume: <b>{asset['vol_ratio']:.1f}x</b> above avg\n"
        f"💵 24h Vol: <b>${asset['volume_usdt']/1e6:.1f}M</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📊 {setup_quality(asset['rsi'], direction)}\n"
        f"✅ Score: <b>{asset['score']}/8</b>\n"
        f"• " + "\n• ".join(asset["reasons"]) + "\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👉 {action}\n"
        f"⚠️ Run TradeCheck before entry. Max 3x lev.\n"
        f"🕐 {now}"
    )

# ── CORE CHECKER ──────────────────────────────────────────────────────────────
def check_asset(ticker: dict, direction: str):
    symbol   = ticker["symbol"]
    gain     = float(ticker["price24hPcnt"]) * 100
    price    = float(ticker["lastPrice"])
    vol_usdt = float(ticker.get("turnover24h", 0))

    ob = get_order_book(symbol)
    if not ob:
        return None
    if direction == "LONG" and ob["ask_pct"] < MIN_IMBALANCE:
        return None
    if direction == "SHORT" and ob["bid_pct"] < MIN_IMBALANCE:
        return None

    closes, volumes = get_klines(symbol)
    if not closes:
        return None
    rsi = calc_rsi(closes)
    if rsi is None:
        return None
    if direction == "LONG" and not (RSI_LONG_MIN <= rsi <= RSI_LONG_MAX):
        return None
    if direction == "SHORT" and not (RSI_SHORT_MIN <= rsi <= RSI_SHORT_MAX):
        return None

    surge, cur_vol, avg_vol = check_volume_surge(volumes)
    if not surge:
        return None

    score, reasons = 0, []
    imbalance  = ob["ask_pct"] if direction == "LONG" else ob["bid_pct"]
    side_label = "Ask wall" if direction == "LONG" else "Bid wall"

    if imbalance >= 65:
        score += 2; reasons.append(f"{side_label} {imbalance:.1f}% 🔥🔥")
    else:
        score += 1; reasons.append(f"{side_label} {imbalance:.1f}%")

    if abs(gain) >= 25:
        score += 2; reasons.append(f"{gain:+.1f}% 24h 🚀🚀")
    else:
        score += 1; reasons.append(f"{gain:+.1f}% 24h")

    sweet = (55 <= rsi <= 65) if direction == "LONG" else (35 <= rsi <= 45)
    if sweet:
        score += 2; reasons.append(f"RSI {rsi:.0f} sweet spot ✅")
    else:
        score += 1; reasons.append(f"RSI {rsi:.0f}")

    vol_ratio = cur_vol / avg_vol if avg_vol > 0 else 0
    if vol_ratio >= 2.0:
        score += 2; reasons.append(f"Volume {vol_ratio:.1f}x surge 🔥🔥")
    else:
        score += 1; reasons.append(f"Volume {vol_ratio:.1f}x avg")

    return {
        "symbol": symbol, "price": price, "gain": gain,
        "ask_pct": ob["ask_pct"], "bid_pct": ob["bid_pct"],
        "rsi": rsi, "vol_ratio": vol_ratio,
        "volume_usdt": vol_usdt, "score": score, "reasons": reasons,
    }

# ── SCANNER ───────────────────────────────────────────────────────────────────
def scan():
    now = datetime.utcnow().strftime("%H:%M UTC")
    print(f"\n[{now}] Scanning...")
    gainers, losers = get_candidates()
    print(f"  Long  candidates: {len(gainers)}")
    print(f"  Short candidates: {len(losers)}")

    matched = []
    for ticker, direction in [(t, "LONG") for t in gainers] + [(t, "SHORT") for t in losers]:
        result = check_asset(ticker, direction)
        if result:
            result["direction"] = direction
            matched.append(result)
        time.sleep(0.3)

    if not matched:
        print("  No setups matched this scan.")
        return

    matched.sort(key=lambda x: x["score"], reverse=True)
    print(f"  {len(matched)} setup(s) found!")
    for asset in matched:
        send_telegram(build_alert(asset, asset["direction"], now))
        print(f"  ✅ ALERT: {asset['symbol']} {asset['direction']} — Score {asset['score']}/8")

# ── MAIN ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 50)
    print("  CRYPTO SETUP SCANNER — $50K → $100K")
    print("  Powered by Bybit API")
    print("=" * 50)
    print(f"  LONG  — Ask ≥ {MIN_IMBALANCE}% | RSI {RSI_LONG_MIN}–{RSI_LONG_MAX}")
    print(f"  SHORT — Bid ≥ {MIN_IMBALANCE}% | RSI {RSI_SHORT_MIN}–{RSI_SHORT_MAX}")
    print(f"  24h move   ≥ {MIN_GAIN_24H}%")
    print(f"  Volume     ≥ {VOLUME_SURGE_MULT}x average")
    print(f"  Min vol    ${MIN_VOLUME_USDT/1e6:.0f}M USDT")
    print("=" * 50)
    if not TELEGRAM_TOKEN:
        print("\n⚠️  TELEGRAM_TOKEN not set\n")
    scan()
