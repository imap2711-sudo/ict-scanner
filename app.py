import streamlit as st
import pandas as pd
import numpy as np
import requests
import io
import os
import gzip
import pickle
import time
import warnings
from datetime import datetime, timedelta, date

warnings.filterwarnings('ignore')

st.set_page_config(
    page_title="DhanHQ NSE Demand Zone Scanner & Backtester",
    page_icon="🎯",
    layout="wide",
    initial_sidebar_state="expanded"
)

# Custom Styling
st.markdown("""
<style>
    .metric-box {
        background-color: #1e293b;
        border: 1px solid #334155;
        border-radius: 8px;
        padding: 12px 16px;
        text-align: center;
    }
    .metric-val {
        font-size: 1.45rem;
        font-weight: 700;
        color: #38bdf8;
    }
    .metric-lbl {
        font-size: 0.78rem;
        color: #94a3b8;
        text-transform: uppercase;
        letter-spacing: 0.05em;
    }
    .win-text { color: #10b981 !important; }
    .loss-text { color: #ef4444 !important; }
</style>
""", unsafe_allow_html=True)

# -------------------------------------------------------------
# IST MARKET CLOCK & PERSISTENT INCREMENTAL CACHE
# -------------------------------------------------------------
CACHE_ROOT = "dhan_market_cache"
DAILY_CACHE_DIR = os.path.join(CACHE_ROOT, "daily")
INTRA25_CACHE_DIR = os.path.join(CACHE_ROOT, "intraday_25m")
INTRA5_CACHE_DIR = os.path.join(CACHE_ROOT, "intraday_5m")

for d in [DAILY_CACHE_DIR, INTRA25_CACHE_DIR, INTRA5_CACHE_DIR]:
    os.makedirs(d, exist_ok=True)

def get_ist_now():
    return pd.Timestamp.now(tz="Asia/Kolkata").to_pydatetime().replace(tzinfo=None)

def get_expected_latest_market_date():
    """
    Returns the latest NSE trading date that should exist in data:
    - Before 09:15 IST on a weekday -> previous business day
    - Saturday -> Friday
    - Sunday -> Friday
    """
    now_ist = get_ist_now()
    dt = now_ist.date()
    if now_ist.weekday() == 5:  # Saturday
        return dt - timedelta(days=1)
    elif now_ist.weekday() == 6:  # Sunday
        return dt - timedelta(days=2)
    elif now_ist.hour < 9 or (now_ist.hour == 9 and now_ist.minute < 15):
        return dt - timedelta(days=3 if now_ist.weekday() == 0 else 1)
    return dt

def is_market_live_now():
    now_ist = get_ist_now()
    if now_ist.weekday() >= 5:
        return False
    mins = now_ist.hour * 60 + now_ist.minute
    return (9 * 60 + 15) <= mins <= (15 * 60 + 35)

def _load_cached_df(filepath):
    if os.path.exists(filepath):
        try:
            df = pd.read_pickle(filepath)
            if isinstance(df, pd.DataFrame) and not df.empty:
                return df.sort_index()
        except Exception:
            pass
    return None

def _save_cached_df(df, filepath):
    if df is not None and not df.empty:
        try:
            df = df[~df.index.duplicated(keep='last')].sort_index()
            df.to_pickle(filepath)
        except Exception:
            pass

def get_cache_stats():
    d_cnt = len(os.listdir(DAILY_CACHE_DIR)) if os.path.exists(DAILY_CACHE_DIR) else 0
    i25_cnt = len(os.listdir(INTRA25_CACHE_DIR)) if os.path.exists(INTRA25_CACHE_DIR) else 0
    i5_cnt = len(os.listdir(INTRA5_CACHE_DIR)) if os.path.exists(INTRA5_CACHE_DIR) else 0
    return d_cnt, i25_cnt, i5_cnt

def export_cache_bundle_bytes():
    bundle = {"daily": {}, "intraday_25m": {}, "intraday_5m": {}}
    for key, folder in [("daily", DAILY_CACHE_DIR), ("intraday_25m", INTRA25_CACHE_DIR), ("intraday_5m", INTRA5_CACHE_DIR)]:
        for fname in os.listdir(folder):
            if fname.endswith(".pkl"):
                df = _load_cached_df(os.path.join(folder, fname))
                if df is not None:
                    bundle[key][fname] = df
    raw = pickle.dumps(bundle)
    return gzip.compress(raw)

def import_cache_bundle_bytes(compressed_bytes):
    raw = gzip.decompress(compressed_bytes)
    bundle = pickle.loads(raw)
    restored = 0
    for key, folder in [("daily", DAILY_CACHE_DIR), ("intraday_25m", INTRA25_CACHE_DIR), ("intraday_5m", INTRA5_CACHE_DIR)]:
        for fname, df in bundle.get(key, {}).items():
            if isinstance(df, pd.DataFrame) and not df.empty:
                existing = _load_cached_df(os.path.join(folder, fname))
                if existing is not None:
                    df = pd.concat([existing, df])
                _save_cached_df(df, os.path.join(folder, fname))
                restored += 1
    return restored

# -------------------------------------------------------------
# 1. NSE UNIVERSE (NIFTY 200 / NIFTY 500 / ALL NSE EQ) & DHAN MAPPING
# -------------------------------------------------------------
@st.cache_data(ttl=86400)
def get_dhan_scrip_master():
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    dhan_map = {}
    try:
        master_url = "https://images.dhan.co/api-data/api-scrip-master.csv"
        res_m = requests.get(master_url, headers=headers, timeout=25)
        df_m = pd.read_csv(io.StringIO(res_m.text), low_memory=False)
        
        df_eq = df_m[
            (df_m['SEM_EXM_EXCH_ID'].astype(str).str.strip() == 'NSE') &
            (df_m['SEM_SERIES'].astype(str).str.strip() == 'EQ')
        ].copy()
        
        df_eq['SYM_CLEAN'] = df_eq['SEM_TRADING_SYMBOL'].astype(str).str.strip().str.upper()
        for _, row in df_eq.iterrows():
            sym = row['SYM_CLEAN']
            sec_id = str(row['SEM_SMST_SECURITY_ID']).strip()
            if sym and sym not in dhan_map:
                dhan_map[sym] = sec_id
    except Exception:
        pass
    return dhan_map

@st.cache_data(ttl=86400)
def fetch_nse_symbol_list(universe_choice):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    urls = []
    symbol_col = "Symbol"

    if universe_choice == "Nifty 200":
        urls = [
            "https://niftyindices.com/IndexConstituent/ind_nifty200list.csv",
            "https://archives.nseindia.com/content/indices/ind_nifty200list.csv"
        ]
    elif universe_choice == "Nifty 500":
        urls = [
            "https://niftyindices.com/IndexConstituent/ind_nifty500list.csv",
            "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"
        ]
    else:
        urls = ["https://archives.nseindia.com/content/equities/EQUITY_L.csv"]
        symbol_col = "SYMBOL"

    for url in urls:
        try:
            res = requests.get(url, headers=headers, timeout=15)
            df = pd.read_csv(io.StringIO(res.text))
            df.columns = [c.strip() for c in df.columns]
            if universe_choice.startswith("All Nifty") and "SERIES" in df.columns:
                df = df[df["SERIES"].astype(str).str.strip() == "EQ"]
            col_to_use = symbol_col if symbol_col in df.columns else df.columns[0]
            syms = [str(s).strip().upper() for s in df[col_to_use].dropna().unique()]
            if len(syms) >= 150:
                return syms
        except Exception:
            continue

    return None

