

import base64
import gzip
import io
import json
import os
import pickle
import re
import shutil
import threading
import time
import warnings
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from urllib.parse import parse_qs, quote, urlparse

import numpy as np
import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components

warnings.filterwarnings("ignore")

st.set_page_config(
    page_title="DhanHQ NSE Demand & Supply Zone Scanner",
    page_icon="🎯",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown("""
<style>
.metric-box{background:#1e293b;border:1px solid #334155;border-radius:8px;padding:12px 16px;text-align:center}
.metric-val{font-size:1.45rem;font-weight:700;color:#38bdf8}
.metric-lbl{font-size:.78rem;color:#94a3b8;text-transform:uppercase;letter-spacing:.05em}
.win-text{color:#10b981!important}
.loss-text{color:#ef4444!important}
</style>
""", unsafe_allow_html=True)

IST = "Asia/Kolkata"
WORKERS = 6
MAX_STYLED_ROWS = 800

# ---
# DHANHQ API-KEY AUTHENTICATION (API Key & Secret Only)
# Streamlit Cloud: add DHAN_CLIENT_ID, DHAN_API_KEY, DHAN_API_SECRET in Settings -> Secrets.
# Local Windows PC: save once via sidebar (.dhan_credentials.json) or fill defaults below.
# ---
DEFAULT_DHAN_CLIENT_ID = ""
DEFAULT_DHAN_API_KEY = ""
DEFAULT_DHAN_API_SECRET = ""
CREDS_FILE = ".dhan_credentials.json"


def _read_st_secret(*names):
    try:
        sec = st.secrets
        for nm in names:
            if nm in sec and str(sec[nm]).strip():
                return str(sec[nm]).strip()
        if "dhan" in sec:
            sub = sec["dhan"]
            for nm in names:
                if nm in sub and str(sub[nm]).strip():
                    return str(sub[nm]).strip()
    except Exception:
        pass
    return ""


def _is_token_expired(expiry_str):
    if not expiry_str or not str(expiry_str).strip():
        return False
    try:
        ts = pd.to_datetime(str(expiry_str).strip())
        if ts.tzinfo is not None:
            ts = ts.tz_convert(IST).tz_localize(None)
        return ts <= (get_ist_now() + timedelta(minutes=5))
    except Exception:
        return False


def extract_token_id(raw_input):
    txt = str(raw_input or "").strip()
    if not txt:
        return ""
    if "tokenid=" in txt.lower() or txt.startswith(("http://", "https://")):
        for k, vals in parse_qs(urlparse(txt).query).items():
            if k.lower() == "tokenid" and vals and vals[0].strip():
                return vals[0].strip()
        for part in txt.replace("#", "?").split("?"):
            for kv in part.split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    if k.strip().lower() == "tokenid" and v.strip():
                        return v.strip()
    return txt


def load_api_key_state():
    disk = {}
    if os.path.exists(CREDS_FILE):
        try:
            with open(CREDS_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                disk = loaded
        except Exception:
            pass

    def _pick(dk, snames, env_nm, default_v):
        if str(disk.get(dk, "")).strip():
            return str(disk[dk]).strip(), "local file"
        s = _read_st_secret(*snames)
        if s:
            return s, "Streamlit Secrets"
        ev = os.environ.get(env_nm, "").strip()
        if ev:
            return ev, "environment"
        if str(default_v).strip():
            return str(default_v).strip(), "code defaults"
        return "", ""

    cid, s1 = _pick("client_id", ("DHAN_CLIENT_ID", "client_id"), "DHAN_CLIENT_ID", DEFAULT_DHAN_CLIENT_ID)
    akey, s2 = _pick("api_key", ("DHAN_API_KEY", "api_key", "app_id"), "DHAN_API_KEY", DEFAULT_DHAN_API_KEY)
    asec, s3 = _pick("api_secret", ("DHAN_API_SECRET", "api_secret", "app_secret"), "DHAN_API_SECRET", DEFAULT_DHAN_API_SECRET)
    tok = str(disk.get("session_token", "") or disk.get("access_token", "")).strip()
    exp = str(disk.get("token_expiry", "")).strip()
    if tok and _is_token_expired(exp):
        tok, exp = "", ""
    srcs = sorted({s for s in (s1, s2, s3) if s})
    return {
        "client_id": cid, "api_key": akey, "api_secret": asec,
        "session_token": tok, "token_expiry": exp,
        "source": ", ".join(srcs) if srcs else "none",
    }


def save_api_key_state(client_id="", api_key="", api_secret="", session_token="", token_expiry=""):
    payload = {
        "client_id": str(client_id).strip(),
        "api_key": str(api_key).strip(),
        "api_secret": str(api_secret).strip(),
        "session_token": str(session_token).strip(),
        "token_expiry": str(token_expiry).strip(),
        "updated_at": get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST"),
    }
    tmp = f"{CREDS_FILE}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, CREDS_FILE)


def clear_local_credentials():
    try:
        if os.path.exists(CREDS_FILE):
            os.remove(CREDS_FILE)
    except Exception:
        pass


def dhan_generate_consent_url(client_id, api_key, api_secret):
    cid, ak, asec = str(client_id).strip(), str(api_key).strip(), str(api_secret).strip()
    if not (cid and ak and asec):
        return None, None, "Please enter your Dhan Client ID, API Key, and API Secret."
    try:
        res = SESSION.post(
            f"https://auth.dhan.co/app/generate-consent?client_id={cid}",
            headers={"app_id": ak, "app_secret": asec},
            timeout=(5, 15),
        )
        data = res.json() if res.content else {}
        consent_id = data.get("consentAppId") or data.get("consentId")
        if res.status_code == 200 and consent_id:
            return f"https://auth.dhan.co/login/consentApp-login?consentAppId={consent_id}", consent_id, None
        return None, None, f"Dhan API Key auth error (HTTP {res.status_code}): {data or res.text[:200]}"
    except Exception as e:
        return None, None, f"Consent request failed: {e}"


def dhan_consume_consent(raw_token_or_url, api_key, api_secret):
    tid, ak, asec = extract_token_id(raw_token_or_url), str(api_key).strip(), str(api_secret).strip()
    if not (tid and ak and asec):
        return None, "Missing tokenId, API Key, or API Secret."
    url = f"https://auth.dhan.co/app/consumeApp-consent?tokenId={tid}"
    headers = {"app_id": ak, "app_secret": asec}
    last_err = None
    for method in (SESSION.post, SESSION.get):
        try:
            res = method(url, headers=headers, timeout=(5, 15))
            data = res.json() if res.content else {}
            tok = data.get("accessToken") or data.get("access_token")
            if res.status_code == 200 and tok:
                return {
                    "session_token": str(tok).strip(),
                    "client_id": str(data.get("dhanClientId") or "").strip(),
                    "expiry": str(data.get("expiryTime") or "").strip(),
                }, None
            last_err = f"HTTP {res.status_code}: {data or res.text[:200]}"
        except Exception as e:
            last_err = str(e)
    return None, f"API Key login exchange failed ({last_err})"


# ---
# NETWORK: shared session + global rate limiter
# ---
class _RateLimiter:
    def __init__(self, rps=4.0):
        self.interval = 1.0 / rps
        self.lock = threading.Lock()
        self.next_t = 0.0
        self.retries = self.failures = self.auth_errors = 0

    def set_rate(self, rps):
        self.interval = 1.0 / max(0.5, float(rps))

    def wait(self):
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next_t)
            self.next_t = t + self.interval
        if t > now:
            time.sleep(t - now)


@st.cache_resource
def get_net():
    s = requests.Session()
    ad = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16)
    s.mount("https://", ad)
    s.mount("http://", ad)
    return s, _RateLimiter()


SESSION, LIMITER = get_net()


def _post_json(url, headers, payload, timeout=(5, 15), retries=3):
    for attempt in range(retries):
        LIMITER.wait()
        try:
            res = SESSION.post(url, json=payload, headers=headers, timeout=timeout)
            if res.status_code == 200:
                return res.json()
            if res.status_code in (401, 403):
                LIMITER.auth_errors += 1
                LIMITER.failures += 1
                return None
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


# ---
# IST MARKET CLOCK & PERSISTENT INCREMENTAL CACHE
# ---
CACHE_ROOT = "dhan_market_cache"
DAILY_CACHE_DIR = os.path.join(CACHE_ROOT, "daily")
INTRA25_CACHE_DIR = os.path.join(CACHE_ROOT, "intraday_25m")
SYNC_FILE = os.path.join(CACHE_ROOT, "sync_meta.json")
_KIND_DIR = {"daily": DAILY_CACHE_DIR, "i25": INTRA25_CACHE_DIR}
for _d in _KIND_DIR.values():
    os.makedirs(_d, exist_ok=True)


