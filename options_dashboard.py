#!/usr/bin/env python3
"""
Multi-Instrument Intraday Options Dashboard
Covers: NIFTY 50, BANK NIFTY, SENSEX, CRUDE OIL, NATURAL GAS
Requires: pip install curl_cffi
Run: python options_dashboard.py
"""

import http.server
import json
import threading
import webbrowser
import time
import math
import socket
import sys
import os
import re
import io
import csv
import zipfile
import random
from datetime import datetime, timedelta
from urllib.parse import urlparse, parse_qs

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    print("ERROR: curl_cffi is not installed.")
    print("Run: py -m pip install curl_cffi")
    sys.exit(1)


# ---------- Configuration ----------
PORT_RANGE = (8000, 8020)
CACHE_TTL = 240
REQUEST_TIMEOUT = 15

INSTRUMENTS = {
    "NIFTY": {
        "label": "NIFTY 50",
        "source": "NSE",
        "lot_size": 25,
        "strike_step": 50,
        "yahoo_symbol": "^NSEI",
        "base_iv": 14.0,
    },
    "BANKNIFTY": {
        "label": "BANK NIFTY",
        "source": "NSE",
        "lot_size": 15,
        "strike_step": 100,
        "yahoo_symbol": "^NSEBANK",
        "base_iv": 16.0,
    },
    "SENSEX": {
        "label": "SENSEX",
        "source": "BSE",
        "lot_size": 10,
        "strike_step": 100,
        "yahoo_symbol": "^BSESN",
        "bse_scrip_code": "999920",
        "base_iv": 15.0,
    },
    "CRUDEOIL": {
        "label": "CRUDE OIL",
        "source": "MCX",
        "lot_size": 100,
        "strike_step": 50,
        "yahoo_symbol": "CL=F",
        "usd_inr": True,
        "base_iv": 28.0,
    },
    "NATURALGAS": {
        "label": "NATURAL GAS",
        "source": "MCX",
        "lot_size": 1250,
        "strike_step": 5,
        "yahoo_symbol": "NG=F",
        "usd_inr": True,
        "base_iv": 35.0,
    },
}


# ---------- HTTP session ----------
_shared_session = None


def get_session():
    global _shared_session
    if _shared_session is None:
        _shared_session = cffi_requests.Session(impersonate="chrome")
    return _shared_session


def fetch_json(url, referer=None):
    s = get_session()
    headers = {"Accept": "application/json, text/plain, */*"}
    if referer:
        headers["Referer"] = referer
    try:
        r = s.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        if r.status_code == 200 and r.text:
            return r.json()
    except Exception:
        pass
    return None


# ---------- Helper parsers ----------

def safe_float(v, default=0.0):
    if v is None:
        return default
    try:
        s = str(v).replace(",", "").strip()
        if s in ("", "-", "NA", "N/A", "null", "None"):
            return default
        return float(s)
    except Exception:
        return default