def get_mapped_universe(universe_choice):
    dhan_map = get_dhan_scrip_master()
    nse_syms = fetch_nse_symbol_list(universe_choice)

    if nse_syms:
        return [(sym, dhan_map[sym]) for sym in nse_syms if sym in dhan_map]
    elif universe_choice.startswith("All Nifty") and dhan_map:
        return sorted([(sym, sid) for sym, sid in dhan_map.items()])
    else:
        fallback = ["RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "BHARTIARTL", "INFY", "ITC", "SBIN", "BANKINDIA"]
        return [(sym, dhan_map[sym]) for sym in fallback if sym in dhan_map]

# -------------------------------------------------------------
# 2. SMART INCREMENTAL DHANHQ DATA FETCHERS (ZERO-REDUNDANCY)
# -------------------------------------------------------------
def fetch_dhan_ltp_batch(security_ids, client_id, access_token):
    url = "https://api.dhan.co/v2/marketfeed/ltp"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "access-token": access_token.strip(),
        "client-id": client_id.strip()
    }
    ltp_dict = {}
    int_ids = [int(sid) for sid in security_ids]
    
    for chunk_start in range(0, len(int_ids), 500):
        chunk = int_ids[chunk_start:chunk_start + 500]
        payload = {"NSE_EQ": chunk}
        try:
            res = requests.post(url, json=payload, headers=headers, timeout=15)
            if res.status_code == 200:
                data = res.json().get("data", {}).get("NSE_EQ", {})
                for k, v in data.items():
                    if isinstance(v, dict) and "last_price" in v:
                        ltp_dict[str(k)] = float(v["last_price"])
        except Exception:
            pass
    return ltp_dict

def _api_fetch_daily_range(security_id, access_token, from_dt, to_dt):
    url = "https://api.dhan.co/v2/charts/historical"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "access-token": access_token.strip()
    }
    payload = {
        "securityId": str(security_id),
        "exchangeSegment": "NSE_EQ",
        "instrument": "EQUITY",
        "expiryCode": 0,
        "oi": False,
        "fromDate": from_dt.strftime("%Y-%m-%d"),
        "toDate": to_dt.strftime("%Y-%m-%d")
    }
    try:
        res = requests.post(url, json=payload, headers=headers, timeout=12)
        if res.status_code != 200:
            return None
        j = res.json()
        if not j.get("timestamp"):
            return None
        df = pd.DataFrame({
            "Open": j["open"],
            "High": j["high"],
            "Low": j["low"],
            "Close": j["close"],
            "Volume": j.get("volume", [0]*len(j["timestamp"]))
        })
        df.index = pd.to_datetime(j["timestamp"], unit="s", utc=True).tz_convert("Asia/Kolkata")
        return df.sort_index()
    except Exception:
        return None

def fetch_dhan_daily_incremental(security_id, access_token, req_from_dt, req_to_dt, force_refresh=False):
    """
    Smart Delta-Sync for Daily OHLC:
    - Recognizes weekends, holidays, and pre-market hours so completed Fridays
      are NOT re-fetched on Saturday/Sunday/Monday morning.
    - Only downloads missing earlier dates or new trading days since last_cached.
    """
    cache_path = os.path.join(DAILY_CACHE_DIR, f"{security_id}.pkl")
    cached_df = None if force_refresh else _load_cached_df(cache_path)
    api_called = False

    req_from_ts = pd.Timestamp(req_from_dt.date()).tz_localize("Asia/Kolkata")
    req_to_ts = pd.Timestamp(req_to_dt.date()).tz_localize("Asia/Kolkata") + pd.Timedelta(hours=23, minutes=59)
    expected_latest_dt = min(req_to_dt.date(), get_expected_latest_market_date())

    if cached_df is None or cached_df.empty:
        df_new = _api_fetch_daily_range(security_id, access_token, req_from_dt, req_to_dt)
        api_called = True
        if df_new is not None and not df_new.empty:
            _save_cached_df(df_new, cache_path)
            cached_df = df_new
        else:
            return None, api_called
    else:
        pieces = [cached_df]
        first_cached = cached_df.index[0]
        last_cached = cached_df.index[-1]

        # 1. Backfill earlier history only if requested window extends earlier than cached start
        if req_from_ts < (first_cached - pd.Timedelta(days=4)):
            df_older = _api_fetch_daily_range(security_id, access_token, req_from_dt, first_cached.to_pydatetime())
            api_called = True
            if df_older is not None and not df_older.empty:
                pieces.append(df_older)

        # 2. Forward-fill only if cache is behind the latest actual trading day (or market is live)
        needs_forward = (last_cached.date() < expected_latest_dt) or is_market_live_now()
        if needs_forward:
            delta_start = last_cached.to_pydatetime().replace(tzinfo=None) - timedelta(days=1)
            df_newer = _api_fetch_daily_range(security_id, access_token, delta_start, req_to_dt)
            api_called = True
            if df_newer is not None and not df_newer.empty:
                pieces.append(df_newer)

        if len(pieces) > 1:
            merged = pd.concat(pieces)
            merged = merged[~merged.index.duplicated(keep='last')].sort_index()
            _save_cached_df(merged, cache_path)
            cached_df = merged

    sliced = cached_df[(cached_df.index >= req_from_ts) & (cached_df.index <= req_to_ts)]
    return sliced, api_called

def _api_fetch_intraday_chunks(security_id, access_token, from_dt, to_dt, interval="25"):
    url = "https://api.dhan.co/v2/charts/intraday"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "access-token": access_token.strip()
    }
    all_chunks = []
    curr_end = to_dt
    while curr_end > from_dt:
        curr_start = max(from_dt, curr_end - timedelta(days=85))
        payload = {
            "securityId": str(security_id),
            "exchangeSegment": "NSE_EQ",
            "instrument": "EQUITY",
            "interval": str(interval),
            "oi": False,
            "fromDate": curr_start.strftime("%Y-%m-%d 09:15:00"),
            "toDate": curr_end.strftime("%Y-%m-%d 15:30:00")
        }
        try:
            res = requests.post(url, json=payload, headers=headers, timeout=12)
            if res.status_code == 200:
                j = res.json()
                if j.get("timestamp"):
                    df_c = pd.DataFrame({
                        "Open": j["open"],
                        "High": j["high"],
                        "Low": j["low"],
                        "Close": j["close"],
                        "Volume": j.get("volume", [0]*len(j["timestamp"]))
                    })
                    df_c.index = pd.to_datetime(j["timestamp"], unit="s", utc=True).tz_convert("Asia/Kolkata")
                    all_chunks.append(df_c)
        except Exception:
            pass
        curr_end = curr_start - timedelta(days=1)

    if not all_chunks:
        return None

    df_raw = pd.concat(all_chunks).sort_index()
    df_raw = df_raw[~df_raw.index.duplicated(keep='last')]
    return df_raw.between_time("09:15", "15:29")

