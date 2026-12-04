#!/usr/bin/env python3
"""
LIVE PAPER TRADING BOT — BTC ATM PUT (DELTA EXCHANGE INDIA)
===========================================================
Locked Rules (Dec 4, 2026):
  - Session Window : 9:08 PM IST to 12:00 AM IST (no new entries after 11:30 PM IST)
  - Direction      : Downside ONLY (Live Next-Day Expiry ATM Put on Delta Exchange India)
  - Entry Engine   : Proven Volatility Filter + 4-Point Bearish Technical Setup
  - Capital / Trade: ₹6,000 deployed per trade (fixed ₹85/USD Delta conversion)
  - Stop Loss      : FIXED ₹1,000 (NO trailing stop loss)
  - Profit Target  : Book full profit at -1.25% BTC downside move (or 30-min time exit)
  - Cooldown       : 5 minutes mandatory cooldown between trades
  - Kill Switch    : Stop automatically for the night after 2 consecutive losses
  - Screen Output  : Minute-by-minute analysis BEFORE entry; SILENT during trade until EXIT/SL/TARGET
  - Safety         : 100% READ-ONLY PAPER TRADING (NO API KEYS, NO REAL ORDERS)
"""

import csv
import os
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

# ========================== CONFIGURATION ==========================
CAPITAL_INR = 6000.0
FIXED_SL_INR = 1000.0
TARGET_BTC_DROP_PCT = 0.0125      # 1.25% downside move in BTC
HOLD_MINUTES = 30
COOLDOWN_MINUTES = 5
MAX_CONSEC_LOSSES = 2             # Kill switch after 2 consecutive losses

USD_INR = 85.0                    # Delta Exchange India fixed conversion rate
LOT_BTC = 0.001                   # 1 BTC option contract = 0.001 BTC
OPT_NOTIONAL_FEE_RATE = 0.0001    # Delta India: 0.01% of notional
OPT_PREM_FEE_CAP = 0.035          # Capped at 3.5% of option premium
GST_RATE = 0.18                   # 18% GST on trading fees

START_HOUR_IST, START_MIN_IST = 21, 8             # 9:08 PM IST
LAST_ENTRY_HOUR_IST, LAST_ENTRY_MIN_IST = 23, 30  # 11:30 PM IST (so 30m trade ends by 12:00 AM)

SCAN_INTERVAL_SEC = 60            # Minute-by-minute analysis while waiting
TRADE_POLL_SEC = 5                # Silent 5-second live quote check while in trade

DELTA_BASE_URL = "https://api.india.delta.exchange"
BINANCE_BASE_URL = "https://data-api.binance.vision"
LOG_CSV = "dec04_btc_put_paper_log.csv"

IST = timezone(timedelta(hours=5, minutes=30))
HTTP = requests.Session()
HTTP.headers.update({"Accept": "application/json", "User-Agent": "BTC-Put-Paper-Bot/1.0"})


# ========================== TIME & FEE HELPERS ==========================
def now_ist() -> datetime:
    return datetime.now(IST)


def calc_delta_option_fee_usd(btc_spot: float, option_price_per_btc: float, lots: int) -> float:
    """Exact Delta Exchange India one-side option fee (USD, incl. 18% GST)."""
    qty_btc = lots * LOT_BTC
    notional_usd = btc_spot * qty_btc
    prem_usd = option_price_per_btc * qty_btc
    raw_fee = min(OPT_NOTIONAL_FEE_RATE * notional_usd, OPT_PREM_FEE_CAP * prem_usd)
    return raw_fee * (1.0 + GST_RATE)


