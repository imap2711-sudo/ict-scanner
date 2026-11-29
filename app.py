import streamlit as st
import pandas as pd
import numpy as np
import requests
import io
import os
import gzip
import pickle
import time
import json
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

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

IST = "Asia/Kolkata"
WORKERS = 6            # worker threads (the API rate limiter is what really paces network calls)
MAX_STYLED_ROWS = 800  # pandas Styler is very slow on big tables; skip colouring above this

# -------------------------------------------------------------
# NETWORK: shared session + global rate limiter (survives Streamlit reruns)
# -------------------------------------------------------------
class _RateLimiter:
    def __init__(self, rps=4.0):
        self.interval = 1.0 / rps
        self.lock = threading.Lock()
        self.next_t = 0.0
        self.retries = 0
        self.failures = 0

    def set_rate(self, rps):
        self.interval = 1.0 / max(0.5, float(rps))

    def wait(self):
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next_t)
            self.next_t = t + self.interval
        delay = t - now
        if delay > 0:
            time.sleep(delay)


@st.cache_resource
def get_net():
    s = requests.Session()
    ad = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16)
    s.mount("https://", ad)
    s.mount("http://", ad)
    return s, _RateLimiter()


SESSION, LIMITER = get_net()


def _post_json(url, headers, payload, timeout=(5, 15), retries=3):
    """POST with global rate limiting + retry/backoff on 429/5xx. Returns parsed JSON or None."""
    for attempt in range(retries):
        LIMITER.wait()
        try:
            res = SESSION.post(url, json=payload, headers=headers, timeout=timeout)
            if res.status_code == 200:
                return res.json()
            if res.status_code in (429, 500, 502, 503, 504):
                LIMITER.retries += 1
                time.sleep(1.5 * (attempt + 1))
                continue
            LIMITER.failures += 1
            return None
        except Exception:
            LIMITER.retries += 1
            time.sleep(0.5 * (attempt + 1))
    LIMITER.failures += 1
    return None


# -------------------------------------------------------------
# IST MARKET CLOCK & PERSISTENT INCREMENTAL CACHE
# -------------------------------------------------------------
CACHE_ROOT = "dhan_market_cache"
DAILY_CACHE_DIR = os.path.join(CACHE_ROOT, "daily")
INTRA25_CACHE_DIR = os.path.join(CACHE_ROOT, "intraday_25m")
INTRA5_CACHE_DIR = os.path.join(CACHE_ROOT, "intraday_5m")
SYNC_FILE = os.path.join(CACHE_ROOT, "sync_meta.json")
_KIND_DIR = {"daily": DAILY_CACHE_DIR, "i25": INTRA25_CACHE_DIR, "i5": INTRA5_CACHE_DIR}

for d in _KIND_DIR.values():
    os.makedirs(d, exist_ok=True)


@st.cache_resource
def get_sync_state():
    data = {}
    try:
        with open(SYNC_FILE) as f:
            data = json.load(f)
    except Exception:
        pass
    return {"data": data, "lock": threading.Lock()}


SYNC = get_sync_state()


def sync_get(key):
    return SYNC["data"].get(key)


def sync_set(key, val):
    with SYNC["lock"]:
        SYNC["data"][key] = val


def sync_save():
    with SYNC["lock"]:
        try:
            os.makedirs(CACHE_ROOT, exist_ok=True)
            tmp = SYNC_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(SYNC["data"], f)
            os.replace(tmp, SYNC_FILE)
        except Exception:
            pass


def get_ist_now():
    return pd.Timestamp.now(tz=IST).to_pydatetime().replace(tzinfo=None)


def get_expected_latest_market_date():
    """Latest NSE trading date that should exist in data (weekend / pre-market aware)."""
    now_ist = get_ist_now()
    dt = now_ist.date()
    if now_ist.weekday() == 5:
        return dt - timedelta(days=1)
    elif now_ist.weekday() == 6:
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
            tmp = f"{filepath}.{threading.get_ident()}.tmp"
            df.to_pickle(tmp)
            os.replace(tmp, filepath)  # atomic: a killed/hung run can't leave a corrupt pickle
        except Exception:
            pass


def get_cache_stats():
    def cnt(p):
        return sum(1 for f in os.listdir(p) if f.endswith(".pkl")) if os.path.exists(p) else 0
    return cnt(DAILY_CACHE_DIR), cnt(INTRA25_CACHE_DIR), cnt(INTRA5_CACHE_DIR)


def export_cache_bundle_bytes():
    bundle = {"daily": {}, "intraday_25m": {}, "intraday_5m": {}}
    for key, folder in [("daily", DAILY_CACHE_DIR), ("intraday_25m", INTRA25_CACHE_DIR), ("intraday_5m", INTRA5_CACHE_DIR)]:
        for fname in os.listdir(folder):
            if fname.endswith(".pkl"):
                df = _load_cached_df(os.path.join(folder, fname))
                if df is not None:
                    bundle[key][fname] = df
    return gzip.compress(pickle.dumps(bundle))


def import_cache_bundle_bytes(compressed_bytes):
    bundle = pickle.loads(gzip.decompress(compressed_bytes))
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
# 1. NSE UNIVERSE & DHAN MAPPING
#    (cached functions RAISE on failure so a failed download is never cached for 24h)
# -------------------------------------------------------------
@st.cache_data(ttl=86400, show_spinner="Loading Dhan scrip master...")
def _fetch_scrip_master():
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    res = requests.get("https://images.dhan.co/api-data/api-scrip-master.csv", headers=headers, timeout=(10, 90))
    res.raise_for_status()
    df = pd.read_csv(
        io.StringIO(res.text), low_memory=False,
        usecols=['SEM_EXM_EXCH_ID', 'SEM_SERIES', 'SEM_TRADING_SYMBOL', 'SEM_SMST_SECURITY_ID']
    )
    df = df[
        (df['SEM_EXM_EXCH_ID'].astype(str).str.strip() == 'NSE') &
        (df['SEM_SERIES'].astype(str).str.strip() == 'EQ')
    ].copy()
    df['SYM'] = df['SEM_TRADING_SYMBOL'].astype(str).str.strip().str.upper()
    df['SID'] = df['SEM_SMST_SECURITY_ID'].astype(str).str.strip()
    df = df[df['SYM'] != ""].drop_duplicates('SYM')
    return dict(zip(df['SYM'], df['SID']))