def fetch_dhan_intraday_incremental(security_id, access_token, req_from_dt, req_to_dt, interval="25", force_refresh=False):
    """
    Smart Delta-Sync for 25-minute and 5-minute intraday bars.
    Zero API calls if cached bars already reach the latest completed trading session.
    """
    folder = INTRA25_CACHE_DIR if str(interval) == "25" else INTRA5_CACHE_DIR
    cache_path = os.path.join(folder, f"{security_id}.pkl")
    cached_df = None if force_refresh else _load_cached_df(cache_path)
    api_called = False

    req_from_ts = pd.Timestamp(req_from_dt.date()).tz_localize("Asia/Kolkata")
    req_to_ts = pd.Timestamp(req_to_dt.date()).tz_localize("Asia/Kolkata") + pd.Timedelta(hours=23, minutes=59)
    expected_latest_dt = min(req_to_dt.date(), get_expected_latest_market_date())

    if cached_df is None or cached_df.empty:
        df_new = _api_fetch_intraday_chunks(security_id, access_token, req_from_dt, req_to_dt, interval=interval)
        api_called = True
        if df_new is not None and not df_new.empty:
            _save_cached_df(df_new, cache_path)
            cached_df = df_new
        else:
            return None, api_called
    else:
        pieces = [cached_df]
        first_cached = cached_df.index[0]
        last_cached = cached_df.index[-1]

        # 1. Backfill older intraday data if requested window extends earlier than cache
        if req_from_ts < (first_cached - pd.Timedelta(days=4)):
            df_older = _api_fetch_intraday_chunks(security_id, access_token, req_from_dt, first_cached.to_pydatetime().replace(tzinfo=None), interval=interval)
            api_called = True
            if df_older is not None and not df_older.empty:
                pieces.append(df_older)

        # 2. Forward-fill only if cache is behind latest trading day OR market is currently live
        needs_forward = (last_cached.date() < expected_latest_dt) or is_market_live_now()
        if needs_forward:
            delta_from = last_cached.to_pydatetime().replace(tzinfo=None) - timedelta(hours=2)
            df_newer = _api_fetch_intraday_chunks(security_id, access_token, delta_from, req_to_dt, interval=interval)
            api_called = True
            if df_newer is not None and not df_newer.empty:
                pieces.append(df_newer)

        if len(pieces) > 1:
            merged = pd.concat(pieces)
            merged = merged[~merged.index.duplicated(keep='last')].sort_index()
            _save_cached_df(merged, cache_path)
            cached_df = merged

    sliced = cached_df[(cached_df.index >= req_from_ts) & (cached_df.index <= req_to_ts)]
    return sliced, api_called

def fetch_dhan_125m_incremental(security_id, access_token, req_from_dt, req_to_dt, force_refresh=False):
    df_25, api_called = fetch_dhan_intraday_incremental(
        security_id, access_token, req_from_dt, req_to_dt, interval="25", force_refresh=force_refresh
    )
    if df_25 is None or df_25.empty:
        return None, api_called

    df_125 = df_25.resample("125min", origin="start_day", offset="9h15min").agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum"
    }).dropna(subset=["Open", "Close"])
    return df_125, api_called

# -------------------------------------------------------------
# 3. PATTERN DETECTION (Shared by Live & Backtester)
# -------------------------------------------------------------
def extract_all_valid_dz_patterns(df, min_price=60.0, base_ratio_max=0.40,
                                  leg_ratio_min=0.65, bo_pct=0.01, min_move_pct=7.0,
                                  gap_up_pct=0.015, allow_pause=True, is_intraday=False):
    if df is None or len(df) < 5:
        return []

    df = df.copy()
    df['Range'] = df['High'] - df['Low']
    df['Body'] = (df['Close'] - df['Open']).abs()
    df['Range'] = df['Range'].replace(0, np.nan)
    df['Body_Ratio'] = df['Body'] / df['Range']
    df['Prev_Close'] = df['Close'].shift(1)

    df['isLegIn'] = df['Body_Ratio'] > leg_ratio_min
    df['isBase'] = df['Body_Ratio'] < base_ratio_max
    df['isBullish'] = df['Close'] > df['Open']

    df['isStandardLegOut'] = df['isBullish'] & (df['Body_Ratio'] > leg_ratio_min)
    df['isGapUpLegOut'] = (
        df['isBullish'] &
        df['Prev_Close'].notna() &
        (df['Open'] >= df['Prev_Close'] * (1.0 + gap_up_pct))
    )
    df['isLegOut'] = df['isStandardLegOut'] | df['isGapUpLegOut']

    n = len(df)
    patterns = []
    date_fmt = '%Y-%m-%d %H:%M' if is_intraday else '%Y-%m-%d'

    for i in range(3, n):
        if not df['isLegOut'].iloc[i]:
            continue

        is_1base = df['isBase'].iloc[i-1] and df['isLegIn'].iloc[i-2]
        is_2base = False
        if i >= 4:
            is_2base = df['isBase'].iloc[i-1] and df['isBase'].iloc[i-2] and df['isLegIn'].iloc[i-3]

        if not (is_1base or is_2base):
            continue

        first_legout_range = df['Range'].iloc[i]
        first_legout_close = df['Close'].iloc[i]
        base_close = df['Close'].iloc[i-1]
        is_gap_first = df['isGapUpLegOut'].iloc[i]

        if is_1base:
            legin_range = df['Range'].iloc[i-2]
            base_high = df['High'].iloc[i-1]
            proximal = max(df['Open'].iloc[i-1], df['Close'].iloc[i-1])
            distal = df['Low'].iloc[i-1]
            base_date_str = df.index[i-1].strftime(date_fmt)
        else:
            legin_range = df['Range'].iloc[i-3]
            base_high = max(df['High'].iloc[i-1], df['High'].iloc[i-2])
            proximal = max(df['Open'].iloc[i-1], df['Close'].iloc[i-1], df['Open'].iloc[i-2], df['Close'].iloc[i-2])
            distal = min(df['Low'].iloc[i-1], df['Low'].iloc[i-2])
            base_date_str = f"{df.index[i-2].strftime(date_fmt)} to {df.index[i-1].strftime(date_fmt)}"

        effective_legout_range = (
            max(df['High'].iloc[i], base_close) - min(df['Low'].iloc[i], base_close)
            if is_gap_first else first_legout_range
        )
        if legin_range < 0.5 * effective_legout_range:
            continue

        if first_legout_close < (base_high * (1.0 + bo_pct)):
            continue

        curr = i
        total_legouts = 1
        pause_used = False
        gap_used = is_gap_first

        while curr + 1 < n:
            if df['isLegOut'].iloc[curr + 1]:
                if df['isGapUpLegOut'].iloc[curr + 1]:
                    gap_used = True
                curr += 1
                total_legouts += 1
            elif allow_pause and not pause_used and df['isBase'].iloc[curr + 1] and (curr + 2 < n) and df['isLegOut'].iloc[curr + 2]:
                if df['isGapUpLegOut'].iloc[curr + 2]:
                    gap_used = True
                curr += 2
                total_legouts += 1
                pause_used = True
            else:
                break

        last_legout_idx = curr
        move_end_price = df['Close'].iloc[last_legout_idx]
        pct_move = ((move_end_price - base_close) / base_close) * 100.0

        if pct_move < min_move_pct:
            continue

        if proximal <= min_price:
            continue

        tags = []
        if pause_used:
            tags.append("incl. pause")
        if gap_used:
            tags.append("gap-up")
        legout_label = f"{total_legouts} ({', '.join(tags)})" if tags else str(total_legouts)

        patterns.append({
            "first_legout_idx": i,
            "last_legout_idx": last_legout_idx,
            "legout_end_ts": df.index[last_legout_idx],
            "first_legout_ts": df.index[i],
            "base_date": base_date_str,
            "proximal": float(proximal),
            "distal": float(distal),
            "legout_candles": legout_label,
            "pct_move": round(pct_move, 2)
        })

    return patterns

