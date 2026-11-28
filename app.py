import streamlit as st
import pandas as pd
import numpy as np
import requests
import io
import time
import warnings
from datetime import datetime, timedelta

warnings.filterwarnings('ignore')

st.set_page_config(
    page_title="DhanHQ Nifty 500 Demand Zone Scanner (Daily & 125m)",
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
        font-size: 1.5rem;
        font-weight: 700;
        color: #38bdf8;
    }
    .metric-lbl {
        font-size: 0.8rem;
        color: #94a3b8;
        text-transform: uppercase;
        letter-spacing: 0.05em;
    }
</style>
""", unsafe_allow_html=True)

# -------------------------------------------------------------
# 1. NSE NIFTY 500 & DHAN SECURITY MASTER MAPPING
# -------------------------------------------------------------
@st.cache_data(ttl=86400)
def get_nifty500_dhan_mapping():
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    
    # 1. Fetch Nifty 500 symbols
    n500_syms = []
    for url in [
        "https://niftyindices.com/IndexConstituent/ind_nifty500list.csv",
        "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"
    ]:
        try:
            res = requests.get(url, headers=headers, timeout=15)
            df_n500 = pd.read_csv(io.StringIO(res.text))
            syms = [str(s).strip().upper() for s in df_n500['Symbol'].dropna().unique()]
            if len(syms) >= 400:
                n500_syms = syms
                break
        except Exception:
            continue

    if not n500_syms:
        n500_syms = ["RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "BHARTIARTL", "INFY", "ITC", "SBIN", "BANKINDIA"]

    # 2. Fetch DhanHQ Scrip Master CSV to get exact Security IDs for NSE_EQ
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
            if sym in n500_syms and sym not in dhan_map:
                dhan_map[sym] = sec_id
    except Exception:
        pass

    mapped_list = [(sym, dhan_map[sym]) for sym in n500_syms if sym in dhan_map]
    return mapped_list

# -------------------------------------------------------------
# 2. DHANHQ DATA FETCHERS (LIVE LTP + DAILY + 125-MIN)
# -------------------------------------------------------------
def fetch_dhan_ltp_batch(security_ids, client_id, access_token):
    """Fetches live LTP for up to 1000 NSE_EQ security IDs in one API call."""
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

def fetch_dhan_daily_history(security_id, access_token, years=3):
    """Fetches unadjusted Daily OHLC from DhanHQ /v2/charts/historical."""
    url = "https://api.dhan.co/v2/charts/historical"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "access-token": access_token.strip()
    }
    to_dt = datetime.now()
    from_dt = to_dt - timedelta(days=int(years * 365 + 15))
    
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
        df = df.sort_index()
        return df
    except Exception:
        return None

def fetch_dhan_125m_history(security_id, access_token, days=90):
    """
    Fetches 25-minute intraday candles from DhanHQ /v2/charts/intraday in 90-day chunks
    and aggregates 5 consecutive bars anchored at 09:15 IST into exact 125-minute bars:
    Bar 1: 09:15 - 11:20
    Bar 2: 11:20 - 13:25
    Bar 3: 13:25 - 15:30
    """
    url = "https://api.dhan.co/v2/charts/intraday"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "access-token": access_token.strip()
    }
    
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=days)
    all_chunks = []
    
    curr_end = end_dt
    while curr_end > start_dt:
        curr_start = max(start_dt, curr_end - timedelta(days=85))
        payload = {
            "securityId": str(security_id),
            "exchangeSegment": "NSE_EQ",
            "instrument": "EQUITY",
            "interval": "25",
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

    df_25 = pd.concat(all_chunks).sort_index()
    df_25 = df_25[~df_25.index.duplicated(keep='last')]
    
    # Filter regular NSE session hours (09:15 to 15:29)
    df_25 = df_25.between_time("09:15", "15:29")
    if df_25.empty:
        return None

    # Resample to 125-minute bars anchored at 09:15 IST per day
    df_125 = df_25.resample("125min", origin="start_day", offset="9h15min").agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum"
    }).dropna(subset=["Open", "Close"])

    return df_125

# -------------------------------------------------------------
# 3. DEMAND ZONE ENGINE (With Gap-Up >= 1.5% Leg-Out Condition)
# -------------------------------------------------------------
def detect_demand_zones(df, symbol, cmp, min_price=60.0, base_ratio_max=0.40,
                        leg_ratio_min=0.65, bo_pct=0.01, min_move_pct=7.0,
                        gap_up_pct=0.015, buffer_pct=0.0025, allow_pause=True,
                        is_intraday=False):
    if df is None or len(df) < 5 or pd.isna(cmp) or cmp <= min_price:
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

    # Standard Leg-Out: Bullish AND Body > 65% of Range
    df['isStandardLegOut'] = df['isBullish'] & (df['Body_Ratio'] > leg_ratio_min)

    # Gap-Up Leg-Out: Opens >= 1.5% above previous candle's Close AND closes above its Open
    df['isGapUpLegOut'] = (
        df['isBullish'] &
        df['Prev_Close'].notna() &
        (df['Open'] >= df['Prev_Close'] * (1.0 + gap_up_pct))
    )

    # Combined Leg-Out Classification
    df['isLegOut'] = df['isStandardLegOut'] | df['isGapUpLegOut']

    n = len(df)
    surviving = []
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

        # Leg-In Size Ratio >= 50% of First Leg-Out
        effective_legout_range = (
            max(df['High'].iloc[i], base_close) - min(df['Low'].iloc[i], base_close)
            if is_gap_first else first_legout_range
        )
        if legin_range < 0.5 * effective_legout_range:
            continue

        # Breakout Strength Check
        if first_legout_close < (base_high * (1.0 + bo_pct)):
            continue

        # Track Consecutive Leg-Outs + Optional Single Pause Base Candle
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

        # Strict Untested Verification (starts at i + 1 with buffer)
        tripwire = proximal * (1.0 + buffer_pct)
        invalidated = False
        tested = False

        if i + 1 < n:
            sub = df.iloc[i + 1:]
            if (sub['Close'] < distal).any():
                invalidated = True
            elif (sub['Low'] <= tripwire).any():
                tested = True

        # Check live CMP against zone
        if cmp < distal:
            invalidated = True
        elif cmp <= tripwire:
            tested = True

        if invalidated or tested:
            continue

        req_fall_pct = ((cmp - proximal) / cmp) * 100.0

        tags = []
        if pause_used:
            tags.append("incl. pause")
        if gap_used:
            tags.append("gap-up")
        legout_label = f"{total_legouts} ({', '.join(tags)})" if tags else str(total_legouts)

        surviving.append({
            "Gfinance ticket": f"NSE:{symbol}",
            "CMP": round(cmp, 2),
            "Base date": base_date_str,
            "Proximal": round(proximal, 2),
            "Distal": round(distal, 2),
            "Legout candles": legout_label,
            "Legout % move": f"{round(pct_move, 2)}%",
            "Required fall %": round(req_fall_pct, 2)
        })

    surviving.sort(key=lambda x: x["Required fall %"])
    return surviving[:2]

# -------------------------------------------------------------
# 4. SIDEBAR: DHAN CREDENTIALS & PARAMETERS
# -------------------------------------------------------------
st.sidebar.title("🔐 DhanHQ API Credentials")
dhan_client_id = st.sidebar.text_input("Dhan Client ID", type="password", help="Your 10-digit Dhan Client ID")
dhan_access_token = st.sidebar.text_input("Dhan Access Token", type="password", help="Active JWT Access Token from web.dhan.co")

st.sidebar.markdown("---")
st.sidebar.title("⚙️ Strategy Parameters")

min_cmp = st.sidebar.number_input("Penny Stock Filter (CMP > ₹)", value=60.0, step=5.0)
base_body_pct = st.sidebar.number_input("Base Candle Body < %", value=40.0, step=5.0)
leg_body_pct = st.sidebar.number_input("Leg Candle Body > %", value=65.0, step=5.0)
gap_up_min_pct = st.sidebar.number_input("Gap-Up Leg-Out Min Opening %", value=1.5, step=0.25, help="Opens >= X% above prior close & closes green")
test_buffer_pct = st.sidebar.number_input("Untested Buffer %", value=0.25, step=0.05)
allow_pause_candle = st.sidebar.selectbox("Allow 1 Pause Base Candle", [True, False], index=0)

st.sidebar.markdown("---")
max_stocks = st.sidebar.slider("Nifty 500 Stocks to Scan", min_value=50, max_value=500, value=500, step=50)

# -------------------------------------------------------------
# 5. MAIN UI: SEPARATE TABS FOR DAILY DZ & 125-MIN DZ
# -------------------------------------------------------------
st.title("🎯 Nifty 500 Demand Zone Screener (DhanHQ Live)")
st.caption("Powered by DhanHQ v2 Historical & Intraday APIs • Includes Gap-Up (≥1.5%) Leg-Out Rule • Strict 0.25% Untested Filter")

mapped_stocks = get_nifty500_dhan_mapping()
st.sidebar.caption(f"Mapped {len(mapped_stocks)} Nifty 500 equities to Dhan Security IDs.")

if "daily_results" not in st.session_state:
    st.session_state.daily_results = pd.DataFrame()
if "m125_results" not in st.session_state:
    st.session_state.m125_results = pd.DataFrame()

tab_daily, tab_125m = st.tabs(["📅 Daily Demand Zones (1D)", "⏱️ 125-Min Demand Zones (125m)"])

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
            st.error("Please enter your **Dhan Client ID** and **Dhan Access Token** in the left sidebar first.")
        else:
            scan_universe = mapped_stocks[:max_stocks]
            sec_ids = [sid for _, sid in scan_universe]
            
            with st.spinner("Fetching live LTP quotes from DhanHQ MarketFeed..."):
                ltp_map = fetch_dhan_ltp_batch(sec_ids, dhan_client_id, dhan_access_token)

            progress = st.progress(0.0)
            status = st.empty()
            daily_hits = []

            for idx, (sym, sid) in enumerate(scan_universe):
                status.text(f"Daily Scan [{idx+1}/{len(scan_universe)}]: NSE:{sym}...")
                live_cmp = ltp_map.get(sid)
                
                if live_cmp is not None and live_cmp <= min_cmp:
                    progress.progress((idx + 1) / len(scan_universe))
                    continue

                df_d = fetch_dhan_daily_history(sid, dhan_access_token, years=daily_years)
                if df_d is not None and not df_d.empty:
                    cmp_to_use = live_cmp if live_cmp is not None else float(df_d['Close'].iloc[-1])
                    zones = detect_demand_zones(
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

                time.sleep(0.08)
                progress.progress((idx + 1) / len(scan_universe))

            status.success(f"Daily Scan Complete! Found {len(daily_hits)} untested Daily Demand Zones.")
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
            height=460
        )

        col_d1, col_d2 = st.columns(2)
        with col_d1:
            st.download_button(
                "📥 Download Daily DZ CSV",
                data=df_d_show[view_cols].to_csv(index=False).encode('utf-8'),
                file_name=f"Dhan_Daily_DZ_{datetime.now().strftime('%Y-%m-%d')}.csv",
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
        st.info("Enter your Dhan credentials in the sidebar and click **'🚀 Scan Daily Demand Zones'**.")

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
            st.error("Please enter your **Dhan Client ID** and **Dhan Access Token** in the left sidebar first.")
        else:
            scan_universe = mapped_stocks[:max_stocks]
            sec_ids = [sid for _, sid in scan_universe]
            
            with st.spinner("Fetching live LTP quotes from DhanHQ MarketFeed..."):
                ltp_map = fetch_dhan_ltp_batch(sec_ids, dhan_client_id, dhan_access_token)

            progress = st.progress(0.0)
            status = st.empty()
            m125_hits = []

            for idx, (sym, sid) in enumerate(scan_universe):
                status.text(f"125m Scan [{idx+1}/{len(scan_universe)}]: NSE:{sym}...")
                live_cmp = ltp_map.get(sid)

                if live_cmp is not None and live_cmp <= min_cmp:
                    progress.progress((idx + 1) / len(scan_universe))
                    continue

                df_125 = fetch_dhan_125m_history(sid, dhan_access_token, days=m125_days)
                if df_125 is not None and not df_125.empty:
                    cmp_to_use = live_cmp if live_cmp is not None else float(df_125['Close'].iloc[-1])
                    zones = detect_demand_zones(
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

                time.sleep(0.08)
                progress.progress((idx + 1) / len(scan_universe))

            status.success(f"125-Min Scan Complete! Found {len(m125_hits)} untested 125m Demand Zones.")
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
            height=460
        )

        col_m1, col_m2 = st.columns(2)
        with col_m1:
            st.download_button(
                "📥 Download 125m DZ CSV",
                data=df_125_show[view_cols].to_csv(index=False).encode('utf-8'),
                file_name=f"Dhan_125m_DZ_{datetime.now().strftime('%Y-%m-%d')}.csv",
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
        st.info("Enter your Dhan credentials in the sidebar and click **'⚡ Scan 125-Min Demand Zones'**.")