def get_dhan_scrip_master():
    try:
        return _fetch_scrip_master()
    except Exception as e:
        st.sidebar.warning(f"Could not load Dhan scrip master ({e}). It will retry on next interaction.")
        return {}


@st.cache_data(ttl=86400, show_spinner="Loading NSE symbol list...")
def _fetch_nse_symbol_list(universe_choice):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    symbol_col = "Symbol"
    if universe_choice == "Nifty 200":
        urls = ["https://niftyindices.com/IndexConstituent/ind_nifty200list.csv",
                "https://archives.nseindia.com/content/indices/ind_nifty200list.csv"]
    elif universe_choice == "Nifty 500":
        urls = ["https://niftyindices.com/IndexConstituent/ind_nifty500list.csv",
                "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"]
    else:
        urls = ["https://archives.nseindia.com/content/equities/EQUITY_L.csv"]
        symbol_col = "SYMBOL"

    for url in urls:
        try:
            res = requests.get(url, headers=headers, timeout=(5, 15))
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
    raise RuntimeError("NSE symbol list unavailable")


def fetch_nse_symbol_list(universe_choice):
    try:
        return _fetch_nse_symbol_list(universe_choice)
    except Exception:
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
# 2. INCREMENTAL DHANHQ FETCHERS (rate-limited, retried, thread-safe)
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
    for n, chunk_start in enumerate(range(0, len(int_ids), 500)):
        if n:
            time.sleep(1.1)  # quote endpoint allows ~1 request/sec
        chunk = int_ids[chunk_start:chunk_start + 500]
        j = _post_json(url, headers, {"NSE_EQ": chunk})
        if not j:
            continue
        data = (j.get("data") or {}).get("NSE_EQ", {})
        for k, v in data.items():
            if isinstance(v, dict) and "last_price" in v:
                ltp_dict[str(k)] = float(v["last_price"])
    return ltp_dict


def _df_from_payload(j):
    ts = j.get("timestamp")
    if not ts:
        return pd.DataFrame()
    df = pd.DataFrame({
        "Open": j["open"], "High": j["high"], "Low": j["low"], "Close": j["close"],
        "Volume": j.get("volume", [0] * len(ts))
    })
    df.index = pd.to_datetime(ts, unit="s", utc=True).tz_convert(IST)
    return df.sort_index()


def _api_fetch_daily_range(security_id, access_token, from_dt, to_dt):
    """Returns DataFrame (possibly empty = no data) or None on request failure."""
    headers = {"Content-Type": "application/json", "Accept": "application/json",
               "access-token": access_token.strip()}
    payload = {
        "securityId": str(security_id), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
        "expiryCode": 0, "oi": False,
        "fromDate": from_dt.strftime("%Y-%m-%d"), "toDate": to_dt.strftime("%Y-%m-%d")
    }
    j = _post_json("https://api.dhan.co/v2/charts/historical", headers, payload)
    if j is None:
        return None
    try:
        return _df_from_payload(j)
    except Exception:
        return None


def _api_fetch_intraday_chunks(security_id, access_token, from_dt, to_dt, interval="25"):
    """Returns DataFrame (possibly empty) or None if ANY chunk request failed (avoids silent gaps)."""
    headers = {"Content-Type": "application/json", "Accept": "application/json",
               "access-token": access_token.strip()}
    chunks = []
    curr_end = to_dt
    while curr_end > from_dt:
        curr_start = max(from_dt, curr_end - timedelta(days=85))
        payload = {
            "securityId": str(security_id), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
            "interval": str(interval), "oi": False,
            "fromDate": curr_start.strftime("%Y-%m-%d 09:15:00"),
            "toDate": curr_end.strftime("%Y-%m-%d 15:30:00")
        }
        j = _post_json("https://api.dhan.co/v2/charts/intraday", headers, payload)
        if j is None:
            return None
        try:
            df_c = _df_from_payload(j)
        except Exception:
            return None
        if not df_c.empty:
            chunks.append(df_c)
        curr_end = curr_start - timedelta(days=1)

    if not chunks:
        return pd.DataFrame()
    df_raw = pd.concat(chunks).sort_index()
    df_raw = df_raw[~df_raw.index.duplicated(keep='last')]
    return df_raw.between_time("09:15", "15:29")