def detect_live_demand_zones(df, symbol, cmp, min_price=60.0, base_ratio_max=0.40,
                             leg_ratio_min=0.65, bo_pct=0.01, min_move_pct=7.0,
                             gap_up_pct=0.015, buffer_pct=0.0025, allow_pause=True,
                             is_intraday=False):
    if df is None or len(df) < 5 or pd.isna(cmp) or cmp <= min_price:
        return []

    patterns = extract_all_valid_dz_patterns(
        df, min_price, base_ratio_max, leg_ratio_min, bo_pct,
        min_move_pct, gap_up_pct, allow_pause, is_intraday
    )

    surviving = []
    n = len(df)

    for p in patterns:
        i = p["first_legout_idx"]
        proximal = p["proximal"]
        distal = p["distal"]
        tripwire = proximal * (1.0 + buffer_pct)

        invalidated = False
        tested = False

        if i + 1 < n:
            sub = df.iloc[i + 1:]
            if (sub['Close'] < distal).any():
                invalidated = True
            elif (sub['Low'] <= tripwire).any():
                tested = True

        if cmp < distal:
            invalidated = True
        elif cmp <= tripwire:
            tested = True

        if invalidated or tested:
            continue

        req_fall_pct = ((cmp - proximal) / cmp) * 100.0
        surviving.append({
            "Gfinance ticket": f"NSE:{symbol}",
            "CMP": round(cmp, 2),
            "Base date": p["base_date"],
            "Proximal": round(proximal, 2),
            "Distal": round(distal, 2),
            "Legout candles": p["legout_candles"],
            "Legout % move": f"{p['pct_move']}%",
            "Required fall %": round(req_fall_pct, 2)
        })

    surviving.sort(key=lambda x: x["Required fall %"])
    return surviving[:2]