def size_lots_for_capital(btc_spot: float, entry_ask: float, capital_inr: float):
    """Deploy up to ₹6,000 reserving entry fee + 18% GST upfront."""
    cap_usd = capital_inr / USD_INR
    cost_per_lot = entry_ask * LOT_BTC
    fee_per_lot = calc_delta_option_fee_usd(btc_spot, entry_ask, 1)
    total_per_lot = cost_per_lot + fee_per_lot
    if total_per_lot <= 0:
        return 0, 0.0, 0.0
    lots = int(cap_usd // total_per_lot)
    prem_usd = lots * cost_per_lot
    entry_fee_usd = calc_delta_option_fee_usd(btc_spot, entry_ask, lots)
    return lots, prem_usd, entry_fee_usd


def get_next_day_expiry_code(ref_ist: datetime) -> str:
    """Returns DDMMYY for next calendar day (e.g., Dec 4 -> '051226')."""
    nxt = ref_ist.date() + timedelta(days=1)
    return nxt.strftime("%d%m%y")


# ========================== MARKET DATA FETCHERS ==========================
def fetch_binance_klines(interval: str, limit: int = 150) -> pd.DataFrame:
    r = HTTP.get(
        f"{BINANCE_BASE_URL}/api/v3/klines",
        params={"symbol": "BTCUSDT", "interval": interval, "limit": limit},
        timeout=15,
    )
    r.raise_for_status()
    cols = [
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "quote_vol", "trades", "taker_buy_base", "taker_buy_quote", "ignore",
    ]
    df = pd.DataFrame(r.json(), columns=cols)
    df["ts_utc"] = pd.to_datetime(df["open_time"].astype("int64"), unit="ms", utc=True)
    for c in ["open", "high", "low", "close", "volume", "taker_buy_base"]:
        df[c] = df[c].astype("float64")
    return df


def fetch_delta_btc_spot() -> float:
    """Live BTC spot/index price from Delta Exchange India (fallback to Binance)."""
    try:
        r = HTTP.get(f"{DELTA_BASE_URL}/v2/tickers/BTCUSD", timeout=10)
        r.raise_for_status()
        res = r.json().get("result", {})
        px = res.get("spot_price") or res.get("mark_price") or res.get("close")
        if px:
            return float(px)
    except Exception:
        pass
    r2 = HTTP.get(f"{BINANCE_BASE_URL}/api/v3/ticker/price", params={"symbol": "BTCUSDT"}, timeout=10)
    r2.raise_for_status()
    return float(r2.json()["price"])


def fetch_delta_atm_put(btc_spot: float, expiry_ddmmyy: str):
    """Finds live Next-Day Expiry ATM Put on Delta Exchange India with real Ask/Bid quotes."""
    r = HTTP.get(
        f"{DELTA_BASE_URL}/v2/tickers",
        params={"contract_types": "put_options", "underlying_asset_symbols": "BTC"},
        timeout=15,
    )
    r.raise_for_status()
    tickers = r.json().get("result", [])
    if not tickers:
        return None

    candidates = []
    suffix = f"-{expiry_ddmmyy}"
    for t in tickers:
        sym = str(t.get("symbol", ""))
        if not sym.startswith("P-BTC-") or not sym.endswith(suffix):
            continue
        strike_raw = t.get("strike_price")
        if strike_raw is None:
            parts = sym.split("-")
            if len(parts) >= 3 and parts[2].isdigit():
                strike_raw = parts[2]
        if strike_raw is None:
            continue
        strike = float(strike_raw)
        quotes = t.get("quotes") or {}
        ask = float(quotes["best_ask"]) if quotes.get("best_ask") else None
        bid = float(quotes["best_bid"]) if quotes.get("best_bid") else None
        mark = float(t["mark_price"]) if t.get("mark_price") else None
        if ask is None and mark is None:
            continue
        candidates.append({
            "symbol": sym,
            "strike": strike,
            "dist": abs(strike - btc_spot),
            "best_ask": ask if ask and ask > 0 else mark,
            "best_bid": bid if bid and bid > 0 else (mark * 0.99 if mark else None),
            "mark_price": mark,
        })

    if not candidates:
        return None
    candidates.sort(key=lambda x: x["dist"])
    return candidates[0]


def fetch_option_live_quote(symbol: str) -> dict:
    """Fetch live Best Bid / Best Ask / Spot for the active Put contract."""
    r = HTTP.get(f"{DELTA_BASE_URL}/v2/tickers/{symbol}", timeout=10)
    r.raise_for_status()
    res = r.json().get("result", {})
    quotes = res.get("quotes") or {}
    ask = float(quotes["best_ask"]) if quotes.get("best_ask") else None
    bid = float(quotes["best_bid"]) if quotes.get("best_bid") else None
    mark = float(res["mark_price"]) if res.get("mark_price") else None
    spot = float(res["spot_price"]) if res.get("spot_price") else fetch_delta_btc_spot()
    return {
        "best_ask": ask if ask and ask > 0 else mark,
        "best_bid": bid if bid and bid > 0 else mark,
        "mark_price": mark,
        "spot_price": spot,
    }


# ========================== TECHNICAL & VOLATILITY ENGINE ==========================
def compute_rsi(series: pd.Series, period: int = 14) -> float:
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1.0 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1.0 / period, adjust=False).mean()
    rs = gain / (loss + 1e-9)
    return float((100.0 - (100.0 / (1.0 + rs))).iloc[-1])