def _incremental_fetch(kind, sid, req_from_dt, req_to_dt, fetch_range, force_refresh=False):
    """
    Delta-sync with sync markers so we never re-hit the API for:
      - stocks with no new data on weekends / holidays / suspended stocks
      - IPO'd stocks whose history is shorter than the requested lookback
    A completed trading day is re-pulled exactly once after market close (fixes stale mid-day partial candles).
    """
    cache_path = os.path.join(_KIND_DIR[kind], f"{sid}.pkl")
    cached = None if force_refresh else _load_cached_df(cache_path)
    api_called = False

    req_from_ts = pd.Timestamp(req_from_dt.date()).tz_localize(IST)
    req_to_ts = pd.Timestamp(req_to_dt.date()).tz_localize(IST) + pd.Timedelta(hours=23, minutes=59)
    expected = min(req_to_dt.date(), get_expected_latest_market_date())
    fwd_key, back_key = f"fwd:{kind}:{sid}", f"back:{kind}:{sid}"
    live = is_market_live_now()

    if cached is None:
        df_new = fetch_range(req_from_dt, req_to_dt)
        api_called = True
        if df_new is None or df_new.empty:
            return None, api_called
        _save_cached_df(df_new, cache_path)
        cached = df_new.sort_index()
        sync_set(back_key, req_from_dt.date().isoformat())
        if not live:
            sync_set(fwd_key, expected.isoformat())
    else:
        pieces = [cached]
        first_cached, last_cached = cached.index[0], cached.index[-1]

        tried = sync_get(back_key)
        if req_from_ts < (first_cached - pd.Timedelta(days=4)) and (tried is None or req_from_dt.date().isoformat() < tried):
            df_older = fetch_range(req_from_dt, first_cached.to_pydatetime().replace(tzinfo=None))
            api_called = True
            if df_older is not None:
                sync_set(back_key, req_from_dt.date().isoformat())
                if not df_older.empty:
                    pieces.append(df_older)

        if live or sync_get(fwd_key) != expected.isoformat():
            back = timedelta(days=1) if kind == "daily" else timedelta(hours=2)
            delta_start = last_cached.to_pydatetime().replace(tzinfo=None) - back
            df_newer = fetch_range(delta_start, req_to_dt)
            api_called = True
            if df_newer is not None:
                if not live:
                    sync_set(fwd_key, expected.isoformat())
                if not df_newer.empty:
                    pieces.append(df_newer)

        if len(pieces) > 1:
            merged = pd.concat(pieces)
            merged = merged[~merged.index.duplicated(keep='last')].sort_index()
            _save_cached_df(merged, cache_path)
            cached = merged

    return cached.loc[req_from_ts:req_to_ts], api_called


def fetch_dhan_daily_incremental(security_id, access_token, req_from_dt, req_to_dt, force_refresh=False):
    return _incremental_fetch(
        "daily", security_id, req_from_dt, req_to_dt,
        lambda a, b: _api_fetch_daily_range(security_id, access_token, a, b), force_refresh)


def fetch_dhan_intraday_incremental(security_id, access_token, req_from_dt, req_to_dt, interval="25", force_refresh=False):
    kind = "i25" if str(interval) == "25" else "i5"
    return _incremental_fetch(
        kind, security_id, req_from_dt, req_to_dt,
        lambda a, b: _api_fetch_intraday_chunks(security_id, access_token, a, b, interval=interval), force_refresh)


def fetch_dhan_125m_incremental(security_id, access_token, req_from_dt, req_to_dt, force_refresh=False):
    df_25, api_called = fetch_dhan_intraday_incremental(
        security_id, access_token, req_from_dt, req_to_dt, interval="25", force_refresh=force_refresh
    )
    if df_25 is None or df_25.empty:
        return None, api_called
    return build_125m_bars(df_25), api_called


def build_125m_bars(df_25):
    """
    Session-aligned 125-minute candles: every trading day is cut at 09:15, 11:20, 13:25.
    (pandas resample('125min') runs one continuous grid across days, and 1440 min is not a
    multiple of 125, so the grid drifts each day and bars get labelled e.g. 07:30 or 11:40.)
    """
    ts = df_25.index
    mins = np.asarray(ts.hour * 60 + ts.minute) - (9 * 60 + 15)
    keep = (mins >= 0) & (mins < 375)
    df_25 = df_25[keep]
    mins = mins[keep]
    if df_25.empty:
        return None
    edge = df_25.index.normalize() + pd.to_timedelta(9 * 60 + 15 + (mins // 125) * 125, unit="m")
    out = df_25.groupby(edge).agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
    }).dropna(subset=["Open", "Close"])
    out.index.name = None
    return out