# -------------------------------------------------------------
# 4. CHRONOLOGICAL INTRADAY-AWARE BACKTESTER ENGINE (CACHED)
# -------------------------------------------------------------
def backtest_symbol_chronological(symbol, sid, access_token, timeframe,
                                  entry_start_dt, entry_end_dt,
                                  risk_per_trade, exit_strategy_choice,
                                  min_price, base_ratio_max, leg_ratio_min,
                                  bo_pct, min_move_pct, gap_up_pct,
                                  buffer_pct, allow_pause):
    is_eod_exit = (exit_strategy_choice == "1:2 or Exit at End of Day")
    rr_ratio = 1 if exit_strategy_choice == "1:1 Target" else 2
    any_api_call = False

    now_dt = get_ist_now()
    if timeframe == "Daily (1D)":
        hist_start = entry_start_dt - timedelta(days=365 * 2)
        df_tf, called_tf = fetch_dhan_daily_incremental(sid, access_token, hist_start, now_dt)
        is_intra = False
    else:
        hist_start = entry_start_dt - timedelta(days=90)
        df_tf, called_tf = fetch_dhan_125m_incremental(sid, access_token, hist_start, now_dt)
        is_intra = True

    if called_tf:
        any_api_call = True

    if df_tf is None or len(df_tf) < 5:
        return [], any_api_call

    patterns = extract_all_valid_dz_patterns(
        df_tf, min_price, base_ratio_max, leg_ratio_min, bo_pct,
        min_move_pct, gap_up_pct, allow_pause, is_intraday=is_intra
    )

    trades_found = []
    n = len(df_tf)
    df_5m_cache = None

    for p in patterns:
        i = p["first_legout_idx"]
        if i + 1 >= n:
            continue

        proximal = p["proximal"]
        distal = p["distal"]
        sl_price = distal * 0.99  # SL is 1% below Distal line
        risk_per_share = proximal - sl_price
        if risk_per_share <= 0:
            continue

        target_price = proximal + (rr_ratio * risk_per_share)
        tripwire = proximal * (1.0 + buffer_pct)

        sub_tf = df_tf.iloc[i + 1:]
        trigger_bar_ts = None
        destroyed_before_touch = False

        for ts, row in sub_tf.iterrows():
            if row['Low'] <= tripwire:
                trigger_bar_ts = ts
                break
            if row['Close'] < distal:
                destroyed_before_touch = True
                break

        if destroyed_before_touch or trigger_bar_ts is None:
            continue

        trigger_date_only = trigger_bar_ts.date()
        if not (entry_start_dt.date() <= trigger_date_only <= entry_end_dt.date()):
            continue

        # Incremental 5-min fetch ONLY for stocks that actually triggered inside the selected entry dates
        if df_5m_cache is None:
            fetch_from = datetime.combine(entry_start_dt.date() - timedelta(days=2), datetime.min.time())
            df_5m_cache, called_5m = fetch_dhan_intraday_incremental(sid, access_token, fetch_from, now_dt, interval="5")
            if called_5m:
                any_api_call = True

        exact_entry_ts = trigger_bar_ts
        outcome = "Open (Active)"
        exit_ts_str = "-"
        exit_price = float(df_tf['Close'].iloc[-1])

        earliest_possible_ts = trigger_bar_ts if is_intra else pd.Timestamp(trigger_date_only).tz_localize("Asia/Kolkata")

        if df_5m_cache is not None and not df_5m_cache.empty:
            post_trigger_5m = df_5m_cache[df_5m_cache.index >= earliest_possible_ts]
            
            entry_5m_idx = None
            for idx_5m, (ts_5m, r_5m) in enumerate(post_trigger_5m.iterrows()):
                if r_5m['Low'] <= tripwire:
                    entry_5m_idx = idx_5m
                    exact_entry_ts = ts_5m
                    break

            if entry_5m_idx is not None:
                entry_day_date = exact_entry_ts.date()
                entry_candle = post_trigger_5m.iloc[entry_5m_idx]

                if entry_candle['Low'] <= sl_price:
                    outcome = "Unsuccessful (SL Hit)"
                    exit_ts_str = exact_entry_ts.strftime("%Y-%m-%d %H:%M")
                    exit_price = sl_price
                else:
                    if is_eod_exit:
                        same_day_subsequent_5m = post_trigger_5m.iloc[entry_5m_idx + 1:]
                        same_day_subsequent_5m = same_day_subsequent_5m[same_day_subsequent_5m.index.date == entry_day_date]

                        hit_during_day = False
                        for ts_after, r_after in same_day_subsequent_5m.iterrows():
                            if r_after['Low'] <= sl_price:
                                outcome = "Unsuccessful (SL Hit)"
                                exit_ts_str = ts_after.strftime("%Y-%m-%d %H:%M")
                                exit_price = sl_price
                                hit_during_day = True
                                break
                            if r_after['High'] >= target_price:
                                outcome = "Successful (1:2 Target)"
                                exit_ts_str = ts_after.strftime("%Y-%m-%d %H:%M")
                                exit_price = target_price
                                hit_during_day = True
                                break

                        if not hit_during_day:
                            same_day_all_5m = df_5m_cache[df_5m_cache.index.date == entry_day_date]
                            if not same_day_all_5m.empty:
                                last_bar_ts = same_day_all_5m.index[-1]
                                exit_price = float(same_day_all_5m['Close'].iloc[-1])
                                exit_ts_str = last_bar_ts.strftime("%Y-%m-%d %H:%M")
                            else:
                                exit_price = float(entry_candle['Close'])
                                exit_ts_str = exact_entry_ts.strftime("%Y-%m-%d %H:%M")

                            if exit_price > proximal:
                                outcome = "Successful (EOD Close Profit)"
                            elif exit_price < proximal:
                                outcome = "Unsuccessful (EOD Close Loss)"
                            else:
                                outcome = "Breakeven (EOD Close)"
                    else:
                        subsequent_5m = post_trigger_5m.iloc[entry_5m_idx + 1:]
                        for ts_after, r_after in subsequent_5m.iterrows():
                            if r_after['Low'] <= sl_price:
                                outcome = "Unsuccessful (SL Hit)"
                                exit_ts_str = ts_after.strftime("%Y-%m-%d %H:%M")
                                exit_price = sl_price
                                break
                            if r_after['High'] >= target_price:
                                outcome = f"Successful (1:{rr_ratio} Target)"
                                exit_ts_str = ts_after.strftime("%Y-%m-%d %H:%M")
                                exit_price = target_price
                                break
        else:
            post_tf = sub_tf[sub_tf.index >= trigger_bar_ts]
            if is_eod_exit:
                same_day_tf = post_tf[post_tf.index.date == trigger_date_only]
                hit_day = False
                for idx_t, (ts_t, r_t) in enumerate(same_day_tf.iterrows()):
                    if r_t['Low'] <= sl_price:
                        outcome = "Unsuccessful (SL Hit)"
                        exit_ts_str = ts_t.strftime("%Y-%m-%d %H:%M" if is_intra else "%Y-%m-%d")
                        exit_price = sl_price
                        hit_day = True
                        break
                    if idx_t > 0 and r_t['High'] >= target_price:
                        outcome = "Successful (1:2 Target)"
                        exit_ts_str = ts_t.strftime("%Y-%m-%d %H:%M" if is_intra else "%Y-%m-%d")
                        exit_price = target_price
                        hit_day = True
                        break
                if not hit_day and not same_day_tf.empty:
                    exit_price = float(same_day_tf['Close'].iloc[-1])
                    exit_ts_str = same_day_tf.index[-1].strftime("%Y-%m-%d %H:%M" if is_intra else "%Y-%m-%d")
                    outcome = "Successful (EOD Close Profit)" if exit_price > proximal else "Unsuccessful (EOD Close Loss)"
            else:
                for idx_t, (ts_t, r_t) in enumerate(post_tf.iterrows()):
                    if r_t['Low'] <= sl_price:
                        outcome = "Unsuccessful (SL Hit)"
                        exit_ts_str = ts_t.strftime("%Y-%m-%d %H:%M" if is_intra else "%Y-%m-%d")
                        exit_price = sl_price
                        break
                    if idx_t > 0 and r_t['High'] >= target_price:
                        outcome = f"Successful (1:{rr_ratio} Target)"
                        exit_ts_str = ts_t.strftime("%Y-%m-%d %H:%M" if is_intra else "%Y-%m-%d")
                        exit_price = target_price
                        break

        qty = max(1, int(risk_per_trade / risk_per_share))
        pnl = qty * (exit_price - proximal)

        trades_found.append({
            "Symbol": f"NSE:{symbol}",
            "Timeframe": timeframe,
            "Exit Strategy": exit_strategy_choice,
            "Base Date": p["base_date"],
            "Entry Timestamp": exact_entry_ts.strftime("%Y-%m-%d %H:%M"),
            "Entry (Proximal)": round(proximal, 2),
            "Distal": round(distal, 2),
            "SL (Distal - 1%)": round(sl_price, 2),
            "Target": round(target_price, 2),
            "Qty": qty,
            "Status": outcome,
            "Exit Timestamp": exit_ts_str,
            "Exit Price": round(exit_price, 2),
            "Net P&L (₹)": round(pnl, 2)
        })

    return trades_found, any_api_call

# -------------------------------------------------------------
# 5. SIDEBAR: DHAN CREDENTIALS, CACHE BACKUP & RULES
# -------------------------------------------------------------
st.sidebar.title("🔐 DhanHQ API Credentials")
dhan_client_id = st.sidebar.text_input("Dhan Client ID", type="password")
dhan_access_token = st.sidebar.text_input("Dhan Access Token", type="password")

st.sidebar.markdown("---")
st.sidebar.title("💾 Incremental Data Cache")
d_cnt, i25_cnt, i5_cnt = get_cache_stats()
st.sidebar.caption(
    f"Cached: **{d_cnt}** Daily | **{i25_cnt}** 25m | **{i5_cnt}** 5m files.\n"
    f"Latest expected trading day: `{get_expected_latest_market_date()}`."
)

# Backup / Restore Cache for Streamlit Cloud persistence across reboots
if d_cnt > 0 or i25_cnt > 0 or i5_cnt > 0:
    st.sidebar.download_button(
        "📦 Backup Cache File (.gz)",
        data=export_cache_bundle_bytes(),
        file_name=f"dhan_dz_cache_{get_expected_latest_market_date()}.pkl.gz",
        mime="application/gzip",
        use_container_width=True,
        help="Save your downloaded historical database to disk so you can restore it instantly if Streamlit Cloud reboots."
    )

uploaded_cache = st.sidebar.file_uploader("Restore Cache Backup (.gz)", type=["gz"], label_visibility="collapsed")
if uploaded_cache is not None:
    if st.sidebar.button("⚡ Load Uploaded Cache", use_container_width=True):
        cnt = import_cache_bundle_bytes(uploaded_cache.read())
        st.sidebar.success(f"Restored {cnt} cached stock files!")
        st.rerun()

if st.sidebar.button("🗑️ Clear Local Data Cache", use_container_width=True):
    import shutil
    shutil.rmtree(CACHE_ROOT, ignore_errors=True)
    for d in [DAILY_CACHE_DIR, INTRA25_CACHE_DIR, INTRA5_CACHE_DIR]:
        os.makedirs(d, exist_ok=True)
    st.sidebar.success("Cache cleared!")
    st.rerun()

st.sidebar.markdown("---")
st.sidebar.title("🌐 Stock Universe & Price Filter")

UNIVERSE_OPTIONS = [
    "Nifty 200",
    "Nifty 500",
    "All Nifty Stocks (Incl. Outside Nifty 500, CMP > ₹100)"
]
selected_universe = st.sidebar.selectbox(
    "Select Stock Universe",
    UNIVERSE_OPTIONS,
    index=1,
    help="Applies across Daily Scanner, 125-Min Scanner, and Backtester."
)