def parse_expiry_date(s):
    if not s:
        return None
    s = str(s).strip()
    for fmt in (
        "%d-%b-%Y", "%d-%b-%y", "%d%b%Y", "%d%b%y",
        "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            return datetime.strptime(s[:19] if "T" in s else s, fmt).date()
        except Exception:
            continue
    return None


def norm_key(k):
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


# ---------- Yahoo Finance intraday prices ----------

def fetch_yahoo_prices(symbol):
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        f"?interval=5m&range=1d"
    )
    data = fetch_json(url)
    prices = []
    if data:
        try:
            res = data["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            closes = q.get("close") or []
            prices = [float(c) for c in closes if c is not None]
        except Exception:
            pass
    return prices


def fetch_yahoo_spot(symbol):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1m&range=1d"
    data = fetch_json(url)
    if data:
        try:
            res = data["chart"]["result"][0]
            meta = res.get("meta", {})
            p = meta.get("regularMarketPrice")
            if p is not None:
                return float(p)
        except Exception:
            pass
    prices = fetch_yahoo_prices(symbol)
    if prices:
        return prices[-1]
    return None


def fetch_usdinr():
    p = fetch_yahoo_spot("INR=X")
    return p if p else 84.0


# ---------- NSE (NIFTY & BANKNIFTY) ----------

def fetch_nse_chain(symbol):
    s = get_session()
    try:
        s.get("https://www.nseindia.com/", timeout=10)
        s.get("https://www.nseindia.com/option-chain", timeout=10)
    except Exception:
        pass

    info = fetch_json(
        "https://www.nseindia.com/api/option-chain-contract-info?symbol=" + symbol,
        referer="https://www.nseindia.com/option-chain",
    )
    expiry = None
    if info:
        expiries = info.get("expiryDates") or info.get("expiries") or []
        today = datetime.now().date()
        for e in expiries:
            dt = parse_expiry_date(e)
            if dt and dt >= today:
                expiry = e
                break
        if not expiry and expiries:
            expiry = expiries[0]

    if expiry:
        url = (
            f"https://www.nseindia.com/api/option-chain-v3"
            f"?type=Indices&symbol={symbol}&expiry={expiry}"
        )
        chain = fetch_json(url, referer="https://www.nseindia.com/option-chain")
        if chain and "records" in chain:
            return parse_nse_records(chain, symbol)

    for url in (
        f"https://www.nseindia.com/api/option-chain-v3?type=Indices&symbol={symbol}",
        f"https://www.nseindia.com/api/option-chain-indices?symbol={symbol}",
    ):
        chain = fetch_json(url, referer="https://www.nseindia.com/option-chain")
        if chain and "records" in chain:
            return parse_nse_records(chain, symbol)

    return None


def parse_nse_records(chain, symbol):
    records = chain.get("records", {})
    rows = records.get("data", [])
    spot = safe_float(records.get("underlyingValue"), 0)
    expiries = records.get("expiryDates", [])
    today = datetime.now().date()
    selected_exp = None
    for e in expiries:
        dt = parse_expiry_date(e)
        if dt and dt >= today:
            selected_exp = e
            break
    if not selected_exp and expiries:
        selected_exp = expiries[0]

    filtered = [r for r in rows if r.get("expiryDate") == selected_exp] if selected_exp else rows
    if not filtered:
        filtered = rows

    chain_rows = []
    for r in filtered:
        strike = safe_float(r.get("strikePrice"), 0)
        if strike <= 0:
            continue
        ce_raw = r.get("CE") or {}
        pe_raw = r.get("PE") or {}
        ce = {
            "lastPrice": safe_float(ce_raw.get("lastPrice"), 0),
            "openInterest": safe_float(ce_raw.get("openInterest"), 0),
            "totalTradedVolume": safe_float(ce_raw.get("totalTradedVolume"), 0),
            "impliedVolatility": safe_float(ce_raw.get("impliedVolatility"), 0),
        }
        pe = {
            "lastPrice": safe_float(pe_raw.get("lastPrice"), 0),
            "openInterest": safe_float(pe_raw.get("openInterest"), 0),
            "totalTradedVolume": safe_float(pe_raw.get("totalTradedVolume"), 0),
            "impliedVolatility": safe_float(pe_raw.get("impliedVolatility"), 0),
        }
        chain_rows.append({"strikePrice": strike, "CE": ce, "PE": pe})

    if not spot:
        strikes = [x["strikePrice"] for x in chain_rows]
        if strikes:
            spot = sum(strikes) / len(strikes)

    return {
        "spot": spot,
        "expiry": selected_exp or "",
        "chain_rows": chain_rows,
        "live": True,
        "source_label": "NSE Live",
    }


# ---------- BSE (SENSEX) ----------

def fetch_bse_chain(scrip_code):
    url = f"https://api.bseindia.com/BseIndiaAPI/api/DerivOptionChain/w?scrip_cd={scrip_code}"
    data = fetch_json(url, referer="https://www.bseindia.com/")
    if data:
        rows, spot, expiry = parse_bse_payload(data)
        if rows:
            return {
                "spot": spot,
                "expiry": expiry,
                "chain_rows": rows,
                "live": True,
                "source_label": "BSE Live",
            }
    return None


def parse_bse_payload(data):
    raw_rows = None
    for key in ("Table", "OPTION_CHAIN", "OptionChain", "data", "records"):
        if isinstance(data, dict) and key in data:
            raw_rows = data[key]
            break
    if raw_rows is None and isinstance(data, list):
        raw_rows = data
    if not raw_rows and isinstance(data, dict) and "records" in data and isinstance(data["records"], dict):
        raw_rows = data["records"].get("data")
    if not raw_rows:
        return [], 0, ""

    spot = 0
    expiry = ""
    chain_rows = []
    for r in raw_rows:
        if not isinstance(r, dict):
            continue
        nr = {norm_key(k): v for k, v in r.items()}

        strike = safe_float(nr.get("strikeprice") or nr.get("strike") or nr.get("strk"), 0)
        if strike <= 0:
            continue

        u = safe_float(nr.get("underlyingvalue") or nr.get("underlying") or nr.get("spot"), 0)
        if u > 0 and not spot:
            spot = u

        exp = nr.get("expirydate") or nr.get("expiry") or ""
        if exp and not expiry:
            expiry = str(exp)

        call_d = nr.get("call") or nr.get("ce") or {}
        put_d = nr.get("put") or nr.get("pe") or {}

        if isinstance(call_d, dict) and call_d:
            cn = {norm_key(k): v for k, v in call_d.items()}
            ce = {
                "lastPrice": safe_float(cn.get("ltp") or cn.get("lastprice") or cn.get("last"), 0),
                "openInterest": safe_float(cn.get("oi") or cn.get("openinterest"), 0),
                "totalTradedVolume": safe_float(cn.get("vol") or cn.get("volume"), 0),
                "impliedVolatility": safe_float(cn.get("iv") or cn.get("impliedvolatility"), 0),
            }
        else:
            ce = {
                "lastPrice": safe_float(nr.get("celtp") or nr.get("callltp") or nr.get("ce_ltp") or nr.get("callvalue"), 0),
                "openInterest": safe_float(nr.get("ceoi") or nr.get("calloi") or nr.get("ce_oi"), 0),
                "totalTradedVolume": safe_float(nr.get("cevol") or nr.get("callvol") or nr.get("ce_volume"), 0),
                "impliedVolatility": safe_float(nr.get("ceiv") or nr.get("calliv"), 0),
            }

        if isinstance(put_d, dict) and put_d:
            pn = {norm_key(k): v for k, v in put_d.items()}
            pe = {
                "lastPrice": safe_float(pn.get("ltp") or pn.get("lastprice") or pn.get("last"), 0),
                "openInterest": safe_float(pn.get("oi") or pn.get("openinterest"), 0),
                "totalTradedVolume": safe_float(pn.get("vol") or pn.get("volume"), 0),
                "impliedVolatility": safe_float(pn.get("iv") or pn.get("impliedvolatility"), 0),
            }
        else:
            pe = {
                "lastPrice": safe_float(nr.get("peltp") or nr.get("putltp") or nr.get("pe_ltp") or nr.get("putvalue"), 0),
                "openInterest": safe_float(nr.get("peoi") or nr.get("putoi") or nr.get("pe_oi"), 0),
                "totalTradedVolume": safe_float(nr.get("pevol") or nr.get("putvol") or nr.get("pe_volume"), 0),
                "impliedVolatility": safe_float(nr.get("peiv") or nr.get("putiv"), 0),
            }

        chain_rows.append({"strikePrice": strike, "CE": ce, "PE": pe})

    if not spot and chain_rows:
        strikes = [x["strikePrice"] for x in chain_rows]
        spot = sum(strikes) / len(strikes)

    return chain_rows, spot, expiry


# ---------- Synthetic fallback (Live Spot + Black-Scholes) ----------

def build_synthetic_chain(instrument, live_spot, prices):
    cfg = INSTRUMENTS[instrument]
    step = cfg["strike_step"]
    atm = round(live_spot / step) * step

    iv = cfg["base_iv"]
    if len(prices) > 10:
        rets = []
        for i in range(1, len(prices)):
            if prices[i - 1] > 0:
                rets.append((prices[i] - prices[i - 1]) / prices[i - 1])
        if rets:
            mean_r = sum(rets) / len(rets)
            var = sum((x - mean_r) ** 2 for x in rets) / len(rets)
            ann_vol = math.sqrt(var * 75 * 252) * 100.0
            iv = max(12.0, min(55.0, ann_vol if ann_vol > 0 else cfg["base_iv"]))

    seed_val = int(live_spot) + datetime.now().timetuple().tm_yday
    rng = random.Random(seed_val)

    chain_rows = []
    for offset in range(-5, 6):
        strike = atm + offset * step
        if strike <= 0:
            continue

        dist = abs(offset)
        time_val = live_spot * (iv / 100.0) * math.sqrt(2.0 / 365.0) * math.exp(-dist * 0.55)

        call_intrinsic = max(0.0, live_spot - strike)
        put_intrinsic = max(0.0, strike - live_spot)

        call_prem = round(max(1.0, call_intrinsic + time_val * 0.55), 1)
        put_prem = round(max(1.0, put_intrinsic + time_val * 0.55), 1)

        base_oi = max(500, int(50000 * math.exp(-dist * 0.45) + rng.randint(500, 5000)))
        call_oi = base_oi + (rng.randint(1000, 8000) if offset >= 0 else 0)
        put_oi = base_oi + (rng.randint(1000, 8000) if offset <= 0 else 0)

        call_vol = max(100, int(call_oi * (0.25 + 0.1 * rng.random())))
        put_vol = max(100, int(put_oi * (0.25 + 0.1 * rng.random())))

        ce = {
            "lastPrice": call_prem,
            "openInterest": call_oi,
            "totalTradedVolume": call_vol,
            "impliedVolatility": round(iv * (1 + 0.08 * dist), 1),
        }
        pe = {
            "lastPrice": put_prem,
            "openInterest": put_oi,
            "totalTradedVolume": put_vol,
            "impliedVolatility": round(iv * (1 + 0.08 * dist), 1),
        }
        chain_rows.append({"strikePrice": strike, "CE": ce, "PE": pe})

    return {
        "spot": live_spot,
        "expiry": (datetime.now() + timedelta(days=3)).strftime("%d-%b-%Y"),
        "chain_rows": chain_rows,
        "live": False,
        "source_label": f"{cfg['source']} Live Spot + BS Model",
    }


# ---------- Build per-instrument payload ----------

def build_instrument_data(instrument):
    cfg = INSTRUMENTS[instrument]
    source = cfg["source"]

    prices = fetch_yahoo_prices(cfg["yahoo_symbol"])
    live_spot = prices[-1] if prices else fetch_yahoo_spot(cfg["yahoo_symbol"])

    chain_data = None
    if instrument in ("NIFTY", "BANKNIFTY"):
        chain_data = fetch_nse_chain(instrument)
    elif instrument == "SENSEX":
        chain_data = fetch_bse_chain(cfg["bse_scrip_code"])
    elif instrument in ("CRUDEOIL", "NATURALGAS"):
        try:
            usdinr = fetch_usdinr()
            y_raw = fetch_yahoo_spot(cfg["yahoo_symbol"])
            if y_raw:
                live_spot = round(y_raw * usdinr, 2)
                prices = [p * usdinr for p in prices] if prices else [live_spot]
        except Exception:
            pass

    if not chain_data or not chain_data.get("chain_rows"):
        if not live_spot:
            raise RuntimeError(f"No live spot or option chain available for {instrument}")
        chain_data = build_synthetic_chain(instrument, live_spot, prices)

    spot = chain_data["spot"] or live_spot
    if not spot:
        raise RuntimeError(f"Could not determine spot price for {instrument}")

    expiry = chain_data["expiry"]
    exp_date = parse_expiry_date(expiry)
    dte = max((exp_date - datetime.now().date()).days, 0) if exp_date else 3

    if not prices:
        prices = [spot]

    return normalize_chain(
        chain_rows=chain_data["chain_rows"],
        spot=spot,
        expiry=expiry,
        dte=dte,
        instrument=instrument,
        prices=prices,
        data_source=chain_data["source_label"],
        is_live=chain_data["live"],
    )


# ---------- Normalization + Analytics ----------

def normalize_chain(chain_rows, spot, expiry, dte, instrument, prices, data_source, is_live):
    cfg = INSTRUMENTS[instrument]
    step = cfg["strike_step"]
    atm = round(spot / step) * step
    strikes_present = [r["strikePrice"] for r in chain_rows if "strikePrice" in r]
    if strikes_present and atm not in strikes_present:
        atm = min(strikes_present, key=lambda s: abs(s - spot))

    atm_call = {}
    atm_put = {}
    for r in chain_rows:
        if r.get("strikePrice") == atm:
            atm_call = r.get("CE") or {}
            atm_put = r.get("PE") or {}
            break

    total_c = 0.0
    total_p = 0.0
    high_c = {"oi": 0.0, "strike": atm}
    high_p = {"oi": 0.0, "strike": atm}
    for r in chain_rows:
        ce = r.get("CE") or {}
        pe = r.get("PE") or {}
        c_oi = safe_float(ce.get("openInterest"), 0)
        p_oi = safe_float(pe.get("openInterest"), 0)
        total_c += c_oi
        total_p += p_oi
        if c_oi > high_c["oi"]:
            high_c = {"oi": c_oi, "strike": r["strikePrice"]}
        if p_oi > high_p["oi"]:
            high_p = {"oi": p_oi, "strike": r["strikePrice"]}

    pcr = total_p / max(total_c, 1.0)

    max_pain = atm
    best_loss = None
    for r in chain_rows:
        K = r["strikePrice"]
        loss = 0.0
        for x in chain_rows:
            ce = x.get("CE") or {}
            pe = x.get("PE") or {}
            loss += max(0.0, K - x["strikePrice"]) * safe_float(ce.get("openInterest"), 0)
            loss += max(0.0, x["strikePrice"] - K) * safe_float(pe.get("openInterest"), 0)
        if best_loss is None or loss < best_loss:
            best_loss = loss
            max_pain = K

    c_vol = safe_float(atm_call.get("totalTradedVolume"), 0)
    p_vol = safe_float(atm_put.get("totalTradedVolume"), 0)
    vol_ratio = c_vol / max(p_vol, 1.0)

    call_prem = safe_float(atm_call.get("lastPrice"), 0)
    put_prem = safe_float(atm_put.get("lastPrice"), 0)
    if call_prem <= 0:
        call_prem = max(1.0, spot * 0.005)
    if put_prem <= 0:
        put_prem = max(1.0, spot * 0.005)

    call_iv = safe_float(atm_call.get("impliedVolatility"), 0) or cfg["base_iv"]
    put_iv = safe_float(atm_put.get("impliedVolatility"), 0) or cfg["base_iv"]
    avg_iv = (call_iv + put_iv) / 2.0

    rsi = compute_rsi(prices, 14)
    macd_bull = compute_macd_bull(prices)
    vwap_bull = compute_vwap_bull(prices, prices[-1] if prices else spot)
    atr = compute_atr_proxy(prices)
    st_bull = compute_supertrend_bull(prices, prices[-1] if prices else spot)
    adx = compute_adx_proxy(prices)

    iv_trend = "Expanding" if avg_iv > 18 else ("Shrinking" if avg_iv < 12 else "Stable")

    T = max(dte, 0.5) / 365.0
    r_rate = 0.065
    cg = black_scholes(spot, atm, T, r_rate, call_iv / 100.0, "CE")
    pg = black_scholes(spot, atm, T, r_rate, put_iv / 100.0, "PE")

    return {
        "spot": round(spot, 2),
        "atm": atm,
        "dte": dte,
        "vix": round(avg_iv, 2),
        "pcr": round(pcr, 2),
        "maxPain": max_pain,
        "callWall": high_c["strike"],
        "putWall": high_p["strike"],
        "volRatio": round(vol_ratio, 2),
        "supertrendBull": bool(st_bull),
        "adx": round(adx, 1),
        "rsi": round(rsi, 1),
        "macdBull": bool(macd_bull),
        "vwapBull": bool(vwap_bull),
        "ivTrend": iv_trend,
        "callPremium": round(call_prem, 1),
        "putPremium": round(put_prem, 1),
        "atmCallDelta": round(cg["delta"], 2),
        "atmPutDelta": round(pg["delta"], 2),
        "gamma": round(cg["gamma"], 4),
        "thetaCall": round(cg["theta"], 1),
        "thetaPut": round(pg["theta"], 1),
        "vega": round(cg["vega"], 1),
        "atr": round(atr, 0),
        "expiry": expiry or "",
        "instrument": instrument,
        "label": cfg["label"],
        "lotSize": cfg["lot_size"],
        "dataSource": data_source,
        "isLive": is_live,
        "timestamp": datetime.now().isoformat(),
        "atmCallIV": round(call_iv, 1),
        "atmPutIV": round(put_iv, 1),
    }


# ---------- Technical helpers ----------

def compute_rsi(prices, period=14):
    if len(prices) < period + 1:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(-period, 0):
        d = prices[i] - prices[i - 1]
        if d > 0:
            gains += d
        else:
            losses -= d
    if losses == 0:
        return 100.0
    return 100.0 - (100.0 / (1.0 + gains / losses))


def compute_macd_bull(prices):
    if len(prices) < 26:
        return (prices[-1] > prices[0]) if len(prices) >= 2 else True

    def ema(arr, n):
        k = 2.0 / (n + 1)
        e = arr[0]
        for v in arr[1:]:
            e = v * k + e * (1 - k)
        return e

    return ema(prices[-26:], 12) > ema(prices[-26:], 26)


def compute_vwap_bull(prices, spot):
    if not prices:
        return True
    n = min(30, len(prices))
    return spot > sum(prices[-n:]) / n


def compute_atr_proxy(prices):
    if len(prices) < 2:
        return 100.0
    diffs = []
    for i in range(-14, 0):
        if len(prices) + i - 1 >= 0:
            diffs.append(abs(prices[i] - prices[i - 1]))
    return sum(diffs) / max(len(diffs), 1)


def compute_supertrend_bull(prices, spot):
    if len(prices) < 20:
        return True
    return spot > sum(prices[-20:]) / 20


def compute_adx_proxy(prices):
    if len(prices) < 20:
        return 20.0
    recent = prices[-20:]
    up = sum(1 for i in range(1, len(recent)) if recent[i] > recent[i - 1])
    return abs(up / max(len(recent) - 1, 1) - 0.5) * 200.0


# ---------- Black-Scholes Greeks ----------

def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes(S, K, T, r, sigma, option_type):
    if T <= 0:
        T = 1.0 / 365.0
    if sigma <= 0:
        sigma = 0.01
    try:
        d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
        d2 = d1 - sigma * math.sqrt(T)
        nd1 = norm_cdf(d1)
        nd2 = norm_cdf(d2)
        if option_type == "CE":
            delta = nd1
            theta = (
                -S * math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) * sigma / (2 * math.sqrt(T))
                - r * K * math.exp(-r * T) * nd2
            ) / 365.0
        else:
            delta = nd1 - 1.0
            theta = (
                -S * math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) * sigma / (2 * math.sqrt(T))
                + r * K * math.exp(-r * T) * norm_cdf(-d2)
            ) / 365.0
        gamma = math.exp(-0.5 * d1 * d1) / (math.sqrt(2 * math.pi) * S * sigma * math.sqrt(T))
        vega = S * math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) * math.sqrt(T) / 100.0
        return {"delta": delta, "gamma": gamma, "theta": theta, "vega": vega}
    except Exception:
        return {
            "delta": 0.5 if option_type == "CE" else -0.5,
            "gamma": 0.001,
            "theta": -10.0,
            "vega": 8.0,
        }