# -------------------------------------------------------------
# 3. PATTERN DETECTION (vectorised with numpy; identical rules to the original)
# -------------------------------------------------------------
def extract_all_valid_dz_patterns(df, min_price=60.0, base_ratio_max=0.40,
                                  leg_ratio_min=0.65, bo_pct=0.01, min_move_pct=7.0,
                                  gap_up_pct=0.015, allow_pause=True, is_intraday=False):
    if df is None or len(df) < 5:
        return []

    o = df['Open'].to_numpy(dtype=float)
    h = df['High'].to_numpy(dtype=float)
    l = df['Low'].to_numpy(dtype=float)
    c = df['Close'].to_numpy(dtype=float)
    n = len(df)

    rng = h - l
    rng = np.where(rng == 0, np.nan, rng)
    with np.errstate(invalid='ignore', divide='ignore'):
        ratio = np.abs(c - o) / rng
        prev_close = np.empty(n)
        prev_close[0] = np.nan
        prev_close[1:] = c[:-1]
        is_leg_in = ratio > leg_ratio_min
        is_base = ratio < base_ratio_max
        is_bull = c > o
        std_lo = is_bull & (ratio > leg_ratio_min)
        gap_lo = is_bull & ~np.isnan(prev_close) & (o >= prev_close * (1.0 + gap_up_pct))
    is_lo = std_lo | gap_lo

    one = np.zeros(n, dtype=bool)
    two = np.zeros(n, dtype=bool)
    one[3:] = is_lo[3:] & is_base[2:n - 1] & is_leg_in[1:n - 2]
    if n > 4:
        two[4:] = is_lo[4:] & is_base[3:n - 1] & is_base[2:n - 2] & is_leg_in[1:n - 3]

    date_fmt = '%Y-%m-%d %H:%M' if is_intraday else '%Y-%m-%d'
    patterns = []

    for i in np.flatnonzero(one | two):
        i = int(i)
        base_close = c[i - 1]
        is_gap_first = bool(gap_lo[i])

        if one[i]:
            legin_range = rng[i - 2]
            base_high = h[i - 1]
            proximal = max(o[i - 1], c[i - 1])
            distal = l[i - 1]
            two_base = False
        else:
            legin_range = rng[i - 3]
            base_high = max(h[i - 1], h[i - 2])
            proximal = max(o[i - 1], c[i - 1], o[i - 2], c[i - 2])
            distal = min(l[i - 1], l[i - 2])
            two_base = True

        effective_legout_range = (
            max(h[i], base_close) - min(l[i], base_close) if is_gap_first else rng[i]
        )
        if legin_range < 0.5 * effective_legout_range:
            continue
        if c[i] < (base_high * (1.0 + bo_pct)):
            continue

        curr = i
        total_legouts = 1
        pause_used = False
        gap_used = is_gap_first

        while curr + 1 < n:
            if is_lo[curr + 1]:
                if gap_lo[curr + 1]:
                    gap_used = True
                curr += 1
                total_legouts += 1
            elif allow_pause and not pause_used and is_base[curr + 1] and (curr + 2 < n) and is_lo[curr + 2]:
                if gap_lo[curr + 2]:
                    gap_used = True
                curr += 2
                total_legouts += 1
                pause_used = True
            else:
                break

        pct_move = ((c[curr] - base_close) / base_close) * 100.0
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

        if two_base:
            base_date_str = f"{df.index[i - 2].strftime(date_fmt)} to {df.index[i - 1].strftime(date_fmt)}"
        else:
            base_date_str = df.index[i - 1].strftime(date_fmt)

        patterns.append({
            "first_legout_idx": i,
            "last_legout_idx": curr,
            "legout_end_ts": df.index[curr],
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
    if not patterns:
        return []

    lows = df['Low'].to_numpy(dtype=float)
    closes = df['Close'].to_numpy(dtype=float)
    surviving = []

    for p in patterns:
        i = p["first_legout_idx"]
        proximal, distal = p["proximal"], p["distal"]
        tripwire = proximal * (1.0 + buffer_pct)

        if i + 1 < len(df):
            if (closes[i + 1:] < distal).any() or (lows[i + 1:] <= tripwire).any():
                continue
        if cmp < distal or cmp <= tripwire:
            continue

        surviving.append({
            "Gfinance ticket": f"NSE:{symbol}",
            "CMP": round(cmp, 2),
            "Base date": p["base_date"],
            "Proximal": round(proximal, 2),
            "Distal": round(distal, 2),
            "Legout candles": p["legout_candles"],
            "Legout % move": f"{p['pct_move']}%",
            "Required fall %": round(((cmp - proximal) / cmp) * 100.0, 2)
        })

    surviving.sort(key=lambda x: x["Required fall %"])
    return surviving[:2]


# -------------------------------------------------------------
# 4. CHRONOLOGICAL BACKTESTER (numpy scans instead of per-row iterrows)
# -------------------------------------------------------------
def _first_true(mask, start=0):
    if start < 0 or start >= len(mask):
        return -1
    k = int(mask[start:].argmax())
    return start + k if mask[start + k] else -1


def _scan_exit(lows, highs, sl, tp, s, e, skip_first_tp=False):
    """First bar in [s, e) hitting SL (checked first on a tie) or TP. Returns ('SL'|'TP'|None, index)."""
    if s >= e:
        return None, -1
    hit_sl = lows[s:e] <= sl
    hit_tp = highs[s:e] >= tp
    if skip_first_tp:
        hit_tp[0] = False
    both = hit_sl | hit_tp
    if not both.any():
        return None, -1
    k = int(both.argmax())
    return ("SL" if hit_sl[k] else "TP"), s + k


def backtest_symbol_chronological(symbol, sid, access_token, timeframe,
                                  entry_start_dt, entry_end_dt,
                                  risk_per_trade, exit_strategy_choice,
                                  min_price, base_ratio_max, leg_ratio_min,
                                  bo_pct, min_move_pct, gap_up_pct,
                                  buffer_pct, allow_pause, zone_width_thr_pct=2.0):
    dynamic_rr = exit_strategy_choice.startswith("Zone-width RR")
    is_eod_exit = (exit_strategy_choice == "1:2 or Exit at End of Day"
                   or (dynamic_rr and exit_strategy_choice.endswith("End of Day")))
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

    any_api_call = any_api_call or bool(called_tf)
    if df_tf is None or len(df_tf) < 5:
        return [], any_api_call

    patterns = extract_all_valid_dz_patterns(
        df_tf, min_price, base_ratio_max, leg_ratio_min, bo_pct,
        min_move_pct, gap_up_pct, allow_pause, is_intraday=is_intra
    )
    if not patterns:
        return [], any_api_call

    n = len(df_tf)
    tf_h = df_tf['High'].to_numpy(dtype=float)
    tf_l = df_tf['Low'].to_numpy(dtype=float)
    tf_c = df_tf['Close'].to_numpy(dtype=float)
    tf_idx = df_tf.index
    tf_day = tf_idx.normalize().asi8
    fmt_tf = "%Y-%m-%d %H:%M" if is_intra else "%Y-%m-%d"
    last_close = float(tf_c[-1])

    m5_loaded = False
    has5 = False
    l5 = h5 = c5 = idx5 = day5 = None
    trades_found = []

    for p in patterns:
        i = p["first_legout_idx"]
        last = p["last_legout_idx"]  # the zone only becomes valid once its LAST leg-out candle has closed
        if last + 1 >= n:
            continue

        proximal, distal = p["proximal"], p["distal"]
        sl_price = distal * 0.99  # SL is 1% below Distal line
        risk_per_share = proximal - sl_price
        if risk_per_share <= 0:
            continue
        width_pct = (proximal - distal) / proximal * 100.0
        if dynamic_rr:
            rr_ratio = 3 if width_pct < zone_width_thr_pct else 2
        target_price = proximal + (rr_ratio * risk_per_share)
        tripwire = proximal * (1.0 + buffer_pct)

        # Same rule as the live scanner: a zone that was touched/broken while still forming is not a valid zone
        if last > i and ((tf_c[i + 1:last + 1] < distal).any() or (tf_l[i + 1:last + 1] <= tripwire).any()):
            continue

        # Entries are only possible AFTER the leg-out sequence is complete (no look-ahead into the move that
        # confirms the zone)
        t = _first_true(tf_l <= tripwire, last + 1)
        if t < 0:
            continue
        d = _first_true(tf_c < distal, last + 1)
        if 0 <= d < t:
            continue  # zone destroyed before it was ever touched

        trigger_bar_ts = tf_idx[t]
        trigger_date_only = trigger_bar_ts.date()
        if not (entry_start_dt.date() <= trigger_date_only <= entry_end_dt.date()):
            continue

        # 5-min data is fetched lazily, and only for stocks that actually triggered in the window
        if not m5_loaded:
            fetch_from = datetime.combine(entry_start_dt.date() - timedelta(days=2), datetime.min.time())
            df5, called_5m = fetch_dhan_intraday_incremental(sid, access_token, fetch_from, now_dt, interval="5")
            any_api_call = any_api_call or bool(called_5m)
            m5_loaded = True
            if df5 is not None and not df5.empty:
                has5 = True
                l5 = df5['Low'].to_numpy(dtype=float)
                h5 = df5['High'].to_numpy(dtype=float)
                c5 = df5['Close'].to_numpy(dtype=float)
                idx5 = df5.index
                day5 = idx5.normalize().asi8

        exact_entry_ts = trigger_bar_ts
        outcome = "Open (Active)"
        exit_ts_str = "-"
        exit_price = last_close
        fill_src = f"{'125m' if is_intra else 'Daily'} bars (no 5m data)"

        if has5:
            earliest = trigger_bar_ts if is_intra else pd.Timestamp(trigger_date_only).tz_localize(IST)
            s5 = int(idx5.searchsorted(earliest, side="left"))
            e = _first_true(l5 <= tripwire, s5)
            fill_src = "5m" if e >= 0 else "5m (no touch found)"

            if e >= 0:
                exact_entry_ts = idx5[e]
                if l5[e] <= sl_price:
                    outcome = "Unsuccessful (SL Hit)"
                    exit_ts_str = exact_entry_ts.strftime("%Y-%m-%d %H:%M")
                    exit_price = sl_price
                elif is_eod_exit:
                    day_end = int(np.searchsorted(day5, day5[e], side="right"))
                    kind, k = _scan_exit(l5, h5, sl_price, target_price, e + 1, day_end)
                    if kind == "SL":
                        outcome, exit_price = "Unsuccessful (SL Hit)", sl_price
                        exit_ts_str = idx5[k].strftime("%Y-%m-%d %H:%M")
                    elif kind == "TP":
                        outcome, exit_price = f"Successful (1:{rr_ratio} Target)", target_price
                        exit_ts_str = idx5[k].strftime("%Y-%m-%d %H:%M")
                    else:
                        last_i = day_end - 1
                        exit_price = float(c5[last_i])
                        exit_ts_str = idx5[last_i].strftime("%Y-%m-%d %H:%M")
                        if exit_price > proximal:
                            outcome = "Successful (EOD Close Profit)"
                        elif exit_price < proximal:
                            outcome = "Unsuccessful (EOD Close Loss)"
                        else:
                            outcome = "Breakeven (EOD Close)"
                else:
                    kind, k = _scan_exit(l5, h5, sl_price, target_price, e + 1, len(l5))
                    if kind == "SL":
                        outcome, exit_price = "Unsuccessful (SL Hit)", sl_price
                        exit_ts_str = idx5[k].strftime("%Y-%m-%d %H:%M")
                    elif kind == "TP":
                        outcome, exit_price = f"Successful (1:{rr_ratio} Target)", target_price
                        exit_ts_str = idx5[k].strftime("%Y-%m-%d %H:%M")
        else:
            # no 5-min data at all: fall back to the scan timeframe's own bars
            end_i = int(np.searchsorted(tf_day, tf_day[t], side="right")) if is_eod_exit else n
            kind, k = _scan_exit(tf_l, tf_h, sl_price, target_price, t, end_i, skip_first_tp=True)
            if kind == "SL":
                outcome, exit_price = "Unsuccessful (SL Hit)", sl_price
                exit_ts_str = tf_idx[k].strftime(fmt_tf)
            elif kind == "TP":
                outcome = f"Successful (1:{rr_ratio} Target)"
                exit_price = target_price
                exit_ts_str = tf_idx[k].strftime(fmt_tf)
            elif is_eod_exit and end_i > t:
                exit_price = float(tf_c[end_i - 1])
                exit_ts_str = tf_idx[end_i - 1].strftime(fmt_tf)
                outcome = "Successful (EOD Close Profit)" if exit_price > proximal else "Unsuccessful (EOD Close Loss)"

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
            "Zone Width %": round(width_pct, 2),
            "RR": f"1:{rr_ratio}",
            "Target": round(target_price, 2),
            "Qty": qty,
            "Status": outcome,
            "Exit Timestamp": exit_ts_str,
            "Exit Price": round(exit_price, 2),
            "Net P&L (₹)": round(pnl, 2),
            "Fill Source": fill_src
        })

    return trades_found, any_api_call