default_min_price = 100.0 if selected_universe.startswith("All Nifty") else 60.0
min_cmp = st.sidebar.number_input(
    "Minimum Stock Price (CMP > ₹)",
    value=default_min_price,
    step=5.0,
    key=f"min_cmp_{selected_universe}"
)

mapped_stocks = get_mapped_universe(selected_universe)
total_available = len(mapped_stocks)
st.sidebar.caption(f"Loaded **{total_available}** mapped NSE_EQ stocks in `{selected_universe}`.")

max_stocks = st.sidebar.slider(
    "Max Stocks to Process",
    min_value=min(50, max(1, total_available)),
    max_value=max(50, total_available),
    value=total_available,
    step=50
)

st.sidebar.markdown("---")
st.sidebar.title("⚙️ Demand Zone Rules")

base_body_pct = st.sidebar.number_input("Base Candle Body < %", value=40.0, step=5.0)
leg_body_pct = st.sidebar.number_input("Leg Candle Body > %", value=65.0, step=5.0)
gap_up_min_pct = st.sidebar.number_input("Gap-Up Leg-Out Min Opening %", value=1.5, step=0.25)
test_buffer_pct = st.sidebar.number_input("Proximal Touch Buffer %", value=0.25, step=0.05)
allow_pause_candle = st.sidebar.selectbox("Allow 1 Pause Base Candle", [True, False], index=0)

# -------------------------------------------------------------
# 6. MAIN UI: DAILY DZ | 125-MIN DZ | STRATEGY BACKTESTER
# -------------------------------------------------------------
st.title("🎯 NSE Demand Zone Engine (Smart Delta-Cache + Backtester)")
st.caption(f"Universe: **{selected_universe}** (CMP > ₹{min_cmp:.0f}) • Zero-Redundancy Incremental Cache • Gap-Up (≥{gap_up_min_pct}%) Rule")

if "daily_results" not in st.session_state:
    st.session_state.daily_results = pd.DataFrame()
if "m125_results" not in st.session_state:
    st.session_state.m125_results = pd.DataFrame()
if "bt_results" not in st.session_state:
    st.session_state.bt_results = pd.DataFrame()

tab_daily, tab_125m, tab_bt = st.tabs([
    "📅 Daily Demand Zones (1D)",
    "⏱️ 125-Min Demand Zones (125m)",
    "🧪 Strategy Backtester (Daily & 125m)"
])

view_cols = [
    "Gfinance ticket", "CMP", "Base date", "Proximal",
    "Distal", "Legout candles", "Legout % move", "Required fall %"
]

# =============================================================
# TAB 1: DAILY DEMAND ZONES
# =============================================================
with tab_daily:
    c1, c2, c3, c4 = st.columns([1.2, 1.2, 1.2, 1.4])
    with c1:
        daily_years = st.selectbox("Daily Lookback", [3, 5, 1], index=0, format_func=lambda x: f"{x} Years")
    with c2:
        daily_bo_pct = st.number_input("Daily Breakout ≥ %", value=1.0, step=0.25)
    with c3:
        daily_move_pct = st.number_input("Daily Min Move ≥ %", value=7.0, step=0.5)
    with c4:
        st.write("")
        run_daily = st.button("🚀 Scan Daily Demand Zones", type="primary", use_container_width=True)

    if run_daily:
        if not dhan_client_id or not dhan_access_token:
            st.error("Please enter your **Dhan Client ID** and **Dhan Access Token** in the left sidebar.")
        else:
            scan_universe = mapped_stocks[:max_stocks]
            sec_ids = [sid for _, sid in scan_universe]
            with st.spinner("Fetching live LTP quotes from DhanHQ & filtering by CMP..."):
                ltp_map = fetch_dhan_ltp_batch(sec_ids, dhan_client_id, dhan_access_token)

            eligible_universe = [
                (sym, sid) for sym, sid in scan_universe
                if (sid not in ltp_map) or (ltp_map[sid] > min_cmp)
            ]

            progress = st.progress(0.0)
            status = st.empty()
            daily_hits = []
            api_calls_made = 0
            now_dt = get_ist_now()
            from_dt = now_dt - timedelta(days=int(daily_years * 365 + 15))

            for idx, (sym, sid) in enumerate(eligible_universe):
                live_cmp = ltp_map.get(sid)
                df_d, called = fetch_dhan_daily_incremental(sid, dhan_access_token, from_dt, now_dt)
                if called:
                    api_calls_made += 1
                    status.text(f"Downloading delta [{idx+1}/{len(eligible_universe)}]: NSE:{sym} (API calls: {api_calls_made})...")
                    time.sleep(0.08)
                elif idx % 25 == 0:
                    status.text(f"Reading from local cache [{idx+1}/{len(eligible_universe)}]: NSE:{sym}...")

                if df_d is not None and not df_d.empty:
                    cmp_to_use = live_cmp if live_cmp is not None else float(df_d['Close'].iloc[-1])
                    if cmp_to_use > min_cmp:
                        zones = detect_live_demand_zones(
                            df_d, sym, cmp_to_use,
                            min_price=min_cmp,
                            base_ratio_max=base_body_pct / 100.0,
                            leg_ratio_min=leg_body_pct / 100.0,
                            bo_pct=daily_bo_pct / 100.0,
                            min_move_pct=daily_move_pct,
                            gap_up_pct=gap_up_min_pct / 100.0,
                            buffer_pct=test_buffer_pct / 100.0,
                            allow_pause=allow_pause_candle,
                            is_intraday=False
                        )
                        daily_hits.extend(zones)

                progress.progress((idx + 1) / len(eligible_universe))

            status.success(f"Daily Scan Complete! Found {len(daily_hits)} untested zones ({api_calls_made} new API downloads, {len(eligible_universe) - api_calls_made} served from cache).")
            st.session_state.daily_results = pd.DataFrame(daily_hits)

    if not st.session_state.daily_results.empty:
        df_d_show = st.session_state.daily_results.sort_values(by="Required fall %", ascending=True).reset_index(drop=True)
        m1, m2, m3 = st.columns(3)
        m1.markdown(f'<div class="metric-box"><div class="metric-val">{len(df_d_show)}</div><div class="metric-lbl">Daily Untested Zones</div></div>', unsafe_allow_html=True)
        m2.markdown(f'<div class="metric-box"><div class="metric-val">{df_d_show.iloc[0]["Gfinance ticket"]}</div><div class="metric-lbl">Closest to Entry</div></div>', unsafe_allow_html=True)
        m3.markdown(f'<div class="metric-box"><div class="metric-val">{len(df_d_show[df_d_show["Required fall %"] <= 3.0])}</div><div class="metric-lbl">Within 3% of Entry</div></div>', unsafe_allow_html=True)

        st.markdown("### 📋 Untested Daily Demand Zones")
        st.dataframe(
            df_d_show[view_cols].style.format({
                "CMP": "₹{:.2f}",
                "Proximal": "₹{:.2f}",
                "Distal": "₹{:.2f}",
                "Required fall %": "{:.2f}%"
            }),
            use_container_width=True,
            height=450
        )

        col_d1, col_d2 = st.columns(2)
        with col_d1:
            st.download_button(
                "📥 Download Daily DZ CSV",
                data=df_d_show[view_cols].to_csv(index=False).encode('utf-8'),
                file_name=f"Dhan_Daily_DZ_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
                mime="text/csv",
                use_container_width=True
            )
        with col_d2:
            gs_lines = ["\t".join(view_cols)]
            for r_i, r in df_d_show.iterrows():
                rn = r_i + 2
                gs_lines.append(f"{r['Gfinance ticket']}\t=GOOGLEFINANCE(A{rn}, \"price\")\t{r['Base date']}\t{r['Proximal']}\t{r['Distal']}\t{r['Legout candles']}\t{r['Legout % move']}\t=(B{rn}-D{rn})/B{rn}")
            st.download_button(
                "📋 Download Google Sheets TSV (Daily)",
                data="\n".join(gs_lines),
                file_name="Dhan_Daily_DZ_GoogleSheets.tsv",
                mime="text/tab-separated-values",
                use_container_width=True
            )
    else:
        st.info("Select your Stock Universe in the sidebar and click **'🚀 Scan Daily Demand Zones'**.")