def evaluate_bearish_setup(btc_live: float) -> dict:
    """
    Combines:
      1. Volatility Gate (ATR ratio >= 1.05 OR prev 15m range >= 0.35% OR 5m vol >= 1.30x avg)
      2. 4-Point Bearish Technical Confluence:
         - B1: Live BTC < Intraday IST VWAP AND < 5m EMA(20)
         - B2: 5m RSI(14) between 25 and 48 (active downside momentum, not exhausted)
         - B3: 30m Spot Taker Buy Ratio < 0.48 (aggressive selling flow)
         - B4: Live BTC < Previous completed 5m candle Low (active breakdown trigger)
    """
    df15 = fetch_binance_klines("15m", limit=120)
    df5 = fetch_binance_klines("5m", limit=120)

    # Strictly use COMPLETED candles (exclude the currently forming last row [-1])
    c15 = df15.iloc[:-1].copy().reset_index(drop=True)
    c5 = df5.iloc[:-1].copy().reset_index(drop=True)

    # Gate 1: Volatility Filter
    tr15 = pd.concat([
        (c15["high"] - c15["low"]),
        (c15["high"] - c15["close"].shift(1)).abs(),
        (c15["low"] - c15["close"].shift(1)).abs(),
    ], axis=1).max(axis=1)
    atr14 = float(tr15.rolling(14).mean().iloc[-1])
    atr96 = float(tr15.rolling(96, min_periods=48).mean().iloc[-1])
    atr_ratio = atr14 / (atr96 + 1e-9)
    prev15_range_pct = float((c15["high"].iloc[-1] - c15["low"].iloc[-1]) / c15["open"].iloc[-1] * 100.0)
    vol5_ratio = float(c5["volume"].iloc[-1] / (c5["volume"].rolling(20).mean().iloc[-1] + 1e-9))
    vol_pass = (atr_ratio >= 1.05) or (prev15_range_pct >= 0.35) or (vol5_ratio >= 1.30)

    # Gate 2: 4-Point Bearish Confluence
    c5["date_ist"] = c5["ts_utc"].dt.tz_convert(IST).dt.strftime("%Y-%m-%d")
    today_str = now_ist().strftime("%Y-%m-%d")
    day5 = c5[c5["date_ist"] == today_str]
    if len(day5) == 0:
        day5 = c5.tail(36)
    tp = (day5["high"] + day5["low"] + day5["close"]) / 3.0
    vwap_ist = float((tp * day5["volume"]).sum() / (day5["volume"].sum() + 1e-9))
    ema20_5m = float(c5["close"].ewm(span=20, adjust=False).mean().iloc[-1])
    rsi_5m = compute_rsi(c5["close"], 14)

    taker_ratio_30m = float(c15["taker_buy_base"].tail(2).sum() / (c15["volume"].tail(2).sum() + 1e-9))
    prev5_low = float(c5["low"].iloc[-1])

    b1_trend = (btc_live < vwap_ist) and (btc_live < ema20_5m)
    b2_rsi = (25.0 <= rsi_5m <= 48.0)
    b3_flow = (taker_ratio_30m < 0.48)
    b4_break = (btc_live < prev5_low)

    score = int(b1_trend) + int(b2_rsi) + int(b3_flow) + int(b4_break)
    trigger_entry = vol_pass and (score == 4)

    return {
        "vol_pass": vol_pass,
        "atr_ratio": atr_ratio,
        "prev15_range_pct": prev15_range_pct,
        "vol5_ratio": vol5_ratio,
        "vwap_ist": vwap_ist,
        "ema20_5m": ema20_5m,
        "rsi_5m": rsi_5m,
        "taker_ratio_30m": taker_ratio_30m,
        "prev5_low": prev5_low,
        "b1_trend": b1_trend,
        "b2_rsi": b2_rsi,
        "b3_flow": b3_flow,
        "b4_break": b4_break,
        "score": score,
        "trigger_entry": trigger_entry,
    }