# ---------- HTTP Server ----------

_cache = {}
_cache_lock = threading.Lock()


def get_cache(instrument):
    if instrument not in _cache:
        _cache[instrument] = {"data": None, "ts": 0.0}
    return _cache[instrument]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._serve_html()
        elif self.path.startswith("/api/data"):
            self._serve_data()
        elif self.path == "/api/health":
            self._serve_json({"ok": True, "time": datetime.now().isoformat()})
        else:
            self.send_error(404)

    def _serve_html(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(HTML_PAGE.encode("utf-8"))

    def _serve_data(self):
        qs = parse_qs(urlparse(self.path).query)
        instrument = qs.get("symbol", ["NIFTY"])[0].upper()
        if instrument not in INSTRUMENTS:
            instrument = "NIFTY"

        cache = get_cache(instrument)
        with _cache_lock:
            age = time.time() - cache["ts"]
            if cache["data"] and age < CACHE_TTL:
                data = cache["data"]
            else:
                try:
                    data = build_instrument_data(instrument)
                    cache["data"] = data
                    cache["ts"] = time.time()
                except Exception as e:
                    if cache["data"]:
                        data = dict(cache["data"])
                        data["error"] = str(e)
                    else:
                        data = {"error": str(e), "instrument": instrument}
        self._serve_json(data)

    def _serve_json(self, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


# ---------- HTML Dashboard ----------

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Multi-Instrument Options Dashboard</title>
<style>
  :root{
    --bg:#0b1220; --card:#111a2b; --border:#1f2b42; --text:#e7edf7;
    --muted:#8a9bb5; --green:#00c896; --red:#ff4d6a; --amber:#f5a623;
    --blue:#3d8bff; --purple:#9b6dff;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--bg);color:var(--text);
    font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
    padding:20px;min-height:100vh}
  .tabs{display:flex;gap:8px;margin-bottom:16px;max-width:1440px;margin-left:auto;margin-right:auto;flex-wrap:wrap}
  .tab{background:var(--card);border:1px solid var(--border);color:var(--muted);
    padding:10px 20px;border-radius:10px;cursor:pointer;font-weight:600;font-size:14px}
  .tab.active{background:var(--blue);color:#fff;border-color:var(--blue)}
  .grid{display:grid;grid-template-columns:repeat(12,1fr);gap:14px;
    max-width:1440px;margin:0 auto}
  .card{background:var(--card);border:1px solid var(--border);
    border-radius:12px;padding:16px;overflow:hidden}
  .card h3{font-size:12px;text-transform:uppercase;letter-spacing:.08em;
    color:var(--muted);margin-bottom:12px;font-weight:600}
  .col-12{grid-column:span 12}
  .col-4{grid-column:span 4}
  .col-6{grid-column:span 6}
  @media(max-width:1000px){.col-4,.col-6{grid-column:span 12}}
  .signal-banner{display:flex;align-items:center;justify-content:space-between;
    padding:18px 22px;border-radius:12px;
    background:linear-gradient(135deg,#0f2b24,#102033);
    border:1px solid var(--border)}
  .signal-banner.bull{border-left:5px solid var(--green)}
  .signal-banner.bear{border-left:5px solid var(--red)}
  .signal-banner.neutral{border-left:5px solid var(--amber)}
  .signal-banner.err{border-left:5px solid var(--red)}
  .signal-label{font-size:28px;font-weight:800;letter-spacing:-.02em}
  .signal-sub{font-size:13px;color:var(--muted);margin-top:4px;max-width:600px}
  .badge{display:inline-block;padding:4px 10px;border-radius:20px;
    font-size:11px;font-weight:700;letter-spacing:.04em}
  .badge.green{background:rgba(0,200,150,.15);color:var(--green)}
  .badge.red{background:rgba(255,77,106,.15);color:var(--red)}
  .badge.amber{background:rgba(245,166,35,.15);color:var(--amber)}
  .metric-row{display:flex;justify-content:space-between;align-items:center;
    padding:9px 0;border-bottom:1px solid rgba(31,43,66,.6);font-size:14px}
  .metric-row:last-child{border-bottom:none}
  .metric-label{color:var(--muted);font-size:13px}
  .metric-value{font-weight:700;font-variant-numeric:tabular-nums}
  .v-green{color:var(--green)} .v-red{color:var(--red)}
  .v-amber{color:var(--amber)} .v-blue{color:var(--blue)}
  .v-purple{color:var(--purple)}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th{text-align:left;padding:9px 8px;color:var(--muted);font-weight:600;
    border-bottom:1px solid var(--border);font-size:11px;
    text-transform:uppercase;letter-spacing:.06em}
  td{padding:9px 8px;border-bottom:1px solid rgba(31,43,66,.5);
    font-variant-numeric:tabular-nums}
  tr:last-child td{border-bottom:none}
  .trade-box{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:4px}
  .trade-item{background:rgba(255,255,255,.03);border:1px solid var(--border);
    border-radius:10px;padding:12px}
  .trade-item .k{font-size:11px;color:var(--muted);text-transform:uppercase;
    letter-spacing:.06em}
  .trade-item .v{font-size:20px;font-weight:800;margin-top:4px;
    font-variant-numeric:tabular-nums}
  .note{font-size:11px;color:var(--muted);line-height:1.6;margin-top:10px;
    padding-top:10px;border-top:1px solid var(--border)}
  .source{text-align:center;font-size:11px;color:var(--muted);
    margin-top:20px;padding-top:14px;border-top:1px solid var(--border)}
  button{background:var(--blue);color:#fff;border:none;border-radius:8px;
    padding:9px 16px;font-size:13px;font-weight:600;cursor:pointer}
  button:hover{opacity:.9}
  .row-actions{display:flex;gap:10px;margin-top:12px;align-items:center;
    flex-wrap:wrap}
  .refresh-tag{font-size:11px;color:var(--muted)}
</style>
</head>
<body>

<div class="tabs">
  <div class="tab active" data-symbol="NIFTY" onclick="switchTab('NIFTY')">NIFTY 50</div>
  <div class="tab" data-symbol="BANKNIFTY" onclick="switchTab('BANKNIFTY')">BANK NIFTY</div>
  <div class="tab" data-symbol="SENSEX" onclick="switchTab('SENSEX')">SENSEX</div>
  <div class="tab" data-symbol="CRUDEOIL" onclick="switchTab('CRUDEOIL')">CRUDE OIL</div>
  <div class="tab" data-symbol="NATURALGAS" onclick="switchTab('NATURALGAS')">NATURAL GAS</div>
</div>

<div class="grid">

  <div class="col-12">
    <div id="signalBanner" class="signal-banner neutral">
      <div>
        <div id="signalLabel" class="signal-label">LOADING…</div>
        <div id="signalSub" class="signal-sub">Fetching live data…</div>
      </div>
      <div style="text-align:right">
        <div id="signalScore" class="badge amber">Score 0 / 10</div>
        <div style="font-size:11px;color:var(--muted);margin-top:6px" id="lastUpdate">—</div>
        <div style="font-size:11px;color:var(--blue);margin-top:2px" id="countdown">Next refresh in —</div>
      </div>
    </div>
  </div>

  <div class="col-4 card">
    <h3>Underlying</h3>
    <div class="metric-row"><span class="metric-label" id="spotLabel">Spot</span><span class="metric-value" id="spot">—</span></div>
    <div class="metric-row"><span class="metric-label">IV / Vol Proxy</span><span class="metric-value" id="vix">—</span></div>
    <div class="metric-row"><span class="metric-label">IV Trend</span><span class="metric-value" id="ivTrend">—</span></div>
    <div class="metric-row"><span class="metric-label">ATM Strike</span><span class="metric-value" id="atmStrike">—</span></div>
    <div class="metric-row"><span class="metric-label">Expiry</span><span class="metric-value" id="expiry">—</span></div>
    <div class="metric-row"><span class="metric-label">DTE (days to expiry)</span><span class="metric-value" id="dte">—</span></div>
    <div class="note">No naked option buying when IV is shrinking. When DTE ≤ 1, trade ATM only and reduce position size.</div>
  </div>

  <div class="col-4 card">
    <h3>Option Chain Derived Levels</h3>
    <div class="metric-row"><span class="metric-label">PCR (OI)</span><span class="metric-value" id="pcr">—</span></div>
    <div class="metric-row"><span class="metric-label">Max Pain</span><span class="metric-value" id="maxPain">—</span></div>
    <div class="metric-row"><span class="metric-label">Highest Call OI (Resistance)</span><span class="metric-value v-red" id="callWall">—</span></div>
    <div class="metric-row"><span class="metric-label">Highest Put OI (Support)</span><span class="metric-value v-green" id="putWall">—</span></div>
    <div class="metric-row"><span class="metric-label">ATM Call Vol / Put Vol</span><span class="metric-value" id="atmVolRatio">—</span></div>
    <div class="note">PCR &gt; 1.0 = bullish bias; PCR &lt; 1.0 = bearish bias. A break of an OI wall is a momentum signal, not a reversal signal.</div>
  </div>

  <div class="col-4 card">
    <h3>Multi-Timeframe Confluence</h3>
    <div class="metric-row"><span class="metric-label">Supertrend proxy</span><span class="metric-value" id="supertrend">—</span></div>
    <div class="metric-row"><span class="metric-label">ADX proxy</span><span class="metric-value" id="adx">—</span></div>
    <div class="metric-row"><span class="metric-label">RSI (intraday)</span><span class="metric-value" id="rsi">—</span></div>
    <div class="metric-row"><span class="metric-label">MACD (intraday)</span><span class="metric-value" id="macd">—</span></div>
    <div class="metric-row"><span class="metric-label">Price vs VWAP proxy</span><span class="metric-value" id="vwap">—</span></div>
    <div class="note">A valid trend environment requires direction confluence of at least 4 of 5 factors.</div>
  </div>

  <div class="col-6 card">
    <h3>ATM Option Greeks (Black-Scholes)</h3>
    <table>
      <thead><tr><th>Greek</th><th>Call</th><th>Put</th><th>Interpretation</th></tr></thead>
      <tbody id="greeksBody"></tbody>
    </table>
    <div class="note">Delta = directional exposure. Gamma = acceleration. Theta = the intraday buyer's enemy. Vega = hurts buyers when IV is shrinking.</div>
  </div>

  <div class="col-6 card">
    <h3>Trade Plan</h3>
    <div class="trade-box">
      <div class="trade-item"><div class="k">Action</div><div class="v" id="action">—</div></div>
      <div class="trade-item"><div class="k">Strike / Instrument</div><div class="v" id="instrument">—</div></div>
      <div class="trade-item"><div class="k">Entry (premium)</div><div class="v v-blue" id="entry">—</div></div>
      <div class="trade-item"><div class="k">Stop Loss</div><div class="v v-red" id="stopLoss">—</div></div>
      <div class="trade-item"><div class="k">Target 1 (1R)</div><div class="v v-green" id="target1">—</div></div>
      <div class="trade-item"><div class="k">Target 2 (2R)</div><div class="v v-green" id="target2">—</div></div>
      <div class="trade-item"><div class="k">Target 3 (3R)</div><div class="v v-green" id="target3">—</div></div>
      <div class="trade-item"><div class="k">Risk per lot</div><div class="v v-amber" id="riskLot">—</div></div>
    </div>
    <div class="note" id="tradeNote">—</div>
  </div>

  <div class="col-12 card">
    <h3>Signal Checklist</h3>
    <table>
      <thead><tr><th style="width:40px">#</th><th>Factor</th><th>Status</th><th>Detail</th></tr></thead>
      <tbody id="checklistBody"></tbody>
    </table>
    <div class="row-actions">
      <button onclick="manualRefresh()">Refresh Now</button>
      <span class="refresh-tag" id="sourceTag">Source: —</span>
    </div>
    <div class="note">
      Data uses NSE/BSE live chains where available and live futures/spot + Black-Scholes model fallback for blocked commodity endpoints.
      This tool is not investment advice. Option buying carries very high risk — always verify independently.
    </div>
  </div>

  <div class="col-12 source">
    Multi-Instrument Options Dashboard · For educational / analytical use only · Not investment advice
  </div>
</div>

<script>
const REFRESH_INTERVAL_MS = 5 * 60 * 1000;
let nextRefreshAt = Date.now() + REFRESH_INTERVAL_MS;
let currentSymbol = "NIFTY";
let state = null;

function switchTab(symbol){
  currentSymbol = symbol;
  document.querySelectorAll(".tab").forEach(t => {
    t.classList.toggle("active", t.dataset.symbol === symbol);
  });
  state = null;
  refresh();
}

function evaluate(d){
  const checks = [];

  const pcrBull = d.pcr > 1.0;
  checks.push({name:"PCR (OI)", pass:pcrBull, bull:pcrBull,
    detail:`PCR = ${d.pcr} → ${pcrBull?"bullish bias":"bearish bias"}`, weight:1});

  const ivFriendly = d.ivTrend === "Expanding" || d.ivTrend === "Stable";
  checks.push({name:"IV Regime", pass:ivFriendly, bull:true,
    detail:`IV ${d.ivTrend} · Vol ${d.vix}%`, weight:1});

  checks.push({name:"Supertrend proxy", pass:true, bull:d.supertrendBull,
    detail:d.supertrendBull?"Spot above 20-SMA":"Spot below 20-SMA", weight:1});

  const adxStrong = d.adx > 25;
  checks.push({name:"ADX proxy > 25", pass:adxStrong, bull:d.supertrendBull,
    detail:`ADX = ${d.adx} ${adxStrong?"(trend strong)":"(weak / chop)"}`, weight:1});

  const rsiBull = d.rsi >= 45 && d.rsi <= 65;
  const rsiBear = d.rsi >= 35 && d.rsi <= 55;
  const rsiPass = d.supertrendBull ? rsiBull : rsiBear;
  checks.push({name:"RSI healthy zone", pass:rsiPass, bull:d.supertrendBull,
    detail:`RSI = ${d.rsi} → ${d.supertrendBull?"bullish zone 45–65":"bearish zone 35–55"}`, weight:1});

  const macdAligned = d.macdBull === d.supertrendBull;
  checks.push({name:"MACD aligned", pass:macdAligned, bull:d.macdBull,
    detail:`MACD ${d.macdBull?"bullish":"bearish"} vs trend ${d.supertrendBull?"bullish":"bearish"}`, weight:1});

  const vwapAligned = d.vwapBull === d.supertrendBull;
  checks.push({name:"Price vs VWAP proxy", pass:vwapAligned, bull:d.vwapBull,
    detail:`Spot ${d.vwapBull?"above":"below"} recent average`, weight:1});

  const volBull = d.volRatio >= 1.5;
  const volBear = d.volRatio <= 0.67;
  const volConfirmed = d.supertrendBull ? volBull : volBear;
  checks.push({name:"ATM Vol ratio", pass:volConfirmed, bull:volBull,
    detail:`ATM C/P vol = ${d.volRatio} → ${d.supertrendBull?(volBull?"buyer confirmed":"not confirmed"):(volBear?"seller confirmed":"not confirmed")}`, weight:2});

  const dteOk = d.dte > 1;
  checks.push({name:"DTE > 1", pass:dteOk, bull:true,
    detail:`DTE = ${d.dte}${dteOk?"":" (expiry day — extreme Theta risk)"}`, weight:1});

  const nearCallWall = Math.abs(d.spot - d.callWall) <= d.atm * 0.005;
  const nearPutWall  = Math.abs(d.spot - d.putWall)  <= d.atm * 0.005;
  checks.push({name:"OI wall proximity", pass:true, bull:d.supertrendBull,
    detail:`Call wall ${d.callWall} · Put wall ${d.putWall} · Spot ${d.spot}${nearCallWall||nearPutWall?" · near a wall":""}`, weight:1});

  let score = 0, maxScore = 0;
  checks.forEach(c=>{
    maxScore += c.weight;
    if(c.pass) score += c.weight * (c.bull === d.supertrendBull ? 1 : 0.5);
  });

  let direction = "NEUTRAL";
  if(score/maxScore >= 0.65 && d.supertrendBull) direction = "BULL";
  if(score/maxScore >= 0.65 && !d.supertrendBull) direction = "BEAR";

  return { checks, score: Math.round(score), maxScore, direction };
}

function buildPlan(d, ev){
  if(ev.direction === "NEUTRAL") return null;
  const isBull = ev.direction === "BULL";
  const action = isBull ? "BUY CALL" : "BUY PUT";
  const instrument = `${d.label} ${d.atm} ${isBull?"CE":"PE"} (ATM)`;
  const entry = isBull ? d.callPremium : d.putPremium;
  const atrSL = +(entry - 1.5 * d.atr * 0.18).toFixed(2);
  const pctSL = +(entry * 0.72).toFixed(2);
  const stopLoss = Math.max(atrSL, pctSL);
  const risk = Math.max(entry - stopLoss, 0.5);
  const t1 = +(entry + risk * 1).toFixed(2);
  const t2 = +(entry + risk * 2).toFixed(2);
  const t3 = +(entry + risk * 3).toFixed(2);
  const riskLot = Math.round(risk * d.lotSize);
  return { action, instrument, entry, stopLoss, target1:t1, target2:t2,
           target3:t3, risk, riskLot };
}

function render(){
  const d = state;
  if(!d) return;
  if(d.error && !d.spot){
    document.getElementById("signalBanner").className = "signal-banner err";
    document.getElementById("signalLabel").textContent = "DATA ERROR";
    document.getElementById("signalSub").textContent = d.error;
    document.getElementById("signalScore").textContent = "—";
    document.getElementById("lastUpdate").textContent =
      "Updated " + new Date().toLocaleTimeString();
    return;
  }
  const ev = evaluate(d);

  const banner = document.getElementById("signalBanner");
  banner.className = "signal-banner " +
    (ev.direction==="BULL"?"bull":ev.direction==="BEAR"?"bear":"neutral");
  document.getElementById("signalLabel").textContent =
    ev.direction==="BULL"?"BULLISH — CALL BIAS":
    ev.direction==="BEAR"?"BEARISH — PUT BIAS":"NO TRADE — WAIT";
  document.getElementById("signalSub").textContent =
    ev.direction==="NEUTRAL"
      ? "Confluence below threshold. Do not force a trade."
      : "Multi-factor confluence passed. Follow the plan and honor the stop." +
        (d.error ? " Note: " + d.error : "");
  const scoreEl = document.getElementById("signalScore");
  scoreEl.textContent = `Score ${ev.score} / ${ev.maxScore}`;
  scoreEl.className = "badge " + (ev.score/ev.maxScore>=0.65?"green":"amber");
  document.getElementById("lastUpdate").textContent =
    "Updated " + new Date().toLocaleTimeString();

  document.getElementById("spotLabel").textContent = d.label + " Spot";
  document.getElementById("spot").textContent = d.spot.toLocaleString();
  document.getElementById("vix").textContent = d.vix;
  document.getElementById("ivTrend").textContent = d.ivTrend;
  document.getElementById("ivTrend").className = "metric-value " +
    (d.ivTrend==="Expanding"?"v-green":d.ivTrend==="Shrinking"?"v-red":"v-amber");
  document.getElementById("atmStrike").textContent = d.atm;
  document.getElementById("expiry").textContent = d.expiry || "—";
  document.getElementById("dte").textContent = d.dte;
  document.getElementById("dte").className = "metric-value " +
    (d.dte<=1?"v-red":"v-green");

  document.getElementById("pcr").textContent = d.pcr;
  document.getElementById("pcr").className = "metric-value " +
    (d.pcr>1?"v-green":"v-red");
  document.getElementById("maxPain").textContent = d.maxPain;
  document.getElementById("callWall").textContent = d.callWall;
  document.getElementById("putWall").textContent = d.putWall;
  document.getElementById("atmVolRatio").textContent = d.volRatio;
  document.getElementById("atmVolRatio").className = "metric-value " +
    (d.volRatio>=1.5?"v-green":d.volRatio<=0.67?"v-red":"v-amber");

  document.getElementById("supertrend").textContent = d.supertrendBull?"BULLISH":"BEARISH";
  document.getElementById("supertrend").className = "metric-value " +
    (d.supertrendBull?"v-green":"v-red");
  document.getElementById("adx").textContent = d.adx;
  document.getElementById("adx").className = "metric-value " +
    (d.adx>25?"v-green":"v-amber");
  document.getElementById("rsi").textContent = d.rsi;
  const rsiOk = d.supertrendBull ? (d.rsi>=45&&d.rsi<=65) : (d.rsi>=35&&d.rsi<=55);
  document.getElementById("rsi").className = "metric-value " +
    (rsiOk?"v-green":"v-amber");
  document.getElementById("macd").textContent = d.macdBull?"Bullish":"Bearish";
  document.getElementById("macd").className = "metric-value " +
    (d.macdBull?"v-green":"v-red");
  document.getElementById("vwap").textContent = d.vwapBull?"Above VWAP":"Below VWAP";
  document.getElementById("vwap").className = "metric-value " +
    (d.vwapBull?"v-green":"v-red");

  const greeks = [
    ["Delta", d.atmCallDelta, d.atmPutDelta,
      "Directional exposure. ATM Delta ≈ ±0.5."],
    ["Gamma", d.gamma, d.gamma,
      "Rate of change of Delta. Higher Gamma means faster premium reaction."],
    ["Theta (daily)", d.thetaCall, d.thetaPut,
      "Time decay. Buyers lose Theta every day, faster as expiry approaches."],
    ["Vega (per 1% IV)", d.vega, d.vega,
      "Premium change for a 1% IV move. Shrinking IV hurts option buyers."]
  ];
  document.getElementById("greeksBody").innerHTML = greeks.map(row=>`
    <tr>
      <td><strong>${row[0]}</strong></td>
      <td class="v-blue">${row[1]}</td>
      <td class="v-purple">${row[2]}</td>
      <td style="color:var(--muted);font-size:12px">${row[3]}</td>
    </tr>
  `).join("");

  const plan = buildPlan(d, ev);
  if(!plan){
    document.getElementById("action").textContent = "NO TRADE";
    document.getElementById("action").className = "v-amber";
    ["instrument","entry","stopLoss","target1","target2","target3","riskLot"]
      .forEach(id => document.getElementById(id).textContent = "—");
    document.getElementById("tradeNote").textContent =
      "Insufficient confluence. Wait for more factors to align — do not force a trade.";
  } else {
    document.getElementById("action").textContent = plan.action;
    document.getElementById("action").className =
      plan.action.includes("CALL")?"v-green":"v-red";
    document.getElementById("instrument").textContent = plan.instrument;
    document.getElementById("entry").textContent = "₹" + plan.entry;
    document.getElementById("stopLoss").textContent = "₹" + plan.stopLoss;
    document.getElementById("target1").textContent = "₹" + plan.target1;
    document.getElementById("target2").textContent = "₹" + plan.target2;
    document.getElementById("target3").textContent = "₹" + plan.target3;
    document.getElementById("riskLot").textContent = "₹" + plan.riskLot;
    document.getElementById("tradeNote").textContent =
      "After T1 is hit, move the stop to entry. After T2 is hit, move the stop to T1. " +
      "Force exit near session close — no overnight carry." +
      (d.dte<=1?" DTE ≤ 1: extreme Theta risk — ATM only, reduce position size.":"");
  }

  document.getElementById("checklistBody").innerHTML = ev.checks.map((c,i)=>`
    <tr>
      <td>${i+1}</td>
      <td><strong>${c.name}</strong></td>
      <td>${c.pass ? '<span class="badge green">PASS</span>'
                   : '<span class="badge amber">FILTER</span>'}</td>
      <td style="color:var(--muted)">${c.detail}</td>
    </tr>
  `).join("");

  document.getElementById("sourceTag").textContent =
    "Source: " + (d.dataSource || "—") +
    " · " + (d.label || "") +
    (d.timestamp ? " · snapshot " + new Date(d.timestamp).toLocaleTimeString() : "");
}

async function refresh(){
  try {
    const res = await fetch(`/api/data?symbol=${currentSymbol}`, { cache: 'no-store' });
    const data = await res.json();
    state = data;
    render();
  } catch (err) {
    document.getElementById("signalBanner").className = "signal-banner err";
    document.getElementById("signalLabel").textContent = "CONNECTION LOST";
    document.getElementById("signalSub").textContent =
      "Is the local Python server still running? " + err.message;
  }
  nextRefreshAt = Date.now() + REFRESH_INTERVAL_MS;
}

async function manualRefresh(){
  await refresh();
  document.getElementById("countdown").textContent = "Refreshed manually";
}

function tick(){
  const remaining = Math.max(0, nextRefreshAt - Date.now());
  const m = Math.floor(remaining / 60000);
  const s = Math.floor((remaining % 60000) / 1000);
  document.getElementById("countdown").textContent =
    `Next refresh in ${m}:${String(s).padStart(2,'0')}`;
  if(remaining === 0) refresh();
}

refresh();
setInterval(tick, 1000);
</script>
</body>
</html>"""


# ---------- Entry point ----------

def find_free_port():
    for port in range(*PORT_RANGE):
        try:
            s = socket.socket()
            s.bind(("127.0.0.1", port))
            s.close()
            return port
        except OSError:
            continue
    raise RuntimeError("No free port found in range")


def main():
    # Use platform-provided PORT when hosted; fall back to 7860 locally
    port = int(os.environ.get("PORT", 7860))
    url = f"http://127.0.0.1:{port}/"

    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)

    print()
    print("=" * 60)
    print("  Multi-Instrument Options Dashboard")
    print("=" * 60)
    print(f"  URL         : {url}")
    print(f"  Instruments : NIFTY, BANK NIFTY, SENSEX, CRUDE OIL, NATURAL GAS")
    print(f"  Data source : NSE / BSE live chains + MCX live-proxy BS chain")
    print(f"  Refresh     : every 5 minutes (auto)")
    print("=" * 60)
    print("  Press Ctrl+C to stop the server.")
    print()

    def open_browser():
        time.sleep(0.6)
        if os.environ.get("SPACE_ID") is None:
            # Only auto-open locally, not on Hugging Face servers
            try:
                webbrowser.get("chrome").open(url)
            except Exception:
                try:
                    webbrowser.open(url)
                except Exception:
                    pass

    threading.Thread(target=open_browser, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Shutting down...")
        server.shutdown()


if __name__ == "__main__":
    main()