# =============================================================
# TAB 2: 125-MINUTE DEMAND ZONES
# =============================================================
with tab_125m:
    c1, c2, c3, c4 = st.columns([1.2, 1.2, 1.2, 1.4])
    with c1:
        m125_days = st.selectbox("125m Lookback", [90, 180, 365], index=0, format_func=lambda x: f"Last {x} Days")
    with c2:
        m125_bo_pct = st.number_input("125m Breakout ≥ %", value=0.5, step=0.1)
    with c3:
        m125_move_pct = st.number_input("125m Min Move ≥ %", value=3.5, step=0.25)
    with c4:
        st.write("")
        run_125m = st.button("⚡ Scan 125-Min Demand Zones", type="primary", use_container_width=True)

    if run_125m:
        if not dhan_client_id or not dhan_access_token:
            st.error("Please enter your **Dhan Client ID** and **Dhan Access Token** in the left sidebar.")
        else:
            scan_universe = mapped_stocks[:max_stocks]
            sec_ids = [sid for _, sid in scan_universe]
            with st.spinner("Fetching live LTP quotes from DhanHQ & filtering by CMP..."):
                ltp_map = fetch_dhan_ltp_batch(sec_ids, dhan_client_id, dhan_access_token)

            eligible_universe = [
                (sym, sid) for sym, sid in scan_universe
                if (sid not in ltp_map) or (ltp_map[sid] > min_cmp)
            ]

            progress = st.progress(0.0)
            status = st.empty()
            m125_hits = []
            api_calls_made = 0
            now_dt = get_ist_now()
            from_dt = now_dt - timedelta(days=m125_days)

            for idx, (sym, sid) in enumerate(eligible_universe):
                live_cmp = ltp_map.get(sid)
                df_125, called = fetch_dhan_125m_incremental(sid, dhan_access_token, from_dt, now_dt)
                if called:
                    api_calls_made += 1
                    status.text(f"Downloading delta [{idx+1}/{len(eligible_universe)}]: NSE:{sym} (API calls: {api_calls_made})...")
                    time.sleep(0.08)
                elif idx % 25 == 0:
                    status.text(f"Reading from local cache [{idx+1}/{len(eligible_universe)}]: NSE:{sym}...")

                if df_125 is not None and not df_125.empty:
                    cmp_to_use = live_cmp if live_cmp is not None else float(df_125['Close'].iloc[-1])
                    if cmp_to_use > min_cmp:
                        zones = detect_live_demand_zones(
                            df_125, sym, cmp_to_use,
                            min_price=min_cmp,
                            base_ratio_max=base_body_pct / 100.0,
                            leg_ratio_min=leg_body_pct / 100.0,
                            bo_pct=m125_bo_pct / 100.0,
                            min_move_pct=m125_move_pct,
                            gap_up_pct=gap_up_min_pct / 100.0,
                            buffer_pct=test_buffer_pct / 100.0,
                            allow_pause=allow_pause_candle,
                            is_intraday=True
                        )
                        m125_hits.extend(zones)

                progress.progress((idx + 1) / len(eligible_universe))

            status.success(f"125-Min Scan Complete! Found {len(m125_hits)} untested zones ({api_calls_made} new API downloads, {len(eligible_universe) - api_calls_made} served from cache).")
            st.session_state.m125_results = pd.DataFrame(m125_hits)

    if not st.session_state.m125_results.empty:
        df_125_show = st.session_state.m125_results.sort_values(by="Required fall %", ascending=True).reset_index(drop=True)
        m1, m2, m3 = st.columns(3)
        m1.markdown(f'<div class="metric-box"><div class="metric-val">{len(df_125_show)}</div><div class="metric-lbl">125m Untested Zones</div></div>', unsafe_allow_html=True)
        m2.markdown(f'<div class="metric-box"><div class="metric-val">{df_125_show.iloc[0]["Gfinance ticket"]}</div><div class="metric-lbl">Closest to Entry</div></div>', unsafe_allow_html=True)
        m3.markdown(f'<div class="metric-box"><div class="metric-val">{len(df_125_show[df_125_show["Required fall %"] <= 2.0])}</div><div class="metric-lbl">Within 2% of Entry</div></div>', unsafe_allow_html=True)

        st.markdown("### 📋 Untested 125-Minute Demand Zones")
        st.dataframe(
            df_125_show[view_cols].style.format({
                "CMP": "₹{:.2f}",
                "Proximal": "₹{:.2f}",
                "Distal": "₹{:.2f}",
                "Required fall %": "{:.2f}%"
            }),
            use_container_width=True,
            height=450
        )

        col_m1, col_m2 = st.columns(2)
        with col_m1:
            st.download_button(
                "📥 Download 125m DZ CSV",
                data=df_125_show[view_cols].to_csv(index=False).encode('utf-8'),
                file_name=f"Dhan_125m_DZ_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
                mime="text/csv",
                use_container_width=True
            )
        with col_m2:
            gs_lines = ["\t".join(view_cols)]
            for r_i, r in df_125_show.iterrows():
                rn = r_i + 2
                gs_lines.append(f"{r['Gfinance ticket']}\t=GOOGLEFINANCE(A{rn}, \"price\")\t{r['Base date']}\t{r['Proximal']}\t{r['Distal']}\t{r['Legout candles']}\t{r['Legout % move']}\t=(B{rn}-D{rn})/B{rn}")
            st.download_button(
                "📋 Download Google Sheets TSV (125m)",
                data="\n".join(gs_lines),
                file_name="Dhan_125m_DZ_GoogleSheets.tsv",
                mime="text/tab-separated-values",
                use_container_width=True
            )
    else:
        st.info("Select your Stock Universe in the sidebar and click **'⚡ Scan 125-Min Demand Zones'**.")