# ========================== CSV LOGGER ==========================
CSV_HEADERS = [
    "trade_no", "date_ist", "entry_time_ist", "exit_time_ist", "hold_mins",
    "option_symbol", "strike", "lots", "entry_btc", "exit_btc", "btc_drop_pct",
    "entry_ask_usd", "exit_bid_usd", "entry_spread_pct", "deployed_inr",
    "gross_pnl_inr", "total_fee_gst_inr", "net_pnl_inr", "exit_reason",
    "session_cum_pnl_inr", "consec_losses",
]


def append_trade_csv(row_dict: dict) -> None:
    file_exists = os.path.isfile(LOG_CSV)
    with open(LOG_CSV, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row_dict)


# ========================== MAIN LIVE PAPER ENGINE ==========================
def main():
    start_ref = now_ist()
    expiry_code = get_next_day_expiry_code(start_ref)

    session_start = start_ref.replace(hour=START_HOUR_IST, minute=START_MIN_IST, second=0, microsecond=0)
    last_entry_dt = start_ref.replace(hour=LAST_ENTRY_HOUR_IST, minute=LAST_ENTRY_MIN_IST, second=0, microsecond=0)
    session_end = (start_ref + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

    print("=" * 84)
    print("  LIVE PAPER TRADING BOT — BTC ATM PUT (DELTA EXCHANGE INDIA — READ-ONLY)")
    print("=" * 84)
    print(f"  Current Time IST  : {start_ref.strftime('%Y-%m-%d %H:%M:%S IST')}")
    print(f"  Scanning Window   : {session_start.strftime('%I:%M %p')} -> {last_entry_dt.strftime('%I:%M %p')} IST (Hard Exit: 12:00 AM IST)")
    print(f"  Expiry Selected   : Next-Day Expiry ({expiry_code})")
    print(f"  Capital / SL / Tgt: ₹{CAPITAL_INR:,.0f} deployed | Fixed SL = -₹{FIXED_SL_INR:,.0f} (NO Trail) | Target = -1.25% BTC")
    print(f"  Controls          : 30m Max Hold | {COOLDOWN_MINUTES}m Cooldown | Kill Switch = {MAX_CONSEC_LOSSES} Consecutive Losses")
    print(f"  Log File          : {os.path.abspath(LOG_CSV)}")
    print("=" * 84)

    # Instant Connectivity Self-Test
    try:
        btc_test = fetch_delta_btc_spot()
        put_test = fetch_delta_atm_put(btc_test, expiry_code)
        if put_test:
            spr = ((put_test["best_ask"] - put_test["best_bid"]) / put_test["best_ask"] * 100.0) if put_test["best_bid"] else 0.0
            print(f"  [API CHECK OK] Live Delta BTC=${btc_test:,.2f} | ATM Put={put_test['symbol']} | Ask=${put_test['best_ask']:.2f} | Bid=${put_test['best_bid']:.2f} (Spread={spr:.2f}%)")
        else:
            print(f"  [API CHECK WARN] Live BTC=${btc_test:,.2f}, but no Put found for suffix -{expiry_code} yet.")
    except Exception as e:
        print(f"  [API CHECK ERROR] {e} — check internet connection!")

    # Wait cleanly if started before 9:08 PM IST
    if now_ist() < session_start:
        wait_s = int((session_start - now_ist()).total_seconds())
        print(f"\n  Waiting {wait_s // 60}m {wait_s % 60}s until {session_start.strftime('%I:%M %p IST')} to start scanning...")
        while now_ist() < session_start:
            time.sleep(min(10, max(1, (session_start - now_ist()).total_seconds())))
        print(f"\n  [{now_ist().strftime('%H:%M:%S IST')}] 9:08 PM IST REACHED — LIVE MINUTE-BY-MINUTE SCANNING STARTED!\n")

    trade_no = 0
    consec_losses = 0
    session_pnl_inr = 0.0
    cooldown_until = None

    while now_ist() < session_end:
        t_now = now_ist()

        # Check Kill Switch
        if consec_losses >= MAX_CONSEC_LOSSES:
            print("\n" + "!" * 84)
            print(f"  [{t_now.strftime('%H:%M:%S IST')}] KILL SWITCH TRIGGERED ({MAX_CONSEC_LOSSES} consecutive losses). Stopping for tonight.")
            print("!" * 84)
            break

        # Stop taking new entries after 11:30 PM IST
        if t_now > last_entry_dt:
            print(f"\n  [{t_now.strftime('%H:%M:%S IST')}] Past 11:30 PM IST cutoff (no new 30m entries). Session finished cleanly.")
            break

        # Enforce 5-minute cooldown between trades
        if cooldown_until and t_now < cooldown_until:
            rem_s = int((cooldown_until - t_now).total_seconds())
            print(f"[{t_now.strftime('%H:%M:%S IST')}] COOLDOWN ACTIVE ({rem_s // 60}m {rem_s % 60:02d}s remaining before next scan)...")
            time.sleep(min(SCAN_INTERVAL_SEC, max(1, rem_s)))
            continue

        # ---------------- MINUTE-BY-MINUTE PRE-TRADE ANALYSIS ----------------
        try:
            btc_px = fetch_delta_btc_spot()
            sig = evaluate_bearish_setup(btc_px)
            opt = fetch_delta_atm_put(btc_px, expiry_code)

            if opt is None:
                print(f"[{t_now.strftime('%H:%M:%S IST')}] BTC=${btc_px:,.2f} | Waiting for Delta next-day ATM Put (-{expiry_code})...")
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            spr_pct = ((opt["best_ask"] - opt["best_bid"]) / opt["best_ask"] * 100.0) if (opt["best_ask"] and opt["best_bid"]) else 0.0
            vol_str = f"PASS (ATR={sig['atr_ratio']:.2f}x, 15mR={sig['prev15_range_pct']:.2f}%, Vol5={sig['vol5_ratio']:.1f}x)" if sig["vol_pass"] else f"FAIL (ATR={sig['atr_ratio']:.2f}x, 15mR={sig['prev15_range_pct']:.2f}%)"
            b_flags = (
                f"Trend<VWAP&EMA:{'Y' if sig['b1_trend'] else 'N'}, "
                f"RSI5={sig['rsi_5m']:.1f}:{'Y' if sig['b2_rsi'] else 'N'}, "
                f"SellFlow({sig['taker_ratio_30m']:.2f}):{'Y' if sig['b3_flow'] else 'N'}, "
                f"Brk5mLow(${sig['prev5_low']:,.0f}):{'Y' if sig['b4_break'] else 'N'}"
            )
            status = ">>> ENTER PUT <<<" if sig["trigger_entry"] else "WAITING"
            print(
                f"[{t_now.strftime('%H:%M:%S IST')}] BTC=${btc_px:,.2f} | Vol={vol_str} | "
                f"Bear={sig['score']}/4 ({b_flags}) | {opt['symbol']} Ask=${opt['best_ask']:.2f} Bid=${opt['best_bid']:.2f} (Spr={spr_pct:.2f}%) -> {status}"
            )

            if not sig["trigger_entry"]:
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            # ---------------- EXECUTE LIVE PAPER ENTRY ----------------
            entry_time = now_ist()
            entry_btc = btc_px
            entry_ask = float(opt["best_ask"])
            lots, prem_usd, entry_fee_usd = size_lots_for_capital(entry_btc, entry_ask, CAPITAL_INR)
            if lots <= 0:
                print(f"[{entry_time.strftime('%H:%M:%S IST')}] Skipping entry: ATM Put premium too high for ₹{CAPITAL_INR:,.0f}.")
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            trade_no += 1
            qty_btc = lots * LOT_BTC
            deployed_inr = prem_usd * USD_INR
            target_btc_px = entry_btc * (1.0 - TARGET_BTC_DROP_PCT)
            max_exit_time = min(entry_time + timedelta(minutes=HOLD_MINUTES), session_end)

            print("\n" + "=" * 84)
            print(f"  TRADE #{trade_no} ENTERED (PAPER) @ {entry_time.strftime('%H:%M:%S IST')}")
            print(f"  Contract       : {opt['symbol']} (Strike ${opt['strike']:,.0f}, Next-Day Expiry {expiry_code})")
            print(f"  BTC Entry Spot : ${entry_btc:,.2f}  |  Target (-1.25%): ${target_btc_px:,.2f}")
            print(f"  Option Ask Fill: ${entry_ask:.2f}/BTC | Lots: {lots} ({qty_btc:.3f} BTC) | Deployed: ₹{deployed_inr:,.2f}")
            print(f"  Entry Fee+GST  : ₹{entry_fee_usd * USD_INR:.2f} | Entry Spread: {spr_pct:.2f}%")
            print(f"  Risk Rules     : FIXED SL = -₹{FIXED_SL_INR:,.0f} (NO Trail) | Max Exit: {max_exit_time.strftime('%H:%M:%S IST')}")
            print("  Monitoring live Delta Bid & BTC silently until TARGET / STOP LOSS / 30M EXIT...")
            print("=" * 84)

            # ---------------- SILENT ACTIVE TRADE MONITOR ----------------
            exit_reason = None
            exit_time = None
            exit_btc = entry_btc
            exit_bid = entry_ask
            gross_pnl_inr = 0.0
            total_fee_inr = 0.0
            net_pnl_inr = 0.0

            while True:
                time.sleep(TRADE_POLL_SEC)
                chk_time = now_ist()
                try:
                    q = fetch_option_live_quote(opt["symbol"])
                    cur_bid = float(q["best_bid"])
                    cur_btc = float(q["spot_price"])
                except Exception:
                    continue  # Silent retry on temporary network hiccup

                exit_fee_usd = calc_delta_option_fee_usd(cur_btc, cur_bid, lots)
                tot_fee_usd = entry_fee_usd + exit_fee_usd
                gross_usd = (cur_bid - entry_ask) * qty_btc
                net_usd = gross_usd - tot_fee_usd
                cur_net_inr = net_usd * USD_INR

                # 1. Fixed Hard Stop Loss (-₹1,000, NO trailing)
                if cur_net_inr <= -FIXED_SL_INR:
                    exit_reason = "STOP_LOSS_HIT"
                # 2. Fixed Profit Target (-1.25% BTC downside move)
                elif cur_btc <= target_btc_px:
                    exit_reason = "TARGET_HIT_1.25%"
             # 3. 30-Minute Time Exit (or 12:00 AM hard session close)
                elif chk_time >= max_exit_time:
                    exit_reason = "30M_TIME_EXIT" if chk_time < session_end else "MIDNIGHT_EXIT"

                if exit_reason:
                    exit_time = chk_time
                    exit_btc = cur_btc
                    exit_bid = cur_bid
                    gross_pnl_inr = gross_usd * USD_INR
                    total_fee_inr = tot_fee_usd * USD_INR
                    net_pnl_inr = cur_net_inr
                    break

            # ---------------- TRADE EXIT BLOCK (ONLY PRINT AFTER ENTRY) ----------------
            hold_mins = round((exit_time - entry_time).total_seconds() / 60.0, 2)
            btc_drop_pct = (entry_btc - exit_btc) / entry_btc * 100.0
            session_pnl_inr += net_pnl_inr
            consec_losses = (consec_losses + 1) if net_pnl_inr < 0 else 0
            cooldown_until = exit_time + timedelta(minutes=COOLDOWN_MINUTES)

            print("\n" + "-" * 84)
            print(f"  TRADE #{trade_no} CLOSED — {exit_reason} @ {exit_time.strftime('%H:%M:%S IST')} (Held: {hold_mins:.1f} min)")
            print(f"  BTC Move       : ${entry_btc:,.2f} -> ${exit_btc:,.2f} ({btc_drop_pct:+.2f}% drop)")
            print(f"  Option Fill    : Entry Ask ${entry_ask:.2f} -> Exit Bid ${exit_bid:.2f}")
            print(f"  Gross P&L      : ₹{gross_pnl_inr:+,.2f} | Real Delta Fee+GST: ₹{total_fee_inr:,.2f}")
            print(f"  NET P&L (INR)  : ₹{net_pnl_inr:+,.2f} | Session Total: ₹{session_pnl_inr:+,.2f} | Consec Losses: {consec_losses}/{MAX_CONSEC_LOSSES}")
            print("-" * 84 + "\n")

            append_trade_csv({
                "trade_no": trade_no,
                "date_ist": entry_time.strftime("%Y-%m-%d"),
                "entry_time_ist": entry_time.strftime("%H:%M:%S"),
                "exit_time_ist": exit_time.strftime("%H:%M:%S"),
                "hold_mins": hold_mins,
                "option_symbol": opt["symbol"],
                "strike": opt["strike"],
                "lots": lots,
                "entry_btc": round(entry_btc, 2),
                "exit_btc": round(exit_btc, 2),
                "btc_drop_pct": round(btc_drop_pct, 4),
                "entry_ask_usd": round(entry_ask, 2),
                "exit_bid_usd": round(exit_bid, 2),
                "entry_spread_pct": round(spr_pct, 3),
                "deployed_inr": round(deployed_inr, 2),
                "gross_pnl_inr": round(gross_pnl_inr, 2),
                "total_fee_gst_inr": round(total_fee_inr, 2),
                "net_pnl_inr": round(net_pnl_inr, 2),
                "exit_reason": exit_reason,
                "session_cum_pnl_inr": round(session_pnl_inr, 2),
                "consec_losses": consec_losses,
            })

        except KeyboardInterrupt:
            print("\n  Bot stopped manually by user.")
            break
        except Exception as e:
            print(f"[{now_ist().strftime('%H:%M:%S IST')}] Temporary fetch error: {e} — retrying in 15s...")
            time.sleep(15)

    # Final Nightly Summary
    print("\n" + "=" * 84)
    print(f"  SESSION COMPLETE ({now_ist().strftime('%Y-%m-%d %H:%M:%S IST')})")
    print(f"  Total Paper Trades : {trade_no}")
    print(f"  Final Net P&L (INR): ₹{session_pnl_inr:+,.2f} (Virtual Ending Capital: ₹{CAPITAL_INR + session_pnl_inr:,.2f})")
    print(f"  Saved CSV Log      : {os.path.abspath(LOG_CSV)}")
    print("=" * 84)


if __name__ == "__main__":
    main()