# -------------------------------------------------------------
# PARALLEL RUNNER (workers never touch st.*; the main thread updates the UI)
# -------------------------------------------------------------
def run_pool(items, work, on_progress):
    ex = ThreadPoolExecutor(max_workers=WORKERS)
    out = []
    try:
        futs = [ex.submit(work, it) for it in items]
        for n, f in enumerate(as_completed(futs), 1):
            res = f.result()
            out.append(res)
            on_progress(n, res)
    finally:
        # if Streamlit interrupts this run (user clicked something), don't block waiting for queued work
        ex.shutdown(wait=False, cancel_futures=True)
        sync_save()
    return out


def eligible_by_price(scan_universe, ltp_map, min_price):
    return [(sym, sid) for sym, sid in scan_universe if (sid not in ltp_map) or (ltp_map[sid] > min_price)]


# -------------------------------------------------------------
# 5. SIDEBAR
# -------------------------------------------------------------
st.sidebar.title("🔐 DhanHQ API Credentials")
dhan_client_id = st.sidebar.text_input("Dhan Client ID", type="password")
dhan_access_token = st.sidebar.text_input("Dhan Access Token", type="password")
api_rps = st.sidebar.slider("API speed (requests/sec)", 1, 5, 4,
                            help="Lower this if you see many rate-limit retries after a run.")