@st.cache_resource
def get_sync_state():
    data = {}
    try:
        with open(SYNC_FILE, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data = loaded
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
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(SYNC["data"], f)
            os.replace(tmp, SYNC_FILE)
        except Exception:
            pass


def get_ist_now():
    return pd.Timestamp.now(tz=IST).to_pydatetime().replace(tzinfo=None)


def get_expected_latest_market_date():
    now_ist = get_ist_now()
    dt = now_ist.date()
    if now_ist.weekday() == 5:
        return dt - timedelta(days=1)
    if now_ist.weekday() == 6:
        return dt - timedelta(days=2)
    if now_ist.hour < 9 or (now_ist.hour == 9 and now_ist.minute < 15):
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
            df = df[~df.index.duplicated(keep="last")].sort_index()
            tmp = f"{filepath}.{threading.get_ident()}.tmp"
            df.to_pickle(tmp)
            os.replace(tmp, filepath)
        except Exception:
            pass


def get_cache_stats():
    cnt = lambda p: sum(1 for f in os.listdir(p) if f.endswith(".pkl")) if os.path.exists(p) else 0
    return cnt(DAILY_CACHE_DIR), cnt(INTRA25_CACHE_DIR)


def export_cache_bundle_bytes():
    bundle = {"daily": {}, "intraday_25m": {}}
    for key, folder in (("daily", DAILY_CACHE_DIR), ("intraday_25m", INTRA25_CACHE_DIR)):
        for fname in os.listdir(folder):
            if fname.endswith(".pkl"):
                df = _load_cached_df(os.path.join(folder, fname))
                if df is not None:
                    bundle[key][fname] = df
    return gzip.compress(pickle.dumps(bundle))


def import_cache_bundle_bytes(compressed_bytes):
    bundle = pickle.loads(gzip.decompress(compressed_bytes))
    restored = 0
    for key, folder in (("daily", DAILY_CACHE_DIR), ("intraday_25m", INTRA25_CACHE_DIR)):
        for fname, df in bundle.get(key, {}).items():
            if isinstance(df, pd.DataFrame) and not df.empty:
                existing = _load_cached_df(os.path.join(folder, fname))
                if existing is not None:
                    df = pd.concat([existing, df])
                _save_cached_df(df, os.path.join(folder, fname))
                restored += 1
    return restored


# ---
# DHAN 5x INTRADAY LEVERAGE LIST (1,218 stocks + 276 ETFs, zlib-packed)
# ---
_LEV_5X_STOCKS_Z = (
    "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"
)
_LEV_5X_ETFS_Z = (
    "eNpNlWt6qzoMRafCECA9uf8dMOBTPwg2pD3zH8iV9rZJvrZoFSTrads8lmzHzjyyf5hoywz07nm4CRjjvbelM35bDZ9Q8pv/6h0w"
    "Rdv0BaObyy+opGJ8Z46SHtZmAAzEz/fQm2kCNQkdQjENqNzkZQ0fA3DLR/dQzf7P100obpF2QtuSvCw+Z9c9sIr5ceIj23vP0CU9"
    "VanIyAWy1UIs3WjyCr1xtcGNksyYQmASY4oZjyNgVSKSINq9AtW3bFVOdrZxtN3kzrRtULdXRoI1k/6Nwxu/Ojuazcmiu+0skrPh"
    "8MWFZych74us8DyMv/U94X5JrbLNi/w5f0po9kRYIuLkTDe7iP/nMC6Axfky9GiF4v1NvwhanQ94fv3XQ6oHSK2GwqVHWwGpp+1a"
    "wVXS1Z5eL6lLHIn2pER+oDXlzRFl0Fx969OZPDGkIKkCoyZPkqkloLbALb0keeBuXLXO/pR3sgtkKKX7FRkb8NcaKtzxcp3mkUME"
    "RJwAWayswLofgOmlcSoGNw13GknENhZgtD+lvpVIh/5CmYuGrjSSTJRk7B/fpLM0RW01QAY42x8i+w0M/lYdncYftlut8WXVxlXS"
    "1hGZKFAcxiXHBf10o/w8brfOTTO92M7FeTf8qgRTF4vdtQNOf9WFPHV5V6hZMBWuQLnQ5vznIqoJYrJ/j+jSDhvvxjDjuxB2aB4b"
    "yiHVUMICznFdNpDWvdfvz2V/1aXQH4qhSo2S9KGDw4SI8SW+X7o3bv5oVvnhGq27IGeAYqiSlkU3Ff0B4SSY2cRFxLfl/gxWj1I8"
    "YVYniQLWRFprqFsVKDOxGuoRUvHJg0Eo22vhHIwXX7IdQ8J5r46SWiGG1I6wkNALEXqBhMRpEcAUiKxZy6hr9UXUC4O7lTvgCBfw"
    "3YLvbgoFX1ou6UM9cjm9lzDxgtxCAjozd3zetBJJFZyMUUi7hqdQd4SAJnqDXUmHvuG2CHl0tex6uKp/XIzq5QsFq/4oUGEi0uMm"
    "RlOI7a1eWRR9b19ErAbQzQFqlkq6cqW6BDoMul69138i13jeejy4kgA0kmOLpaN74H7VU0QunyY1GMV6GRNpg0PmA6H71AFYjZ+7"
    "JzerVrs2uRZebjLZC3KE6mwr1stOEVeoSPv0Ly2nICZKpIOu7CBdSqgWXIkdVmR8IImJ1PotWA9BJXZcZtyOxW2p46ehSk2lkjaB"
    "iAo0lDbUw07DATlimeUm0HlUzHoKZSmvY3mbX4ihSngjLQ3gFvhhR7dANJ1Ivzq5OpdypItzfo46nbSPnMsPlKWKKQb1FdC1umLH"
    "tSuRp1lJW1sJqGEq8MrTQ5hH83l1GJtFQ/8fcuvDaQ=="
)
LEVERAGE_5X_STOCKS = zlib.decompress(base64.b64decode(_LEV_5X_STOCKS_Z)).decode("utf-8").split()
LEVERAGE_5X_ETFS = zlib.decompress(base64.b64decode(_LEV_5X_ETFS_Z)).decode("utf-8").split()
LEVERAGE_FILE = "dhan_leverage_5x.json"
UNIVERSE_5X = "5x Leverage Stocks (Dhan Intraday)"


def parse_leverage_list(text):
    stocks, etfs = set(), set()
    for ln in text.splitlines():
        p = [x.strip() for x in ln.split("\t")]
        if len(p) >= 5 and p[0].isdigit() and p[3].replace(" ", "").lower() == "5x":
            (stocks if p[2].startswith("INE") else etfs).add(p[1].upper())
    return sorted(stocks), sorted(etfs)


def load_leverage_lists():
    try:
        with open(LEVERAGE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("stocks"):
            return d["stocks"], d.get("etfs", [])
    except Exception:
        pass
    return LEVERAGE_5X_STOCKS, LEVERAGE_5X_ETFS


# ---
# 1. NSE UNIVERSE & DHAN SCRIP MASTER
# ---
SCRIP_MASTER_CACHE = os.path.join(CACHE_ROOT, "scrip_master_nse_eq.json")
SCRIP_NAMES_CACHE = os.path.join(CACHE_ROOT, "scrip_names_nse_eq.json")
NSE_NAMES_CACHE = os.path.join(CACHE_ROOT, "nse_company_names.json")


@st.cache_data(ttl=86400, show_spinner="Loading Dhan scrip master...")
def _fetch_scrip_master():
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        res = requests.get("https://images.dhan.co/api-data/api-scrip-master.csv", headers=headers, timeout=(6, 20))
        res.raise_for_status()
        wanted = {"SEM_EXM_EXCH_ID", "SEM_SERIES", "SEM_TRADING_SYMBOL", "SEM_SMST_SECURITY_ID", "SM_SYMBOL_NAME"}
        df = pd.read_csv(io.StringIO(res.text), low_memory=False, usecols=lambda c: c in wanted)
        df = df[
            (df["SEM_EXM_EXCH_ID"].astype(str).str.strip() == "NSE")
            & (df["SEM_SERIES"].astype(str).str.strip() == "EQ")
        ].copy()
        df["SYM"] = df["SEM_TRADING_SYMBOL"].astype(str).str.strip().str.upper()
        sid_num = pd.to_numeric(df["SEM_SMST_SECURITY_ID"], errors="coerce")
        df = df[sid_num.notna()].copy()
        df["SID"] = sid_num.loc[df.index].astype("int64").astype(str)
        df = df[(df["SYM"] != "") & (df["SYM"] != "NAN")].drop_duplicates("SYM")
        mapping = dict(zip(df["SYM"], df["SID"]))
        try:
            os.makedirs(CACHE_ROOT, exist_ok=True)
            with open(SCRIP_MASTER_CACHE, "w", encoding="utf-8") as f:
                json.dump(mapping, f)
            if "SM_SYMBOL_NAME" in df.columns:
                nm_map = dict(zip(df["SYM"], df["SM_SYMBOL_NAME"].fillna("").astype(str).str.strip()))
                with open(SCRIP_NAMES_CACHE, "w", encoding="utf-8") as f:
                    json.dump(nm_map, f)
        except Exception:
            pass
        return mapping
    except Exception:
        if os.path.exists(SCRIP_MASTER_CACHE):
            with open(SCRIP_MASTER_CACHE, "r", encoding="utf-8") as f:
                return json.load(f)
        raise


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
            col = symbol_col if symbol_col in df.columns else df.columns[0]
            syms = [str(s).strip().upper() for s in df[col].dropna().unique()]
            if len(syms) >= 150:
                return syms
        except Exception:
            continue
    raise RuntimeError("NSE symbol list unavailable")


def get_mapped_universe(universe_choice, include_etfs=False):
    dhan_map = get_dhan_scrip_master()
    if universe_choice == UNIVERSE_5X:
        stocks, etfs = load_leverage_lists()
        syms = stocks + (etfs if include_etfs else [])
        return [(s, dhan_map[s]) for s in syms if s in dhan_map]
    try:
        nse_syms = _fetch_nse_symbol_list(universe_choice)
    except Exception:
        nse_syms = None
    if nse_syms:
        return [(s, dhan_map[s]) for s in nse_syms if s in dhan_map]
    if universe_choice.startswith("All Nifty") and dhan_map:
        return sorted(dhan_map.items())
    fallback = ["RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "BHARTIARTL", "INFY", "ITC", "SBIN", "BANKINDIA"]
    return [(s, dhan_map[s]) for s in fallback if s in dhan_map]


# ---
# 2. INCREMENTAL DHANHQ FETCHERS
# ---
def fetch_dhan_ltp_batch(security_ids, client_id, access_token):
    headers = {
        "Content-Type": "application/json", "Accept": "application/json",
        "access-token": access_token.strip(), "client-id": client_id.strip(),
    }
    ltp_dict, int_ids = {}, []
    for sid in security_ids:
        try:
            int_ids.append(int(float(sid)))
        except (ValueError, TypeError):
            pass
    for n, start in enumerate(range(0, len(int_ids), 500)):
        if n:
            time.sleep(1.1)
        j = _post_json("https://api.dhan.co/v2/marketfeed/ltp", headers, {"NSE_EQ": int_ids[start:start + 500]})
        if not j:
            continue
        for k, v in ((j.get("data") or {}).get("NSE_EQ", {})).items():
            if isinstance(v, dict) and "last_price" in v:
                ltp_dict[str(k)] = float(v["last_price"])
    return ltp_dict


def _df_from_payload(j):
    ts = j.get("timestamp")
    if not ts:
        return pd.DataFrame()
    df = pd.DataFrame({
        "Open": j["open"], "High": j["high"], "Low": j["low"], "Close": j["close"],
        "Volume": j.get("volume", [0] * len(ts)),
    })
    df.index = pd.to_datetime(ts, unit="s", utc=True).tz_convert(IST)
    return df.sort_index()


def _api_fetch_daily_range(security_id, access_token, from_dt, to_dt):
    headers = {"Content-Type": "application/json", "Accept": "application/json", "access-token": access_token.strip()}
    payload = {
        "securityId": str(security_id), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
        "expiryCode": 0, "oi": False,
        "fromDate": from_dt.strftime("%Y-%m-%d"), "toDate": to_dt.strftime("%Y-%m-%d"),
    }
    j = _post_json("https://api.dhan.co/v2/charts/historical", headers, payload)
    if j is None:
        return None
    try:
        return _df_from_payload(j)
    except Exception:
        return None


def _api_fetch_intraday_chunks(security_id, access_token, from_dt, to_dt, interval="25"):
    headers = {"Content-Type": "application/json", "Accept": "application/json", "access-token": access_token.strip()}
    chunks, curr_end = [], to_dt
    while curr_end > from_dt:
        curr_start = max(from_dt, curr_end - timedelta(days=85))
        payload = {
            "securityId": str(security_id), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
            "interval": str(interval), "oi": False,
            "fromDate": curr_start.strftime("%Y-%m-%d 09:00:00"),
            "toDate": curr_end.strftime("%Y-%m-%d 15:35:00"),
        }
        j = _post_json("https://api.dhan.co/v2/charts/intraday", headers, payload)
        if j is None:
            if chunks:
                break
            return None
        try:
            df_c = _df_from_payload(j)
        except Exception:
            if chunks:
                break
            return None
        if not df_c.empty:
            chunks.append(df_c)
        curr_end = curr_start - timedelta(days=1)
    if not chunks:
        return pd.DataFrame()
    df_raw = pd.concat(chunks).sort_index()
    df_raw = df_raw[~df_raw.index.duplicated(keep="last")]
    return df_raw.between_time("09:15", "15:29")


def _incremental_fetch(kind, sid, req_from_dt, req_to_dt, fetch_range, force_refresh=False):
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
        first_c, last_c = cached.index[0], cached.index[-1]
        tried = sync_get(back_key)
        if req_from_ts < (first_c - pd.Timedelta(days=4)) and (tried is None or req_from_dt.date().isoformat() < tried):
            df_older = fetch_range(req_from_dt, first_c.to_pydatetime().replace(tzinfo=None))
            api_called = True
            if df_older is not None:
                sync_set(back_key, req_from_dt.date().isoformat())
                if not df_older.empty:
                    pieces.append(df_older)
        if live or sync_get(fwd_key) != expected.isoformat():
            back = timedelta(days=1) if kind == "daily" else timedelta(hours=2)
            df_newer = fetch_range(last_c.to_pydatetime().replace(tzinfo=None) - back, req_to_dt)
            api_called = True
            if df_newer is not None:
                if not live:
                    sync_set(fwd_key, expected.isoformat())
                if not df_newer.empty:
                    pieces.append(df_newer)
        if len(pieces) > 1:
            merged = pd.concat(pieces)
            merged = merged[~merged.index.duplicated(keep="last")].sort_index()
            _save_cached_df(merged, cache_path)
            cached = merged
    return cached.loc[req_from_ts:req_to_ts], api_called


def fetch_dhan_daily_incremental(sid, token, req_from_dt, req_to_dt, force_refresh=False):
    return _incremental_fetch("daily", sid, req_from_dt, req_to_dt,
                              lambda a, b: _api_fetch_daily_range(sid, token, a, b), force_refresh)


def fetch_dhan_25m_incremental(sid, token, req_from_dt, req_to_dt, force_refresh=False):
    return _incremental_fetch("i25", sid, req_from_dt, req_to_dt,
                              lambda a, b: _api_fetch_intraday_chunks(sid, token, a, b, "25"), force_refresh)


def _build_session_bars(df_25, bar_mins):
    if df_25 is None or df_25.empty:
        return None
    ts = df_25.index
    mins = np.asarray(ts.hour * 60 + ts.minute) - (9 * 60 + 15)
    keep = (mins >= 0) & (mins < 375)
    df_25, mins = df_25[keep], mins[keep]
    if df_25.empty:
        return None
    edge = df_25.index.normalize() + pd.to_timedelta(9 * 60 + 15 + (mins // bar_mins) * bar_mins, unit="m")
    out = df_25.groupby(edge).agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna(subset=["Open", "Close"])
    out.index.name = None
    return out


def build_75m_bars(df_25):
    return _build_session_bars(df_25, 75)


def build_125m_bars(df_25):
    return _build_session_bars(df_25, 125)


def fetch_dhan_75m_incremental(sid, token, req_from_dt, req_to_dt, force_refresh=False):
    df_25, called = fetch_dhan_25m_incremental(sid, token, req_from_dt, req_to_dt, force_refresh)
    return (build_75m_bars(df_25) if (df_25 is not None and not df_25.empty) else None), called


def fetch_dhan_125m_incremental(sid, token, req_from_dt, req_to_dt, force_refresh=False):
    df_25, called = fetch_dhan_25m_incremental(sid, token, req_from_dt, req_to_dt, force_refresh)
    return (build_125m_bars(df_25) if (df_25 is not None and not df_25.empty) else None), called


def get_special_session_dates(df, check_start_time=True, min_start_cutoff_hm=(10, 0)):
    if df is None or df.empty:
        return set()
    idx = df.index
    special = set(idx[idx.weekday >= 5].date)
    if check_start_time:
        cut_mins = min_start_cutoff_hm[0] * 60 + min_start_cutoff_hm[1]
        today = get_ist_now().date()
        for ts in idx.to_series().groupby(idx.normalize()).first():
            if ts.date() != today and (ts.hour * 60 + ts.minute) > cut_mins:
                special.add(ts.date())
    return special


# ---
# 3. TIMEFRAME CONFIG, HTF BUILDERS & A+ / A ZONE ENGINE
# ---
ZONE_TYPES = ["Demand Zone (Long)", "Supply Zone (Short)"]
SCAN_TIMEFRAMES = [
    "75-Min (75m)", "125-Min (125m)", "Daily (1D)", "Weekly (1W)",
    "Monthly (1M)", "Quarterly (1Q)", "Half-Yearly (6M)", "Yearly (1Y)",
]


def _mk_rules(mb, bp, li, lo, sz, bo, mv, gp):
    return {"max_bases": mb, "base_pct": bp, "legin_pct": li, "legout_pct": lo,
             "size_pct": sz, "bo_pct": bo, "move_pct": mv, "gap_pct": gp, "min_lo": 1}


TF_CONFIG = {
    "75-Min (75m)":     {"kind": "75m", "is_intraday": True, "unit": "Days", "lookback_opts": [90, 180, 365], "within_pct": 2.0,
                         "ap": _mk_rules(2, 40.0, 65.0, 65.0, 50.0, 0.5, 3.0, 1.5), "a": _mk_rules(3, 55.0, 45.0, 50.0, 25.0, 0.25, 3.0, 1.0)},
    "125-Min (125m)":   {"kind": "125m", "is_intraday": True, "unit": "Days", "lookback_opts": [90, 180, 365], "within_pct": 2.0,
                         "ap": _mk_rules(2, 40.0, 65.0, 65.0, 50.0, 0.5, 3.5, 1.5), "a": _mk_rules(3, 55.0, 45.0, 50.0, 25.0, 0.25, 3.5, 1.0)},
    "Daily (1D)":       {"kind": "daily", "is_intraday": False, "unit": "Years", "lookback_opts": [3, 5, 1, 10], "within_pct": 3.0,
                         "ap": _mk_rules(2, 40.0, 65.0, 65.0, 50.0, 1.0, 7.0, 1.5), "a": _mk_rules(3, 55.0, 45.0, 50.0, 25.0, 0.25, 7.0, 1.0)},
    "Weekly (1W)":      {"kind": "weekly", "is_intraday": False, "unit": "Years", "lookback_opts": [5, 3, 10, 2], "within_pct": 5.0,
                         "ap": _mk_rules(2, 45.0, 55.0, 60.0, 40.0, 2.0, 10.0, 1.5), "a": _mk_rules(3, 55.0, 40.0, 48.0, 20.0, 0.5, 10.0, 1.0)},
    "Monthly (1M)":     {"kind": "monthly", "is_intraday": False, "unit": "Years", "lookback_opts": [10, 15, 5, 20], "within_pct": 7.0,
                         "ap": _mk_rules(2, 50.0, 50.0, 55.0, 35.0, 1.0, 8.0, 1.5), "a": _mk_rules(3, 60.0, 38.0, 45.0, 20.0, 0.25, 8.0, 1.0)},
    "Quarterly (1Q)":   {"kind": "quarterly", "is_intraday": False, "unit": "Years", "lookback_opts": [15, 20, 10, 25], "within_pct": 10.0,
                         "ap": _mk_rules(2, 50.0, 50.0, 55.0, 35.0, 1.0, 12.0, 1.5), "a": _mk_rules(3, 60.0, 38.0, 45.0, 20.0, 0.25, 12.0, 1.0)},
    "Half-Yearly (6M)": {"kind": "half_yearly", "is_intraday": False, "unit": "Years", "lookback_opts": [20, 25, 15, 10], "within_pct": 12.0,
                         "ap": _mk_rules(2, 50.0, 50.0, 55.0, 35.0, 1.0, 15.0, 1.5), "a": _mk_rules(3, 60.0, 38.0, 45.0, 20.0, 0.25, 15.0, 1.0)},
    "Yearly (1Y)":      {"kind": "yearly", "is_intraday": False, "unit": "Years", "lookback_opts": [25, 20, 15, 30], "within_pct": 15.0,
                         "ap": _mk_rules(2, 50.0, 50.0, 55.0, 35.0, 1.0, 20.0, 1.5), "a": _mk_rules(3, 60.0, 38.0, 45.0, 20.0, 0.25, 20.0, 1.0)},
}

DZ_AGE_OPTIONS = (
    ["All Ages", "1 Month Old"]
    + [f"{m} Months Old" for m in range(2, 12)]
    + ["1 Year Old (12 Months)", "More than 1 Year Old"]
)
DZ_AGE_MONTH_MAP = {opt: i for i, opt in enumerate(DZ_AGE_OPTIONS[1:13], 1)}
DZ_AGE_MODES = ["Up to selected age (≤ X mo)", "Exact age bucket ((X-1)–X mo)", "At least selected age (≥ X mo)"]
MAX_TOUCH_DAYS = 5


def format_zone_age(age_days):
    d = max(0, int(age_days))
    if d < 30:
        return f"{d}d"
    return f"{d / 30.4375:.1f} mo" if d <= 365 else f"{d / 365.25:.1f} yr"


def filter_df_by_zone_age(df, age_choice, age_mode="Up to selected age (≤ X mo)"):
    if df is None or df.empty or age_choice == "All Ages" or "_age_days" not in df.columns:
        return df
    days = pd.to_numeric(df["_age_days"], errors="coerce")
    if age_choice == "More than 1 Year Old":
        return df[days > 365].reset_index(drop=True)
    m = DZ_AGE_MONTH_MAP.get(age_choice)
    if m is None:
        return df
    hi = int(round(m * 365.0 / 12.0))
    lo = int(round((m - 1) * 365.0 / 12.0))
    if age_mode.startswith("Exact age bucket"):
        mask = ((days >= 0) & (days <= hi)) if m == 1 else ((days > lo) & (days <= hi))
    elif age_mode.startswith("At least"):
        mask = days >= hi
    else:
        mask = days <= hi
    return df[mask].reset_index(drop=True)


def _agg_htf(df_d, key_series, drop_last_if_eq=None):
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    grouped = df_d.groupby(key_series).agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna(subset=["Open", "Close"])
    if grouped.empty:
        return None, pd.DataFrame()
    last_dates = df_d.index.to_series().groupby(key_series).max()
    last_key = grouped.index[-1]
    grouped.index = pd.DatetimeIndex(last_dates.tolist())
    grouped.index.name = None
    if drop_last_if_eq is not None and last_key == drop_last_if_eq:
        grouped = grouped.iloc[:-1]
    if grouped.empty:
        return None, df_d
    return grouped, df_d[df_d.index > grouped.index[-1]]


def build_weekly_bars(df_d):
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    wk_start = df_d.index.normalize() - pd.to_timedelta(df_d.index.weekday, unit="D")
    now = get_ist_now()
    curr_mon = pd.Timestamp(now.date() - timedelta(days=now.weekday())).tz_localize(IST)
    running = (now.weekday() < 4) or (now.weekday() == 4 and (now.hour * 60 + now.minute) < 930)
    return _agg_htf(df_d, wk_start, curr_mon if running else None)


def build_monthly_bars(df_d):
    now = get_ist_now()
    return _agg_htf(df_d, df_d.index.year * 100 + df_d.index.month, now.year * 100 + now.month)


def build_quarterly_bars(df_d):
    now = get_ist_now()
    return _agg_htf(df_d, df_d.index.year * 10 + ((df_d.index.month - 1) // 3 + 1), now.year * 10 + ((now.month - 1) // 3 + 1))


def build_half_yearly_bars(df_d):
    now = get_ist_now()
    return _agg_htf(df_d, df_d.index.year * 10 + ((df_d.index.month - 1) // 6 + 1), now.year * 10 + ((now.month - 1) // 6 + 1))


def build_yearly_bars(df_d):
    return _agg_htf(df_d, df_d.index.year, get_ist_now().year)


HTF_BUILDERS = {
    "weekly": build_weekly_bars, "monthly": build_monthly_bars,
    "quarterly": build_quarterly_bars, "half_yearly": build_half_yearly_bars, "yearly": build_yearly_bars,
}


def _fmt_period(ts, tf_kind):
    if tf_kind in ("75m", "125m"):
        return ts.strftime("%Y-%m-%d %H:%M")
    if tf_kind in ("daily", "weekly"):
        return ts.strftime("%Y-%m-%d")
    if tf_kind == "monthly":
        return ts.strftime("%Y-%b")
    if tf_kind == "quarterly":
        return f"{ts.year}-Q{(ts.month - 1) // 3 + 1}"
    if tf_kind == "half_yearly":
        return f"{ts.year}-H{(ts.month - 1) // 6 + 1}"
    return f"{ts.year}"


def _extract_patterns_for_grade(o, h, l, c, rng, ratio, prev_close, idx,
                                tf_kind, side, min_price, rules,
                                allow_pause=True, excluded_dates=None):
    n = len(c)
    if n < 4:
        return {}
    short = (side == "short")
    max_b = max(1, min(5, int(rules["max_bases"])))
    base_max = float(rules["base_pct"]) / 100.0
    legin_min = float(rules["legin_pct"]) / 100.0
    legout_min = float(rules["legout_pct"]) / 100.0
    size_min = float(rules["size_pct"]) / 100.0
    bo_pct = float(rules["bo_pct"]) / 100.0
    min_move = float(rules["move_pct"])
    gap_pct = float(rules["gap_pct"]) / 100.0
    min_lo = max(1, int(rules.get("min_lo", 1)))

    with np.errstate(invalid="ignore", divide="ignore"):
        is_leg_in = ratio > legin_min
        is_base = ratio < base_max
        is_dir = (c < o) if short else (c > o)
        std_lo = is_dir & (ratio > legout_min)
        if gap_pct > 0:
            gap_lo = is_dir & ~np.isnan(prev_close) & ((o <= prev_close * (1.0 - gap_pct)) if short else (o >= prev_close * (1.0 + gap_pct)))
        else:
            gap_lo = np.zeros(n, dtype=bool)
    is_lo = std_lo | gap_lo
    bar_dates = idx.date if excluded_dates else None
    found = {}

    for i in range(2, n):
        if not is_lo[i]:
            continue
        matched_bc = 0
        for bc in range(1, max_b + 1):
            li = i - bc - 1
            if li < 0:
                break
            if is_leg_in[li] and all(is_base[i - k] for k in range(1, bc + 1)):
                matched_bc = bc
                break
        if matched_bc == 0:
            continue

        li, bs, be = i - matched_bc - 1, i - matched_bc, i - 1
        if excluded_dates and any(bar_dates[k] in excluded_dates for k in range(li, i + 1)):
            continue

        base_close = c[be]
        is_gap_first = bool(gap_lo[i])
        legin_rng = rng[li]
        eff_lo_rng = (max(h[i], base_close) - min(l[i], base_close)) if is_gap_first else rng[i]
        if np.isnan(legin_rng) or np.isnan(eff_lo_rng) or legin_rng < size_min * eff_lo_rng:
            continue

        if short:
            base_edge = float(np.min(l[bs:i]))
            if c[i] > base_edge * (1.0 - bo_pct):
                continue
            proximal = float(np.min(np.minimum(o[bs:i], c[bs:i])))
            distal = float(np.max(h[bs:i]))
            if proximal <= min_price or distal <= min_price or distal <= proximal:
                continue
        else:
            base_edge = float(np.max(h[bs:i]))
            if c[i] < base_edge * (1.0 + bo_pct):
                continue
            proximal = float(np.max(np.maximum(o[bs:i], c[bs:i])))
            distal = float(np.min(l[bs:i]))
            if proximal <= min_price or distal <= min_price or proximal <= distal:
                continue

        curr, total_lo, pause_used, gap_used = i, 1, False, is_gap_first
        while curr + 1 < n:
            if is_lo[curr + 1]:
                gap_used = gap_used or bool(gap_lo[curr + 1])
                curr += 1
                total_lo += 1
            elif allow_pause and not pause_used and is_base[curr + 1] and (curr + 2 < n) and is_lo[curr + 2]:
                gap_used = gap_used or bool(gap_lo[curr + 2])
                curr += 2
                total_lo += 1
                pause_used = True
            else:
                break

        if total_lo < min_lo:
            continue
        pct_move = (((base_close - c[curr]) if short else (c[curr] - base_close)) / base_close) * 100.0
        if pct_move < min_move:
            continue

        tags = (["incl. pause"] if pause_used else []) + (["gap-down" if short else "gap-up"] if gap_used else [])
        lo_lbl = f"{total_lo} ({', '.join(tags)})" if tags else str(total_lo)
        base_lbl = _fmt_period(idx[be], tf_kind) if matched_bc == 1 else f"{_fmt_period(idx[bs], tf_kind)} to {_fmt_period(idx[be], tf_kind)}"
        bo_act = ((base_edge - c[i]) / base_edge if short else (c[i] - base_edge) / base_edge) * 100.0

        found[i] = {
            "first_legout_idx": i, "base_count": matched_bc, "base_end_ts": idx[be],
            "first_legout_ts": idx[i], "base_date": base_lbl,
            "proximal": proximal, "distal": distal, "legout_candles": lo_lbl,
            "pct_move": round(pct_move, 2),
            "max_base_body": float(np.nanmax(ratio[bs:i])) * 100.0,
            "legin_body": float(ratio[li]) * 100.0, "legout_body": float(ratio[i]) * 100.0,
            "size_ratio": (legin_rng / eff_lo_rng) * 100.0 if eff_lo_rng > 0 else 100.0,
            "bo_actual": bo_act, "is_gap_first": is_gap_first,
        }
    return found


def _grade_a_reason(p, ap):
    r = []
    if p["base_count"] > int(ap["max_bases"]):
        r.append(f"{p['base_count']} bases")
    if p["max_base_body"] >= float(ap["base_pct"]):
        r.append("wider base body")
    if p["legin_body"] <= float(ap["legin_pct"]):
        r.append("relaxed leg-in")
    if (not p["is_gap_first"]) and p["legout_body"] <= float(ap["legout_pct"]):
        r.append("relaxed leg-out")
    if p["size_ratio"] < float(ap["size_pct"]):
        r.append("smaller leg-in")
    if p["bo_actual"] < float(ap["bo_pct"]):
        r.append("tighter BO")
    return ", ".join(r[:2]) if r else "relaxed sharp-move"


def detect_live_zones(df_primary, symbol, cmp, tf_kind, side, min_price, ap_rules, a_rules,
                      include_grade_a=True, buffer_pct=0.0025, allow_pause=True, strict_wick_break=True):
    if df_primary is None or df_primary.empty or pd.isna(cmp) or cmp <= min_price:
        return [], []

    is_short = (side == "short")
    is_intra = tf_kind in ("75m", "125m")
    is_htf = tf_kind in HTF_BUILDERS
    df_d_ref = df_primary if is_htf else None
    df_tf, df_run = HTF_BUILDERS[tf_kind](df_primary) if is_htf else (df_primary, pd.DataFrame())
    if df_tf is None or len(df_tf) < 4:
        return [], []

    special = get_special_session_dates(df_tf, check_start_time=is_intra) if not is_htf else set()
    o = df_tf["Open"].to_numpy(dtype=float)
    h = df_tf["High"].to_numpy(dtype=float)
    l = df_tf["Low"].to_numpy(dtype=float)
    c = df_tf["Close"].to_numpy(dtype=float)
    n, idx = len(df_tf), df_tf.index

    rng = np.where((h - l) == 0, np.nan, h - l)
    with np.errstate(invalid="ignore", divide="ignore"):
        ratio = np.abs(c - o) / rng
    prev_c = np.empty(n)
    prev_c[0], prev_c[1:] = np.nan, c[:-1]

    ap_map = _extract_patterns_for_grade(o, h, l, c, rng, ratio, prev_c, idx, tf_kind, side, min_price, ap_rules, allow_pause, special)
    cands = [dict(p, grade="A+", grade_note="Strict A+") for p in ap_map.values()]
    if include_grade_a:
        a_map = _extract_patterns_for_grade(o, h, l, c, rng, ratio, prev_c, idx, tf_kind, side, min_price, a_rules, allow_pause, special)
        for k, p in a_map.items():
            if k not in ap_map:
                cands.append(dict(p, grade="A", grade_note=_grade_a_reason(p, ap_rules)))
    if not cands:
        return [], []

    # Mirror space: sign = +1 for Long (DZ), -1 for Short (SZ) so breach/touch checks share one clean path
    sgn = -1.0 if is_short else 1.0
    m_lo = (-h if is_short else l)
    m_cl = (-c if is_short else c)
    run_lo = (-df_run["High"].to_numpy(dtype=float) if is_short else df_run["Low"].to_numpy(dtype=float)) if not df_run.empty else np.array([], dtype=float)
    run_cl = (-df_run["Close"].to_numpy(dtype=float) if is_short else df_run["Close"].to_numpy(dtype=float)) if not df_run.empty else np.array([], dtype=float)
    d_idx = df_d_ref.index if (df_d_ref is not None and not df_d_ref.empty) else None
    d_mlo = (-df_d_ref["High"].to_numpy(dtype=float) if is_short else df_d_ref["Low"].to_numpy(dtype=float)) if d_idx is not None else None

    today = get_ist_now().date()
    today_str = today.strftime("%Y-%m-%d")
    ts_fmt = "%Y-%m-%d %H:%M" if is_intra else "%Y-%m-%d"
    req_col = "Required rise %" if is_short else "Required fall %"

    # Unique sorted trading dates in the stock's price series for exact trading-day counts
    ref_dates = np.unique((df_d_ref.index if d_idx is not None else idx).date)
    if is_market_live_now() and (ref_dates.size == 0 or today > ref_dates[-1]):
        ref_dates = np.append(ref_dates, today)

    untested, touched_5d = [], []

    for p in cands:
        i, prox, dist = p["first_legout_idx"], p["proximal"], p["distal"]
        zh = abs(prox - dist)
        if zh <= 0:
            continue
        trip_r = prox * (1.0 - buffer_pct) if is_short else prox * (1.0 + buffer_pct)
        m_dist, m_trip, m_cmp = sgn * dist, sgn * trip_r, sgn * cmp
        post_lo = m_lo[i + 1:] if i + 1 < n else np.array([], dtype=float)
        post_cl = m_cl[i + 1:] if i + 1 < n else np.array([], dtype=float)

        chk_arr, run_chk = (post_lo, run_lo) if strict_wick_break else (post_cl, run_cl)
        if (chk_arr.size > 0 and (chk_arr < m_dist).any()) or (run_chk.size > 0 and (run_chk < m_dist).any()) or (m_cmp < m_dist):
            continue

        hit_post = post_lo.size > 0 and (post_lo <= m_trip).any()
        hit_run = run_lo.size > 0 and (run_lo <= m_trip).any()
        hit_cmp = m_cmp <= m_trip
        dist_pct = ((prox - cmp) / cmp * 100.0) if is_short else ((cmp - prox) / cmp * 100.0)
        age_days = max(0, (today - p["base_end_ts"].date()).days)

        if not (hit_post or hit_run or hit_cmp):
            untested.append({
                "Gfinance ticket": f"NSE:{symbol}", "Quality": p["grade"], "Quality Notes": p["grade_note"],
                "CMP": round(cmp, 2), "Base date": p["base_date"],
                "Zone Age": format_zone_age(age_days), "_age_days": age_days,
                "Proximal": round(prox, 2), "Distal": round(dist, 2),
                "Legout candles": p["legout_candles"], "Legout % move": f"{p['pct_move']}%",
                req_col: round(dist_pct, 2),
            })
        else:
            first_ts, last_ts, test_cnt, m_deepest = None, None, 0, m_cmp
            touch_dates = set()
            if is_htf and d_idx is not None:
                s_d = int(d_idx.searchsorted(p["first_legout_ts"], side="right"))
                if s_d < len(d_idx):
                    t_mask = d_mlo[s_d:] <= m_trip
                    if t_mask.any():
                        hits = np.flatnonzero(t_mask)
                        hit_idx = d_idx[s_d + hits]
                        touch_dates = set(hit_idx.date)
                        test_cnt = len(touch_dates)
                        first_ts, last_ts = hit_idx[0], hit_idx[-1]
                        m_deepest = min(float(np.min(d_mlo[s_d + hits])), m_cmp)
            elif i + 1 < n:
                t_mask = post_lo <= m_trip
                if t_mask.any():
                    hits = np.flatnonzero(t_mask)
                    hit_idx = idx[i + 1 + hits]
                    touch_dates = set(hit_idx.date)
                    test_cnt = len(touch_dates)
                    first_ts, last_ts = hit_idx[0], hit_idx[-1]
                    m_deepest = min(float(np.min(post_lo[hits])), m_cmp)

            if hit_cmp:
                touch_dates.add(today)
                test_cnt = max(1, len(touch_dates))
                last_str = get_ist_now().strftime(ts_fmt) if is_intra else today_str
                cal_days_ago = 0
                td_days_ago = 0
                first_date = first_ts.date() if first_ts is not None else today
            elif last_ts is not None:
                last_str = last_ts.strftime(ts_fmt)
                cal_days_ago = max(0, (today - last_ts.date()).days)
                td_days_ago = int(np.sum(ref_dates > last_ts.date()))
                first_date = first_ts.date()
            else:
                last_str, cal_days_ago, td_days_ago, test_cnt = today_str, 0, 0, 1
                first_date = today

            # Keep ONLY zones that touched proximal up to 5 days ago (5 trading days or 5 calendar days)
            if td_days_ago > MAX_TOUCH_DAYS and cal_days_ago > MAX_TOUCH_DAYS:
                continue

            first_td_ago = int(np.sum(ref_dates > first_date))
            is_fresh_touch = (first_td_ago <= MAX_TOUCH_DAYS)
            touch_type = "Fresh Touch (1st)" if is_fresh_touch else f"Re-test ({test_cnt}d)"
            ago_lbl = "Today" if td_days_ago == 0 else (f"1d ({cal_days_ago} cal)" if td_days_ago == 1 and cal_days_ago != 1 else f"{td_days_ago} trading d")

            deepest = sgn * m_deepest
            pen_pct = max(0.0, min(100.0, ((deepest - prox) if is_short else (prox - deepest)) / zh * 100.0))
            state_lbl = "Inside Zone" if hit_cmp else ("Rejected (Below Prox)" if is_short else "Bounced (Above Prox)")
            touched_5d.append({
                "Gfinance ticket": f"NSE:{symbol}", "Quality": p["grade"], "Quality Notes": p["grade_note"],
                "CMP": round(cmp, 2), "Zone State": state_lbl, "Touch Type": touch_type,
                "_is_fresh_touch": is_fresh_touch,
                "Last Touched": last_str, "Touched Ago": ago_lbl,
                "_td_since_touch": td_days_ago, "_cal_since_touch": cal_days_ago,
                "Max Depth %": round(pen_pct, 1),
                "Base date": p["base_date"], "Zone Age": format_zone_age(age_days), "_age_days": age_days,
                "Proximal": round(prox, 2), "Distal": round(dist, 2),
                "Legout candles": p["legout_candles"], "Legout % move": f"{p['pct_move']}%",
                "Dist from Prox %": round(dist_pct, 2),
            })

    untested.sort(key=lambda x: x[req_col])
    touched_5d.sort(key=lambda x: (x["_td_since_touch"], 0 if x["_is_fresh_touch"] else 1, abs(x["Dist from Prox %"])))
    return untested, touched_5d


# ---
# 4. PARALLEL RUNNER
# ---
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
        ex.shutdown(wait=False, cancel_futures=True)
        sync_save()
    return out


def eligible_by_price(scan_universe, ltp_map, min_price):
    return [(sym, sid) for sym, sid in scan_universe if (sid not in ltp_map) or (ltp_map[sid] > min_price)]


# ---
# 5. SIDEBAR
# ---
st.sidebar.title("🔑 DhanHQ API Key Login")

if "_creds_loaded" not in st.session_state:
    _init = load_api_key_state()
    st.session_state["dhan_client_id_inp"] = _init["client_id"]
    st.session_state["dhan_api_key_inp"] = _init["api_key"]
    st.session_state["dhan_api_secret_inp"] = _init["api_secret"]
    st.session_state["dhan_session_token"] = _init["session_token"]
    st.session_state["dhan_token_expiry"] = _init["token_expiry"]
    st.session_state["dhan_creds_source"] = _init["source"]
    st.session_state["_creds_loaded"] = True

_pending_cid = st.session_state.pop("_pending_client_id", None)
if _pending_cid:
    st.session_state["dhan_client_id_inp"] = _pending_cid

try:
    _qp_tid = st.query_params.get("tokenId")
    if isinstance(_qp_tid, list):
        _qp_tid = _qp_tid[0] if _qp_tid else None
except Exception:
    _qp_tid = None

if _qp_tid and st.session_state.get("_last_consumed_tid") != _qp_tid:
    _ak_cb = st.session_state.get("dhan_api_key_inp", "")
    _as_cb = st.session_state.get("dhan_api_secret_inp", "")
    if _ak_cb and _as_cb:
        _exch, _exch_err = dhan_consume_consent(_qp_tid, _ak_cb, _as_cb)
        st.session_state["_last_consumed_tid"] = _qp_tid
        if _exch:
            st.session_state["dhan_session_token"] = _exch["session_token"]
            if _exch.get("client_id"):
                st.session_state["dhan_client_id_inp"] = _exch["client_id"]
            st.session_state["dhan_token_expiry"] = _exch.get("expiry", "")
            st.session_state.pop("_dhan_login_url", None)
            try:
                save_api_key_state(st.session_state["dhan_client_id_inp"], _ak_cb, _as_cb,
                                   st.session_state["dhan_session_token"], st.session_state["dhan_token_expiry"])
            except Exception:
                pass
            try:
                del st.query_params["tokenId"]
            except Exception:
                pass
            st.sidebar.success("Logged in via Dhan API Key!")
        else:
            st.sidebar.error(_exch_err)

if st.session_state.get("dhan_session_token") and _is_token_expired(st.session_state.get("dhan_token_expiry", "")):
    st.session_state["dhan_session_token"] = ""
    st.session_state["dhan_token_expiry"] = ""

dhan_client_id = st.sidebar.text_input("Dhan Client ID", type="password", key="dhan_client_id_inp")
dhan_api_key = st.sidebar.text_input("Dhan API Key (app_id)", type="password", key="dhan_api_key_inp")
dhan_api_secret = st.sidebar.text_input("Dhan API Secret (app_secret)", type="password", key="dhan_api_secret_inp")
dhan_access_token = st.session_state.get("dhan_session_token", "")

_src_lbl = st.session_state.get("dhan_creds_source", "none")
_exp_lbl = st.session_state.get("dhan_token_expiry", "")
if dhan_client_id and dhan_access_token:
    _st_msg = f"🟢 **Connected via API Key** (keys: `{_src_lbl}`)" + (f"  \nSession expires: `{_exp_lbl}`" if _exp_lbl else "")
    st.sidebar.success(_st_msg)
elif dhan_client_id and dhan_api_key and dhan_api_secret:
    st.sidebar.info(f"🔑 API Key loaded (`{_src_lbl}`). Click **Login with Dhan API Key** below.")
else:
    st.sidebar.warning("Enter your **Client ID**, **API Key**, and **API Secret** (or add to Streamlit Secrets).")

_login_lbl = "🔄 Re-Login with Dhan API Key" if dhan_access_token else "🔑 Login with Dhan API Key"
if st.sidebar.button(_login_lbl, type=("secondary" if dhan_access_token else "primary"), use_container_width=True):
    _lurl, _, _cerr = dhan_generate_consent_url(dhan_client_id, dhan_api_key, dhan_api_secret)
    if _lurl:
        try:
            save_api_key_state(dhan_client_id, dhan_api_key, dhan_api_secret, dhan_access_token, _exp_lbl)
            st.session_state["dhan_creds_source"] = "local file"
        except Exception:
            pass
        st.session_state["_dhan_login_url"] = _lurl
    else:
        st.sidebar.error(_cerr)

if st.session_state.get("_dhan_login_url"):
    st.sidebar.link_button("➡️ Open Dhan 2FA Login", st.session_state["_dhan_login_url"], use_container_width=True)
    st.sidebar.caption("If your Redirect URL is this app, login finishes automatically. Otherwise paste the redirected URL or `tokenId`:")
    _manual_tid = st.sidebar.text_input("Redirect URL or tokenId", key="dhan_manual_tid")
    if st.sidebar.button("⚡ Complete API Key Login", type="primary", use_container_width=True):
        _ex, _ex_err = dhan_consume_consent(_manual_tid, dhan_api_key, dhan_api_secret)
        if _ex:
            _res_cid = _ex.get("client_id") or dhan_client_id
            st.session_state["dhan_session_token"] = _ex["session_token"]
            if _res_cid and _res_cid != dhan_client_id:
                st.session_state["_pending_client_id"] = _res_cid
            st.session_state["dhan_token_expiry"] = _ex.get("expiry", "")
            st.session_state.pop("_dhan_login_url", None)
            try:
                save_api_key_state(_res_cid, dhan_api_key, dhan_api_secret, _ex["session_token"], _ex.get("expiry", ""))
            except Exception:
                pass
            st.sidebar.success("Connected via Dhan API Key!")
            st.rerun()
        else:
            st.sidebar.error(_ex_err)

_cb1, _cb2 = st.sidebar.columns(2)
with _cb1:
    if st.button("💾 Save Keys", use_container_width=True):
        try:
            save_api_key_state(dhan_client_id, dhan_api_key, dhan_api_secret, dhan_access_token, _exp_lbl)
            st.session_state["dhan_creds_source"] = "local file"
            st.sidebar.success("Saved locally!")
        except Exception as e:
            st.sidebar.error(f"Could not save: {e}")
with _cb2:
    if st.button("🚪 Logout", use_container_width=True, disabled=not bool(dhan_access_token)):
        st.session_state["dhan_session_token"] = ""
        st.session_state["dhan_token_expiry"] = ""
        st.session_state.pop("_dhan_login_url", None)
        try:
            save_api_key_state(dhan_client_id, dhan_api_key, dhan_api_secret, "", "")
        except Exception:
            pass
        st.rerun()

if os.path.exists(CREDS_FILE) and st.sidebar.button("🧹 Forget Locally Saved Keys", use_container_width=True):
    clear_local_credentials()
    st.session_state["dhan_session_token"] = ""
    st.session_state["dhan_token_expiry"] = ""
    st.session_state["dhan_creds_source"] = "cleared"
    st.rerun()

api_rps = st.sidebar.slider("API speed (requests/sec)", 1, 5, 4)
LIMITER.set_rate(api_rps)

st.sidebar.markdown("---")
st.sidebar.title("💾 Incremental Data Cache")
d_cnt, i25_cnt = get_cache_stats()
st.sidebar.caption(f"Cached: **{d_cnt}** Daily | **{i25_cnt}** 25m files.\nLatest expected trading day: `{get_expected_latest_market_date()}`.")

if d_cnt > 0 or i25_cnt > 0:
    if st.sidebar.button("📦 Prepare Cache Backup", use_container_width=True):
        with st.spinner("Compressing cache..."):
            st.session_state["cache_bundle"] = export_cache_bundle_bytes()
    if st.session_state.get("cache_bundle"):
        st.sidebar.download_button(
            "⬇️ Download Cache Backup (.gz)", data=st.session_state["cache_bundle"],
            file_name=f"dhan_dz_cache_{get_expected_latest_market_date()}.pkl.gz",
            mime="application/gzip", use_container_width=True,
        )

uploaded_cache = st.sidebar.file_uploader("Restore Cache Backup (.gz)", type=["gz"], label_visibility="collapsed")
if uploaded_cache is not None and st.sidebar.button("⚡ Load Uploaded Cache", use_container_width=True):
    try:
        cnt = import_cache_bundle_bytes(uploaded_cache.getvalue())
        st.sidebar.success(f"Restored {cnt} cached stock files!")
        st.rerun()
    except Exception as e:
        st.sidebar.error(f"Invalid cache archive: {e}")

if st.sidebar.button("🗑️ Clear Local Data Cache", use_container_width=True):
    shutil.rmtree(CACHE_ROOT, ignore_errors=True)
    for _d in _KIND_DIR.values():
        os.makedirs(_d, exist_ok=True)
    SYNC["data"].clear()
    st.session_state.pop("cache_bundle", None)
    st.rerun()

st.sidebar.markdown("---")
st.sidebar.title("🌐 Stock Universe & Price Filter")
UNIVERSE_OPTIONS = ["Nifty 200", "Nifty 500", "All Nifty Stocks (Incl. Outside Nifty 500, CMP > ₹100)", UNIVERSE_5X]
selected_universe = st.sidebar.selectbox("Select Stock Universe", UNIVERSE_OPTIONS, index=1)
min_cmp = st.sidebar.number_input("Minimum Stock Price (CMP > ₹)", value=100.0 if selected_universe.startswith("All Nifty") else 60.0,
                                  step=5.0, key=f"min_cmp_{selected_universe}")

include_etfs = False
if selected_universe == UNIVERSE_5X:
    include_etfs = st.sidebar.checkbox("Include ETFs / funds with 5x", value=False)
    lev_up = st.sidebar.file_uploader("Update 5x list (.txt/.tsv)", type=["txt", "tsv"], key="lev_up")
    if lev_up is not None and st.sidebar.button("Save uploaded 5x list", use_container_width=True):
        new_st, new_etf = parse_leverage_list(lev_up.read().decode("utf-8", errors="ignore"))
        if len(new_st) >= 50:
            with open(LEVERAGE_FILE, "w", encoding="utf-8") as f:
                json.dump({"stocks": new_st, "etfs": new_etf}, f)
            st.sidebar.success(f"Saved {len(new_st)} stocks + {len(new_etf)} ETFs.")
            st.rerun()
        else:
            st.sidebar.error("Could not find 5x rows in that file.")

mapped_stocks = get_mapped_universe(selected_universe, include_etfs)
total_available = len(mapped_stocks)
st.sidebar.caption(f"Loaded **{total_available}** mapped NSE_EQ stocks in `{selected_universe}`.")
if total_available <= 1:
    max_stocks = total_available
else:
    _smin = min(50, total_available - 1) if total_available <= 50 else 50
    max_stocks = st.sidebar.slider("Max Stocks to Process", _smin, total_available, total_available,
                                   50 if (total_available - _smin) >= 50 else 1)

st.sidebar.markdown("---")
_DHAN_SLUG_OVERRIDES = {
    "TCS": "tcs-tata-consultancy-services-ltd",
    "LT": "lt-larsen-toubro-ltd",
    "DMART": "dmart-avenue-supermarts-ltd",
    "MARUTI": "maruti-suzuki-ltd",
    "SUNPHARMA": "sun-pharmaceutical-ltd",
    "TITAN": "titan-ltd",
    "SBIN": "state-bank-of-india-ltd",
    "M&M": "mahindra-mahindra-ltd",
    "KOTAKBANK": "kotak-mahindra-bank-ltd",
    "HINDUNILVR": "hindustan-unilever-ltd",
    "LTIM": "ltimindtree-ltd",
    "SMLMAH": "sml-isuzu-ltd",
    "SAREGAMA": "saregama-india-ltd",
}


@st.cache_data(ttl=86400, show_spinner=False)
def _fetch_nse_company_names():
    """Maps NSE SYMBOL -> official company name from NSE EQUITY_L.csv (with local & Dhan scrip-master fallback)."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    names = {}
    if os.path.exists(SCRIP_NAMES_CACHE):
        try:
            with open(SCRIP_NAMES_CACHE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                names.update(loaded)
        except Exception:
            pass
    try:
        res = requests.get("https://archives.nseindia.com/content/equities/EQUITY_L.csv", headers=headers, timeout=(5, 15))
        res.raise_for_status()
        df = pd.read_csv(io.StringIO(res.text))
        df.columns = [c.strip() for c in df.columns]
        if "SYMBOL" in df.columns and "NAME OF COMPANY" in df.columns:
            nse_map = dict(zip(
                df["SYMBOL"].astype(str).str.strip().str.upper(),
                df["NAME OF COMPANY"].astype(str).str.strip(),
            ))
            names.update(nse_map)
            try:
                os.makedirs(CACHE_ROOT, exist_ok=True)
                with open(NSE_NAMES_CACHE, "w", encoding="utf-8") as f:
                    json.dump(nse_map, f)
            except Exception:
                pass
            return names
    except Exception:
        if os.path.exists(NSE_NAMES_CACHE):
            try:
                with open(NSE_NAMES_CACHE, "r", encoding="utf-8") as f:
                    names.update(json.load(f))
            except Exception:
                pass
    return names


def build_dhan_chart_url(sym, name_map):
    s = str(sym).strip().upper()
    if s in _DHAN_SLUG_OVERRIDES:
        slug = _DHAN_SLUG_OVERRIDES[s]
    else:
        raw_name = str(name_map.get(s) or s).lower().strip()
        raw_name = re.sub(r"\blimited\b", "ltd", raw_name)
        raw_name = raw_name.replace("&", " ")
        slug = re.sub(r"[^a-z0-9]+", "-", raw_name).strip("-")
        if slug and not slug.endswith("-ltd"):
            slug = f"{slug}-ltd"
    return f"https://dhan.co/stocks/{slug}-chart/#NSE:{quote(s, safe='-_&')}"


_nse_name_map = _fetch_nse_company_names()

CHART_PLATFORMS = {
    "Dhan Live Chart (dhan.co — Per-Stock NSE)": (
        lambda sym: build_dhan_chart_url(sym, _nse_name_map),
        r"#(.+)$",
    ),
    "TradingView India (NSE — Connect Dhan)": (
        lambda sym: f"https://in.tradingview.com/chart/?symbol=NSE:{quote(sym.replace('&', '_').replace('-', '_'), safe='_')}#NSE:{quote(sym, safe='-_&')}",
        r"#(.+)$",
    ),
    "Dhan TradingCharts (charts.dhan.co)": (
        lambda sym: f"https://charts.dhan.co/#NSE:{quote(sym.strip().upper(), safe='-_&')}",
        r"#(.+)$",
    ),
    "TradingCharts Standalone (tradingcharts.co)": (
        lambda sym: f"https://tradingcharts.co/terminal#NSE:{quote(sym.strip().upper(), safe='-_&')}",
        r"#(.+)$",
    ),
    "Dhan TradingView (tv.dhan.co)": (
        lambda sym: f"https://tv.dhan.co/#NSE:{quote(sym.strip().upper(), safe='-_&')}",
        r"#(.+)$",
    ),
    "Chartink (NSE)": (
        lambda sym: f"https://chartink.com/stocks-new?symbol={quote(sym, safe='-_')}#NSE:{quote(sym, safe='-_&')}",
        r"#(.+)$",
    ),
    "Screener.in (NSE)": (
        lambda sym: f"https://www.screener.in/company/{quote(sym, safe='-_')}/#NSE:{quote(sym, safe='-_&')}",
        r"#(.+)$",
    ),
}

st.sidebar.title("⚙️ Global Zone Settings")
test_buffer_pct = st.sidebar.number_input("Proximal Touch Buffer %", value=0.25, step=0.05, key="sb_buf_pct")
allow_pause_candle = st.sidebar.selectbox("Allow 1 Pause Base Candle", [True, False], index=0, key="sb_pause")
selected_chart_platform = st.sidebar.selectbox(
    "Chart on Stock Click (NSE)",
    list(CHART_PLATFORMS.keys()),
    index=0,
    key="sb_chart_platform",
    help="Dhan Live Chart & TradingView India open the exact clicked stock. charts.dhan.co, tradingcharts.co, and tv.dhan.co do not support ?symbol= URLs — use the built-in Interactive Chart Preview or Bulk Watchlist Export below each table.",
)
chart_url_fn, chart_display_rx = CHART_PLATFORMS[selected_chart_platform]

st.sidebar.markdown("---")
st.sidebar.title("⏳ Zone Age Filter")
dz_age_filter = st.sidebar.selectbox("Age of Zone", DZ_AGE_OPTIONS, index=0, key="dz_age_filter",
                                     help="Filters both Proximal Touched (≤5 Days) and Untested zones instantly without re-scanning.")
if dz_age_filter not in ("All Ages", "More than 1 Year Old"):
    dz_age_mode = st.sidebar.selectbox("Age Filter Mode", DZ_AGE_MODES, index=0, key="dz_age_mode")
else:
    dz_age_mode = DZ_AGE_MODES[0]


# ---
# 6. HOME SCREEN: ZONE TYPE & TIMEFRAME + 2 TABS (TESTED / UNTESTED)
# ---
st.title("🎯 NSE Demand & Supply Zone Engine")
st.caption(f"Universe: **{selected_universe}** (CMP > ₹{min_cmp:.0f}) • A+ (Best Quality) & A (Relaxed Sharp-Move) • Proximal Touched (≤5d, Unbreached) & Untested Zones")

if "scan_store" not in st.session_state:
    st.session_state["scan_store"] = {}

h1, h2, h3, h4 = st.columns([1.25, 1.25, 1.0, 1.35])
selected_zone_type = h1.selectbox("1️⃣ Zone Type", ZONE_TYPES, index=0, key="home_zone_type")
selected_tf = h2.selectbox("2️⃣ Timeframe", SCAN_TIMEFRAMES, index=2, key="home_tf")

_cfg = TF_CONFIG[selected_tf]
_tf_kind = _cfg["kind"]
_is_short = selected_zone_type.startswith("Supply")
_side = "short" if _is_short else "long"
_zone_noun = "Supply Zones" if _is_short else "Demand Zones"
_zone_short = "SZ" if _is_short else "DZ"

selected_lookback = h3.selectbox(
    f"3️⃣ Lookback ({_cfg['unit']})", _cfg["lookback_opts"], index=0,
    format_func=lambda x: f"Last {x} {_cfg['unit']}" if _cfg["unit"] == "Days" else f"{x} {_cfg['unit']}",
    key=f"home_lb_{_tf_kind}",
)
h4.write("")
run_scan = h4.button(f"🚀 Scan {selected_tf.split()[0]} {_zone_noun}", type="primary", use_container_width=True, key="home_run_scan")


def _grade_card(title, prefix_key, defaults, base_opts, disabled=False):
    with st.container(border=True):
        st.markdown(f"##### {title}")
        r1 = st.columns(4)
        mb = r1[0].selectbox("Max Bases", base_opts, index=base_opts.index(defaults["max_bases"]), disabled=disabled, key=f"{prefix_key}_b_{_tf_kind}")
        bp = r1[1].number_input("Base < %", 10.0, 85.0, defaults["base_pct"], 5.0, disabled=disabled, key=f"{prefix_key}_bp_{_tf_kind}")
        li = r1[2].number_input("Leg-In > %", 10.0, 95.0, defaults["legin_pct"], 5.0, disabled=disabled, key=f"{prefix_key}_li_{_tf_kind}")
        lo = r1[3].number_input("Leg-Out > %", 20.0, 95.0, defaults["legout_pct"], 5.0, disabled=disabled, key=f"{prefix_key}_lo_{_tf_kind}")
        r2 = st.columns(4)
        sz = r2[0].number_input("Leg-In Size ≥ %", 0.0, 100.0, defaults["size_pct"], 5.0, disabled=disabled, key=f"{prefix_key}_sz_{_tf_kind}")
        bo = r2[1].number_input("Breakout ≥ %", 0.0, 10.0, defaults["bo_pct"], 0.25, disabled=disabled, key=f"{prefix_key}_bo_{_tf_kind}")
        mv = r2[2].number_input("Min Move ≥ %", 0.5, 50.0, defaults["move_pct"], 0.5, disabled=disabled, key=f"{prefix_key}_mv_{_tf_kind}")
        gp = r2[3].number_input("Gap ≥ %", 0.0, 10.0, defaults["gap_pct"], 0.25, disabled=disabled, key=f"{prefix_key}_gp_{_tf_kind}")
    return _mk_rules(mb, bp, li, lo, sz, bo, mv, gp)


with st.expander(f"⚙️ Zone Quality Rules ({selected_tf}) — A+ (Best Quality) vs A (Relaxed Sharp-Move)"):
    o1, o2, o3 = st.columns([1.2, 1.4, 1.0])
    include_grade_a = o1.toggle("Include Grade A (Relaxed Sharp-Move) Zones", value=True, key="home_incl_grade_a")
    distal_rule = o2.radio("Distal Breach Rule (Invalidation)", ["Wick beyond Distal (Strict)", "Close beyond Distal"],
                           index=0, horizontal=True, key="home_distal_rule",
                           help="Strict removes any zone whose intraday/candle wick breached Distal. Switch to Close to allow wick dips that closed back inside.")
    max_per_stock = o3.selectbox("Max Zones / Stock (Display)", [2, 3, 5, 0], index=0,
                                 format_func=lambda x: "All" if x == 0 else f"Top {x}", key="home_max_per_stock")
    strict_wick_break = distal_rule.startswith("Wick")

    col_ap, col_a = st.columns(2)
    with col_ap:
        ap_rules_live = _grade_card("⭐ Grade A+ (Strict / Best Quality)", "ap", _cfg["ap"], [1, 2, 3], disabled=False)
    with col_a:
        a_rules_live = _grade_card("⚡ Grade A (Relaxed — Sharp Move)", "a", _cfg["a"], [2, 3, 4], disabled=not include_grade_a)

store_key = (selected_zone_type, selected_tf)
if run_scan:
    if not dhan_client_id or not dhan_access_token:
        st.error("Please log in using **🔑 Login with Dhan API Key** in the left sidebar first.")
    else:
        scan_universe = mapped_stocks[:max_stocks]
        with st.spinner("Fetching live LTP quotes from DhanHQ & filtering by CMP..."):
            ltp_map = fetch_dhan_ltp_batch([sid for _, sid in scan_universe], dhan_client_id, dhan_access_token)
        eligible = eligible_by_price(scan_universe, ltp_map, min_cmp)
        total = max(1, len(eligible))

        now_dt = get_ist_now()
        if _cfg["is_intraday"]:
            from_dt = now_dt - timedelta(days=int(selected_lookback))
            fetch_fn = (lambda sid: fetch_dhan_75m_incremental(sid, dhan_access_token, from_dt, now_dt)) if _tf_kind == "75m" else (lambda sid: fetch_dhan_125m_incremental(sid, dhan_access_token, from_dt, now_dt))
        else:
            from_dt = max(datetime(1995, 1, 1), now_dt - timedelta(days=int(selected_lookback * 365 + 45)))
            fetch_fn = lambda sid: fetch_dhan_daily_incremental(sid, dhan_access_token, from_dt, now_dt)

        def scan_work(item):
            sym, sid = item
            try:
                df_raw, called = fetch_fn(sid)
                if df_raw is None or df_raw.empty:
                    return sym, called, [], [], None
                live = ltp_map.get(sid)
                cmp_ = live if live is not None else float(df_raw["Close"].iloc[-1])
                if cmp_ <= min_cmp:
                    return sym, called, [], [], None
                u_r, t_r = detect_live_zones(
                    df_raw, sym, cmp_, _tf_kind, _side, min_cmp, ap_rules_live, a_rules_live,
                    include_grade_a=include_grade_a, buffer_pct=test_buffer_pct / 100.0,
                    allow_pause=allow_pause_candle, strict_wick_break=strict_wick_break,
                )
                for _row in u_r:
                    _row["_sid"] = sid
                for _row in t_r:
                    _row["_sid"] = sid
                return sym, called, u_r, t_r, None
            except Exception as e:
                return sym, False, [], [], f"{sym}: {e}"

        progress, status = st.progress(0.0), st.empty()
        st_ = {"api": 0, "untested": [], "touched_5d": [], "errs": []}
        t0 = time.time()
        LIMITER.retries = LIMITER.failures = LIMITER.auth_errors = 0

        def on_prog(n, res):
            _, called, u_r, t_r, err = res
            st_["api"] += 1 if called else 0
            st_["untested"].extend(u_r)
            st_["touched_5d"].extend(t_r)
            if err:
                st_["errs"].append(err)
            if n % 5 == 0 or n == total:
                progress.progress(min(1.0, n / total))
                status.text(f"{selected_tf} {_zone_noun}: {n}/{total} done • {len(st_['touched_5d'])} touched ≤5d | {len(st_['untested'])} untested • {st_['api']} downloads • {time.time() - t0:.0f}s")

        run_pool(eligible, scan_work, on_prog)
        msg = f"Scan complete ({selected_tf} {_zone_noun}) in {time.time() - t0:.0f}s: **{len(st_['touched_5d'])}** Proximal Touched (≤5d, Unbreached) & **{len(st_['untested'])}** Untested zones ({st_['api']} downloaded, {len(eligible) - st_['api']} cached)."
        if LIMITER.auth_errors:
            st.error(f"DhanHQ returned {LIMITER.auth_errors} auth error(s) (401/403). Click **🔑 Login with Dhan API Key** in the sidebar and retry.")
        if LIMITER.retries or LIMITER.failures:
            msg += f" Retries: {LIMITER.retries}, failed: {LIMITER.failures}."
        status.success(msg)
        if st_["errs"]:
            st.warning(f"{len(st_['errs'])} stocks errored, e.g. {st_['errs'][0]}")
        st.session_state["scan_store"][store_key] = {"untested": pd.DataFrame(st_["untested"]), "touched_5d": pd.DataFrame(st_["touched_5d"])}


# ---
# TABLE & EXPORT HELPERS
# ---
def _col_letter(idx):
    return chr(ord("A") + idx)


def build_sheets_tsv(df_show, cols, is_short=False):
    sym_c, cmp_c, prox_c = _col_letter(cols.index("Gfinance ticket")), _col_letter(cols.index("CMP")), _col_letter(cols.index("Proximal"))
    dist_nm = "Required rise %" if is_short else "Required fall %"
    lines = ["\t".join(cols)]
    for r_i, r in df_show.iterrows():
        rn = r_i + 2
        vals = []
        for c_nm in cols:
            if c_nm == "CMP":
                vals.append(f'=GOOGLEFINANCE({sym_c}{rn}, "price")')
            elif c_nm in (dist_nm, "Dist from Prox %"):
                vals.append(f"=({prox_c}{rn}-{cmp_c}{rn})/{cmp_c}{rn}" if is_short else f"=({cmp_c}{rn}-{prox_c}{rn})/{cmp_c}{rn}")
            else:
                vals.append(str(r[c_nm]))
        lines.append("\t".join(vals))
    return "\n".join(lines)


def _with_chart_links(df_disp, url_fn):
    out = df_disp.copy()
    if "Gfinance ticket" in out.columns:
        out["Gfinance ticket"] = out["Gfinance ticket"].astype(str).map(
            lambda s: url_fn(s.split(":", 1)[-1].strip())
        )
    return out


def _style_quality_df(df_disp):
    if len(df_disp) > MAX_STYLED_ROWS or "Quality" not in df_disp.columns:
        return df_disp
    fn = lambda v: "color: #10b981; font-weight: 700;" if str(v) == "A+" else ("color: #f59e0b; font-weight: 700;" if str(v) == "A" else "")
    styler = df_disp.style
    return styler.map(fn, subset=["Quality"]) if hasattr(styler, "map") else styler.applymap(fn, subset=["Quality"])


def _metric_row(items):
    for col, (val, lbl, cls) in zip(st.columns(len(items)), items):
        col.markdown(f'<div class="metric-box"><div class="metric-val {cls}">{val}</div><div class="metric-lbl">{lbl}</div></div>', unsafe_allow_html=True)


def _load_chart_bars_for_preview(sid, tf_kind):
    if not sid:
        return None
    if tf_kind in ("75m", "125m"):
        df_25 = _load_cached_df(os.path.join(INTRA25_CACHE_DIR, f"{sid}.pkl"))
        df_b = build_75m_bars(df_25) if tf_kind == "75m" else build_125m_bars(df_25)
    else:
        df_d = _load_cached_df(os.path.join(DAILY_CACHE_DIR, f"{sid}.pkl"))
        if df_d is None or df_d.empty:
            return None
        if tf_kind in HTF_BUILDERS:
            df_b, df_run = HTF_BUILDERS[tf_kind](df_d)
            if df_b is not None and not df_run.empty:
                run_row = pd.DataFrame([{
                    "Open": float(df_run["Open"].iloc[0]), "High": float(df_run["High"].max()),
                    "Low": float(df_run["Low"].min()), "Close": float(df_run["Close"].iloc[-1]),
                    "Volume": float(df_run["Volume"].sum()),
                }], index=[df_run.index[-1]])
                df_b = pd.concat([df_b, run_row])
        else:
            df_b = df_d
    return df_b.tail(180) if (df_b is not None and not df_b.empty) else None


def _render_zone_chart_preview(df_rows, key_prefix, selected_idx=None):
    if df_rows is None or df_rows.empty:
        return
    n_rows = len(df_rows)
    labels = [
        f"{r['Gfinance ticket'].split(':', 1)[-1]} | {r['Quality']} | Prox ₹{r['Proximal']} – Dist ₹{r['Distal']} | Base: {r['Base date']}"
        for _, r in df_rows.iterrows()
    ]
    pk_key, prev_key = f"chart_pick_{key_prefix}", f"_prev_sel_{key_prefix}"
    if selected_idx is not None and 0 <= selected_idx < n_rows and selected_idx != st.session_state.get(prev_key):
        st.session_state[pk_key] = selected_idx
        st.session_state[prev_key] = selected_idx
    if pk_key in st.session_state and not (0 <= st.session_state[pk_key] < n_rows):
        st.session_state[pk_key] = 0

    with st.expander("📈 Instant Zone Chart Preview & Dhan TradingCharts (TC) Bar", expanded=True):
        q1, q2, q3, q4, q5 = st.columns([2.2, 0.85, 0.95, 0.95, 0.95])
        pick = q1.selectbox("Select stock (or click a row above)", range(n_rows), index=0,
                            format_func=lambda idx: labels[idx], key=pk_key)
        row = df_rows.iloc[pick]
        sym = str(row["Gfinance ticket"]).split(":", 1)[-1].strip()
        sid = str(row.get("_sid", "")).strip() or get_dhan_scrip_master().get(sym, "")

        with q2:
            st.write("")
            components.html(
                f"""<button onclick="navigator.clipboard.writeText('{sym}');this.innerText='✅ Copied';setTimeout(()=>this.innerText='📋 {sym}',1400);"
                style="width:100%;height:38px;background:#1e293b;color:#f8fafc;border:1px solid #475569;border-radius:8px;cursor:pointer;font:600 12px sans-serif;">
                📋 {sym}</button>""",
                height=44,
            )
        q3.write("")
        q3.link_button("📊 charts.dhan.co", "https://charts.dhan.co/", use_container_width=True)
        q4.write("")
        q4.link_button("⚡ tradingcharts.co", "https://tradingcharts.co/terminal", use_container_width=True)
        q5.write("")
        q5.link_button("🎯 Dhan Chart", build_dhan_chart_url(sym, _nse_name_map), use_container_width=True)

        df_bars = _load_chart_bars_for_preview(sid, _tf_kind)
        if df_bars is None or df_bars.empty:
            st.caption("Run a scan to cache OHLC candles for instant in-app zone preview.")
            return

        is_intra = _tf_kind in ("75m", "125m")
        candles = [
            {"time": (int(ts.timestamp()) + 19800 if is_intra else ts.strftime("%Y-%m-%d")),
             "open": round(float(r["Open"]), 2), "high": round(float(r["High"]), 2),
             "low": round(float(r["Low"]), 2), "close": round(float(r["Close"]), 2)}
            for ts, r in df_bars.iterrows()
        ]
        prox, dist, cmp_v = float(row["Proximal"]), float(row["Distal"]), float(row["CMP"])
        z_hi, z_lo = max(prox, dist), min(prox, dist)
        z_fill = "rgba(239,68,68,0.22)" if _is_short else "rgba(16,185,129,0.22)"
        z_edge = "#ef4444" if _is_short else "#10b981"
        payload_js = json.dumps({"c": candles, "p": prox, "d": dist, "hi": z_hi, "lo": z_lo,
                                 "f": z_fill, "e": z_edge, "i": is_intra})
        chart_html = (
            f'<div style="position:relative;width:100%;height:370px;background:#0f172a;border:1px solid #334155;border-radius:8px;overflow:hidden;">'
            f'<div style="position:absolute;top:8px;left:10px;z-index:5;color:#e2e8f0;font:600 12px monospace;background:rgba(15,23,42,.78);padding:4px 8px;border-radius:6px;">'
            f'NSE:{sym} • {selected_tf} • {_zone_short} ({row["Quality"]}) • Prox ₹{prox:.2f} | Dist ₹{dist:.2f} | CMP ₹{cmp_v:.2f}</div>'
            f'<div id="tvc" style="width:100%;height:100%;"></div></div>'
            f'<script src="https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>'
            f'<script>const D={payload_js},el=document.getElementById("tvc");'
            f'if(typeof LightweightCharts!=="undefined"){{const ch=LightweightCharts.createChart(el,{{width:el.clientWidth,height:370,'
            f'layout:{{background:{{color:"#0f172a"}},textColor:"#cbd5e1"}},grid:{{vertLines:{{color:"#1e293b"}},horzLines:{{color:"#1e293b"}}}},'
            f'rightPriceScale:{{borderColor:"#334155"}},timeScale:{{borderColor:"#334155",timeVisible:D.i}}}});'
            f'const cs=ch.addCandlestickSeries({{upColor:"#10b981",downColor:"#ef4444",borderVisible:false,wickUpColor:"#10b981",wickDownColor:"#ef4444"}});'
            f'cs.setData(D.c);'
            f'const z=ch.addBaselineSeries({{baseValue:{{type:"price",price:D.lo}},topFillColor1:D.f,topFillColor2:D.f,'
            f'topLineColor:"rgba(0,0,0,0)",bottomFillColor1:"rgba(0,0,0,0)",bottomFillColor2:"rgba(0,0,0,0)",bottomLineColor:"rgba(0,0,0,0)",'
            f'lineWidth:0,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false}});'
            f'z.setData(D.c.map(x=>({{time:x.time,value:D.hi}})));'
            f'cs.createPriceLine({{price:D.p,color:D.e,lineWidth:2,lineStyle:0,axisLabelVisible:true,title:"PROX"}});'
            f'cs.createPriceLine({{price:D.d,color:"#f59e0b",lineWidth:2,lineStyle:2,axisLabelVisible:true,title:"DIST"}});'
            f'ch.timeScale().fitContent();window.addEventListener("resize",()=>ch.applyOptions({{width:el.clientWidth}}));}}'
            f'else{{el.innerHTML="<div style=\'color:#94a3b8;padding:40px;text-align:center;font-family:sans-serif\'>Chart library blocked offline — use Dhan buttons above.</div>";}}</script>'
        )
        components.html(chart_html, height=380)


def _export_buttons(df_disp, cols, tag, prefix_file, key_prefix):
    uniq_syms = list(dict.fromkeys(
        s.split(":", 1)[-1].strip() for s in df_disp["Gfinance ticket"].astype(str)
    ))
    dhan_wl_txt = "\n".join(uniq_syms)
    c1, c2, c3, c4, c5 = st.columns([1.05, 1.15, 1.3, 0.9, 0.95])
    c1.download_button(
        f"📥 {tag} {_zone_short} CSV", data=df_disp[cols].to_csv(index=False).encode("utf-8"),
        file_name=f"Dhan_{prefix_file}_{_tf_kind}_{_zone_short}_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
        mime="text/csv", use_container_width=True, key=f"dl_{key_prefix}_csv",
    )
    c2.download_button(
        f"📋 Google Sheets TSV", data=build_sheets_tsv(df_disp, cols, _is_short),
        file_name=f"Dhan_{prefix_file}_{_tf_kind}_{_zone_short}_GoogleSheets.tsv",
        mime="text/tab-separated-values", use_container_width=True, key=f"dl_{key_prefix}_tsv",
    )
    c3.download_button(
        f"📤 Dhan TC / TV Watchlist ({len(uniq_syms)})", data=dhan_wl_txt.encode("utf-8"),
        file_name=f"dhan_watchlist_{prefix_file}_{_tf_kind}_{_zone_short}_{datetime.now().strftime('%Y-%m-%d')}.txt",
        mime="text/plain", use_container_width=True, key=f"dl_{key_prefix}_dhan_wl",
        help="Import into tradingcharts.co, charts.dhan.co, or tv.dhan.co via Import Watchlist, then press Spacebar / Down-Arrow to cycle all charts.",
    )
    c4.link_button("📊 charts.dhan.co", "https://charts.dhan.co/", use_container_width=True)
    c5.link_button("⚡ tradingcharts.co", "https://tradingcharts.co/terminal", use_container_width=True)


# ---
# TWO MAIN TABS: PROXIMAL TOUCHED (≤5 DAYS) & UNTESTED ZONES
# ---
cached_pair = st.session_state["scan_store"].get(store_key)
df_touched_raw = cached_pair.get("touched_5d", pd.DataFrame()) if cached_pair else pd.DataFrame()
df_untested_raw = cached_pair.get("untested", pd.DataFrame()) if cached_pair else pd.DataFrame()

tab_touched, tab_untested = st.tabs([
    f"⚡ Proximal Touched (≤5 Days){f' ({len(df_touched_raw)})' if not df_touched_raw.empty else ''}",
    f"🎯 Untested Zones{f' ({len(df_untested_raw)})' if not df_untested_raw.empty else ''}",
])

# TAB 1: PROXIMAL TOUCHED (UP TO 5 DAYS AGO, DISTAL UNBREACHED)
with tab_touched:
    if df_touched_raw.empty:
        st.info(
            f"No **{selected_tf} {_zone_noun}** scanned yet (or 0 stocks touched Proximal within the last 5 days without breaching Distal). "
            f"Click **'🚀 Scan {selected_tf.split()[0]} {_zone_noun}'** above."
        )
    else:
        f1, f2, f3, f4, f5 = st.columns([1.15, 1.0, 1.05, 1.05, 1.05])
        t_grade = f1.radio("Quality Grade", ["All (A+ & A)", "A+ Only", "A Only"], 0, horizontal=True, key="t5_grade_flt")
        t_days_cap = f2.selectbox("Touched Up To", [5, 4, 3, 2, 1, 0], 0,
                                  format_func=lambda d: "Today Only" if d == 0 else f"Last {d} Day{'s' if d > 1 else ''}",
                                  key="t5_days_cap")
        t_day_basis = f3.selectbox("Day Count Basis", ["Trading Days", "Calendar Days"], 0, key="t5_day_basis")
        t_touch_flt = f4.selectbox("Touch Type", ["All (≤5 Days)", "Fresh 1st Touch Only", "Inside Zone Now",
                                                  "Rejected (Below Prox)" if _is_short else "Bounced (Above Prox)"],
                                   0, key=f"t5_touch_flt_{_side}")
        t_sort = f5.selectbox("Sort By", ["Most Recently Touched", "Closest to Proximal", "Grade (A+ first)"], 0, key="t5_sort")

        df_t = filter_df_by_zone_age(df_touched_raw, dz_age_filter, dz_age_mode).copy()
        if t_grade != "All (A+ & A)":
            df_t = df_t[df_t["Quality"] == ("A+" if t_grade == "A+ Only" else "A")]

        day_col = "_td_since_touch" if t_day_basis == "Trading Days" else "_cal_since_touch"
        if day_col in df_t.columns:
            df_t = df_t[df_t[day_col] <= t_days_cap]

        if t_touch_flt == "Fresh 1st Touch Only":
            df_t = df_t[df_t["_is_fresh_touch"] == True]
        elif t_touch_flt == "Inside Zone Now":
            df_t = df_t[df_t["Zone State"] == "Inside Zone"]
        elif t_touch_flt != "All (≤5 Days)":
            df_t = df_t[df_t["Zone State"] == t_touch_flt]

        if df_t.empty:
            st.warning(
                f"Found **{len(df_touched_raw)}** zone(s) touched within 5 days, but **0** match current filters "
                f"(`{t_grade}` • `≤{t_days_cap} {t_day_basis}` • `{t_touch_flt}` • Age: `{dz_age_filter}`)."
            )
        else:
            df_t["_abs_dist"] = df_t["Dist from Prox %"].abs()
            df_t["_g_rank"] = np.where(df_t["Quality"] == "A+", 0, 1)
            df_t["_f_rank"] = np.where(df_t["_is_fresh_touch"], 0, 1)
            sort_cols = (
                ["_abs_dist", day_col] if t_sort == "Closest to Proximal"
                else (["_g_rank", day_col, "_abs_dist"] if t_sort == "Grade (A+ first)"
                      else [day_col, "_f_rank", "_abs_dist"])
            )
            df_t = df_t.sort_values(by=sort_cols, ascending=True)
            if max_per_stock > 0:
                df_t = df_t.groupby("Gfinance ticket", sort=False).head(max_per_stock)
            df_t = df_t.reset_index(drop=True)

            _metric_row([
                (len(df_t), f"Touched ≤{t_days_cap}d (Unbreached)", ""),
                (f"{int((df_t['Quality'] == 'A+').sum())} A+ / {int((df_t['Quality'] == 'A').sum())} A", "Quality Split", "win-text"),
                (int(df_t["_is_fresh_touch"].sum()), "Fresh 1st Touches", ""),
                (int((df_t["Zone State"] == "Inside Zone").sum()), "Inside Zone Right Now", ""),
            ])

            t_cols = [
                "Gfinance ticket", "Quality", "Quality Notes", "CMP", "Zone State", "Touch Type",
                "Last Touched", "Touched Ago", "Max Depth %",
                "Base date", "Zone Age", "Proximal", "Distal", "Legout candles", "Legout % move", "Dist from Prox %"
            ]
            t_cfg = {
                "Gfinance ticket": st.column_config.LinkColumn(
                    "Stock (Dhan NSE Chart)",
                    display_text=chart_display_rx,
                    help="Click stock name to open its live NSE chart.",
                ),
                "CMP": st.column_config.NumberColumn("CMP (₹)", format="%.2f"),
                "Max Depth %": st.column_config.NumberColumn("Max Depth (%)", format="%.1f"),
                "Proximal": st.column_config.NumberColumn("Proximal (₹)", format="%.2f"),
                "Distal": st.column_config.NumberColumn("Distal (₹)", format="%.2f"),
                "Dist from Prox %": st.column_config.NumberColumn("Dist from Prox (%)", format="%.2f"),
            }
            _breach_lbl = "Wick Never Breached Distal" if strict_wick_break else "Close Never Breached Distal"
            st.markdown(f"### ⚡ {selected_tf} {_zone_noun} — Touched Proximal ≤ {t_days_cap} {t_day_basis} Ago ({_breach_lbl})")
            _t_ev = st.dataframe(
                _style_quality_df(_with_chart_links(df_t[t_cols], chart_url_fn)), column_config=t_cfg,
                use_container_width=True, height=420, hide_index=True,
                on_select="rerun", selection_mode="single-row", key="df_sel_touched5d",
            )
            _t_sel = _t_ev.selection.rows[0] if (_t_ev and getattr(_t_ev, "selection", None) and _t_ev.selection.rows) else None
            _render_zone_chart_preview(df_t, "touched5d", _t_sel)
            _export_buttons(df_t, t_cols, "Touched ≤5d", "ProxTouched5D", "touched5d")

# TAB 2: UNTESTED ZONES
with tab_untested:
    if df_untested_raw.empty:
        st.info(f"No **{selected_tf} {_zone_noun}** scanned yet (or 0 untested zones found). Click **'🚀 Scan {selected_tf.split()[0]} {_zone_noun}'** above.")
    else:
        req_col = "Required rise %" if _is_short else "Required fall %"
        u1, u2 = st.columns([1.4, 1.2])
        u_grade = u1.radio("Quality Grade", ["All (A+ & A)", "A+ Only", "A Only"], 0, horizontal=True, key="u_grade_flt")
        u_sort = u2.selectbox("Sort By", ["Closest to Entry", "Grade (A+ first)", "Newest Zone First"], 0, key="u_sort")

        df_u = filter_df_by_zone_age(df_untested_raw, dz_age_filter, dz_age_mode).copy()
        if u_grade != "All (A+ & A)":
            df_u = df_u[df_u["Quality"] == ("A+" if u_grade == "A+ Only" else "A")]

        if df_u.empty:
            st.warning(f"Found **{len(df_untested_raw)}** untested zones, but **0** match current filters (`{u_grade}` • Age: `{dz_age_filter}`).")
        else:
            df_u["_g_rank"] = np.where(df_u["Quality"] == "A+", 0, 1)
            sort_cols = ["_g_rank", req_col] if u_sort == "Grade (A+ first)" else (["_age_days", req_col] if u_sort == "Newest Zone First" else [req_col])
            df_u = df_u.sort_values(by=sort_cols, ascending=True)
            if max_per_stock > 0:
                df_u = df_u.groupby("Gfinance ticket", sort=False).head(max_per_stock)
            df_u = df_u.reset_index(drop=True)

            within_pct = _cfg["within_pct"]
            _metric_row([
                (len(df_u), "Untested Zones", ""),
                (f"{int((df_u['Quality'] == 'A+').sum())} A+ / {int((df_u['Quality'] == 'A').sum())} A", "Quality Split", "win-text"),
                (f"{df_u.iloc[0]['Gfinance ticket']} ({df_u.iloc[0][req_col]:.2f}%)", "Closest to Entry", ""),
                (len(df_u[df_u[req_col] <= within_pct]), f"Within {within_pct:g}% of Entry", ""),
            ])

            u_cols = ["Gfinance ticket", "Quality", "Quality Notes", "CMP", "Base date", "Zone Age", "Proximal", "Distal", "Legout candles", "Legout % move", req_col]
            u_cfg = {
                "Gfinance ticket": st.column_config.LinkColumn(
                    "Stock (Dhan NSE Chart)",
                    display_text=chart_display_rx,
                    help="Click stock name to open its live NSE chart.",
                ),
                "CMP": st.column_config.NumberColumn("CMP (₹)", format="%.2f"),
                "Proximal": st.column_config.NumberColumn("Proximal (₹)", format="%.2f"),
                "Distal": st.column_config.NumberColumn("Distal (₹)", format="%.2f"),
                req_col: st.column_config.NumberColumn(req_col.replace("%", "(%)"), format="%.2f"),
            }
            st.markdown(f"### 🎯 Untested {selected_tf} {_zone_noun}")
            _u_ev = st.dataframe(
                _style_quality_df(_with_chart_links(df_u[u_cols], chart_url_fn)), column_config=u_cfg,
                use_container_width=True, height=420, hide_index=True,
                on_select="rerun", selection_mode="single-row", key="df_sel_untested",
            )
            _u_sel = _u_ev.selection.rows[0] if (_u_ev and getattr(_u_ev, "selection", None) and _u_ev.selection.rows) else None
            _render_zone_chart_preview(df_u, "untested", _u_sel)
            _export_buttons(df_u, u_cols, "Untested", "Untested", "untested")