# =============================================================
# TAB 3: STRATEGY BACKTESTER (ZERO-REDUNDANCY CACHE)
# =============================================================
with tab_bt:
    st.subheader("🧪 Chronological Strategy Backtester (Daily & 125-Min)")
    st.caption(f"Testing Universe: **{selected_universe}** (CMP > ₹{min_cmp:.0f}) • Instant Cache Replay (Only Downloads New Trading Days)")

    bt_col1, bt_col2, bt_col3, bt_col4 = st.columns([1.1, 1.2, 1.1, 1.6])
    with bt_col1:
        bt_tf = st.selectbox("Backtest Timeframe", ["Daily (1D)", "125-Min (125m)"])
    with bt_col2:
        date_mode = st.radio("Entry Date Filter Mode", ["Specific Date", "Date Range"], horizontal=True)
    with bt_col3:
        risk_per_trade = st.number_input("Risk Per Trade (₹)", min_value=500, max_value=1000000, value=5000, step=500)
    with bt_col4:
        exit_strategy = st.selectbox(
            "Exit Strategy",
            ["1:1 Target", "1:2 Target", "1:2 or Exit at End of Day"],
            index=2
        )

    d_col1, d_col2, d_col3 = st.columns([1.2, 1.2, 1.6])
    today_dt = get_ist_now().date()
    if date_mode == "Specific Date":
        with d_col1:
            specific_entry_date = st.date_input("Select Entry Date", value=today_dt - timedelta(days=5), max_value=today_dt)
            entry_start = datetime.combine(specific_entry_date, datetime.min.time())
            entry_end = datetime.combine(specific_entry_date, datetime.max.time())
        with d_col2:
            st.write("")
    else:
        with d_col1:
            start_entry_date = st.date_input("Entry From Date", value=today_dt - timedelta(days=30), max_value=today_dt)
        with d_col2:
            end_entry_date = st.date_input("Entry To Date", value=today_dt, max_value=today_dt)
        entry_start = datetime.combine(start_entry_date, datetime.min.time())
        entry_end = datetime.combine(end_entry_date, datetime.max.time())

    with d_col3:
        st.write("")
        run_bt = st.button("🔬 Run Chronological Backtest", type="primary", use_container_width=True)

    bt_bo = 0.01 if bt_tf == "Daily (1D)" else 0.005
    bt_move = 7.0 if bt_tf == "Daily (1D)" else 3.5

    if run_bt:
        if not dhan_client_id or not dhan_access_token:
            st.error("Please enter your **Dhan Client ID** and **Dhan Access Token** in the left sidebar.")
        elif entry_start > entry_end:
            st.error("'Entry From Date' cannot be after 'Entry To Date'.")
        else:
            scan_universe = mapped_stocks[:max_stocks]
            sec_ids = [sid for _, sid in scan_universe]
            with st.spinner("Pre-filtering stocks by CMP via DhanHQ MarketFeed..."):
                ltp_map = fetch_dhan_ltp_batch(sec_ids, dhan_client_id, dhan_access_token)

            eligible_universe = [
                (sym, sid) for sym, sid in scan_universe
                if (sid not in ltp_map) or (ltp_map[sid] > min_cmp)
            ]

            progress = st.progress(0.0)
            status = st.empty()
            bt_all_trades = []
            api_calls_made = 0

            for idx, (sym, sid) in enumerate(eligible_universe):
                sym_trades, called_api = backtest_symbol_chronological(
                    sym, sid, dhan_access_token, bt_tf,
                    entry_start, entry_end,
                    risk_per_trade=risk_per_trade,
                    exit_strategy_choice=exit_strategy,
                    min_price=min_cmp,
                    base_ratio_max=base_body_pct / 100.0,
                    leg_ratio_min=leg_body_pct / 100.0,
                    bo_pct=bt_bo,
                    min_move_pct=bt_move,
                    gap_up_pct=gap_up_min_pct / 100.0,
                    buffer_pct=test_buffer_pct / 100.0,
                    allow_pause=allow_pause_candle
                )
                bt_all_trades.extend(sym_trades)
                if called_api:
                    api_calls_made += 1
                    status.text(f"Downloading delta [{idx+1}/{len(eligible_universe)}]: NSE:{sym} (API updates: {api_calls_made})...")
                    time.sleep(0.08)
                elif idx % 25 == 0:
                    status.text(f"Replaying from local cache [{idx+1}/{len(eligible_universe)}]: NSE:{sym}...")
                progress.progress((idx + 1) / len(eligible_universe))

            status.success(f"Backtest Complete! Evaluated {len(bt_all_trades)} trades ({api_calls_made} new API downloads, {len(eligible_universe) - api_calls_made} served instantly from cache).")
            st.session_state.bt_results = pd.DataFrame(bt_all_trades)

    if not st.session_state.bt_results.empty:
        df_bt = st.session_state.bt_results.copy()

        total_trades = len(df_bt)
        successful_trades = len(df_bt[df_bt["Status"].str.contains("Successful")])
        unsuccessful_trades = len(df_bt[df_bt["Status"].str.contains("Unsuccessful")])
        open_trades = total_trades - successful_trades - unsuccessful_trades
        total_pnl = df_bt["Net P&L (₹)"].sum()

        pnl_class = "win-text" if total_pnl >= 0 else "loss-text"

        s1, s2, s3, s4, s5 = st.columns(5)
        s1.markdown(f'<div class="metric-box"><div class="metric-val">{total_trades}</div><div class="metric-lbl">Total Trades</div></div>', unsafe_allow_html=True)
        s2.markdown(f'<div class="metric-box"><div class="metric-val win-text">{successful_trades}</div><div class="metric-lbl">Successful</div></div>', unsafe_allow_html=True)
        s3.markdown(f'<div class="metric-box"><div class="metric-val loss-text">{unsuccessful_trades}</div><div class="metric-lbl">Unsuccessful</div></div>', unsafe_allow_html=True)
        s4.markdown(f'<div class="metric-box"><div class="metric-val">{open_trades}</div><div class="metric-lbl">Still Open</div></div>', unsafe_allow_html=True)
        s5.markdown(f'<div class="metric-box"><div class="metric-val {pnl_class}">₹{total_pnl:,.2f}</div><div class="metric-lbl">Total Profit / Loss</div></div>', unsafe_allow_html=True)

        st.markdown("### 📜 Backtest Trade Ledger")
        st.dataframe(
            df_bt.style.format({
                "Entry (Proximal)": "₹{:.2f}",
                "Distal": "₹{:.2f}",
                "SL (Distal - 1%)": "₹{:.2f}",
                "Target": "₹{:.2f}",
                "Exit Price": "₹{:.2f}",
                "Net P&L (₹)": "₹{:,.2f}"
            }).map(
                lambda v: "color: #10b981; font-weight: bold;" if "Successful" in str(v) else ("color: #ef4444; font-weight: bold;" if "Unsuccessful" in str(v) else ""),
                subset=["Status"]
            ),
            use_container_width=True,
            height=460
        )

        st.download_button(
            "📥 Download Backtest Ledger CSV",
            data=df_bt.to_csv(index=False).encode('utf-8'),
            file_name=f"Dhan_DZ_Backtest_{bt_tf.split()[0]}_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
            mime="text/csv",
            use_container_width=True
        )
    else:
        st.info("Configure your Stock Universe in the sidebar and your backtest settings above, then click **'🔬 Run Chronological Backtest'**.")