LIMITER.set_rate(api_rps)

st.sidebar.markdown("---")
st.sidebar.title("💾 Incremental Data Cache")
d_cnt, i25_cnt, i5_cnt = get_cache_stats()
st.sidebar.caption(
    f"Cached: **{d_cnt}** Daily | **{i25_cnt}** 25m | **{i5_cnt}** 5m files.\n"
    f"Latest expected trading day: `{get_expected_latest_market_date()}`."
)

# Backup is built ONLY when asked (building it reads + gzips the whole cache; doing that on every rerun froze the app)
if d_cnt > 0 or i25_cnt > 0 or i5_cnt > 0:
    if st.sidebar.button("📦 Prepare Cache Backup", use_container_width=True):
        with st.spinner("Compressing cache..."):
            st.session_state["cache_bundle"] = export_cache_bundle_bytes()
    if st.session_state.get("cache_bundle"):
        st.sidebar.download_button(
            "⬇️ Download Cache Backup (.gz)",
            data=st.session_state["cache_bundle"],
            file_name=f"dhan_dz_cache_{get_expected_latest_market_date()}.pkl.gz",
            mime="application/gzip",
            use_container_width=True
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
    for d in _KIND_DIR.values():
        os.makedirs(d, exist_ok=True)
    SYNC["data"].clear()
    st.session_state.pop("cache_bundle", None)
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
    "Select Stock Universe", UNIVERSE_OPTIONS, index=1,
    help="Applies across Daily Scanner, 125-Min Scanner, and Backtester."
)

default_min_price = 100.0 if selected_universe.startswith("All Nifty") else 60.0
min_cmp = st.sidebar.number_input(
    "Minimum Stock Price (CMP > ₹)", value=default_min_price, step=5.0,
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
# SHARED SCAN RUNNER
# -------------------------------------------------------------
def run_zone_scan(fetch_fn, is_intraday, bo_pct, move_pct, label):
    scan_universe = mapped_stocks[:max_stocks]
    sec_ids = [sid for _, sid in scan_universe]
    with st.spinner("Fetching live LTP quotes from DhanHQ & filtering by CMP..."):
        ltp_map = fetch_dhan_ltp_batch(sec_ids, dhan_client_id, dhan_access_token)
    eligible = eligible_by_price(scan_universe, ltp_map, min_cmp)
    total = max(1, len(eligible))

    kw = dict(
        min_price=min_cmp, base_ratio_max=base_body_pct / 100.0, leg_ratio_min=leg_body_pct / 100.0,
        bo_pct=bo_pct / 100.0, min_move_pct=move_pct, gap_up_pct=gap_up_min_pct / 100.0,
        buffer_pct=test_buffer_pct / 100.0, allow_pause=allow_pause_candle, is_intraday=is_intraday
    )

    def work(item):
        sym, sid = item
        try:
            df, called = fetch_fn(sid)
            zones = []
            if df is not None and not df.empty:
                live = ltp_map.get(sid)
                cmp_ = live if live is not None else float(df['Close'].iloc[-1])
                if cmp_ > min_cmp:
                    zones = detect_live_demand_zones(df, sym, cmp_, **kw)
            return sym, called, zones, None
        except Exception as e:
            return sym, False, [], f"{sym}: {e}"

    progress = st.progress(0.0)
    status = st.empty()
    st_ = {"api": 0, "hits": [], "errs": []}
    t0 = time.time()
    LIMITER.retries = LIMITER.failures = 0

    def on_progress(n, res):
        sym, called, zones, err = res
        st_["api"] += 1 if called else 0
        st_["hits"].extend(zones)
        if err:
            st_["errs"].append(err)
        if n % 5 == 0 or n == total:
            progress.progress(min(1.0, n / total))
            status.text(f"{label}: {n}/{total} done • {st_['api']} API downloads • {time.time() - t0:.0f}s elapsed")

    run_pool(eligible, work, on_progress)
    msg = (f"{label} complete in {time.time() - t0:.0f}s: {len(st_['hits'])} untested zones "
           f"({st_['api']} downloaded, {len(eligible) - st_['api']} from cache).")
    if LIMITER.retries or LIMITER.failures:
        msg += f" Rate-limit retries: {LIMITER.retries}, failed requests: {LIMITER.failures} (lower API speed if high)."
    status.success(msg)
    if st_["errs"]:
        st.warning(f"{len(st_['errs'])} stocks errored, e.g. {st_['errs'][0]}")
    return st_["hits"]


# -------------------------------------------------------------
# 6. MAIN UI
# -------------------------------------------------------------
st.title("🎯 NSE Demand Zone Engine (Smart Delta-Cache + Backtester)")
st.caption(f"Universe: **{selected_universe}** (CMP > ₹{min_cmp:.0f}) • Zero-Redundancy Incremental Cache • Gap-Up (≥{gap_up_min_pct}%) Rule")

for key in ("daily_results", "m125_results", "bt_results"):
    if key not in st.session_state:
        st.session_state[key] = pd.DataFrame()

tab_daily, tab_125m, tab_bt = st.tabs([
    "📅 Daily Demand Zones (1D)",
    "⏱️ 125-Min Demand Zones (125m)",
    "🧪 Strategy Backtester (Daily & 125m)"
])

view_cols = ["Gfinance ticket", "CMP", "Base date", "Proximal", "Distal",
             "Legout candles", "Legout % move", "Required fall %"]

SCAN_COLCFG = {
    "CMP": st.column_config.NumberColumn("CMP (₹)", format="%.2f"),
    "Proximal": st.column_config.NumberColumn("Proximal (₹)", format="%.2f"),
    "Distal": st.column_config.NumberColumn("Distal (₹)", format="%.2f"),
    "Required fall %": st.column_config.NumberColumn("Required fall (%)", format="%.2f"),
}


def sheets_tsv(df_show):
    lines = ["\t".join(view_cols)]
    for r_i, r in df_show.iterrows():
        rn = r_i + 2
        lines.append(f"{r['Gfinance ticket']}\t=GOOGLEFINANCE(A{rn}, \"price\")\t{r['Base date']}\t{r['Proximal']}\t{r['Distal']}\t{r['Legout candles']}\t{r['Legout % move']}\t=(B{rn}-D{rn})/B{rn}")
    return "\n".join(lines)


def render_scan_results(df_res, zone_label, within_pct, tag, csv_prefix, tsv_name):
    df_show = df_res.sort_values(by="Required fall %", ascending=True).reset_index(drop=True)
    m1, m2, m3 = st.columns(3)
    m1.markdown(f'<div class="metric-box"><div class="metric-val">{len(df_show)}</div><div class="metric-lbl">{zone_label} Untested Zones</div></div>', unsafe_allow_html=True)
    m2.markdown(f'<div class="metric-box"><div class="metric-val">{df_show.iloc[0]["Gfinance ticket"]}</div><div class="metric-lbl">Closest to Entry</div></div>', unsafe_allow_html=True)
    m3.markdown(f'<div class="metric-box"><div class="metric-val">{len(df_show[df_show["Required fall %"] <= within_pct])}</div><div class="metric-lbl">Within {within_pct:g}% of Entry</div></div>', unsafe_allow_html=True)

    st.markdown(f"### 📋 Untested {tag} Demand Zones")
    st.dataframe(df_show[view_cols], column_config=SCAN_COLCFG, use_container_width=True, height=450, hide_index=True)

    c_a, c_b = st.columns(2)
    with c_a:
        st.download_button(
            f"📥 Download {zone_label} DZ CSV",
            data=df_show[view_cols].to_csv(index=False).encode('utf-8'),
            file_name=f"{csv_prefix}_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
            mime="text/csv", use_container_width=True)
    with c_b:
        st.download_button(
            f"📋 Download Google Sheets TSV ({zone_label})",
            data=sheets_tsv(df_show), file_name=tsv_name,
            mime="text/tab-separated-values", use_container_width=True)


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
            now_dt = get_ist_now()
            from_dt = now_dt - timedelta(days=int(daily_years * 365 + 15))
            hits = run_zone_scan(
                lambda sid: fetch_dhan_daily_incremental(sid, dhan_access_token, from_dt, now_dt),
                False, daily_bo_pct, daily_move_pct, "Daily scan")
            st.session_state.daily_results = pd.DataFrame(hits)

    if not st.session_state.daily_results.empty:
        render_scan_results(st.session_state.daily_results, "Daily", 3.0, "Daily",
                            "Dhan_Daily_DZ", "Dhan_Daily_DZ_GoogleSheets.tsv")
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
            now_dt = get_ist_now()
            from_dt = now_dt - timedelta(days=m125_days)
            hits = run_zone_scan(
                lambda sid: fetch_dhan_125m_incremental(sid, dhan_access_token, from_dt, now_dt),
                True, m125_bo_pct, m125_move_pct, "125m scan")
            st.session_state.m125_results = pd.DataFrame(hits)

    if not st.session_state.m125_results.empty:
        render_scan_results(st.session_state.m125_results, "125m", 2.0, "125-Minute",
                            "Dhan_125m_DZ", "Dhan_125m_DZ_GoogleSheets.tsv")
    else:
        st.info("Select your Stock Universe in the sidebar and click **'⚡ Scan 125-Min Demand Zones'**.")

# =============================================================
# TAB 3: STRATEGY BACKTESTER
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
            ["1:1 Target", "1:2 Target", "1:2 or Exit at End of Day",
             "Zone-width RR (1:3 narrow, 1:2 wide)",
             "Zone-width RR (1:3 narrow, 1:2 wide) or Exit at End of Day"],
            index=2,
            help="Zone-width RR: zones narrower than the threshold use a 1:3 target, wider zones use 1:2. "
                 "Zone width = (Proximal - Distal) / Proximal.")
    with bt_col3:
        zone_thr = st.number_input("Zone width threshold % (Zone-width RR)", min_value=0.1, value=2.0, step=0.25)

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
            eligible = eligible_by_price(scan_universe, ltp_map, min_cmp)
            total = max(1, len(eligible))

            def bt_work(item):
                sym, sid = item
                try:
                    trades, called = backtest_symbol_chronological(
                        sym, sid, dhan_access_token, bt_tf, entry_start, entry_end,
                        risk_per_trade=risk_per_trade, exit_strategy_choice=exit_strategy,
                        min_price=min_cmp, base_ratio_max=base_body_pct / 100.0,
                        leg_ratio_min=leg_body_pct / 100.0, bo_pct=bt_bo, min_move_pct=bt_move,
                        gap_up_pct=gap_up_min_pct / 100.0, buffer_pct=test_buffer_pct / 100.0,
                        allow_pause=allow_pause_candle, zone_width_thr_pct=zone_thr)
                    return sym, called, trades, None
                except Exception as e:
                    return sym, False, [], f"{sym}: {e}"

            progress = st.progress(0.0)
            status = st.empty()
            bt_state = {"api": 0, "trades": [], "errs": []}
            t0 = time.time()
            LIMITER.retries = LIMITER.failures = 0

            def bt_progress(n, res):
                sym, called, trades, err = res
                bt_state["api"] += 1 if called else 0
                bt_state["trades"].extend(trades)
                if err:
                    bt_state["errs"].append(err)
                if n % 5 == 0 or n == total:
                    progress.progress(min(1.0, n / total))
                    status.text(f"Backtest: {n}/{total} stocks • {len(bt_state['trades'])} trades • {bt_state['api']} API downloads • {time.time() - t0:.0f}s")

            run_pool(eligible, bt_work, bt_progress)
            msg = (f"Backtest complete in {time.time() - t0:.0f}s: {len(bt_state['trades'])} trades "
                   f"({bt_state['api']} downloaded, {len(eligible) - bt_state['api']} from cache).")
            if LIMITER.retries or LIMITER.failures:
                msg += f" Rate-limit retries: {LIMITER.retries}, failed requests: {LIMITER.failures}."
            status.success(msg)
            if bt_state["errs"]:
                st.warning(f"{len(bt_state['errs'])} stocks errored, e.g. {bt_state['errs'][0]}")
            st.session_state.bt_results = pd.DataFrame(bt_state["trades"])

    if not st.session_state.bt_results.empty:
        df_bt = st.session_state.bt_results

        total_trades = len(df_bt)
        successful_trades = int(df_bt["Status"].str.contains("Successful").sum())
        unsuccessful_trades = int(df_bt["Status"].str.contains("Unsuccessful").sum())
        open_trades = total_trades - successful_trades - unsuccessful_trades
        total_pnl = df_bt["Net P&L (₹)"].sum()
        pnl_class = "win-text" if total_pnl >= 0 else "loss-text"

        s1, s2, s3, s4, s5 = st.columns(5)
        s1.markdown(f'<div class="metric-box"><div class="metric-val">{total_trades}</div><div class="metric-lbl">Total Trades</div></div>', unsafe_allow_html=True)
        s2.markdown(f'<div class="metric-box"><div class="metric-val win-text">{successful_trades}</div><div class="metric-lbl">Successful</div></div>', unsafe_allow_html=True)
        s3.markdown(f'<div class="metric-box"><div class="metric-val loss-text">{unsuccessful_trades}</div><div class="metric-lbl">Unsuccessful</div></div>', unsafe_allow_html=True)
        s4.markdown(f'<div class="metric-box"><div class="metric-val">{open_trades}</div><div class="metric-lbl">Still Open</div></div>', unsafe_allow_html=True)
        s5.markdown(f'<div class="metric-box"><div class="metric-val {pnl_class}">₹{total_pnl:,.2f}</div><div class="metric-lbl">Total Profit / Loss</div></div>', unsafe_allow_html=True)

        if "Fill Source" in df_bt.columns:
            n_fb = int(df_bt["Fill Source"].str.contains("no 5m data").sum())
            if n_fb:
                st.warning(
                    f"{n_fb} of {total_trades} trades had no 5-minute data, so entry/exit times and results come "
                    f"from the coarser {bt_tf} bars and are only approximate. This usually means the 5-minute "
                    f"download failed (rate limit or API error). Run the backtest again to retry; completed "
                    f"downloads are cached.")

        st.markdown("### 📜 Backtest Trade Ledger")
        bt_cfg = {
            "Entry (Proximal)": st.column_config.NumberColumn("Entry (₹)", format="%.2f"),
            "Distal": st.column_config.NumberColumn("Distal (₹)", format="%.2f"),
            "SL (Distal - 1%)": st.column_config.NumberColumn("SL (₹)", format="%.2f"),
            "Target": st.column_config.NumberColumn("Target (₹)", format="%.2f"),
            "Zone Width %": st.column_config.NumberColumn("Zone Width (%)", format="%.2f"),
            "Exit Price": st.column_config.NumberColumn("Exit (₹)", format="%.2f"),
            "Net P&L (₹)": st.column_config.NumberColumn("Net P&L (₹)", format="%.2f"),
        }
        if len(df_bt) <= MAX_STYLED_ROWS:
            shown = df_bt.style.map(
                lambda v: "color: #10b981; font-weight: bold;" if "Successful" in str(v) and "Unsuccessful" not in str(v)
                else ("color: #ef4444; font-weight: bold;" if "Unsuccessful" in str(v) else ""),
                subset=["Status"])
        else:
            shown = df_bt
            st.caption(f"Row colouring disabled for large ledgers (> {MAX_STYLED_ROWS} rows) to keep the page fast.")
        st.dataframe(shown, column_config=bt_cfg, use_container_width=True, height=460, hide_index=True)

        st.download_button(
            "📥 Download Backtest Ledger CSV",
            data=df_bt.to_csv(index=False).encode('utf-8'),
            file_name=f"Dhan_DZ_Backtest_{bt_tf.split()[0]}_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
            mime="text/csv", use_container_width=True)
    else:
        st.info("Configure your Stock Universe in the sidebar and your backtest settings above, then click **'🔬 Run Chronological Backtest'**.")
