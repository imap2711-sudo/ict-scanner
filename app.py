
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
from urllib.parse import urlparse, parse_qs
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
# DHANHQ API-KEY AUTHENTICATION (API Key & Secret Only)
# Recommended for GitHub / Streamlit Cloud: add DHAN_CLIENT_ID, DHAN_API_KEY, DHAN_API_SECRET in Streamlit Secrets.
# For strictly local Windows PC runs, save them once from the sidebar (stored in .dhan_credentials.json)
# or fill the three DEFAULT_DHAN_* constants below.
# -------------------------------------------------------------
DEFAULT_DHAN_CLIENT_ID = ""
DEFAULT_DHAN_API_KEY = ""
DEFAULT_DHAN_API_SECRET = ""
CREDS_FILE = ".dhan_credentials.json"  # kept outside CACHE_ROOT so "Clear cache" does not wipe saved keys/session


def _read_st_secret(*names):
    """Safely reads a credential from st.secrets (supports top-level keys or a [dhan] section)."""
    try:
        secrets_obj = st.secrets
        for nm in names:
            if nm in secrets_obj and str(secrets_obj[nm]).strip():
                return str(secrets_obj[nm]).strip()
        if "dhan" in secrets_obj:
            dhan_sec = secrets_obj["dhan"]
            for nm in names:
                if nm in dhan_sec and str(dhan_sec[nm]).strip():
                    return str(dhan_sec[nm]).strip()
    except Exception:
        pass
    return ""


def _is_token_expired(expiry_str):
    """Returns True if expiry_str parses to a past IST timestamp (with a 5-min safety buffer)."""
    if not expiry_str or not str(expiry_str).strip():
        return False
    try:
        exp_ts = pd.to_datetime(str(expiry_str).strip())
        if exp_ts.tzinfo is not None:
            exp_ts = exp_ts.tz_convert(IST).tz_localize(None)
        return exp_ts <= (get_ist_now() + timedelta(minutes=5))
    except Exception:
        return False


def extract_token_id(raw_input):
    """Extracts tokenId whether the user pastes the full redirect URL or just the raw tokenId."""
    txt = str(raw_input or "").strip()
    if not txt:
        return ""
    if "tokenId=" in txt or "tokenid=" in txt.lower() or txt.startswith(("http://", "https://")):
        parsed = urlparse(txt)
        qs = parse_qs(parsed.query)
        for k, vals in qs.items():
            if k.lower() == "tokenid" and vals and vals[0].strip():
                return vals[0].strip()
        # Handle fragments or bare query strings like "tokenId=abc&foo=bar"
        for part in txt.replace("#", "?").split("?"):
            for kv in part.split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    if k.strip().lower() == "tokenid" and v.strip():
                        return v.strip()
    return txt


def load_api_key_state():
    """Loads API Key credentials (priority: local file > Streamlit Secrets > env vars > inline defaults)
    and restores any non-expired session token previously issued by API Key OAuth."""
    disk = {}
    if os.path.exists(CREDS_FILE):
        try:
            with open(CREDS_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                disk = loaded
        except Exception:
            pass

    def _pick(disk_key, secret_names, env_name, default_val):
        if str(disk.get(disk_key, "")).strip():
            return str(disk[disk_key]).strip(), "local file"
        sec = _read_st_secret(*secret_names)
        if sec:
            return sec, "Streamlit Secrets"
        env_v = os.environ.get(env_name, "").strip()
        if env_v:
            return env_v, "environment"
        if str(default_val).strip():
            return str(default_val).strip(), "code defaults"
        return "", ""

    cid, src_cid = _pick("client_id", ("DHAN_CLIENT_ID", "client_id"), "DHAN_CLIENT_ID", DEFAULT_DHAN_CLIENT_ID)
    akey, src_ak = _pick("api_key", ("DHAN_API_KEY", "api_key", "app_id"), "DHAN_API_KEY", DEFAULT_DHAN_API_KEY)
    asec, src_as = _pick("api_secret", ("DHAN_API_SECRET", "api_secret", "app_secret"), "DHAN_API_SECRET", DEFAULT_DHAN_API_SECRET)

    # Restore OAuth session token only if saved for this API key and not expired
    sess_tok = str(disk.get("session_token", "") or disk.get("access_token", "")).strip()
    expiry = str(disk.get("token_expiry", "")).strip()
    if sess_tok and _is_token_expired(expiry):
        sess_tok = ""
        expiry = ""

    sources = sorted({s for s in (src_cid, src_ak, src_as) if s})
    return {
        "client_id": cid,
        "api_key": akey,
        "api_secret": asec,
        "session_token": sess_tok,
        "token_expiry": expiry,
        "source": ", ".join(sources) if sources else "none"
    }


def save_api_key_state(client_id="", api_key="", api_secret="", session_token="", token_expiry=""):
    payload = {
        "client_id": str(client_id).strip(),
        "api_key": str(api_key).strip(),
        "api_secret": str(api_secret).strip(),
        "session_token": str(session_token).strip(),
        "token_expiry": str(token_expiry).strip(),
        "updated_at": get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST")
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
    """Step 1 of DhanHQ v2 API Key Login: returns (login_url, consent_id, error_msg)."""
    cid = str(client_id).strip()
    ak = str(api_key).strip()
    asec = str(api_secret).strip()
    if not (cid and ak and asec):
        return None, None, "Please enter your Dhan Client ID, API Key, and API Secret."
    url = f"https://auth.dhan.co/app/generate-consent?client_id={cid}"
    headers = {"app_id": ak, "app_secret": asec}
    try:
        res = SESSION.post(url, headers=headers, timeout=(5, 15))
        data = res.json() if res.content else {}
        consent_id = data.get("consentAppId") or data.get("consentId")
        if res.status_code == 200 and consent_id:
            login_url = f"https://auth.dhan.co/login/consentApp-login?consentAppId={consent_id}"
            return login_url, consent_id, None
        return None, None, f"Dhan API Key auth error (HTTP {res.status_code}): {data or res.text[:200]}"
    except Exception as e:
        return None, None, f"Consent request failed: {e}"


def dhan_consume_consent(raw_token_or_url, api_key, api_secret):
    """Step 3 of DhanHQ v2 API Key Login: exchanges tokenId (or full redirect URL) for a 24h session token."""
    tid = extract_token_id(raw_token_or_url)
    ak = str(api_key).strip()
    asec = str(api_secret).strip()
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
                    "expiry": str(data.get("expiryTime") or "").strip()
                }, None
            last_err = f"HTTP {res.status_code}: {data or res.text[:200]}"
        except Exception as e:
            last_err = str(e)
    return None, f"API Key login exchange failed ({last_err})"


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
        self.auth_errors = 0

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


# -------------------------------------------------------------
# IST MARKET CLOCK & PERSISTENT INCREMENTAL CACHE
# -------------------------------------------------------------
CACHE_ROOT = "dhan_market_cache"
DAILY_CACHE_DIR = os.path.join(CACHE_ROOT, "daily")
INTRA25_CACHE_DIR = os.path.join(CACHE_ROOT, "intraday_25m")
INTRA5_CACHE_DIR = os.path.join(CACHE_ROOT, "intraday_5m")
INTRA1_CACHE_DIR = os.path.join(CACHE_ROOT, "intraday_1m")
SYNC_FILE = os.path.join(CACHE_ROOT, "sync_meta.json")
_KIND_DIR = {"daily": DAILY_CACHE_DIR, "i25": INTRA25_CACHE_DIR, "i5": INTRA5_CACHE_DIR, "i1": INTRA1_CACHE_DIR}

for d in _KIND_DIR.values():
    os.makedirs(d, exist_ok=True)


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
    return cnt(DAILY_CACHE_DIR), cnt(INTRA25_CACHE_DIR), cnt(INTRA5_CACHE_DIR), cnt(INTRA1_CACHE_DIR)


def export_cache_bundle_bytes():
    bundle = {"daily": {}, "intraday_25m": {}, "intraday_5m": {}, "intraday_1m": {}}
    for key, folder in [("daily", DAILY_CACHE_DIR), ("intraday_25m", INTRA25_CACHE_DIR), ("intraday_5m", INTRA5_CACHE_DIR), ("intraday_1m", INTRA1_CACHE_DIR)]:
        for fname in os.listdir(folder):
            if fname.endswith(".pkl"):
                df = _load_cached_df(os.path.join(folder, fname))
                if df is not None:
                    bundle[key][fname] = df
    return gzip.compress(pickle.dumps(bundle))


def import_cache_bundle_bytes(compressed_bytes):
    bundle = pickle.loads(gzip.decompress(compressed_bytes))
    restored = 0
    for key, folder in [("daily", DAILY_CACHE_DIR), ("intraday_25m", INTRA25_CACHE_DIR), ("intraday_5m", INTRA5_CACHE_DIR), ("intraday_1m", INTRA1_CACHE_DIR)]:
        for fname, df in bundle.get(key, {}).items():
            if isinstance(df, pd.DataFrame) and not df.empty:
                existing = _load_cached_df(os.path.join(folder, fname))
                if existing is not None:
                    df = pd.concat([existing, df])
                _save_cached_df(df, os.path.join(folder, fname))
                restored += 1
    return restored


# -------------------------------------------------------------
# DHAN 5x INTRADAY LEVERAGE LIST (snapshot from Dhan's margin list, 2026-11-29)
# Upload a fresh copy of Dhan's list from the sidebar to update it.
# -------------------------------------------------------------
LEVERAGE_5X_STOCKS = """
360ONE 3MINDIA 63MOONS AADHARHFC AARTIDRUGS AARTIIND AARTIPHARM AAVAS ABB ABBOTINDIA ABCAPITAL ABDL
ABFRL ABLBL ABREL ABSLAMC ACC ACE ACEVECTOR ACI ACMESOLAR ACUTAAS ADANIENSOL ADANIENT ADANIGREEN
ADANIPORTS ADANIPOWER ADFFOODS ADOR ADVAIT ADVENZYMES AEGISLOG AEGISVOPAK AEQUS AEROFLEX AETHER
AFCONS AFFLE AGARWALEYE AGI AGIIL AHLUCONT AIAENG AIIL AJANTPHARM AJAXENGG AJMERA AKUMS ALEMBICLTD
ALGOQUANT ALIVUS ALKEM ALKYLAMINE ALLCARGO ALOKINDS AMAGI AMBER AMBUJACEM AMRUTANJAN ANANDRATHI
ANANTRAJ ANDHRSUGAR ANGELONE ANTHEM ANUP ANURAS AONESTEELS APARINDS APCOTEXIND APLAPOLLO APLLTD
APOLLO APOLLOHOSP APOLLOPIPE APOLLOTYRE APTUS ARDEE ARE&M ARFIN ARIS ARKADE ARMANFIN ARSSBL
ARTEMISMED ARVIND ARVINDFASN ARVSMART ASAHIINDIA ASALCBR ASHAPURMIN ASHIANA ASHOKA ASHOKLEY
ASIANPAINT ASKAUTOLTD ASTERDM ASTRAL ASTRAMICRO ASTRAZEN ATGL ATHERENERG ATLANTAELE ATUL ATULAUTO
AUBANK AUGMONT AURIONPRO AUROPHARMA AURUM AVALON AVANTEL AVANTIFEED AVL AWFIS AWL AXISBANK AXISCADES
AYE AZAD BAJAJ-AUTO BAJAJCON BAJAJELEC BAJAJFINSV BAJAJHCARE BAJAJHFL BAJAJHIND BAJAJHLDNG BAJEL
BAJFINANCE BALAMINES BALKRISIND BALMLAWRIE BALRAMCHIN BALUFORGE BANARISUG BANCOINDIA BANDHANBNK
BANKBARODA BANKINDIA BANSALWIRE BASF BATAINDIA BAYERCROP BBL BBOX BBTC BDL BECTORFOOD BEL BELRISE
BEML BENGALASM BEPL BERGEPAINT BHARATCOAL BHARATFORG BHARTIARTL BHARTIHEXA BHEL BIKAJI BIOCON
BIRLACORPN BLACKBUCK BLEL BLKASHYAP BLS BLSE BLUEDART BLUEJET BLUESTARCO BLUESTONE BOMDYEING BOROLTD
BORORENEW BOSCH-HCIL BOSCHLTD BPCL BRIGADE BRITANNIA BSE BSOFT BUILDPRO CAMPUS CAMS CANBK CANFINHOME
CANHLIFE CANTABIL CAPACITE CAPILLARY CAPLIPOINT CARBORUNIV CARERATING CARRARO CARTRADE CARYSIL
CASTROLIND CCAVENUE CCL CDSL CEATLTD CEIGALL CELLO CEMPRO CENTRALBK CENTUM CENTURYPLY CERA CESC CGCL
CGPOWER CHALET CHAMBLFERT CHEMPLASTS CHENNPETRO CHOICEIN CHOLAFIN CHOLAHLDNG CIEINDIA CIPLA CLEAN
CLEANMAX CLSEL CMLL CMPDI CMRGREEN CMSINFO COALINDIA COCHINSHIP COCKERILL COFORGE COHANCE COLPAL
CONCOR CONCORDBIO CORDELIA COROMANDEL CORONA COSMOFIRST CPPLUS CRAFTSMAN CRAMC CREDITACC CRISIL
CRIZAC CROMPTON CSBBANK CUB CUMMINSIND CYIENT CYIENTDLM DABUR DALBHARAT DALMIASUG DAMCAPITAL
DATAMATICS DATAPATTNS DBCORP DBL DBREALTY DCBBANK DCMSHRIRAM DCW DCXINDIA DDEVPLSTIK DECNGOLD DEEDEV
DEEPA DEEPAKFERT DEEPAKNTR DEEPINDS DELHIVERY DEVYANI DHAMPURSUG DHANUKA DHOOTTRANS DIAMONDYD
DIFFNKG DIVGIITTS DIVISLAB DIXON DLF DLINKINDIA DMART DODLA DOLLAR DOMS DREDGECORP DRREDDY
DYNAMATECH EASEMYTRIP EBGNG ECLERX EDELWEISS EFCIL EICHERMOT EIDPARRY EIEL EIHOTEL EIMCOELECO EKC
ELANTAS ELECON ELECTCAST ELEVATE ELGIEQUIP ELLEN EMAMILTD EMBDL EMCURE EMIL EMMVEE EMSLIMITED
ENDURANCE ENGINERSIN ENRIN ENTERO EPACK EPACKPEB EPIGRAL EPL EQUITASBNK ERIS ESABINDIA ESCORTS
ETERNAL ETHOSLTD EUREKAFORB EVEREADY EVONILE EXIDEIND EXPLEOSOL FACT FCL FDC FEDERALBNK FEDFINA
FIEMIND FILATEX FINCABLES FINEORG FINPIPE FIRSTCRY FIVESTAR FLAIR FLUOROCHEM FMGOETZE FORCEMOT
FORTIS FOSECOIND FRACTAL FSL FUSION GABRIEL GAEL GAIL GAJA GALAPREC GALAXYSURF GALLANTT GANDHAR
GANECOS GANESHHOU GARFIBRES GARUDA GATEWAY GCSL GENUSPOWER GEOJITFSL GESHIP GHCL GHCLTEXTIL GICRE
GILLETTE GIPCL GKENERGY GKSL GLAND GLASSWALL GLAXO GLENMARK GLOBUSSPR GMBREW GMDCLTD GMMPFAUDLR
GMRAIRPORT GMRP&UI GNA GNFC GOCLCORP GOCOLORS GODAVARIB GODFRYPHLP GODIGIT GODREJAGRO GODREJCP
GODREJIND GODREJPROP GOKEX GOKULAGRO GOLDIAM GOODLUCK GOPAL GPIL GPPL GRANULES GRAPHITE GRASIM
GRAUWEIL GRAVITA GREAVESCOT GREENLAM GREENPANEL GREENPLY GREENPOWER GRINDWELL GRINFRA GRMOVER GROWW
GRSE GRWRHITECH GSFC GSPCROP GUFICBIO GUJALKALI GUJENERGY GUJTHEM GULFOILLUB GVPIL GVT&D HAL
HAPPSTMNDS HAPPYFORGE HARIOMPIPE HARSHA HATHWAY HATSUN HAVELLS HAWKINCOOK HBLENGINE HCC HCG HCLTECH
HDBFS HDFCAMC HDFCBANK HDFCLIFE HEGAM HEIDELBERG HEMIPROP HERITGFOOD HEROMOTOCO HEXT HGINFRA HIKAL
HINDALCO HINDCOPPER HINDOILEXP HINDPETRO HINDUNILVR HINDZINC HITECH HNDFDS HOMEFIRST HONASA HONAUT
HORIZONIND HPL HSCL HUDCO HUHTAMAKI HYUNDAI IBULLSLTD ICICIAMC ICICIBANK ICICIGI ICICILIFE ICIL ICRA
IDBI IDEA IDEAFORGE IDFCFIRSTB IEX IFBIND IFCI IGARASHI IGIL IGL IGPL IIFL IIFLCAPS IKS IMAGICAA
IMFA INA INDGN INDHOTEL INDIACEM INDIAMART INDIANB INDIANHUME INDIASHLTR INDIGO INDIGOPNTS INDIQUBE
INDNIPPON INDOBORAX INDOCO INDOMIM INDRAMEDCO INDUSINDBK INDUSTOWER INFY INGERRAND INNOVACAP
INOXGREEN INOXINDIA INOXWIND INTELLECT INTERARCH IOB IOC IOLCP IONEXCHANG IPCALAB IPL IRB IRCON
IRCTC IREDA IRFC ISGEC ITC ITCHOTELS ITDC ITI IVALUE IXIGO J&KBANK JAGRAN JAGSNPHARM JAIBALAJI
JAICORPLTD JAINREC JAMNAAUTO JASH JAYNECOIND JBMA JGCHEM JINDALSAW JINDALSTEL JINDRILL JINDWORLD
JIOFIN JISLJALEQS JKCEMENT JKIL JKLAKSHMI JKPAPER JKTYRE JLHL JMFINANCIL JNPR JPL JPPOWER JSFB JSL
JSLL JSWCEMENT JSWDULUX JSWENERGY JSWHL JSWINFRA JSWSTEEL JTEKTINDIA JUBLFOOD JUBLINGREA JUBLPHARMA
JUNIPER JUSTDIAL JWL JYOTHYLAB JYOTICNC KAJARIACER KALAMANDIR KALPATARU KALYANKJIL KAMAHOLD KANOHAR
KANSAINER KARURVYSYA KAYNES KCP KDDL KEC KEI KENNAMET KFINTECH KHAZANCHI KIMS KINGFA KIOCL KIRIINDUS
KIRLFER KIRLOSBROS KIRLOSENG KIRLOSIND KIRLPNU KISSHT KITEX KLBRENG-B KMCSHIL KMEW KNACK KNRCON
KOLTEPATIL KOTAKBANK KOVAI KPIGREEN KPIL KPITTECH KPL KPRMILL KRBL KRISHANA KRISHNADEF KRN KROSS
KRSNAA KSB KSCL KSHINTL KSL KTKBANK KUSUMGAR KWIL LALITHAA LALPATHLAB LANDMARK LAOPALA LASERPOWER
LATENTVIEW LAURUSLABS LCL LEAPIND LEMONTREE LENSKART LGBBROSLTD LGEINDIA LICHSGFIN LICI LINCOLN
LINDEINDIA LLOYDSENGG LLOYDSENT LLOYDSME LMW LODHA LT LTF LTFOODS LTM LTTS LUMAXIND LUMAXTECH LUMINO
LUPIN LUXIND LXCHEM M&M M&MFIN MAHABANK MAHLIFE MAHLOG MAHSCOOTER MAHSEAMLES MAITHANALL MANAKCOAT
MANALIPETC MANAPPURAM MANGLMCEM MANINDS MANINFRA MANIPALHOS MANKIND MANORAMA MANYAVAR MAPMYINDIA
MARICO MARINE MARKSANS MARUTI MASFIN MASTEK MAXESTATES MAXHEALTH MAYURUNIQ MAZDOCK MBAPL MBEL MCX
MEDANTA MEDIASSIST MEDPLUS MEESHO METROBRAND METROPOLIS MFSL MGL MHRIL MIDHANI MINDACORP MMTC
MOBIKWIK MOIL MOL MOLBIO MOLDTKPAC MONARCH MONEYVIEW MONTECARLO MOSCHIP MOTHERSON MOTILALOFS
MOTISONS MPHASIS MPIMANIPAL MPSLTD MRF MRPL MSTCLTD MSUMI MTNL MUFIN MUKANDLTD MUTHOOTFIN MUTHOOTMF
MVELECTRO NAM-INDIA NATCOPHARM NATIONALUM NAUKRI NAVA NAVINFLUOR NAVKARCORP NAVNETEDUL NAZARA NBCC
NCC NELCO NEOGEN NEPHROPLUS NESCO NESTLEIND NETWEB NETWORK18 NEULANDLAB NEWGEN NFL NH NHPC NIACL
NIITMTS NILKAMAL NIRLON NITCO NITINSPIN NIVABUPA NLCINDIA NMDC NOCIL NORTHARC NPST NRBBEARING NSDL
NSE NSLNISP NTPC NTPCGREEN NUVAMA NUVOCO NYKAA OBEROIRLTY OFSS OIL OLAELEC OLECTRA ONEPOINT
ONESOURCE ONGC OPTIEMUS ORCHPHARMA ORIENTCEM ORIENTELEC ORIENTHOT ORISSAMINE ORKLAINDIA OSWALPUMPS
PACEDIGITK PAGEIND PAISALO PANAMAPET PARADEEP PARAGMILK PARAS PARKHOSPS PARKHOTELS PATANJALI
PATELENG PAYTM PCBL PCJEWELLER PDSL PENIND PERNIASPOP PERSISTENT PETRONET PFC PFIZER PFOCUS PFS PGEL
PGHH PGHL PGIL PHOENIXLTD PICCADIL PIDILITIND PIIND PILANIINVS PINELABS PIRAMALFIN PITTIENG PIXTRANS
PNB PNBGILTS PNBHOUSING PNCINFRA PNGJL PNGSREVA POCL POLICYBZR POLYCAB POLYMED POLYPLEX POONAWALLA
POWERGRID POWERICA POWERINDIA POWERMECH PPLPHARMA PRAJIND PRAKASH PRECWIRE PREMEXPLN PREMIERENE
PRESTIGE PRICOLLTD PRINCEPIPE PRIVISCL PROTEAN PRSMJOHNSN PRUDENT PSB PSPPROJECT PTC PTCIL PURVA
PVRINOX PWL QPOWER QUESS RACLGEAR RADICO RAILTEL RAIN RAINBOW RAJRATAN RALLIS RAMCOCEM RAMCOIND
RAMRAT RANEHOLDIN RATEGAIN RATNAMANI RATNAVEER RAYMOND RAYMONDLSL RAYMONDREL RBA RBLBANK RCF RECLTD
REDINGTON REDTAPE REFEX RELAXO RELIANCE RELIGARE RENTOMOJO RENUKA REPCOHOME RESPONIND RHIM RIIL
RISHABH RITES RKFORGE RML ROLEXRINGS ROSSARI ROSSTECH ROUTE RPEL RPGLIFE RPOWER RPTECH RRKABEL RSL
RSYSTEMS RTNINDIA RTNPOWER RUBICON RUNWALENTR RUSTOMJEE RVNL SAATVIKGL SAFARI SAGILITY SAIL SAILIFE
SAIPARENT SAKSOFT SAMBHV SAMHI SAMMAANCAP SANATHAN SANDHAR SANDUMA SANGAMIND SANGHVIMOV SANOFI
SANOFICONR SANSERA SANSTAR SAPPHIRE SARDAEN SAREGAMA SATIN SBC SBCL SBFC SBICARD SBIFUNDS SBILIFE
SBIN SCHAEFFLER SCHNEIDER SCI SDBL SEAMECLTD SEDEMAC SEIL SENCO SENORES SERVOTECH SETL SFL SGFIN
SGMART SHADOWFAX SHAILY SHAKTIPUMP SHANKESH SHANTIGEAR SHANTIGOLD SHARDACROP SHARDAMOTR SHAREINDIA
SHILCTECH SHILPAMED SHIPROCKET SHK SHOPERSTOP SHREECEM SHREEJISPG SHRINGARMS SHRIPISTON SHRIRAMFIN
SHRIRAMPPS SHYAMMETL SIEMENS SIGNATURE SINDHUTRAD SIRCA SIS SIYSIL SJS SJVN SKFINDIA SKFINDUS
SKIPPER SKYGOLD SKYWAYS SMARTWORKS SMCGLOBAL SMLMAH SMSPHARMA SOBHA SOLARA SOLARINDS SOMANYCERA
SONACOMS SONATSOFTW SOTL SOUTHBANK SPAL SPANDANA SPARC SPIC SPLPETRO SPMLINFRA SPORTKING SRF
SSRETAIL SSWL STAR STARCEMENT STARHEALTH STEAMHOUSE STEELCAS STEELXIND STOVEKRAFT STUDDS STYL
STYLAMIND STYLEBAAZA STYRENIX SUBROS SUDARSCHEM SUDEEPPHRM SULA SUMICHEM SUNDARMFIN SUNDRMFAST
SUNFLAG SUNPHARMA SUNTECK SUNTV SUPRAJIT SUPREMEIND SUPRIYA SURYAROSNI SURYODAY SUVEN SUZLON
SWANCORP SWARAJENG SWIGGY SWSOLAR SYMBIOTEC SYMPHONY SYNCOMF SYNGENE SYRMA TAJGVK TALBROAUTO TANLA
TARC TARIL TARSONS TASTYBITE TATACAP TATACHEM TATACOMM TATACONSUM TATAELXSI TATAINVEST TATAPOWER
TATASTEEL TATATECH TATVA TBOTEK TCI TCPLPACK TCS TDPOWERSYS TEAMLEASE TECHM TECHNOCRAF TECHNOE TEGA
TEJASNET TEMPSENS TENNIND TEXRAIL TFCILTD THANGAMAYL THELEELA THERMAX THOMASCOOK THYROCARE TI TIIL
TIINDIA TIMETECHNO TIMEX TIMKEN TINNARUBR TIPSMUSIC TIRUMALCHM TITAGARH TITAN TMB TMCV TMPV
TORNTPHARM TORNTPOWER TRANSRAILL TRAVELFOOD TRENT TRIDENT TRITURBINE TRIVENI TRUALT TSFINV
TTKPRESTIG TTML TVSHLTD TVSMOTOR TVSSCS TVSSRICHAK UBL UCOBANK UDS UFLEX UGROCAP UJJIVANSFB
ULTRACEMCO UNICHEMLAB UNIMECH UNIONBANK UNIPARTS UNITDSPR UNIVCABLES UNOMINDA UPL URBANCO USHAMART
UTIAMC UTKARSHBNK UTLSOLAR V2RETAIL VADILALIND VAIBHAVGBL VAML VARMORA VARROC VBL VEDL VEDPOWER
VEEDOL VENKEYS VENTIVE VENUSPIPES VESUVIUS VGUARD VIJAYA VIKRAMSOLR VIKRAN VIMTALABS VINATIORGA
VINCOFE VIPIND VISHNU VIYASH VMART VMM VOGL VOLTAMP VOLTAS VRLLOG VSSL VSTIND VSTTILLERS VTL
WAAREEENER WAAREERTL WABAG WAKEFIT WELCORP WELENT WELSPLSOL WELSPUNLIV WENDT WESTLIFE WEWORK WHEELS
WHIRLPOOL WINDLAS WINDMACHIN WIPRO WOCKPHARMA WONDERLA WPIL WSTCSTPAPR XPROINDIA YASHO YATHARTH
YESBANK ZEEL ZENSARTECH ZENTEC ZFCVINDIA ZOTA ZYDUSLIFE ZYDUSWELL
""".split()
LEVERAGE_5X_ETFS = """
ABGSEC ABSLBANETF ABSLLIQUID ABSLNN50ET ALPHA ALPHAETF ALPL30IETF AONELIQUID AONENIFTY AONETOTAL
AUTOBEES AUTOIETF BANK10ADD BANKADD BANKBEES BANKBETA BANKBETF BANKETF BANKIETF BANKNIFTY1 BANKPSU
BBETF0432 BBNPNBETF BBNPPGOLD BFSI BNKETFAXIS BSE500IETF BSLGOLDETF BSLNIFTY BSLSENETFG CASHIETF
CHEMICAL COMMOIETF CONS CONSUMAXIS CONSUMBEES CONSUMER CONSUMIETF CPSEETF DEFENCE DIVOPPBEES
EBANKNIFTY EBBETF0430 EBBETF0431 EBBETF0433 ECAPINSURE EGOLD EMULTIMQ ENERGY EQUAL200 EQUAL50
EQUAL50ADD ESG ESILVER EVIETF EVINDIA FINIETF FMCGIETF GILT10BETA GILT5BETA GILT5YBEES GOLD1 GOLD360
GOLDADD GOLDAXIS GOLDBEES GOLDBETA GOLDCASE GOLDETF GOLDIETF GROWWDEFNC GROWWEV GROWWGOLD GROWWHOSPI
GROWWLIQID GROWWLOVOL GROWWMOM50 GROWWN200 GROWWNET GROWWNIFTY GROWWPOWER GROWWRAIL GROWWSLVR
GSEC10ABSL GSEC10IETF GSEC10YEAR GSEC5IETF HDFCBSE500 HDFCGOLD HDFCGROWTH HDFCLIQUID HDFCLOWVOL
HDFCMID150 HDFCMOMENT HDFCNEXT50 HDFCNIF100 HDFCNIFBAN HDFCNIFIT HDFCNIFTY HDFCPSUBK HDFCPVTBAN
HDFCQUAL HDFCSENSEX HDFCSILVER HDFCSML250 HDFCVALUE HEALTHADD HEALTHAXIS HEALTHIETF HEALTHY
HNGSNGBEES ICICIB22 IDFSENSEXE INFRABEES INFRAIETF INTERNET IT ITADD ITAXIS ITBEES ITBETA ITETF
ITIETF IVZINGOLD IVZINNIFTY JUNIORBEES LICMFGOLD LICNETFGSC LICNETFN50 LICNETFSEN LICNFNHGP
LICNMID100 LIQGRWBEES LIQUID LIQUID1 LIQUIDADD LIQUIDBEES LIQUIDBETF LIQUIDCASE LIQUIDETF LIQUIDIETF
LIQUIDPLUS LIQUIDSBI LIQUIDSHRI LOWVOL LOWVOL1 LOWVOLIETF LTGILTBEES LTGILTCASE MAFANG MAKEINDIA
METAL METALIETF MID150 MID150BEES MID150CASE MIDCAP MIDCAPBETA MIDCAPETF MIDCAPIETF MIDQ50ADD
MIDSELIETF MIDSMALL MNC MOALPHA50 MOCAPITAL MODEFENCE MOGOLD MOGSEC MOHEALTH MOINFRA MOLOWVOL MOM100
MOM30IETF MOM50 MOMENTUM MOMENTUM50 MOMGF MOMIDMTM MOMMIDCAP MOMOMENTUM MON100 MON50EQUAL MONEXT50
MONIFTY500 MOPSE MOQUALITY MOREALTY MOSILVER MOSMALL250 MOTOUR MOVALUE MSCIINDIA MULTICAP NETF
NEXT30ADD NEXT50 NEXT50BETA NEXT50IETF NIF100BEES NIF100IETF NIFTY1 NIFTY100EW NIFTYADD NIFTYAXIS
NIFTYBEES NIFTYBETA NIFTYBETF NIFTYCASE NIFTYETF NIFTYIETF NIFTYQLITY NV20 NV20BEES NV20IETF OILIETF
PHARMABEES PSUBANK PSUBANKADD PSUBNKBEES PSUBNKIETF PVTBANIETF PVTBANKADD QGOLDHALF QNIFTY
QUAL30IETF QUALITY30 SBI10YGILT SBIBANKNIF SBICONS SBIEQLWT50 SBIGOLD SBIIT SBILIQETF SBINEXT50
SBINIFTY50 SBIPSUBNK SBIPVTBNK SBIQUALITY SBISENSEX SBISILVER SELECTIPO SENSEX1 SENSEXADD SENSEXAXIS
SENSEXBEES SENSEXBETA SENSEXETF SENSEXIETF SETFBSE100 SETFSN50 SHARIABEES SILVER SILVER1 SILVERADD
SILVERAG SILVERAXIS SILVERBEES SILVERBETA SILVERCASE SILVERIETF SMALLCAP SML100CASE SNXT30BEES
SNXT50BEES SNXT50BETA TATAGOLD TATSILV TECH TNIDETF TOP100CASE TOP10ADD TOP15IETF UNIONGOLD
VAL30IETF VALUEAXIS
""".split()

LEVERAGE_FILE = "dhan_leverage_5x.json"  # kept outside the price cache so "Clear cache" does not delete it
UNIVERSE_5X = "5x Leverage Stocks (Dhan Intraday)"


def parse_leverage_list(text):
    """Parses Dhan's margin-list table (copied from the website) -> (stocks, etfs) with 5x intraday leverage."""
    stocks, etfs = set(), set()
    for ln in text.splitlines():
        p = [x.strip() for x in ln.split("\t")]
        if len(p) >= 5 and p[0].isdigit() and p[3].replace(" ", "").lower() == "5x":
            (stocks if p[2].startswith("INE") else etfs).add(p[1].upper())
    return sorted(stocks), sorted(etfs)


def load_leverage_lists():
    try:
        with open(LEVERAGE_FILE) as f:
            d = json.load(f)
        if d.get("stocks"):
            return d["stocks"], d.get("etfs", [])
    except Exception:
        pass
    return LEVERAGE_5X_STOCKS, LEVERAGE_5X_ETFS

# -------------------------------------------------------------
# 1. NSE UNIVERSE & DHAN MAPPING
#    (cached functions RAISE on failure so a failed download is never cached for 24h)
# -------------------------------------------------------------
SCRIP_MASTER_CACHE = os.path.join(CACHE_ROOT, "scrip_master_nse_eq.json")


@st.cache_data(ttl=86400, show_spinner="Loading Dhan scrip master...")
def _fetch_scrip_master():
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        res = requests.get("https://images.dhan.co/api-data/api-scrip-master.csv", headers=headers, timeout=(6, 20))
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
        sid_num = pd.to_numeric(df['SEM_SMST_SECURITY_ID'], errors='coerce')
        df = df[sid_num.notna()].copy()
        df['SID'] = sid_num.loc[df.index].astype('int64').astype(str)
        df = df[(df['SYM'] != "") & (df['SYM'] != "NAN")].drop_duplicates('SYM')
        mapping = dict(zip(df['SYM'], df['SID']))
        try:
            os.makedirs(CACHE_ROOT, exist_ok=True)
            with open(SCRIP_MASTER_CACHE, "w", encoding="utf-8") as f:
                json.dump(mapping, f)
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


def get_mapped_universe(universe_choice, include_etfs=False):
    dhan_map = get_dhan_scrip_master()
    if universe_choice == UNIVERSE_5X:
        stocks, etfs = load_leverage_lists()
        syms = stocks + (etfs if include_etfs else [])
        return [(sym, dhan_map[sym]) for sym in syms if sym in dhan_map]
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
    int_ids = []
    for sid in security_ids:
        try:
            int_ids.append(int(float(sid)))
        except (ValueError, TypeError):
            continue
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
            "fromDate": curr_start.strftime("%Y-%m-%d 09:00:00"),
            "toDate": curr_end.strftime("%Y-%m-%d 15:35:00")
        }
        j = _post_json("https://api.dhan.co/v2/charts/intraday", headers, payload)
        if j is None:
            if chunks:
                break  # keep valid recent chunks if older history exceeds Dhan's intraday window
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
    df_raw = df_raw[~df_raw.index.duplicated(keep='last')]
    end_t = "15:30" if str(interval) == "1" else "15:29"
    return df_raw.between_time("09:15", end_t)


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


def get_special_session_dates(df, check_start_time=True, min_start_cutoff_hm=(10, 0)):
    """Identifies weekend sessions (e.g., Sunday Diwali Muhurat) and abnormally late-starting special sessions.
    Candles are KEPT in the price series so existing zones touched/broken during Muhurat are still invalidated;
    this date set is used only to block new base formation and new trade entries on those dates."""
    if df is None or df.empty:
        return set()
    idx = df.index
    special = set(idx[idx.weekday >= 5].date)
    if check_start_time:
        cut_mins = min_start_cutoff_hm[0] * 60 + min_start_cutoff_hm[1]
        today_date = get_ist_now().date()
        first_ts_per_day = idx.to_series().groupby(idx.normalize()).first()
        for ts in first_ts_per_day:
            d = ts.date()
            if d != today_date and (ts.hour * 60 + ts.minute) > cut_mins:
                special.add(d)
    return special


def calc_dhan_intraday_charges(qty, entry_price, exit_price, is_short=False, slippage_pct=0.0):
    """Dhan NSE Intraday Equity charges: Brokerage (min ₹20 or 0.03%/leg) + STT (0.025% sell)
    + NSE txn (0.00297%) + SEBI (0.0001%) + Stamp (0.003% buy) + 18% GST + optional slippage."""
    if qty <= 0 or entry_price <= 0 or exit_price <= 0:
        return 0.0
    entry_val = qty * entry_price
    exit_val = qty * exit_price
    buy_val, sell_val = (exit_val, entry_val) if is_short else (entry_val, exit_val)
    turnover = buy_val + sell_val
    brokerage = min(20.0, 0.0003 * buy_val) + min(20.0, 0.0003 * sell_val)
    stt = 0.00025 * sell_val
    exch = 0.0000297 * turnover
    sebi = 0.000001 * turnover
    stamp = 0.00003 * buy_val
    gst = 0.18 * (brokerage + exch + sebi)
    slippage = (max(0.0, float(slippage_pct)) / 100.0) * turnover
    return round(brokerage + stt + exch + sebi + stamp + gst + slippage, 2)


def calc_dhan_delivery_charges(qty, entry_price, exit_price, slippage_pct=0.0):
    """Dhan NSE Equity Delivery charges (multi-day Longs): ₹0 brokerage + STT (0.1% buy & sell)
    + NSE txn (0.00297%) + SEBI (0.0001%) + Stamp (0.015% buy) + 18% GST on txn/SEBI + optional slippage."""
    if qty <= 0 or entry_price <= 0 or exit_price <= 0:
        return 0.0
    buy_val = qty * entry_price
    sell_val = qty * exit_price
    turnover = buy_val + sell_val
    brokerage = 0.0
    stt = 0.001 * turnover
    exch = 0.0000297 * turnover
    sebi = 0.000001 * turnover
    stamp = 0.00015 * buy_val
    gst = 0.18 * (brokerage + exch + sebi)
    slippage = (max(0.0, float(slippage_pct)) / 100.0) * turnover
    return round(brokerage + stt + exch + sebi + stamp + gst + slippage, 2)


def fetch_dhan_125m_incremental(security_id, access_token, req_from_dt, req_to_dt, force_refresh=False):
    df_25, api_called = fetch_dhan_intraday_incremental(
        security_id, access_token, req_from_dt, req_to_dt, interval="25", force_refresh=force_refresh
    )
    if df_25 is None or df_25.empty:
        return None, api_called
    return build_125m_bars(df_25), api_called


def fetch_dhan_1m_for_date(security_id, access_token, target_date):
    """Fetches and caches 1-minute candles for a single trading date to resolve intra-bar look-ahead bias."""
    cache_path = os.path.join(INTRA1_CACHE_DIR, f"{security_id}_{target_date.isoformat()}.pkl")
    cached = _load_cached_df(cache_path)
    if cached is not None:
        return cached, False

    day_start = datetime.combine(target_date, datetime.min.time())
    day_end = datetime.combine(target_date, datetime.max.time())
    df_1m = None
    for attempt in range(3):
        df_1m = _api_fetch_intraday_chunks(security_id, access_token, day_start, day_end, interval="1")
        if df_1m is not None:
            break
        time.sleep(1.2 * (attempt + 1))

    if df_1m is not None and not df_1m.empty:
        if target_date < get_expected_latest_market_date() or not is_market_live_now():
            _save_cached_df(df_1m, cache_path)
        return df_1m, True
    return None, True


def _build_session_bars(df_25, bar_mins):
    """Session-aligned NSE intraday bars built from 25m candles (375m session: 09:15 to 15:30 IST).
    bar_mins=75  -> 5 bars/day: 09:15, 10:30, 11:45, 13:00, 14:15
    bar_mins=125 -> 3 bars/day: 09:15, 11:20, 13:25"""
    if df_25 is None or df_25.empty:
        return None
    ts = df_25.index
    mins = np.asarray(ts.hour * 60 + ts.minute) - (9 * 60 + 15)
    keep = (mins >= 0) & (mins < 375)
    df_25 = df_25[keep]
    mins = mins[keep]
    if df_25.empty:
        return None
    edge = df_25.index.normalize() + pd.to_timedelta(9 * 60 + 15 + (mins // bar_mins) * bar_mins, unit="m")
    out = df_25.groupby(edge).agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
    }).dropna(subset=["Open", "Close"])
    out.index.name = None
    return out


def build_125m_bars(df_25):
    """Session-aligned 125-minute candles: 09:15, 11:20, 13:25 IST."""
    return _build_session_bars(df_25, 125)


def build_75m_bars(df_25):
    """Session-aligned 75-minute candles: 09:15, 10:30, 11:45, 13:00, 14:15 IST."""
    return _build_session_bars(df_25, 75)


# -------------------------------------------------------------
# 3. PATTERN DETECTION (vectorised with numpy; identical rules to the original)
# -------------------------------------------------------------
def extract_all_valid_dz_patterns(df, min_price=60.0, base_ratio_max=0.40,
                                  leg_ratio_min=0.65, bo_pct=0.01, min_move_pct=7.0,
                                  gap_up_pct=0.015, allow_pause=True, is_intraday=False, side="long",
                                  excluded_dates=None):
    """side='long' finds demand zones (rally-base-rally...), side='short' finds supply zones (the mirror image:
    big-body leg-in, small base, then bearish / gap-down leg-out(s) closing below the base)."""
    if df is None or len(df) < 5:
        return []
    short = (side == "short")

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
        is_dir = (c < o) if short else (c > o)      # leg-out direction: bearish for supply, bullish for demand
        std_lo = is_dir & (ratio > leg_ratio_min)
        if short:
            gap_lo = is_dir & ~np.isnan(prev_close) & (o <= prev_close * (1.0 - gap_up_pct))
        else:
            gap_lo = is_dir & ~np.isnan(prev_close) & (o >= prev_close * (1.0 + gap_up_pct))
    is_lo = std_lo | gap_lo

    one = np.zeros(n, dtype=bool)
    two = np.zeros(n, dtype=bool)
    one[3:] = is_lo[3:] & is_base[2:n - 1] & is_leg_in[1:n - 2]
    if n > 4:
        two[4:] = is_lo[4:] & is_base[3:n - 1] & is_base[2:n - 2] & is_leg_in[1:n - 3]

    date_fmt = '%Y-%m-%d %H:%M' if is_intraday else '%Y-%m-%d'
    patterns = []

    bar_dates = df.index.date if excluded_dates else None
    for i in np.flatnonzero(one | two):
        i = int(i)
        if excluded_dates:
            legin_idx_chk = (i - 2) if one[i] else (i - 3)
            if any(bar_dates[k] in excluded_dates for k in range(legin_idx_chk, i + 1)):
                continue
        base_close = c[i - 1]
        is_gap_first = bool(gap_lo[i])

        if one[i]:
            legin_range = rng[i - 2]
            base_edge = l[i - 1] if short else h[i - 1]          # base extreme the leg-out must break
            if short:
                proximal, distal = min(o[i - 1], c[i - 1]), h[i - 1]
            else:
                proximal, distal = max(o[i - 1], c[i - 1]), l[i - 1]
            two_base = False
        else:
            legin_range = rng[i - 3]
            if short:
                base_edge = min(l[i - 1], l[i - 2])
                proximal = min(o[i - 1], c[i - 1], o[i - 2], c[i - 2])
                distal = max(h[i - 1], h[i - 2])
            else:
                base_edge = max(h[i - 1], h[i - 2])
                proximal = max(o[i - 1], c[i - 1], o[i - 2], c[i - 2])
                distal = min(l[i - 1], l[i - 2])
            two_base = True

        effective_legout_range = (
            max(h[i], base_close) - min(l[i], base_close) if is_gap_first else rng[i]
        )
        if legin_range < 0.5 * effective_legout_range:
            continue
        if short:
            if c[i] > (base_edge * (1.0 - bo_pct)):
                continue
        elif c[i] < (base_edge * (1.0 + bo_pct)):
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

        pct_move = (((base_close - c[curr]) if short else (c[curr] - base_close)) / base_close) * 100.0
        if pct_move < min_move_pct:
            continue
        if proximal <= min_price or distal <= min_price:
            continue

        tags = []
        if pause_used:
            tags.append("incl. pause")
        if gap_used:
            tags.append("gap-down" if short else "gap-up")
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
            "base_end_ts": df.index[i - 1],
            "base_date": base_date_str,
            "proximal": float(proximal),
            "distal": float(distal),
            "legout_candles": legout_label,
            "pct_move": round(pct_move, 2),
            "side": side
        })

    return patterns


DZ_AGE_OPTIONS = [
    "All Ages",
    "1 Month Old",
    "2 Months Old",
    "3 Months Old",
    "4 Months Old",
    "5 Months Old",
    "6 Months Old",
    "7 Months Old",
    "8 Months Old",
    "9 Months Old",
    "10 Months Old",
    "11 Months Old",
    "1 Year Old (12 Months)",
    "More than 1 Year Old",
]
DZ_AGE_MONTH_MAP = {
    "1 Month Old": 1,
    "2 Months Old": 2,
    "3 Months Old": 3,
    "4 Months Old": 4,
    "5 Months Old": 5,
    "6 Months Old": 6,
    "7 Months Old": 7,
    "8 Months Old": 8,
    "9 Months Old": 9,
    "10 Months Old": 10,
    "11 Months Old": 11,
    "1 Year Old (12 Months)": 12,
}
DZ_AGE_MODES = [
    "Up to selected age (≤ X mo)",
    "Exact age bucket ((X-1)–X mo)",
    "At least selected age (≥ X mo)",
]


def format_zone_age(age_days):
    """Formats calendar age in days into a compact human-readable label."""
    d = max(0, int(age_days))
    if d < 30:
        return f"{d}d"
    if d <= 365:
        return f"{d / 30.4375:.1f} mo"
    return f"{d / 365.25:.1f} yr"


def filter_df_by_zone_age(df, age_choice, age_mode="Up to selected age (≤ X mo)"):
    """Filters any scanner DataFrame containing `_age_days` by the selected Demand Zone Age option."""
    if df is None or df.empty or age_choice == "All Ages" or "_age_days" not in df.columns:
        return df
    days = pd.to_numeric(df["_age_days"], errors="coerce")
    if age_choice == "More than 1 Year Old":
        return df[days > 365].reset_index(drop=True)
    m = DZ_AGE_MONTH_MAP.get(age_choice)
    if m is None:
        return df
    hi_days = int(round(m * 365.0 / 12.0))
    lo_days = int(round((m - 1) * 365.0 / 12.0))
    if age_mode.startswith("Exact age bucket"):
        if m == 1:
            mask = (days >= 0) & (days <= hi_days)
        else:
            mask = (days > lo_days) & (days <= hi_days)
    elif age_mode.startswith("At least"):
        mask = days >= hi_days
    else:
        mask = days <= hi_days
    return df[mask].reset_index(drop=True)


def detect_live_demand_zones(df, symbol, cmp, min_price=60.0, base_ratio_max=0.40,
                             leg_ratio_min=0.65, bo_pct=0.01, min_move_pct=7.0,
                             gap_up_pct=0.015, buffer_pct=0.0025, allow_pause=True,
                             is_intraday=False):
    if df is None or len(df) < 5 or pd.isna(cmp) or cmp <= min_price:
        return []

    special_dates = get_special_session_dates(df, check_start_time=is_intraday)
    patterns = extract_all_valid_dz_patterns(
        df, min_price, base_ratio_max, leg_ratio_min, bo_pct,
        min_move_pct, gap_up_pct, allow_pause, is_intraday,
        excluded_dates=special_dates
    )
    if not patterns:
        return []

    lows = df['Low'].to_numpy(dtype=float)
    closes = df['Close'].to_numpy(dtype=float)
    today_date = get_ist_now().date()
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

        age_days = max(0, (today_date - p["base_end_ts"].date()).days)
        surviving.append({
            "Gfinance ticket": f"NSE:{symbol}",
            "CMP": round(cmp, 2),
            "Base date": p["base_date"],
            "Zone Age": format_zone_age(age_days),
            "_age_days": age_days,
            "Proximal": round(proximal, 2),
            "Distal": round(distal, 2),
            "Legout candles": p["legout_candles"],
            "Legout % move": f"{p['pct_move']}%",
            "Required fall %": round(((cmp - proximal) / cmp) * 100.0, 2)
        })

    surviving.sort(key=lambda x: x["Required fall %"])
    return surviving


def build_monthly_bars(df_d):
    """Aggregates daily OHLCV into completed calendar Monthly candles (IST-aware)
    and returns (df_monthly_closed, df_running_month_daily)."""
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    month_key = df_d.index.year * 100 + df_d.index.month
    grouped = df_d.groupby(month_key).agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
    }).dropna(subset=["Open", "Close"])
    if grouped.empty:
        return None, pd.DataFrame()
    last_dates = df_d.index.to_series().groupby(month_key).max()
    grouped.index = pd.DatetimeIndex(last_dates.tolist())
    grouped.index.name = None

    # Exclude the incomplete current running calendar month from pattern formation
    now_ist = get_ist_now()
    last_ts = grouped.index[-1]
    if last_ts.year == now_ist.year and last_ts.month == now_ist.month:
        grouped = grouped.iloc[:-1]

    if grouped.empty:
        return None, df_d
    df_running = df_d[df_d.index > grouped.index[-1]]
    return grouped, df_running


def extract_monthly_demand_zones(df_m, df_running, cmp,
                                 max_bases=3, base_ratio_max=0.50,
                                 legin_ratio_min=0.50, legin_size_ratio=0.35,
                                 legout_ratio_min=0.55, bo_pct=0.01,
                                 min_move_pct=8.0, allow_pause=True,
                                 require_untested=True):
    """Finds valid Monthly Demand Zones (1 to max_bases base candles) and checks
    both invalidation and untested status across subsequent closed months and the running month."""
    if df_m is None or len(df_m) < 4:
        return []

    o = df_m['Open'].to_numpy(dtype=float)
    h = df_m['High'].to_numpy(dtype=float)
    l = df_m['Low'].to_numpy(dtype=float)
    c = df_m['Close'].to_numpy(dtype=float)
    n = len(df_m)

    rng = h - l
    rng = np.where(rng == 0, np.nan, rng)
    with np.errstate(invalid='ignore', divide='ignore'):
        ratio = np.abs(c - o) / rng
        is_leg_in = ratio > legin_ratio_min
        is_base = ratio < base_ratio_max
        is_lo = (c > o) & (ratio > legout_ratio_min)

    run_lows = df_running['Low'].to_numpy(dtype=float) if (df_running is not None and not df_running.empty) else np.array([], dtype=float)
    run_closes = df_running['Close'].to_numpy(dtype=float) if (df_running is not None and not df_running.empty) else np.array([], dtype=float)

    zones = []
    max_b = max(1, min(3, int(max_bases)))

    for i in range(2, n):
        if not is_lo[i]:
            continue

        matched_bc = 0
        for bc in range(1, max_b + 1):
            legin_idx = i - bc - 1
            if legin_idx < 0:
                break
            if is_leg_in[legin_idx] and all(is_base[i - k] for k in range(1, bc + 1)):
                matched_bc = bc
                break

        if matched_bc == 0:
            continue

        legin_idx = i - matched_bc - 1
        base_start = i - matched_bc
        base_end = i - 1

        legin_range = rng[legin_idx]
        first_lo_range = rng[i]
        if np.isnan(legin_range) or np.isnan(first_lo_range) or legin_range < legin_size_ratio * first_lo_range:
            continue

        base_high = float(np.max(h[base_start:i]))
        if c[i] < base_high * (1.0 + bo_pct):
            continue

        proximal = float(np.max(np.maximum(o[base_start:i], c[base_start:i])))
        distal = float(np.min(l[base_start:i]))
        if proximal <= 0 or distal <= 0 or proximal <= distal:
            continue

        curr = i
        total_legouts = 1
        pause_used = False
        while curr + 1 < n:
            if is_lo[curr + 1]:
                curr += 1
                total_legouts += 1
            elif allow_pause and not pause_used and is_base[curr + 1] and (curr + 2 < n) and is_lo[curr + 2]:
                curr += 2
                total_legouts += 1
                pause_used = True
            else:
                break

        base_close = c[base_end]
        pct_move = ((c[curr] - base_close) / base_close) * 100.0
        if pct_move < min_move_pct:
            continue

        # Invalidation check: never closed below Monthly Distal after formation
        post_closes = c[i + 1:] if (i + 1 < n) else np.array([], dtype=float)
        post_lows = l[i + 1:] if (i + 1 < n) else np.array([], dtype=float)
        if (post_closes.size > 0 and (post_closes < distal).any()) or (run_closes.size > 0 and (run_closes < distal).any()) or cmp < distal:
            continue

        # Tested check: touched or dipped into Monthly Proximal after formation
        was_tested = (
            (post_lows.size > 0 and (post_lows <= proximal).any())
            or (run_lows.size > 0 and (run_lows <= proximal).any())
            or (cmp <= proximal)
        )
        if require_untested and was_tested:
            continue

        if matched_bc == 1:
            base_label = df_m.index[base_end].strftime('%Y-%b')
        else:
            base_label = f"{df_m.index[base_start].strftime('%Y-%b')} to {df_m.index[base_end].strftime('%Y-%b')}"

        zones.append({
            "m_base_date": base_label,
            "m_proximal": round(proximal, 2),
            "m_distal": round(distal, 2),
            "m_legouts": f"{total_legouts} (incl. pause)" if pause_used else str(total_legouts),
            "m_move": round(pct_move, 2),
            "m_status": "Untested" if not was_tested else "Intact (Tapped)"
        })

    return zones


def detect_daily_in_monthly_zones(df_d, symbol, cmp, min_price=60.0,
                                  d_base_ratio_max=0.40, d_leg_ratio_min=0.65,
                                  d_bo_pct=0.01, d_min_move_pct=7.0,
                                  d_gap_up_pct=0.015, d_buffer_pct=0.0025,
                                  allow_pause=True,
                                  m_max_bases=3, m_base_ratio_max=0.50,
                                  m_legin_ratio_min=0.50, m_legin_size_ratio=0.35,
                                  m_legout_ratio_min=0.55, m_bo_pct=0.01,
                                  m_min_move_pct=8.0, require_untested_monthly=True,
                                  max_above_pct=5.0):
    """Finds untested Daily DZs lying either within a valid Monthly DZ
    (Monthly Distal <= Daily Distal < Daily Proximal <= Monthly Proximal)
    or with Daily Proximal up to max_above_pct% above Monthly Proximal."""
    if df_d is None or len(df_d) < 30 or pd.isna(cmp) or cmp <= min_price:
        return []

    df_m, df_running = build_monthly_bars(df_d)
    if df_m is None or len(df_m) < 4:
        return []

    monthly_zones = extract_monthly_demand_zones(
        df_m, df_running, cmp,
        max_bases=m_max_bases, base_ratio_max=m_base_ratio_max,
        legin_ratio_min=m_legin_ratio_min, legin_size_ratio=m_legin_size_ratio,
        legout_ratio_min=m_legout_ratio_min, bo_pct=m_bo_pct,
        min_move_pct=m_min_move_pct, allow_pause=allow_pause,
        require_untested=require_untested_monthly
    )
    if not monthly_zones:
        return []

    # Extract ALL surviving untested Daily DZs (not truncated to top 2)
    special_dates = get_special_session_dates(df_d, check_start_time=False)
    daily_patterns = extract_all_valid_dz_patterns(
        df_d, min_price, d_base_ratio_max, d_leg_ratio_min, d_bo_pct,
        d_min_move_pct, d_gap_up_pct, allow_pause, is_intraday=False,
        excluded_dates=special_dates
    )
    if not daily_patterns:
        return []

    d_lows = df_d['Low'].to_numpy(dtype=float)
    d_closes = df_d['Close'].to_numpy(dtype=float)
    n_d = len(df_d)

    confluences = []
    for dp in daily_patterns:
        i = dp["first_legout_idx"]
        d_prox, d_dist = dp["proximal"], dp["distal"]
        tripwire = d_prox * (1.0 + d_buffer_pct)

        if i + 1 < n_d:
            if (d_closes[i + 1:] < d_dist).any() or (d_lows[i + 1:] <= tripwire).any():
                continue
        if cmp < d_dist or cmp <= tripwire:
            continue

        # Match this untested Daily DZ against all valid Monthly DZs
        best_match = None
        for mz in monthly_zones:
            m_prox, m_dist = mz["m_proximal"], mz["m_distal"]
            if d_dist < m_dist:
                continue  # Daily SL lies below Monthly Distal floor
            offset_pct = ((d_prox - m_prox) / m_prox) * 100.0
            if d_prox <= m_prox:
                align_cat = "Inside Monthly DZ"
                align_label = "Inside Monthly DZ"
                rank_key = (0 if mz["m_status"] == "Untested" else 1, 0, abs(offset_pct))
            elif offset_pct <= max_above_pct:
                align_cat = "Above Monthly Prox"
                align_label = f"Above M-Prox (+{offset_pct:.2f}%)"
                rank_key = (0 if mz["m_status"] == "Untested" else 1, 1, offset_pct)
            else:
                continue

            if best_match is None or rank_key < best_match[0]:
                best_match = (rank_key, mz, align_cat, align_label, offset_pct)

        if best_match is not None:
            _, mz, align_cat, align_label, offset_pct = best_match
            req_fall = ((cmp - d_prox) / cmp) * 100.0
            age_days = max(0, (get_ist_now().date() - dp["base_end_ts"].date()).days)
            confluences.append({
                "Gfinance ticket": f"NSE:{symbol}",
                "CMP": round(cmp, 2),
                "Alignment": align_label,
                "_align_cat": align_cat,
                "Offset vs M-Prox %": round(offset_pct, 2),
                "Daily Base Date": dp["base_date"],
                "Zone Age": format_zone_age(age_days),
                "_age_days": age_days,
                "Daily Proximal": round(d_prox, 2),
                "Daily Distal": round(d_dist, 2),
                "Daily Legout / Move": f"{dp['legout_candles']} / {dp['pct_move']}%",
                "Monthly Base Date": mz["m_base_date"],
                "Monthly Proximal": mz["m_proximal"],
                "Monthly Distal": mz["m_distal"],
                "Monthly Status": mz["m_status"],
                "Required fall %": round(req_fall, 2)
            })

    confluences.sort(key=lambda x: x["Required fall %"])
    return confluences[:2]


def build_weekly_bars(df_d):
    """Aggregates daily OHLCV into completed calendar NSE Weekly candles (Mon-Sun anchored, IST-aware)
    and returns (df_weekly_closed, df_running_week_daily)."""
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    week_start = df_d.index.normalize() - pd.to_timedelta(df_d.index.weekday, unit="D")
    grouped = df_d.groupby(week_start).agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
    }).dropna(subset=["Open", "Close"])
    if grouped.empty:
        return None, pd.DataFrame()
    last_dates = df_d.index.to_series().groupby(week_start).max()
    grouped.index = pd.DatetimeIndex(last_dates.tolist())
    grouped.index.name = None

    # Exclude the incomplete current running week from Weekly pattern formation
    now_ist = get_ist_now()
    curr_week_mon = now_ist.date() - timedelta(days=now_ist.weekday())
    last_bar_date = grouped.index[-1].date()
    last_bar_mon = last_bar_date - timedelta(days=last_bar_date.weekday())
    week_still_running = (
        (now_ist.weekday() < 4)
        or (now_ist.weekday() == 4 and (now_ist.hour * 60 + now_ist.minute) < (15 * 60 + 30))
    )
    if last_bar_mon == curr_week_mon and week_still_running:
        grouped = grouped.iloc[:-1]

    if grouped.empty:
        return None, df_d
    df_running = df_d[df_d.index > grouped.index[-1]]
    return grouped, df_running


def extract_weekly_demand_zones(df_w, df_running, cmp,
                                max_bases=2, base_ratio_max=0.45,
                                legin_ratio_min=0.55, legin_size_ratio=0.40,
                                legout_ratio_min=0.60, bo_pct=0.02,
                                min_move_pct=10.0, allow_pause=True,
                                require_untested=True):
    """Finds valid Weekly Demand Zones (1 to max_bases base candles) and checks
    invalidation and untested status across subsequent closed weeks and the running week."""
    if df_w is None or len(df_w) < 4:
        return []

    o = df_w['Open'].to_numpy(dtype=float)
    h = df_w['High'].to_numpy(dtype=float)
    l = df_w['Low'].to_numpy(dtype=float)
    c = df_w['Close'].to_numpy(dtype=float)
    n = len(df_w)

    rng = h - l
    rng = np.where(rng == 0, np.nan, rng)
    with np.errstate(invalid='ignore', divide='ignore'):
        ratio = np.abs(c - o) / rng
        is_leg_in = ratio > legin_ratio_min
        is_base = ratio < base_ratio_max
        is_lo = (c > o) & (ratio > legout_ratio_min)

    run_lows = df_running['Low'].to_numpy(dtype=float) if (df_running is not None and not df_running.empty) else np.array([], dtype=float)
    run_closes = df_running['Close'].to_numpy(dtype=float) if (df_running is not None and not df_running.empty) else np.array([], dtype=float)

    zones = []
    max_b = max(1, min(3, int(max_bases)))

    for i in range(2, n):
        if not is_lo[i]:
            continue

        matched_bc = 0
        for bc in range(1, max_b + 1):
            legin_idx = i - bc - 1
            if legin_idx < 0:
                break
            if is_leg_in[legin_idx] and all(is_base[i - k] for k in range(1, bc + 1)):
                matched_bc = bc
                break

        if matched_bc == 0:
            continue

        legin_idx = i - matched_bc - 1
        base_start = i - matched_bc
        base_end = i - 1

        legin_range = rng[legin_idx]
        first_lo_range = rng[i]
        if np.isnan(legin_range) or np.isnan(first_lo_range) or legin_range < legin_size_ratio * first_lo_range:
            continue

        base_high = float(np.max(h[base_start:i]))
        if c[i] < base_high * (1.0 + bo_pct):
            continue

        proximal = float(np.max(np.maximum(o[base_start:i], c[base_start:i])))
        distal = float(np.min(l[base_start:i]))
        if proximal <= 0 or distal <= 0 or proximal <= distal:
            continue

        curr = i
        total_legouts = 1
        pause_used = False
        while curr + 1 < n:
            if is_lo[curr + 1]:
                curr += 1
                total_legouts += 1
            elif allow_pause and not pause_used and is_base[curr + 1] and (curr + 2 < n) and is_lo[curr + 2]:
                curr += 2
                total_legouts += 1
                pause_used = True
            else:
                break

        base_close = c[base_end]
        pct_move = ((c[curr] - base_close) / base_close) * 100.0
        if pct_move < min_move_pct:
            continue

        # Invalidation check: never closed below Weekly Distal after formation
        post_closes = c[i + 1:] if (i + 1 < n) else np.array([], dtype=float)
        post_lows = l[i + 1:] if (i + 1 < n) else np.array([], dtype=float)
        if (post_closes.size > 0 and (post_closes < distal).any()) or (run_closes.size > 0 and (run_closes < distal).any()) or cmp < distal:
            continue

        # Tested check: touched or dipped into Weekly Proximal after formation
        was_tested = (
            (post_lows.size > 0 and (post_lows <= proximal).any())
            or (run_lows.size > 0 and (run_lows <= proximal).any())
            or (cmp <= proximal)
        )
        if require_untested and was_tested:
            continue

        if matched_bc == 1:
            base_label = df_w.index[base_end].strftime('%Y-%m-%d')
        else:
            base_label = f"{df_w.index[base_start].strftime('%Y-%m-%d')} to {df_w.index[base_end].strftime('%Y-%m-%d')}"

        zones.append({
            "w_base_date": base_label,
            "w_proximal": round(proximal, 2),
            "w_distal": round(distal, 2),
            "w_legouts": f"{total_legouts} (incl. pause)" if pause_used else str(total_legouts),
            "w_move": round(pct_move, 2),
            "w_status": "Untested" if not was_tested else "Intact (Tapped)"
        })

    return zones


def can_ltf_window_reach_weekly_zones(df_d, weekly_zones, ltf_from_dt, max_above_pct=5.0):
    """Lossless pre-filter: returns False if Daily lows inside the LTF intraday lookback never traded
    at or below the highest valid Weekly DZ ceiling (max_w_prox * (1 + max_above_pct/100)).
    Avoids downloading 25m intraday data when confluence is mathematically impossible."""
    if df_d is None or df_d.empty or not weekly_zones:
        return False
    ltf_from_ts = pd.Timestamp(ltf_from_dt.date()).tz_localize(IST)
    sub_d = df_d[df_d.index >= ltf_from_ts]
    if sub_d.empty:
        return False
    max_ceiling = max(wz["w_proximal"] for wz in weekly_zones) * (1.0 + max_above_pct / 100.0)
    return float(sub_d["Low"].min()) <= max_ceiling


def detect_ltf_in_weekly_zones(df_25, weekly_zones, symbol, cmp,
                               ltf_list=("75m", "125m"),
                               min_price=60.0,
                               ltf_base_ratio_max=0.40, ltf_leg_ratio_min=0.65,
                               bo_pct_75=0.005, move_pct_75=3.0,
                               bo_pct_125=0.005, move_pct_125=3.5,
                               ltf_gap_up_pct=0.015, ltf_buffer_pct=0.0025,
                               allow_pause=True, max_above_pct=5.0):
    """Finds untested 75m and/or 125m Demand Zones lying either within a valid Weekly DZ
    (Weekly Distal <= LTF Distal < LTF Proximal <= Weekly Proximal)
    or with LTF Proximal up to max_above_pct% above Weekly Proximal."""
    if df_25 is None or df_25.empty or not weekly_zones or pd.isna(cmp) or cmp <= min_price:
        return []

    tf_specs = {
        "75m": (build_75m_bars, bo_pct_75, move_pct_75),
        "125m": (build_125m_bars, bo_pct_125, move_pct_125),
    }

    all_confluences = []
    for tf_label in ltf_list:
        if tf_label not in tf_specs:
            continue
        builder, bo_pct, move_pct = tf_specs[tf_label]
        df_ltf = builder(df_25)
        if df_ltf is None or len(df_ltf) < 5:
            continue

        special_dates = get_special_session_dates(df_ltf, check_start_time=True)
        ltf_patterns = extract_all_valid_dz_patterns(
            df_ltf, min_price, ltf_base_ratio_max, ltf_leg_ratio_min, bo_pct,
            move_pct, ltf_gap_up_pct, allow_pause, is_intraday=True,
            excluded_dates=special_dates
        )
        if not ltf_patterns:
            continue

        l_lows = df_ltf['Low'].to_numpy(dtype=float)
        l_closes = df_ltf['Close'].to_numpy(dtype=float)
        n_l = len(df_ltf)

        tf_hits = []
        for lp in ltf_patterns:
            i = lp["first_legout_idx"]
            l_prox, l_dist = lp["proximal"], lp["distal"]
            tripwire = l_prox * (1.0 + ltf_buffer_pct)

            if i + 1 < n_l:
                if (l_closes[i + 1:] < l_dist).any() or (l_lows[i + 1:] <= tripwire).any():
                    continue
            if cmp < l_dist or cmp <= tripwire:
                continue

            best_match = None
            for wz in weekly_zones:
                w_prox, w_dist = wz["w_proximal"], wz["w_distal"]
                if l_dist < w_dist:
                    continue  # LTF SL lies below Weekly Distal floor
                offset_pct = ((l_prox - w_prox) / w_prox) * 100.0
                if l_prox <= w_prox:
                    align_cat = "Inside Weekly DZ"
                    align_label = "Inside Weekly DZ"
                    rank_key = (0 if wz["w_status"] == "Untested" else 1, 0, abs(offset_pct))
                elif offset_pct <= max_above_pct:
                    align_cat = "Above Weekly Prox"
                    align_label = f"Above W-Prox (+{offset_pct:.2f}%)"
                    rank_key = (0 if wz["w_status"] == "Untested" else 1, 1, offset_pct)
                else:
                    continue

                if best_match is None or rank_key < best_match[0]:
                    best_match = (rank_key, wz, align_cat, align_label, offset_pct)

            if best_match is not None:
                _, wz, align_cat, align_label, offset_pct = best_match
                req_fall = ((cmp - l_prox) / cmp) * 100.0
                age_days = max(0, (get_ist_now().date() - lp["base_end_ts"].date()).days)
                tf_hits.append({
                    "Gfinance ticket": f"NSE:{symbol}",
                    "LTF": tf_label,
                    "CMP": round(cmp, 2),
                    "Alignment": align_label,
                    "_align_cat": align_cat,
                    "Offset vs W-Prox %": round(offset_pct, 2),
                    "LTF Base Date": lp["base_date"],
                    "Zone Age": format_zone_age(age_days),
                    "_age_days": age_days,
                    "LTF Proximal": round(l_prox, 2),
                    "LTF Distal": round(l_dist, 2),
                    "LTF Legout / Move": f"{lp['legout_candles']} / {lp['pct_move']}%",
                    "Weekly Base Date": wz["w_base_date"],
                    "Weekly Proximal": wz["w_proximal"],
                    "Weekly Distal": wz["w_distal"],
                    "Weekly Status": wz["w_status"],
                    "Required fall %": round(req_fall, 2)
                })

        tf_hits.sort(key=lambda x: x["Required fall %"])
        all_confluences.extend(tf_hits[:2])

    all_confluences.sort(key=lambda x: x["Required fall %"])
    return all_confluences


def _aggregate_calendar_htf(df_d, key_series, current_key):
    """Aggregates daily OHLCV into completed calendar HTF bars preserving IST timestamps
    and returns (df_closed_htf, df_running_period_daily)."""
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    grouped = df_d.groupby(key_series).agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
    }).dropna(subset=["Open", "Close"])
    if grouped.empty:
        return None, pd.DataFrame()
    last_dates = df_d.index.to_series().groupby(key_series).max()
    last_key = grouped.index[-1]
    grouped.index = pd.DatetimeIndex(last_dates.tolist())
    grouped.index.name = None

    if last_key == current_key:
        grouped = grouped.iloc[:-1]

    if grouped.empty:
        return None, df_d
    df_running = df_d[df_d.index > grouped.index[-1]]
    return grouped, df_running


def build_quarterly_bars(df_d):
    """Aggregates daily OHLCV into completed calendar Quarterly candles (Q1–Q4, IST-aware)."""
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    now_ist = get_ist_now()
    q_key = df_d.index.year * 10 + ((df_d.index.month - 1) // 3 + 1)
    curr_q = now_ist.year * 10 + ((now_ist.month - 1) // 3 + 1)
    return _aggregate_calendar_htf(df_d, q_key, curr_q)


def build_half_yearly_bars(df_d):
    """Aggregates daily OHLCV into completed calendar Half-Yearly candles (H1: Jan–Jun, H2: Jul–Dec, IST-aware)."""
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    now_ist = get_ist_now()
    h_key = df_d.index.year * 10 + ((df_d.index.month - 1) // 6 + 1)
    curr_h = now_ist.year * 10 + ((now_ist.month - 1) // 6 + 1)
    return _aggregate_calendar_htf(df_d, h_key, curr_h)


def build_yearly_bars(df_d):
    """Aggregates daily OHLCV into completed calendar Yearly candles (Jan–Dec, IST-aware)."""
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    now_ist = get_ist_now()
    return _aggregate_calendar_htf(df_d, df_d.index.year, now_ist.year)


def _format_htf_period_label(ts, tf_kind):
    if tf_kind == "weekly":
        return ts.strftime("%Y-%m-%d")
    if tf_kind == "monthly":
        return ts.strftime("%Y-%b")
    if tf_kind == "quarterly":
        return f"{ts.year}-Q{(ts.month - 1) // 3 + 1}"
    if tf_kind == "half_yearly":
        return f"{ts.year}-H{(ts.month - 1) // 6 + 1}"
    return f"{ts.year}"


def detect_live_htf_demand_zones(df_d, symbol, cmp, tf_kind="weekly",
                                 min_price=60.0, max_bases=2,
                                 base_ratio_max=0.45, legin_ratio_min=0.55,
                                 legin_size_ratio=0.40, legout_ratio_min=0.60,
                                 bo_pct=0.02, min_move_pct=10.0, min_legouts=1,
                                 buffer_pct=0.0025, allow_pause=True,
                                 require_untested=True):
    """Unified live HTF Demand Zone detector for Weekly, Monthly, Quarterly, Half-Yearly, and Yearly charts.
    Builds completed HTF candles from daily data, validates invalidation & test status across subsequent
    closed HTF bars + running-period daily candles + live CMP, and returns ALL surviving zones with Age."""
    if df_d is None or len(df_d) < 15 or pd.isna(cmp) or cmp <= min_price:
        return []

    builders = {
        "weekly": build_weekly_bars,
        "monthly": build_monthly_bars,
        "quarterly": build_quarterly_bars,
        "half_yearly": build_half_yearly_bars,
        "yearly": build_yearly_bars,
    }
    builder = builders.get(tf_kind)
    if builder is None:
        return []

    df_htf, df_running = builder(df_d)
    if df_htf is None or len(df_htf) < 4:
        return []

    o = df_htf['Open'].to_numpy(dtype=float)
    h = df_htf['High'].to_numpy(dtype=float)
    l = df_htf['Low'].to_numpy(dtype=float)
    c = df_htf['Close'].to_numpy(dtype=float)
    n = len(df_htf)

    rng = h - l
    rng = np.where(rng == 0, np.nan, rng)
    with np.errstate(invalid='ignore', divide='ignore'):
        ratio = np.abs(c - o) / rng
        is_leg_in = ratio > legin_ratio_min
        is_base = ratio < base_ratio_max
        is_lo = (c > o) & (ratio > legout_ratio_min)

    run_lows = df_running['Low'].to_numpy(dtype=float) if (df_running is not None and not df_running.empty) else np.array([], dtype=float)
    run_closes = df_running['Close'].to_numpy(dtype=float) if (df_running is not None and not df_running.empty) else np.array([], dtype=float)

    today_date = get_ist_now().date()
    max_b = max(1, min(3, int(max_bases)))
    min_lo = max(1, int(min_legouts))
    surviving = []

    for i in range(2, n):
        if not is_lo[i]:
            continue

        matched_bc = 0
        for bc in range(1, max_b + 1):
            legin_idx = i - bc - 1
            if legin_idx < 0:
                break
            if is_leg_in[legin_idx] and all(is_base[i - k] for k in range(1, bc + 1)):
                matched_bc = bc
                break
        if matched_bc == 0:
            continue

        legin_idx = i - matched_bc - 1
        base_start = i - matched_bc
        base_end = i - 1

        legin_range = rng[legin_idx]
        first_lo_range = rng[i]
        if np.isnan(legin_range) or np.isnan(first_lo_range) or legin_range < legin_size_ratio * first_lo_range:
            continue

        base_high = float(np.max(h[base_start:i]))
        if c[i] < base_high * (1.0 + bo_pct):
            continue

        proximal = float(np.max(np.maximum(o[base_start:i], c[base_start:i])))
        distal = float(np.min(l[base_start:i]))
        if proximal <= min_price or distal <= min_price or proximal <= distal:
            continue

        curr = i
        total_legouts = 1
        pause_used = False
        while curr + 1 < n:
            if is_lo[curr + 1]:
                curr += 1
                total_legouts += 1
            elif allow_pause and not pause_used and is_base[curr + 1] and (curr + 2 < n) and is_lo[curr + 2]:
                curr += 2
                total_legouts += 1
                pause_used = True
            else:
                break

        if total_legouts < min_lo:
            continue

        base_close = c[base_end]
        pct_move = ((c[curr] - base_close) / base_close) * 100.0
        if pct_move < min_move_pct:
            continue

        tripwire = proximal * (1.0 + buffer_pct)
        post_closes = c[i + 1:] if (i + 1 < n) else np.array([], dtype=float)
        post_lows = l[i + 1:] if (i + 1 < n) else np.array([], dtype=float)

        # Invalidation check: never closed below Distal after formation
        if (post_closes.size > 0 and (post_closes < distal).any()) or (run_closes.size > 0 and (run_closes < distal).any()) or cmp < distal:
            continue

        # Tested check: touched or dipped into Proximal (+buffer) after formation
        was_tested = (
            (post_lows.size > 0 and (post_lows <= tripwire).any())
            or (run_lows.size > 0 and (run_lows <= tripwire).any())
            or (cmp <= tripwire)
        )
        if require_untested and was_tested:
            continue

        if matched_bc == 1:
            base_label = _format_htf_period_label(df_htf.index[base_end], tf_kind)
        else:
            s_lbl = _format_htf_period_label(df_htf.index[base_start], tf_kind)
            e_lbl = _format_htf_period_label(df_htf.index[base_end], tf_kind)
            base_label = f"{s_lbl} to {e_lbl}"

        age_days = max(0, (today_date - df_htf.index[base_end].date()).days)
        legout_label = f"{total_legouts} (incl. pause)" if pause_used else str(total_legouts)

        surviving.append({
            "Gfinance ticket": f"NSE:{symbol}",
            "CMP": round(cmp, 2),
            "Base date": base_label,
            "Zone Age": format_zone_age(age_days),
            "_age_days": age_days,
            "Proximal": round(proximal, 2),
            "Distal": round(distal, 2),
            "Legout candles": legout_label,
            "Legout % move": f"{round(pct_move, 2)}%",
            "Status": "Untested" if not was_tested else "Intact (Tapped)",
            "Required fall %": round(((cmp - proximal) / cmp) * 100.0, 2)
        })

    surviving.sort(key=lambda x: x["Required fall %"])
    return surviving


# -------------------------------------------------------------
# 4. CHRONOLOGICAL BACKTESTER (Standalone + M+D / W+75m / W+125m Confluence + RR & Proximity Rules)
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


def _parse_hhmm(hhmm_str, default_hm):
    if not hhmm_str or hhmm_str == "No Cutoff":
        return None
    try:
        tok = str(hhmm_str).split()[0]
        h, m = tok.split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return default_hm


def _fmt_rr(val):
    v = float(val)
    return f"1:{int(v)}" if abs(v - round(v)) < 1e-6 else f"1:{v:.2f}".rstrip("0").rstrip(".")


def extract_htf_zones_for_backtest(df_htf, df_daily=None, side="long",
                                   max_bases=3, base_ratio_max=0.50,
                                   legin_ratio_min=0.50, legin_size_ratio=0.35,
                                   legout_ratio_min=0.55, bo_pct=0.01,
                                   min_move_pct=8.0, allow_pause=True,
                                   date_fmt="%Y-%b"):
    """Extracts ALL historical Monthly or Weekly Demand (side='long') or Supply (side='short') zones
    with point-in-time confirmation, invalidation, and first-tap dates (zero look-ahead)."""
    if df_htf is None or len(df_htf) < 4:
        return []
    short = (side == "short")

    o = df_htf['Open'].to_numpy(dtype=float)
    h = df_htf['High'].to_numpy(dtype=float)
    l = df_htf['Low'].to_numpy(dtype=float)
    c = df_htf['Close'].to_numpy(dtype=float)
    idx_htf = df_htf.index
    n = len(df_htf)

    rng = h - l
    rng = np.where(rng == 0, np.nan, rng)
    with np.errstate(invalid='ignore', divide='ignore'):
        ratio = np.abs(c - o) / rng
        is_leg_in = ratio > legin_ratio_min
        is_base = ratio < base_ratio_max
        is_dir = (c < o) if short else (c > o)
        is_lo = is_dir & (ratio > legout_ratio_min)

    # Pre-extract daily arrays for mid-month/mid-week invalidation checks
    has_d = df_daily is not None and not df_daily.empty
    if has_d:
        d_idx = df_daily.index
        d_closes = df_daily['Close'].to_numpy(dtype=float)
        d_dates = d_idx.date

    zones = []
    max_b = max(1, min(3, int(max_bases)))

    for i in range(2, n):
        if not is_lo[i]:
            continue

        matched_bc = 0
        for bc in range(1, max_b + 1):
            legin_idx = i - bc - 1
            if legin_idx < 0:
                break
            if is_leg_in[legin_idx] and all(is_base[i - k] for k in range(1, bc + 1)):
                matched_bc = bc
                break
        if matched_bc == 0:
            continue

        legin_idx = i - matched_bc - 1
        base_start = i - matched_bc
        base_end = i - 1

        legin_range = rng[legin_idx]
        first_lo_range = rng[i]
        if np.isnan(legin_range) or np.isnan(first_lo_range) or legin_range < legin_size_ratio * first_lo_range:
            continue

        if short:
            base_edge = float(np.min(l[base_start:i]))
            if c[i] > base_edge * (1.0 - bo_pct):
                continue
            proximal = float(np.min(np.minimum(o[base_start:i], c[base_start:i])))
            distal = float(np.max(h[base_start:i]))
            if proximal <= 0 or distal <= 0 or distal <= proximal:
                continue
        else:
            base_edge = float(np.max(h[base_start:i]))
            if c[i] < base_edge * (1.0 + bo_pct):
                continue
            proximal = float(np.max(np.maximum(o[base_start:i], c[base_start:i])))
            distal = float(np.min(l[base_start:i]))
            if proximal <= 0 or distal <= 0 or proximal <= distal:
                continue

        curr = i
        total_legouts = 1
        pause_used = False
        while curr + 1 < n:
            if is_lo[curr + 1]:
                curr += 1
                total_legouts += 1
            elif allow_pause and not pause_used and is_base[curr + 1] and (curr + 2 < n) and is_lo[curr + 2]:
                curr += 2
                total_legouts += 1
                pause_used = True
            else:
                break

        base_close = c[base_end]
        pct_move = (((base_close - c[curr]) if short else (c[curr] - base_close)) / base_close) * 100.0
        if pct_move < min_move_pct:
            continue

        prox_r = round(proximal, 2)
        dist_r = round(distal, 2)
        confirmed_ts = idx_htf[curr]
        confirmed_date = confirmed_ts.date()

        # Precompute first HTF invalidation & first HTF tap strictly after formation (i + 1 .. n)
        inv_htf_date = None
        first_tap_htf_date = None
        if i + 1 < n:
            inv_mask = (c[i + 1:] > dist_r) if short else (c[i + 1:] < dist_r)
            inv_k = _first_true(inv_mask, 0)
            if inv_k >= 0:
                inv_htf_date = idx_htf[i + 1 + inv_k].date()

            tap_mask = (h[i + 1:] >= prox_r) if short else (l[i + 1:] <= prox_r)
            tap_k = _first_true(tap_mask, 0)
            if tap_k >= 0:
                first_tap_htf_date = idx_htf[i + 1 + tap_k].date()

        # Also precompute first Daily close invalidation strictly after confirmed_ts
        inv_daily_date = None
        if has_d:
            d_s = int(d_idx.searchsorted(confirmed_ts, side="right"))
            if d_s < len(d_closes):
                d_inv_mask = (d_closes[d_s:] > dist_r) if short else (d_closes[d_s:] < dist_r)
                dk = _first_true(d_inv_mask, 0)
                if dk >= 0:
                    inv_daily_date = d_dates[d_s + dk]

        # Earliest invalidation date
        if inv_htf_date is not None and inv_daily_date is not None:
            inv_date = min(inv_htf_date, inv_daily_date)
        else:
            inv_date = inv_htf_date or inv_daily_date

        # If zone was invalidated while still completing its own leg-out sequence, discard it
        if inv_date is not None and inv_date <= confirmed_date:
            continue

        if matched_bc == 1:
            base_label = idx_htf[base_end].strftime(date_fmt)
        else:
            base_label = f"{idx_htf[base_start].strftime(date_fmt)} to {idx_htf[base_end].strftime(date_fmt)}"

        zones.append({
            "side": side,
            "base_date": base_label,
            "proximal": prox_r,
            "distal": dist_r,
            "confirmed_date": confirmed_date,
            "invalidated_date": inv_date,
            "first_tap_htf_date": first_tap_htf_date,
            "legouts": f"{total_legouts} (incl. pause)" if pause_used else str(total_legouts),
            "pct_move": round(pct_move, 2)
        })

    return zones


def match_htf_confluence_at_entry(htf_zones, ltf_prox, ltf_dist, trigger_date_only,
                                  side="long",
                                  proximity_mode="Inside HTF Zone or up to +X% beyond HTF Proximal",
                                  max_beyond_pct=5.0, min_offset_pct=-100.0,
                                  require_ltf_dist_inside_htf=True,
                                  require_untested_htf=True):
    """Point-in-time check (zero look-ahead) matching an LTF zone against HTF zones confirmed strictly
    before trigger_date_only and intact before trigger_date_only."""
    if not htf_zones:
        return None
    is_short = (side == "short")
    best = None

    for hz in htf_zones:
        if hz["side"] != side:
            continue
        if hz["confirmed_date"] >= trigger_date_only:
            continue  # HTF zone not yet confirmed on entry date
        if hz["invalidated_date"] is not None and hz["invalidated_date"] < trigger_date_only:
            continue  # HTF zone already broken before entry date

        was_tested_prior = (
            hz["first_tap_htf_date"] is not None and hz["first_tap_htf_date"] < trigger_date_only
        )
        if require_untested_htf and was_tested_prior:
            continue

        h_prox, h_dist = hz["proximal"], hz["distal"]
        if is_short:
            if require_ltf_dist_inside_htf and ltf_dist > h_dist:
                continue
            if not require_ltf_dist_inside_htf and ltf_prox > h_dist:
                continue
            offset_pct = ((h_prox - ltf_prox) / h_prox) * 100.0
        else:
            if require_ltf_dist_inside_htf and ltf_dist < h_dist:
                continue
            if not require_ltf_dist_inside_htf and ltf_prox < h_dist:
                continue
            offset_pct = ((ltf_prox - h_prox) / h_prox) * 100.0

        # Apply user-defined proximity rule
        if proximity_mode == "Strictly Inside HTF Zone only":
            if offset_pct > 0.0:
                continue
        elif proximity_mode.startswith("Custom Offset Band"):
            if offset_pct < min_offset_pct or offset_pct > max_beyond_pct:
                continue
        else:
            # Default: Inside HTF Zone or up to +X% beyond HTF Proximal
            if offset_pct > max_beyond_pct:
                continue

        is_inside = (offset_pct <= 0.0)
        prox_cat = "Inside HTF Zone" if is_inside else "Beyond HTF Prox"
        prox_label = "Inside HTF Zone" if is_inside else f"Beyond HTF Prox (+{offset_pct:.2f}%)"
        htf_status = "Untested" if not was_tested_prior else "Intact (Tapped)"

        rank_key = (0 if not was_tested_prior else 1, 0 if is_inside else 1, abs(offset_pct))
        if best is None or rank_key < best[0]:
            best = (rank_key, hz, prox_cat, prox_label, round(offset_pct, 2), htf_status)

    if best is None:
        return None
    _, hz, prox_cat, prox_label, offset_pct, htf_status = best
    return {
        "htf_base_date": hz["base_date"],
        "htf_proximal": hz["proximal"],
        "htf_distal": hz["distal"],
        "htf_status": htf_status,
        "prox_cat": prox_cat,
        "prox_label": prox_label,
        "offset_pct": offset_pct
    }


def compute_available_rr_at_entry(opp_htf_zones, opp_ltf_patterns, tf_closes_raw, tf_idx,
                                  entry_prox, risk_per_share, trigger_idx, trigger_bar_ts,
                                  trigger_date_only, side="long",
                                  rr_check_source="Nearest of HTF or LTF"):
    """Computes point-in-time available Risk-to-Reward up to the nearest intact opposing Supply Zone
    (for Longs) or Demand Zone (for Shorts) confirmed strictly before trigger_bar_ts.
    Returns (avail_rr_float, nearest_opp_prox_or_None, label_str)."""
    if risk_per_share <= 0:
        return float("inf"), None, "Blue Sky"
    is_short = (side == "short")
    opp_side = "long" if is_short else "short"
    candidates = []

    use_htf = rr_check_source in ("Nearest of HTF or LTF", "HTF Opposing Zone only")
    use_ltf = rr_check_source in ("Nearest of HTF or LTF", "LTF Opposing Zone only")

    if use_htf and opp_htf_zones:
        for hz in opp_htf_zones:
            if hz["side"] != opp_side:
                continue
            if hz["confirmed_date"] >= trigger_date_only:
                continue
            if hz["invalidated_date"] is not None and hz["invalidated_date"] < trigger_date_only:
                continue
            opx = hz["proximal"]
            if (is_short and opx < entry_prox) or ((not is_short) and opx > entry_prox):
                candidates.append(opx)

    if use_ltf and opp_ltf_patterns:
        for op in opp_ltf_patterns:
            if op["side"] != opp_side:
                continue
            if op["last_legout_idx"] >= trigger_idx:
                continue
            opx = round(float(op["proximal"]), 2)
            odist = round(float(op["distal"]), 2)
            if (is_short and opx >= entry_prox) or ((not is_short) and opx <= entry_prox):
                continue
            # Ensure opposing LTF zone was NOT broken prior to trigger_idx
            s_chk = op["first_legout_idx"] + 1
            if s_chk < trigger_idx:
                sub_c = tf_closes_raw[s_chk:trigger_idx]
                if is_short:
                    if (sub_c < odist).any():
                        continue
                else:
                    if (sub_c > odist).any():
                        continue
            candidates.append(opx)

    if not candidates:
        return float("inf"), None, "Blue Sky"

    nearest_opp = max(candidates) if is_short else min(candidates)
    avail_rr = abs(nearest_opp - entry_prox) / risk_per_share
    return avail_rr, round(nearest_opp, 2), f"1:{avail_rr:.2f}"


def _run_ltf_backtest_on_df(symbol, sid, access_token, df_tf, tf_label, is_intra,
                            entry_start_dt, entry_end_dt,
                            risk_per_trade, exit_strategy_choice,
                            min_price, base_ratio_max, leg_ratio_min,
                            bo_pct, min_move_pct, gap_up_pct,
                            buffer_pct, allow_pause,
                            zone_width_thr_pct=2.0, custom_rr=3.0,
                            entry_before_1230=False, include_shorts=False,
                            use_1m_drilldown=True, no_overlapping_trades=True,
                            eod_square_off_str="15:15", latest_eod_entry_str="14:45",
                            exclude_special_sessions=True,
                            deduct_charges=True, slippage_pct=0.0,
                            # Optional HTF confluence & RR entry filters
                            htf_label=None, htf_zones=None,
                            proximity_mode="Inside HTF Zone or up to +X% beyond HTF Proximal",
                            max_beyond_pct=5.0, min_offset_pct=-100.0,
                            require_ltf_dist_inside_htf=True, require_untested_htf=True,
                            sl_basis="LTF Distal ± 1%",
                            min_avail_rr=0.0, rr_check_source="Nearest of HTF or LTF",
                            max_risk_pct=0.0,
                            # Shared 5m cache across 75m/125m runs for the same stock
                            m5_cache=None):
    """Core chronological backtester on a single LTF DataFrame (Daily, 75m, or 125m),
    supporting optional HTF Confluence proximity rules and pre-entry Available RR filtering."""
    if df_tf is None or len(df_tf) < 5:
        return [], False

    dynamic_rr = exit_strategy_choice.startswith("Zone-width RR")
    is_custom_rr = exit_strategy_choice.startswith("Custom Fixed RR")
    is_eod_exit = exit_strategy_choice.endswith("End of Day")
    if is_custom_rr:
        base_rr = max(0.5, float(custom_rr))
    elif exit_strategy_choice == "1:1 Target":
        base_rr = 1.0
    else:
        base_rr = 2.0

    sq_off_hm = _parse_hhmm(eod_square_off_str, 15 * 60 + 15) if is_eod_exit else None
    latest_entry_hm = _parse_hhmm(latest_eod_entry_str, 14 * 60 + 45) if is_eod_exit else None
    if is_eod_exit and sq_off_hm is not None:
        hard_cap = sq_off_hm - 5
        latest_entry_hm = hard_cap if latest_entry_hm is None else min(latest_entry_hm, hard_cap)

    any_api_call = False
    now_dt = get_ist_now()

    special_dates = (
        get_special_session_dates(df_tf, check_start_time=is_intra)
        if exclude_special_sessions else set()
    )

    # Extract tradeable LTF patterns
    sides_to_trade = ["long", "short"] if include_shorts else ["long"]
    all_patterns = []
    ltf_by_side = {}
    for sd in sides_to_trade:
        pats = extract_all_valid_dz_patterns(
            df_tf, min_price, base_ratio_max, leg_ratio_min, bo_pct,
            min_move_pct, gap_up_pct, allow_pause, is_intraday=is_intra, side=sd,
            excluded_dates=special_dates
        )
        ltf_by_side[sd] = pats
        all_patterns.extend(pats)

    if not all_patterns:
        return [], any_api_call

    # Extract opposing LTF zones if RR pre-entry check uses LTF opposing zones
    need_opp_ltf = (min_avail_rr > 0 or htf_label is not None) and (
        rr_check_source in ("Nearest of HTF or LTF", "LTF Opposing Zone only")
    )
    opp_ltf_patterns = []
    if need_opp_ltf:
        for sd in sides_to_trade:
            opp_sd = "short" if sd == "long" else "long"
            if opp_sd not in ltf_by_side:
                ltf_by_side[opp_sd] = extract_all_valid_dz_patterns(
                    df_tf, min_price, base_ratio_max, leg_ratio_min, bo_pct,
                    min_move_pct, gap_up_pct, allow_pause, is_intraday=is_intra, side=opp_sd,
                    excluded_dates=special_dates
                )
        opp_ltf_patterns = ltf_by_side.get("long", []) + ltf_by_side.get("short", [])

    n = len(df_tf)
    tf_o = df_tf['Open'].to_numpy(dtype=float)
    tf_h = df_tf['High'].to_numpy(dtype=float)
    tf_l = df_tf['Low'].to_numpy(dtype=float)
    tf_c = df_tf['Close'].to_numpy(dtype=float)
    tfa = {1.0: (tf_o, tf_l, tf_h, tf_c), -1.0: (-tf_o, -tf_h, -tf_l, -tf_c)}
    tf_idx = df_tf.index
    tf_day = tf_idx.normalize().asi8
    fmt_tf = "%Y-%m-%d %H:%M" if is_intra else "%Y-%m-%d"

    if m5_cache is None:
        m5_cache = {"loaded": False, "has5": False, "m5a": None, "idx5": None, "day5": None, "hm5": None}

    all_patterns.sort(key=lambda x: (x["first_legout_idx"], x["last_legout_idx"]))
    trades_found = []
    occupied_intervals = []
    is_confluence = (htf_label is not None)

    for p in all_patterns:
        i = p["first_legout_idx"]
        last = p["last_legout_idx"]
        if last + 1 >= n:
            continue

        side = p["side"]
        is_short = (side == "short")
        sign = -1.0 if is_short else 1.0
        tf_op, tf_lo, tf_hi, tf_cl = tfa[sign]

        proximal_r = round(float(p["proximal"]), 2)
        distal_r = round(float(p["distal"]), 2)
        tripwire_r = proximal_r * (1.0 - buffer_pct) if is_short else proximal_r * (1.0 + buffer_pct)

        # Invalidation / touch check during leg-out formation (in mirrored space)
        proximal, distal, tripwire = sign * proximal_r, sign * distal_r, sign * tripwire_r
        if last > i and ((tf_cl[i + 1:last + 1] < distal).any() or (tf_lo[i + 1:last + 1] <= tripwire).any()):
            continue

        # Locate first chronological touch after leg-out completes
        t = _first_true(tf_lo <= tripwire, last + 1)
        if t < 0:
            continue
        d = _first_true(tf_cl < distal, last + 1)
        if 0 <= d < t:
            continue  # zone destroyed before it was ever touched

        trigger_bar_ts = tf_idx[t]
        trigger_date_only = trigger_bar_ts.date()
        if exclude_special_sessions and trigger_date_only in special_dates:
            continue
        if not (entry_start_dt.date() <= trigger_date_only <= entry_end_dt.date()):
            continue

        # --- HTF Confluence Proximity Check (point-in-time at trigger_date_only) ---
        htf_match = None
        if is_confluence:
            htf_match = match_htf_confluence_at_entry(
                htf_zones, proximal_r, distal_r, trigger_date_only,
                side=side, proximity_mode=proximity_mode,
                max_beyond_pct=max_beyond_pct, min_offset_pct=min_offset_pct,
                require_ltf_dist_inside_htf=require_ltf_dist_inside_htf,
                require_untested_htf=require_untested_htf
            )
            if htf_match is None:
                continue

        # --- Stop-Loss, Zone Width, Risk %, and Target RR ---
        sl_anchor_dist = (
            htf_match["htf_distal"]
            if (is_confluence and sl_basis.startswith("HTF Distal"))
            else distal_r
        )
        if is_short:
            sl_r = round(sl_anchor_dist * 1.01, 2)
            risk_per_share = round(sl_r - proximal_r, 4)
        else:
            sl_r = round(sl_anchor_dist * 0.99, 2)
            risk_per_share = round(proximal_r - sl_r, 4)
        if risk_per_share <= 0:
            continue

        risk_pct = (risk_per_share / proximal_r) * 100.0
        if max_risk_pct > 0 and risk_pct > max_risk_pct:
            continue

        width_pct = abs(distal_r - proximal_r) / proximal_r * 100.0
        if dynamic_rr:
            rr_ratio = 3.0 if width_pct < zone_width_thr_pct else 2.0
        else:
            rr_ratio = base_rr
        target_r = round(proximal_r + sign * rr_ratio * risk_per_share, 2)
        sl_price, target_price = sign * sl_r, sign * target_r

        # --- Pre-Entry Available RR Filter (Opposing Supply/Demand Room-to-Move Check) ---
        avail_rr_val, opp_prox_r, avail_rr_lbl = float("inf"), None, "N/A"
        if min_avail_rr > 0 or is_confluence:
            avail_rr_val, opp_prox_r, avail_rr_lbl = compute_available_rr_at_entry(
                htf_zones, opp_ltf_patterns, tf_c, tf_idx,
                proximal_r, risk_per_share, t, trigger_bar_ts,
                trigger_date_only, side=side, rr_check_source=rr_check_source
            )
            if min_avail_rr > 0 and avail_rr_val < min_avail_rr:
                continue

        # 5-min data is fetched lazily, and only for stocks that actually passed all entry rules
        if not m5_cache["loaded"]:
            fetch_from = datetime.combine(entry_start_dt.date() - timedelta(days=2), datetime.min.time())
            df5, called_5m = fetch_dhan_intraday_incremental(sid, access_token, fetch_from, now_dt, interval="5")
            any_api_call = any_api_call or bool(called_5m)
            m5_cache["loaded"] = True
            if df5 is not None and not df5.empty:
                m5_cache["has5"] = True
                o5r = df5['Open'].to_numpy(dtype=float)
                l5r = df5['Low'].to_numpy(dtype=float)
                h5r = df5['High'].to_numpy(dtype=float)
                c5r = df5['Close'].to_numpy(dtype=float)
                m5_cache["m5a"] = {1.0: (o5r, l5r, h5r, c5r), -1.0: (-o5r, -h5r, -l5r, -c5r)}
                m5_cache["idx5"] = df5.index
                m5_cache["day5"] = df5.index.normalize().asi8
                m5_cache["hm5"] = np.asarray(df5.index.hour * 60 + df5.index.minute)

        has5 = m5_cache["has5"]
        idx5 = m5_cache["idx5"]
        day5 = m5_cache["day5"]
        hm5 = m5_cache["hm5"]
        m5a = m5_cache["m5a"]

        # If trigger date is older than Dhan's available 5m history window, fall back cleanly to LTF bars
        use_5m_for_trade = has5 and (trigger_date_only >= idx5[0].date())

        cutoff = (12 * 60 + 30) if (entry_before_1230 and is_intra) else None
        if latest_entry_hm is not None:
            cutoff = latest_entry_hm if cutoff is None else min(cutoff, latest_entry_hm)

        exact_entry_ts = trigger_bar_ts
        outcome = "Open (Active)"
        exit_ts_str = "-"
        exit_price = float(tf_cl[-1])
        fill_src = f"{tf_label} bars (older than 5m window)" if (has5 and not use_5m_for_trade) else f"{tf_label} bars (no 5m data)"

        if use_5m_for_trade:
            o5, l5, h5, c5 = m5a[sign]
            earliest = trigger_bar_ts if is_intra else pd.Timestamp(trigger_date_only).tz_localize(IST)
            s5 = int(idx5.searchsorted(earliest, side="left"))
            trig_day_end5 = int(idx5.searchsorted(
                pd.Timestamp(trigger_date_only).tz_localize(IST) + pd.Timedelta(days=1), side="left"
            ))
            e_rel = _first_true(l5[s5:trig_day_end5] <= tripwire, 0) if s5 < trig_day_end5 else -1
            e = (s5 + e_rel) if e_rel >= 0 else -1
            fill_src = "5m" if e >= 0 else "5m (no touch found)"
            if e < 0 and cutoff is not None and (trigger_bar_ts.hour * 60 + trigger_bar_ts.minute) >= cutoff:
                continue
            if e < 0:
                outcome = "Unverified (no 5m touch)"
                exit_price = proximal

            if e >= 0:
                m5_touch_ts = idx5[e]
                resolved_on_1m = False

                if use_1m_drilldown:
                    df1, called_1m = fetch_dhan_1m_for_date(sid, access_token, m5_touch_ts.date())
                    any_api_call = any_api_call or bool(called_1m)
                    if df1 is not None and not df1.empty:
                        o1r = df1['Open'].to_numpy(dtype=float)
                        l1r = df1['Low'].to_numpy(dtype=float)
                        h1r = df1['High'].to_numpy(dtype=float)
                        c1r = df1['Close'].to_numpy(dtype=float)
                        o1 = -o1r if is_short else o1r
                        l1 = -h1r if is_short else l1r
                        h1 = -l1r if is_short else h1r
                        c1 = -c1r if is_short else c1r
                        idx1 = df1.index
                        hm1 = np.asarray(idx1.hour * 60 + idx1.minute)

                        is_close_ts_1m = (
                            (idx1[0].hour == 9 and idx1[0].minute == 16)
                            and (idx1[-1].hour == 15 and idx1[-1].minute in (15, 30))
                        )
                        search_start_1m = (m5_touch_ts + pd.Timedelta(minutes=1)) if is_close_ts_1m else m5_touch_ts
                        search_end_1m = m5_touch_ts + pd.Timedelta(minutes=5 if is_close_ts_1m else 4)
                        s1 = int(idx1.searchsorted(search_start_1m, side="left"))
                        end_win_1m = int(idx1.searchsorted(search_end_1m, side="right"))
                        e1_rel = _first_true(l1[s1:end_win_1m] <= tripwire, 0) if s1 < end_win_1m else -1
                        e1 = (s1 + e1_rel) if e1_rel >= 0 else -1

                        if e1 >= 0:
                            resolved_on_1m = True
                            exact_entry_ts = idx1[e1]
                            entry_hm = exact_entry_ts.hour * 60 + exact_entry_ts.minute
                            if cutoff is not None and entry_hm >= cutoff:
                                continue

                            if is_eod_exit and sq_off_hm is not None:
                                max_1m_hm = (
                                    sq_off_hm if is_close_ts_1m
                                    else (sq_off_hm - 1 if sq_off_hm != (15 * 60 + 29) else sq_off_hm)
                                )
                                sq_end_1m = int(np.searchsorted(hm1, max_1m_hm, side="right"))
                                if sq_end_1m <= e1:
                                    continue
                                last_close_hm_1m = int(hm1[sq_end_1m - 1]) + (0 if is_close_ts_1m else 1)
                                if (last_close_hm_1m - entry_hm) < 5:
                                    continue
                            else:
                                sq_end_1m = len(l1)

                            fill_src = "1m"
                            if o1[e1] <= sl_price:
                                outcome = "Skipped (Gapped Past SL)"
                                exit_ts_str = exact_entry_ts.strftime("%Y-%m-%d %H:%M")
                                exit_price = proximal
                            elif l1[e1] <= sl_price:
                                outcome = "Unsuccessful (SL Hit)"
                                exit_ts_str = exact_entry_ts.strftime("%Y-%m-%d %H:%M")
                                exit_price = sl_price
                            elif is_eod_exit:
                                kind, k = _scan_exit(l1, h1, sl_price, target_price, e1 + 1, sq_end_1m)
                                if kind == "SL":
                                    outcome, exit_price = "Unsuccessful (SL Hit)", sl_price
                                    exit_ts_str = idx1[k].strftime("%Y-%m-%d %H:%M")
                                elif kind == "TP":
                                    outcome, exit_price = f"Successful ({_fmt_rr(rr_ratio)} Target)", target_price
                                    exit_ts_str = idx1[k].strftime("%Y-%m-%d %H:%M")
                                else:
                                    last_i = sq_end_1m - 1
                                    exit_price = float(c1[last_i])
                                    exit_ts_str = idx1[last_i].strftime("%Y-%m-%d %H:%M")
                                    if exit_price > proximal:
                                        outcome = "Successful (EOD Close Profit)"
                                    elif exit_price < proximal:
                                        outcome = "Unsuccessful (EOD Close Loss)"
                                    else:
                                        outcome = "Breakeven (EOD Close)"
                            else:
                                kind, k = _scan_exit(l1, h1, sl_price, target_price, e1 + 1, len(l1))
                                if kind == "SL":
                                    outcome, exit_price = "Unsuccessful (SL Hit)", sl_price
                                    exit_ts_str = idx1[k].strftime("%Y-%m-%d %H:%M")
                                elif kind == "TP":
                                    outcome, exit_price = f"Successful ({_fmt_rr(rr_ratio)} Target)", target_price
                                    exit_ts_str = idx1[k].strftime("%Y-%m-%d %H:%M")
                                else:
                                    next_day_s5 = int(np.searchsorted(day5, day5[e], side="right"))
                                    kind5, k5 = _scan_exit(l5, h5, sl_price, target_price, next_day_s5, len(l5))
                                    if kind5 == "SL":
                                        outcome, exit_price = "Unsuccessful (SL Hit)", sl_price
                                        exit_ts_str = idx5[k5].strftime("%Y-%m-%d %H:%M")
                                    elif kind5 == "TP":
                                        outcome, exit_price = f"Successful ({_fmt_rr(rr_ratio)} Target)", target_price
                                        exit_ts_str = idx5[k5].strftime("%Y-%m-%d %H:%M")

                if not resolved_on_1m:
                    exact_entry_ts = m5_touch_ts
                    entry_hm = exact_entry_ts.hour * 60 + exact_entry_ts.minute
                    if cutoff is not None and entry_hm >= cutoff:
                        continue

                    day_end = int(np.searchsorted(day5, day5[e], side="right"))
                    if is_eod_exit and sq_off_hm is not None:
                        max_bar_hm = min(15 * 60 + 25, sq_off_hm - 5)
                        day_hm_slice = hm5[e:day_end]
                        sq_len5 = int(np.searchsorted(day_hm_slice, max_bar_hm, side="right"))
                        sq_end_5 = e + sq_len5
                        if sq_end_5 <= e:
                            continue
                        if (int(hm5[sq_end_5 - 1]) + 5 - entry_hm) < 5:
                            continue
                    else:
                        sq_end_5 = day_end

                    if o5[e] <= sl_price:
                        outcome = "Skipped (Gapped Past SL)"
                        exit_ts_str = exact_entry_ts.strftime("%Y-%m-%d %H:%M")
                        exit_price = proximal
                    elif l5[e] <= sl_price:
                        outcome = "Unsuccessful (SL Hit)"
                        exit_ts_str = exact_entry_ts.strftime("%Y-%m-%d %H:%M")
                        exit_price = sl_price
                    elif is_eod_exit:
                        kind, k = _scan_exit(l5, h5, sl_price, target_price, e + 1, sq_end_5)
                        if kind == "SL":
                            outcome, exit_price = "Unsuccessful (SL Hit)", sl_price
                            exit_ts_str = idx5[k].strftime("%Y-%m-%d %H:%M")
                        elif kind == "TP":
                            outcome, exit_price = f"Successful ({_fmt_rr(rr_ratio)} Target)", target_price
                            exit_ts_str = idx5[k].strftime("%Y-%m-%d %H:%M")
                        else:
                            last_i = sq_end_5 - 1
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
                            outcome, exit_price = f"Successful ({_fmt_rr(rr_ratio)} Target)", target_price
                            exit_ts_str = idx5[k].strftime("%Y-%m-%d %H:%M")
        else:
            if cutoff is not None and (trigger_bar_ts.hour * 60 + trigger_bar_ts.minute) >= cutoff:
                continue
            if tf_op[t] <= sl_price:
                outcome = "Skipped (Gapped Past SL)"
                exit_ts_str = trigger_bar_ts.strftime(fmt_tf)
                exit_price = proximal
            else:
                end_i = int(np.searchsorted(tf_day, tf_day[t], side="right")) if is_eod_exit else n
                kind, k = _scan_exit(tf_lo, tf_hi, sl_price, target_price, t, end_i, skip_first_tp=True)
                if kind == "SL":
                    outcome, exit_price = "Unsuccessful (SL Hit)", sl_price
                    exit_ts_str = tf_idx[k].strftime(fmt_tf)
                elif kind == "TP":
                    outcome = f"Successful ({_fmt_rr(rr_ratio)} Target)"
                    exit_price = target_price
                    exit_ts_str = tf_idx[k].strftime(fmt_tf)
                elif is_eod_exit and end_i > t:
                    exit_price = float(tf_cl[end_i - 1])
                    exit_ts_str = tf_idx[end_i - 1].strftime(fmt_tf)
                    if exit_price > proximal:
                        outcome = "Successful (EOD Close Profit)"
                    elif exit_price < proximal:
                        outcome = "Unsuccessful (EOD Close Loss)"
                    else:
                        outcome = "Breakeven (EOD Close)"

        end_of_data_ts = idx5[-1] if use_5m_for_trade else tf_idx[-1]
        if exit_ts_str != "-":
            try:
                ts_parsed = pd.Timestamp(exit_ts_str)
                trade_exit_ts = ts_parsed.tz_localize(IST) if ts_parsed.tzinfo is None else ts_parsed.tz_convert(IST)
            except Exception:
                trade_exit_ts = end_of_data_ts
        else:
            trade_exit_ts = end_of_data_ts

        if no_overlapping_trades and outcome != "Unverified (no 5m touch)":
            if any((exact_entry_ts < prev_exit) and (trade_exit_ts > prev_entry) for prev_entry, prev_exit in occupied_intervals):
                continue

        qty = max(1, int(risk_per_trade / risk_per_share))
        exit_price_r = round(sign * exit_price, 2)
        gross_pnl = round(qty * sign * (exit_price_r - proximal_r), 2)

        non_executed = outcome in ("Unverified (no 5m touch)", "Skipped (Gapped Past SL)")
        if non_executed:
            gross_pnl = 0.0
            charges = 0.0
        else:
            occupied_intervals.append((exact_entry_ts, trade_exit_ts))
            if deduct_charges:
                is_delivery = (not is_short) and (trade_exit_ts.date() > exact_entry_ts.date())
                charges = (
                    calc_dhan_delivery_charges(qty, proximal_r, exit_price_r, slippage_pct=slippage_pct)
                    if is_delivery
                    else calc_dhan_intraday_charges(qty, proximal_r, exit_price_r, is_short=is_short, slippage_pct=slippage_pct)
                )
            else:
                charges = 0.0
        net_pnl = round(gross_pnl - charges, 2)

        row_dict = {
            "Symbol": f"NSE:{symbol}",
            "Side": "Short" if is_short else "Long",
            "Timeframe": tf_label,
            "Exit Strategy": exit_strategy_choice,
            "Base Date": p["base_date"],
            "Entry Timestamp": exact_entry_ts.strftime("%Y-%m-%d %H:%M"),
            "Entry (Proximal)": proximal_r,
            "Distal": distal_r,
            "Stop Loss": sl_r,
            "Zone Width %": round(width_pct, 2),
            "RR": _fmt_rr(rr_ratio),
            "Target": target_r,
        }
        if min_avail_rr > 0 or is_confluence:
            row_dict["Avail RR"] = avail_rr_lbl
        if is_confluence and htf_match is not None:
            row_dict["HTF"] = htf_label
            row_dict["HTF Base Date"] = htf_match["htf_base_date"]
            row_dict["HTF Proximal"] = htf_match["htf_proximal"]
            row_dict["HTF Distal"] = htf_match["htf_distal"]
            row_dict["HTF Status"] = htf_match["htf_status"]
            row_dict["HTF Proximity"] = htf_match["prox_label"]
            row_dict["Offset vs HTF Prox %"] = htf_match["offset_pct"]

        row_dict.update({
            "Qty": qty,
            "Status": outcome,
            "Exit Timestamp": exit_ts_str,
            "Exit Price": exit_price_r,
            "Gross P&L (₹)": gross_pnl,
            "Charges (₹)": charges,
            "Net P&L (₹)": net_pnl,
            "Fill Source": fill_src
        })
        trades_found.append(row_dict)

    return trades_found, any_api_call


def backtest_symbol_chronological(symbol, sid, access_token, timeframe,
                                  entry_start_dt, entry_end_dt,
                                  risk_per_trade, exit_strategy_choice,
                                  min_price, base_ratio_max, leg_ratio_min,
                                  bo_pct, min_move_pct, gap_up_pct,
                                  buffer_pct, allow_pause, zone_width_thr_pct=2.0,
                                  custom_rr=3.0,
                                  entry_before_1230=False, include_shorts=False, use_1m_drilldown=True,
                                  no_overlapping_trades=True,
                                  eod_square_off_str="15:15",
                                  latest_eod_entry_str="14:45",
                                  exclude_special_sessions=True,
                                  deduct_charges=True,
                                  slippage_pct=0.0,
                                  # Pre-entry RR & risk filters
                                  min_avail_rr=0.0, rr_check_source="Nearest of HTF or LTF",
                                  max_risk_pct=0.0,
                                  # Confluence strategy parameters
                                  htf_years=10, ltf_days=90,
                                  htf_max_bases=3, htf_base_ratio_max=0.50,
                                  htf_legin_ratio_min=0.50, htf_legin_size_ratio=0.35,
                                  htf_legout_ratio_min=0.55, htf_bo_pct=0.01, htf_min_move_pct=8.0,
                                  bo_pct_75=0.005, move_pct_75=3.0,
                                  bo_pct_125=0.005, move_pct_125=3.5,
                                  proximity_mode="Inside HTF Zone or up to +X% beyond HTF Proximal",
                                  max_beyond_pct=5.0, min_offset_pct=-100.0,
                                  require_ltf_dist_inside_htf=True, require_untested_htf=True,
                                  sl_basis="LTF Distal ± 1%"):
    now_dt = get_ist_now()
    common_kw = dict(
        entry_start_dt=entry_start_dt, entry_end_dt=entry_end_dt,
        risk_per_trade=risk_per_trade, exit_strategy_choice=exit_strategy_choice,
        min_price=min_price, base_ratio_max=base_ratio_max, leg_ratio_min=leg_ratio_min,
        gap_up_pct=gap_up_pct, buffer_pct=buffer_pct, allow_pause=allow_pause,
        zone_width_thr_pct=zone_width_thr_pct, custom_rr=custom_rr,
        entry_before_1230=entry_before_1230, include_shorts=include_shorts,
        use_1m_drilldown=use_1m_drilldown, no_overlapping_trades=no_overlapping_trades,
        eod_square_off_str=eod_square_off_str, latest_eod_entry_str=latest_eod_entry_str,
        exclude_special_sessions=exclude_special_sessions,
        deduct_charges=deduct_charges, slippage_pct=slippage_pct,
        min_avail_rr=min_avail_rr, rr_check_source=rr_check_source, max_risk_pct=max_risk_pct
    )

    # 1. Standalone Daily or 125-Min
    if timeframe == "Daily (1D)":
        hist_start = entry_start_dt - timedelta(days=365 * 2)
        df_tf, called_tf = fetch_dhan_daily_incremental(sid, access_token, hist_start, now_dt)
        trades, called_sub = _run_ltf_backtest_on_df(
            symbol, sid, access_token, df_tf, "Daily (1D)", False,
            bo_pct=bo_pct, min_move_pct=min_move_pct, **common_kw
        )
        return trades, bool(called_tf or called_sub)

    if timeframe == "125-Min (125m)":
        hist_start = entry_start_dt - timedelta(days=max(90, int(ltf_days)))
        df_tf, called_tf = fetch_dhan_125m_incremental(sid, access_token, hist_start, now_dt)
        trades, called_sub = _run_ltf_backtest_on_df(
            symbol, sid, access_token, df_tf, "125-Min (125m)", True,
            bo_pct=bo_pct, min_move_pct=min_move_pct, **common_kw
        )
        return trades, bool(called_tf or called_sub)

    # 2. Monthly + Daily Confluence (1M + 1D)
    if timeframe == "Monthly + Daily Confluence (1M + 1D)":
        hist_start = entry_start_dt - timedelta(days=int(htf_years * 365 + 45))
        df_d, called_d = fetch_dhan_daily_incremental(sid, access_token, hist_start, now_dt)
        if df_d is None or len(df_d) < 60:
            return [], bool(called_d)
        df_m, _ = build_monthly_bars(df_d)
        if df_m is None or len(df_m) < 4:
            return [], bool(called_d)

        # Extract Monthly DZ (and Monthly SZ if shorts enabled OR RR check needs opposing Monthly SZ)
        htf_sides = ["long", "short"] if (include_shorts or min_avail_rr > 0 or rr_check_source != "LTF Opposing Zone only") else ["long"]
        htf_zones = []
        for hsd in htf_sides:
            htf_zones.extend(extract_htf_zones_for_backtest(
                df_m, df_daily=df_d, side=hsd,
                max_bases=htf_max_bases, base_ratio_max=htf_base_ratio_max,
                legin_ratio_min=htf_legin_ratio_min, legin_size_ratio=htf_legin_size_ratio,
                legout_ratio_min=htf_legout_ratio_min, bo_pct=htf_bo_pct,
                min_move_pct=htf_min_move_pct, allow_pause=allow_pause, date_fmt="%Y-%b"
            ))
        trade_sides = {"long", "short"} if include_shorts else {"long"}
        if not any(z["side"] in trade_sides and z["confirmed_date"] < entry_end_dt.date() for z in htf_zones):
            return [], bool(called_d)

        trades, called_sub = _run_ltf_backtest_on_df(
            symbol, sid, access_token, df_d, "Monthly + Daily", False,
            bo_pct=bo_pct, min_move_pct=min_move_pct,
            htf_label="Monthly", htf_zones=htf_zones,
            proximity_mode=proximity_mode, max_beyond_pct=max_beyond_pct,
            min_offset_pct=min_offset_pct, require_ltf_dist_inside_htf=require_ltf_dist_inside_htf,
            require_untested_htf=require_untested_htf, sl_basis=sl_basis,
            **common_kw
        )
        return trades, bool(called_d or called_sub)

    # 3. Weekly + 75m / 125m Confluence
    w_hist_start = entry_start_dt - timedelta(days=int(htf_years * 365 + 21))
    df_d, called_d = fetch_dhan_daily_incremental(sid, access_token, w_hist_start, now_dt)
    any_api = bool(called_d)
    if df_d is None or len(df_d) < 30:
        return [], any_api

    df_w, _ = build_weekly_bars(df_d)
    if df_w is None or len(df_w) < 4:
        return [], any_api

    htf_sides = ["long", "short"] if (include_shorts or min_avail_rr > 0 or rr_check_source != "LTF Opposing Zone only") else ["long"]
    htf_zones = []
    for hsd in htf_sides:
        htf_zones.extend(extract_htf_zones_for_backtest(
            df_w, df_daily=df_d, side=hsd,
            max_bases=htf_max_bases, base_ratio_max=htf_base_ratio_max,
            legin_ratio_min=htf_legin_ratio_min, legin_size_ratio=htf_legin_size_ratio,
            legout_ratio_min=htf_legout_ratio_min, bo_pct=htf_bo_pct,
            min_move_pct=htf_min_move_pct, allow_pause=allow_pause, date_fmt="%Y-%m-%d"
        ))

    trade_sides = {"long", "short"} if include_shorts else {"long"}
    active_w = [
        z for z in htf_zones
        if z["side"] in trade_sides
        and z["confirmed_date"] < entry_end_dt.date()
        and (z["invalidated_date"] is None or z["invalidated_date"] >= entry_start_dt.date())
    ]
    if not active_w:
        return [], any_api

    # Lossless pre-filter: skip 25m download if Daily prices in the LTF window never approached any active Weekly zone
    ltf_hist_start = entry_start_dt - timedelta(days=int(ltf_days))
    ltf_ts_start = pd.Timestamp(ltf_hist_start.date()).tz_localize(IST)
    ltf_ts_end = pd.Timestamp(entry_end_dt.date()).tz_localize(IST) + pd.Timedelta(hours=23, minutes=59)
    sub_d = df_d.loc[ltf_ts_start:ltf_ts_end]
    if not sub_d.empty:
        max_pct_reach = max(0.0, float(max_beyond_pct))
        reachable = False
        long_w = [z for z in active_w if z["side"] == "long"]
        short_w = [z for z in active_w if z["side"] == "short"]
        if long_w:
            max_long_ceil = max(z["proximal"] for z in long_w) * (1.0 + max_pct_reach / 100.0)
            if float(sub_d["Low"].min()) <= max_long_ceil:
                reachable = True
        if (not reachable) and short_w:
            min_short_floor = min(z["proximal"] for z in short_w) * (1.0 - max_pct_reach / 100.0)
            if float(sub_d["High"].max()) >= min_short_floor:
                reachable = True
        if not reachable:
            return [], any_api

    df_25, called_25 = fetch_dhan_intraday_incremental(sid, access_token, ltf_hist_start, now_dt, interval="25")
    any_api = any_api or bool(called_25)
    if df_25 is None or df_25.empty:
        return [], any_api

    if timeframe == "Weekly + 75m Confluence (1W + 75m)":
        ltf_runs = [("Weekly + 75m", build_75m_bars(df_25), bo_pct_75, move_pct_75)]
    elif timeframe == "Weekly + 125m Confluence (1W + 125m)":
        ltf_runs = [("Weekly + 125m", build_125m_bars(df_25), bo_pct_125, move_pct_125)]
    else:
        ltf_runs = [
            ("Weekly + 75m", build_75m_bars(df_25), bo_pct_75, move_pct_75),
            ("Weekly + 125m", build_125m_bars(df_25), bo_pct_125, move_pct_125),
        ]

    shared_m5 = {"loaded": False, "has5": False, "m5a": None, "idx5": None, "day5": None, "hm5": None}
    all_trades = []
    for lbl, df_ltf, l_bo, l_move in ltf_runs:
        tr, c_sub = _run_ltf_backtest_on_df(
            symbol, sid, access_token, df_ltf, lbl, True,
            bo_pct=l_bo, min_move_pct=l_move,
            htf_label="Weekly", htf_zones=htf_zones,
            proximity_mode=proximity_mode, max_beyond_pct=max_beyond_pct,
            min_offset_pct=min_offset_pct, require_ltf_dist_inside_htf=require_ltf_dist_inside_htf,
            require_untested_htf=require_untested_htf, sl_basis=sl_basis,
            m5_cache=shared_m5, **common_kw
        )
        any_api = any_api or bool(c_sub)
        all_trades.extend(tr)

    return all_trades, any_api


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
st.sidebar.title("🔑 DhanHQ API Key Login")

# Auto-load API Key, Secret, Client ID, and any active 24h session once per run
if "_creds_loaded" not in st.session_state:
    _init = load_api_key_state()
    st.session_state["dhan_client_id_inp"] = _init["client_id"]
    st.session_state["dhan_api_key_inp"] = _init["api_key"]
    st.session_state["dhan_api_secret_inp"] = _init["api_secret"]
    st.session_state["dhan_session_token"] = _init["session_token"]
    st.session_state["dhan_token_expiry"] = _init["token_expiry"]
    st.session_state["dhan_creds_source"] = _init["source"]
    st.session_state["_creds_loaded"] = True

# Apply any deferred widget updates BEFORE widgets are instantiated (avoids StreamlitWidgetAlreadyInstantiatedError)
_pending_cid = st.session_state.pop("_pending_client_id", None)
if _pending_cid:
    st.session_state["dhan_client_id_inp"] = _pending_cid

# Auto-capture ?tokenId=... callback if Dhan OAuth redirected back to this Streamlit app URL
try:
    _qp_token_id = st.query_params.get("tokenId")
    if isinstance(_qp_token_id, list):
        _qp_token_id = _qp_token_id[0] if _qp_token_id else None
except Exception:
    _qp_token_id = None

if _qp_token_id and st.session_state.get("_last_consumed_tid") != _qp_token_id:
    _ak_cb = st.session_state.get("dhan_api_key_inp", "")
    _as_cb = st.session_state.get("dhan_api_secret_inp", "")
    if _ak_cb and _as_cb:
        _exch, _exch_err = dhan_consume_consent(_qp_token_id, _ak_cb, _as_cb)
        st.session_state["_last_consumed_tid"] = _qp_token_id
        if _exch:
            st.session_state["dhan_session_token"] = _exch["session_token"]
            if _exch.get("client_id"):
                st.session_state["dhan_client_id_inp"] = _exch["client_id"]
            st.session_state["dhan_token_expiry"] = _exch.get("expiry", "")
            st.session_state.pop("_dhan_login_url", None)
            try:
                save_api_key_state(
                    st.session_state["dhan_client_id_inp"], _ak_cb, _as_cb,
                    st.session_state["dhan_session_token"], st.session_state["dhan_token_expiry"]
                )
            except Exception:
                pass
            try:
                del st.query_params["tokenId"]
            except Exception:
                pass
            st.sidebar.success("Logged in via Dhan API Key!")
        else:
            st.sidebar.error(_exch_err)

# Drop active session automatically if its 24h expiry has passed
if st.session_state.get("dhan_session_token") and _is_token_expired(st.session_state.get("dhan_token_expiry", "")):
    st.session_state["dhan_session_token"] = ""
    st.session_state["dhan_token_expiry"] = ""

dhan_client_id = st.sidebar.text_input("Dhan Client ID", type="password", key="dhan_client_id_inp")
dhan_api_key = st.sidebar.text_input("Dhan API Key (app_id)", type="password", key="dhan_api_key_inp")
dhan_api_secret = st.sidebar.text_input("Dhan API Secret (app_secret)", type="password", key="dhan_api_secret_inp")
dhan_access_token = st.session_state.get("dhan_session_token", "")

# Connection Status Indicator
_src_lbl = st.session_state.get("dhan_creds_source", "none")
_exp_lbl = st.session_state.get("dhan_token_expiry", "")
if dhan_client_id and dhan_access_token:
    _st_msg = f"🟢 **Connected via API Key** (keys: `{_src_lbl}`)"
    if _exp_lbl:
        _st_msg += f"  \nSession expires: `{_exp_lbl}`"
    st.sidebar.success(_st_msg)
elif dhan_client_id and dhan_api_key and dhan_api_secret:
    st.sidebar.info(f"🔑 API Key loaded (`{_src_lbl}`). Click **Login with Dhan API Key** below to start today's 24h session.")
else:
    st.sidebar.warning("Enter your **Client ID**, **API Key**, and **API Secret** (or add them to Streamlit Secrets).")

# Primary API Key Login Trigger
_login_btn_lbl = "🔄 Re-Login with Dhan API Key" if dhan_access_token else "🔑 Login with Dhan API Key"
if st.sidebar.button(_login_btn_lbl, type=("secondary" if dhan_access_token else "primary"), use_container_width=True):
    _login_url, _cid_app, _c_err = dhan_generate_consent_url(dhan_client_id, dhan_api_key, dhan_api_secret)
    if _login_url:
        try:
            save_api_key_state(
                dhan_client_id, dhan_api_key, dhan_api_secret,
                dhan_access_token, st.session_state.get("dhan_token_expiry", "")
            )
            st.session_state["dhan_creds_source"] = "local file"
        except Exception:
            pass
        st.session_state["_dhan_login_url"] = _login_url
    else:
        st.sidebar.error(_c_err)

if st.session_state.get("_dhan_login_url"):
    st.sidebar.link_button("➡️ Open Dhan 2FA Login", st.session_state["_dhan_login_url"], use_container_width=True)
    st.sidebar.caption(
        "If your Dhan App Redirect URL is this app, login finishes automatically. "
        "Otherwise paste the redirected URL (or `tokenId`) below:"
    )
    _manual_tid = st.sidebar.text_input("Redirect URL or tokenId", key="dhan_manual_tid")
    if st.sidebar.button("⚡ Complete API Key Login", type="primary", use_container_width=True):
        _ex, _ex_err = dhan_consume_consent(_manual_tid, dhan_api_key, dhan_api_secret)
        if _ex:
            _resolved_cid = _ex.get("client_id") or dhan_client_id
            st.session_state["dhan_session_token"] = _ex["session_token"]
            if _resolved_cid and _resolved_cid != dhan_client_id:
                st.session_state["_pending_client_id"] = _resolved_cid
            st.session_state["dhan_token_expiry"] = _ex.get("expiry", "")
            st.session_state.pop("_dhan_login_url", None)
            try:
                save_api_key_state(
                    _resolved_cid, dhan_api_key, dhan_api_secret,
                    _ex["session_token"], _ex.get("expiry", "")
                )
            except Exception:
                pass
            st.sidebar.success("Connected via Dhan API Key!")
            st.rerun()
        else:
            st.sidebar.error(_ex_err)

# Save / Logout controls
_cb1, _cb2 = st.sidebar.columns(2)
with _cb1:
    if st.button("💾 Save Keys", use_container_width=True, help="Saves Client ID, API Key, and API Secret locally in .dhan_credentials.json so you never have to re-type them."):
        try:
            save_api_key_state(
                dhan_client_id, dhan_api_key, dhan_api_secret,
                dhan_access_token, st.session_state.get("dhan_token_expiry", "")
            )
            st.session_state["dhan_creds_source"] = "local file"
            st.sidebar.success("API Key saved locally!")
        except Exception as e:
            st.sidebar.error(f"Could not save: {e}")
with _cb2:
    if st.button("🚪 Logout", use_container_width=True, disabled=not bool(dhan_access_token), help="Ends the active 24h session while keeping your saved API Key."):
        st.session_state["dhan_session_token"] = ""
        st.session_state["dhan_token_expiry"] = ""
        st.session_state.pop("_dhan_login_url", None)
        try:
            save_api_key_state(dhan_client_id, dhan_api_key, dhan_api_secret, "", "")
        except Exception:
            pass
        st.rerun()

if os.path.exists(CREDS_FILE):
    if st.sidebar.button("🧹 Forget Locally Saved Keys", use_container_width=True):
        clear_local_credentials()
        st.session_state["dhan_session_token"] = ""
        st.session_state["dhan_token_expiry"] = ""
        st.session_state["dhan_creds_source"] = "cleared"
        st.sidebar.success("Cleared saved local keys.")
        st.rerun()

api_rps = st.sidebar.slider("API speed (requests/sec)", 1, 5, 4,
                            help="Lower this if you see many rate-limit retries after a run.")
LIMITER.set_rate(api_rps)

st.sidebar.markdown("---")
st.sidebar.title("💾 Incremental Data Cache")
d_cnt, i25_cnt, i5_cnt, i1_cnt = get_cache_stats()
st.sidebar.caption(
    f"Cached: **{d_cnt}** Daily | **{i25_cnt}** 25m | **{i5_cnt}** 5m | **{i1_cnt}** 1m files.\n"
    f"Latest expected trading day: `{get_expected_latest_market_date()}`."
)

# Backup is built ONLY when asked (building it reads + gzips the whole cache; doing that on every rerun froze the app)
if d_cnt > 0 or i25_cnt > 0 or i5_cnt > 0 or i1_cnt > 0:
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
        try:
            cnt = import_cache_bundle_bytes(uploaded_cache.getvalue())
            st.sidebar.success(f"Restored {cnt} cached stock files!")
            st.rerun()
        except Exception as e:
            st.sidebar.error(f"Invalid cache archive: {e}")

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
    "All Nifty Stocks (Incl. Outside Nifty 500, CMP > ₹100)",
    UNIVERSE_5X
]
selected_universe = st.sidebar.selectbox(
    "Select Stock Universe", UNIVERSE_OPTIONS, index=1,
    help="Applies across all Scanners, Confluence Tabs, and the Backtester."
)

default_min_price = 100.0 if selected_universe.startswith("All Nifty") else 60.0
min_cmp = st.sidebar.number_input(
    "Minimum Stock Price (CMP > ₹)", value=default_min_price, step=5.0,
    key=f"min_cmp_{selected_universe}"
)

include_etfs = False
if selected_universe == UNIVERSE_5X:
    include_etfs = st.sidebar.checkbox("Include ETFs / funds with 5x", value=False,
                                       help="Off = only company stocks (INE ISINs). On = also ETFs such as NIFTYBEES.")
    lev_up = st.sidebar.file_uploader("Update 5x list (paste Dhan's table into a .txt)", type=["txt", "tsv"], key="lev_up")
    if lev_up is not None and st.sidebar.button("Save uploaded 5x list", use_container_width=True):
        new_st, new_etf = parse_leverage_list(lev_up.read().decode("utf-8", errors="ignore"))
        if len(new_st) >= 50:
            os.makedirs(CACHE_ROOT, exist_ok=True)
            with open(LEVERAGE_FILE, "w") as f:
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
    _slider_min = min(50, total_available - 1) if total_available <= 50 else 50
    _slider_step = 50 if (total_available - _slider_min) >= 50 else 1
    max_stocks = st.sidebar.slider(
        "Max Stocks to Process",
        min_value=_slider_min,
        max_value=total_available,
        value=total_available,
        step=_slider_step
    )

st.sidebar.markdown("---")
st.sidebar.title("⚙️ Demand Zone Rules")

base_body_pct = st.sidebar.number_input("Base Candle Body < %", value=40.0, step=5.0)
leg_body_pct = st.sidebar.number_input("Leg Candle Body > %", value=65.0, step=5.0)
gap_up_min_pct = st.sidebar.number_input("Gap-Up Leg-Out Min Opening %", value=1.5, step=0.25)
test_buffer_pct = st.sidebar.number_input("Proximal Touch Buffer %", value=0.25, step=0.05)
allow_pause_candle = st.sidebar.selectbox("Allow 1 Pause Base Candle", [True, False], index=0)

st.sidebar.markdown("---")
st.sidebar.title("⏳ Demand Zone Age Filter")
dz_age_filter = st.sidebar.selectbox(
    "Age of Demand Zone",
    DZ_AGE_OPTIONS,
    index=0,
    key="dz_age_filter",
    help="Filters Demand Zones across all scanner tabs instantly without re-scanning."
)
if dz_age_filter not in ("All Ages", "More than 1 Year Old"):
    dz_age_mode = st.sidebar.selectbox(
        "Age Filter Mode",
        DZ_AGE_MODES,
        index=0,
        key="dz_age_mode",
        help="Choose whether '3 Months Old' means ≤ 3 months, exact 2–3 month bucket, or ≥ 3 months."
    )
else:
    dz_age_mode = DZ_AGE_MODES[0]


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
    LIMITER.retries = LIMITER.failures = LIMITER.auth_errors = 0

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
    if LIMITER.auth_errors:
        st.error(f"DhanHQ returned {LIMITER.auth_errors} authentication error(s) (HTTP 401/403). Your 24h API Key session may have expired—click **🔑 Login with Dhan API Key** in the left sidebar and retry.")
    if LIMITER.retries or LIMITER.failures:
        msg += f" Rate-limit retries: {LIMITER.retries}, failed requests: {LIMITER.failures} (lower API speed if high)."
    status.success(msg)
    if st_["errs"]:
        st.warning(f"{len(st_['errs'])} stocks errored, e.g. {st_['errs'][0]}")
    return st_["hits"]


def run_htf_zone_scan(tf_kind, years_lookback, label, max_bases, base_pct,
                      legin_pct, legin_size_ratio, legout_pct, bo_pct,
                      move_pct, min_legouts, require_untested):
    scan_universe = mapped_stocks[:max_stocks]
    sec_ids = [sid for _, sid in scan_universe]
    with st.spinner("Fetching live LTP quotes from DhanHQ & filtering by CMP..."):
        ltp_map = fetch_dhan_ltp_batch(sec_ids, dhan_client_id, dhan_access_token)
    eligible = eligible_by_price(scan_universe, ltp_map, min_cmp)
    total = max(1, len(eligible))

    now_dt = get_ist_now()
    from_dt = max(datetime(1995, 1, 1), now_dt - timedelta(days=int(years_lookback * 365 + 45)))

    kw = dict(
        tf_kind=tf_kind,
        min_price=min_cmp,
        max_bases=max_bases,
        base_ratio_max=base_pct / 100.0,
        legin_ratio_min=legin_pct / 100.0,
        legin_size_ratio=legin_size_ratio,
        legout_ratio_min=legout_pct / 100.0,
        bo_pct=bo_pct / 100.0,
        min_move_pct=move_pct,
        min_legouts=min_legouts,
        buffer_pct=test_buffer_pct / 100.0,
        allow_pause=allow_pause_candle,
        require_untested=require_untested
    )

    def work(item):
        sym, sid = item
        try:
            df_d, called = fetch_dhan_daily_incremental(sid, dhan_access_token, from_dt, now_dt)
            zones = []
            if df_d is not None and not df_d.empty:
                live = ltp_map.get(sid)
                cmp_ = live if live is not None else float(df_d['Close'].iloc[-1])
                if cmp_ > min_cmp:
                    zones = detect_live_htf_demand_zones(df_d, sym, cmp_, **kw)
            return sym, called, zones, None
        except Exception as e:
            return sym, False, [], f"{sym}: {e}"

    progress = st.progress(0.0)
    status = st.empty()
    st_ = {"api": 0, "hits": [], "errs": []}
    t0 = time.time()
    LIMITER.retries = LIMITER.failures = LIMITER.auth_errors = 0

    def on_progress(n, res):
        sym, called, zones, err = res
        st_["api"] += 1 if called else 0
        st_["hits"].extend(zones)
        if err:
            st_["errs"].append(err)
        if n % 5 == 0 or n == total:
            progress.progress(min(1.0, n / total))
            status.text(f"{label}: {n}/{total} done • {len(st_['hits'])} zones • {st_['api']} API downloads • {time.time() - t0:.0f}s elapsed")

    run_pool(eligible, work, on_progress)
    msg = (f"{label} complete in {time.time() - t0:.0f}s: {len(st_['hits'])} zones found "
           f"({st_['api']} downloaded, {len(eligible) - st_['api']} from cache).")
    if LIMITER.auth_errors:
        st.error(f"DhanHQ returned {LIMITER.auth_errors} authentication error(s) (HTTP 401/403). Your 24h API Key session may have expired—click **🔑 Login with Dhan API Key** in the left sidebar and retry.")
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

for key in (
    "daily_results", "m125_results",
    "weekly_results", "monthly_results", "quarterly_results", "half_yearly_results", "yearly_results",
    "confluence_results", "weekly_conf_results", "bt_results"
):
    if key not in st.session_state:
        st.session_state[key] = pd.DataFrame()

(
    tab_125m, tab_daily,
    tab_weekly, tab_monthly, tab_quarterly, tab_half_yearly, tab_yearly,
    tab_conf, tab_wconf, tab_bt
) = st.tabs([
    "⏱️ 125m DZ",
    "📅 Daily DZ",
    "📆 Weekly DZ",
    "🗓️ Monthly DZ",
    "📊 Quarterly DZ",
    "📈 Half-Yearly DZ",
    "🏛️ Yearly DZ",
    "🏔️ M+D Confluence",
    "🌊 W+75m/125m",
    "🧪 Backtester"
])

view_cols = ["Gfinance ticket", "CMP", "Base date", "Zone Age", "Proximal", "Distal",
             "Legout candles", "Legout % move", "Required fall %"]

SCAN_COLCFG = {
    "CMP": st.column_config.NumberColumn("CMP (₹)", format="%.2f"),
    "Proximal": st.column_config.NumberColumn("Proximal (₹)", format="%.2f"),
    "Distal": st.column_config.NumberColumn("Distal (₹)", format="%.2f"),
    "Required fall %": st.column_config.NumberColumn("Required fall (%)", format="%.2f"),
}


def _col_letter(idx):
    return chr(ord("A") + idx)


def sheets_tsv(df_show, cols=None):
    cols = cols or [c for c in view_cols if c in df_show.columns]
    sym_col = _col_letter(cols.index("Gfinance ticket"))
    cmp_col = _col_letter(cols.index("CMP"))
    prox_col = _col_letter(cols.index("Proximal"))
    lines = ["\t".join(cols)]
    for r_i, r in df_show.iterrows():
        rn = r_i + 2
        row_vals = []
        for c in cols:
            if c == "CMP":
                row_vals.append(f'=GOOGLEFINANCE({sym_col}{rn}, "price")')
            elif c == "Required fall %":
                row_vals.append(f"=({cmp_col}{rn}-{prox_col}{rn})/{cmp_col}{rn}")
            else:
                row_vals.append(str(r[c]))
        lines.append("\t".join(row_vals))
    return "\n".join(lines)


def render_scan_results(df_res, zone_label, within_pct, tag, csv_prefix, tsv_name, max_per_stock=2):
    df_filtered = filter_df_by_zone_age(df_res, dz_age_filter, dz_age_mode)
    if df_filtered is None or df_filtered.empty:
        st.warning(
            f"Found **{len(df_res)}** total {tag} zone(s), but **0** match the current sidebar age filter "
            f"(`{dz_age_filter}` — `{dz_age_mode}`). Change **Age of Demand Zone** in the sidebar to view them."
        )
        return

    df_show = df_filtered.sort_values(by="Required fall %", ascending=True)
    if max_per_stock and max_per_stock > 0:
        df_show = df_show.groupby("Gfinance ticket", sort=False).head(max_per_stock)
    df_show = df_show.reset_index(drop=True)

    show_cols = [c for c in (
        ["Gfinance ticket", "CMP", "Base date", "Zone Age", "Proximal", "Distal",
         "Legout candles", "Legout % move", "Status", "Required fall %"]
    ) if c in df_show.columns]

    m1, m2, m3 = st.columns(3)
    m1.markdown(f'<div class="metric-box"><div class="metric-val">{len(df_show)}</div><div class="metric-lbl">{zone_label} Matching Zones</div></div>', unsafe_allow_html=True)
    m2.markdown(f'<div class="metric-box"><div class="metric-val">{df_show.iloc[0]["Gfinance ticket"]}</div><div class="metric-lbl">Closest to Entry</div></div>', unsafe_allow_html=True)
    m3.markdown(f'<div class="metric-box"><div class="metric-val">{len(df_show[df_show["Required fall %"] <= within_pct])}</div><div class="metric-lbl">Within {within_pct:g}% of Entry</div></div>', unsafe_allow_html=True)

    if dz_age_filter != "All Ages":
        _mode_note = "" if dz_age_filter == "More than 1 Year Old" else f" ({dz_age_mode})"
        st.caption(f"⏳ Age Filter Active: **{dz_age_filter}**{_mode_note} — showing {len(df_show)} of {len(df_res)} scanned zone(s).")

    st.markdown(f"### 📋 {tag} Demand Zones")
    st.dataframe(df_show[show_cols], column_config=SCAN_COLCFG, use_container_width=True, height=450, hide_index=True)

    c_a, c_b = st.columns(2)
    with c_a:
        st.download_button(
            f"📥 Download {zone_label} DZ CSV",
            data=df_show[show_cols].to_csv(index=False).encode('utf-8'),
            file_name=f"{csv_prefix}_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
            mime="text/csv", use_container_width=True,
            key=f"dl_csv_{csv_prefix}")
    with c_b:
        st.download_button(
            f"📋 Download Google Sheets TSV ({zone_label})",
            data=sheets_tsv(df_show, show_cols), file_name=tsv_name,
            mime="text/tab-separated-values", use_container_width=True,
            key=f"dl_tsv_{csv_prefix}")


def render_htf_scanner_tab(tf_kind, icon, title_label, state_key, lookback_opts,
                           default_bases, default_base_pct, default_legin_pct,
                           legin_size_ratio, default_legout_pct, default_bo_pct,
                           default_move_pct, within_pct, csv_prefix, tsv_name):
    st.subheader(f"{icon} {title_label} Demand Zones")
    st.caption(
        f"Resamples your incremental Daily cache into completed **{title_label}** candles (excluding the incomplete running period) "
        f"and checks live price + running-period daily candles for invalidation and touches. "
        f"Use **⏳ Demand Zone Age Filter** in the sidebar to filter results instantaneously."
    )

    h1, h2, h3, h4, h5 = st.columns([1.05, 1.0, 1.0, 1.05, 1.35])
    with h1:
        htf_years = st.selectbox(
            f"{title_label} Lookback", lookback_opts, index=0,
            format_func=lambda x: f"{x} Years", key=f"htf_{tf_kind}_years"
        )
    with h2:
        htf_bo = st.number_input(
            f"{title_label} Breakout ≥ %", value=float(default_bo_pct), step=0.25, key=f"htf_{tf_kind}_bo"
        )
    with h3:
        htf_move = st.number_input(
            f"{title_label} Min Move ≥ %", value=float(default_move_pct), step=1.0, key=f"htf_{tf_kind}_move"
        )
    with h4:
        htf_min_lo = st.selectbox(
            "Min Leg-Out Candles", [1, 2, 3], index=0, key=f"htf_{tf_kind}_minlo"
        )
    with h5:
        st.write("")
        run_htf = st.button(f"{icon} Scan {title_label} DZ", type="primary", use_container_width=True, key=f"run_{tf_kind}_btn")

    with st.expander(f"⚙️ {title_label} Zone Quality Settings"):
        q1, q2, q3, q4, q5 = st.columns(5)
        with q1:
            base_idx = [1, 2, 3].index(default_bases) if default_bases in (1, 2, 3) else 1
            htf_max_bases = st.selectbox("Max Base Candles", [1, 2, 3], index=base_idx, key=f"htf_{tf_kind}_bases")
        with q2:
            htf_base_pct = st.number_input("Base Body < %", value=float(default_base_pct), step=5.0, key=f"htf_{tf_kind}_bpct")
        with q3:
            htf_legin_pct = st.number_input("Leg-In Body > %", value=float(default_legin_pct), step=5.0, key=f"htf_{tf_kind}_lipct")
        with q4:
            htf_legout_pct = st.number_input("Leg-Out Body > %", value=float(default_legout_pct), step=5.0, key=f"htf_{tf_kind}_lopct")
        with q5:
            htf_untested = st.checkbox(
                "100% Untested Only", value=True, key=f"htf_{tf_kind}_untested",
                help="Uncheck to also show intact zones that have been tapped without closing below Distal."
            )

    if run_htf:
        if not dhan_client_id or not dhan_access_token:
            st.error("Please log in using **🔑 Login with Dhan API Key** in the left sidebar first.")
        else:
            hits = run_htf_zone_scan(
                tf_kind=tf_kind,
                years_lookback=htf_years,
                label=f"{title_label} scan",
                max_bases=htf_max_bases,
                base_pct=htf_base_pct,
                legin_pct=htf_legin_pct,
                legin_size_ratio=legin_size_ratio,
                legout_pct=htf_legout_pct,
                bo_pct=htf_bo,
                move_pct=htf_move,
                min_legouts=htf_min_lo,
                require_untested=htf_untested
            )
            st.session_state[state_key] = pd.DataFrame(hits)

    if not st.session_state[state_key].empty:
        render_scan_results(
            st.session_state[state_key], title_label, within_pct, title_label, csv_prefix, tsv_name
        )
    else:
        st.info(f"Select your Stock Universe in the sidebar and click **'{icon} Scan {title_label} DZ'**.")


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
            st.error("Please log in using **🔑 Login with Dhan API Key** in the left sidebar first.")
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
            st.error("Please log in using **🔑 Login with Dhan API Key** in the left sidebar first.")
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
# HTF TABS: WEEKLY, MONTHLY, QUARTERLY, HALF-YEARLY, YEARLY DZ
# =============================================================
with tab_weekly:
    render_htf_scanner_tab(
        tf_kind="weekly", icon="📆", title_label="Weekly", state_key="weekly_results",
        lookback_opts=[5, 3, 10, 2], default_bases=2, default_base_pct=45.0,
        default_legin_pct=55.0, legin_size_ratio=0.40, default_legout_pct=60.0,
        default_bo_pct=2.0, default_move_pct=10.0, within_pct=5.0,
        csv_prefix="Dhan_Weekly_DZ", tsv_name="Dhan_Weekly_DZ_GoogleSheets.tsv"
    )

with tab_monthly:
    render_htf_scanner_tab(
        tf_kind="monthly", icon="🗓️", title_label="Monthly", state_key="monthly_results",
        lookback_opts=[10, 15, 5, 20], default_bases=3, default_base_pct=50.0,
        default_legin_pct=50.0, legin_size_ratio=0.35, default_legout_pct=55.0,
        default_bo_pct=1.0, default_move_pct=8.0, within_pct=7.0,
        csv_prefix="Dhan_Monthly_DZ", tsv_name="Dhan_Monthly_DZ_GoogleSheets.tsv"
    )

with tab_quarterly:
    render_htf_scanner_tab(
        tf_kind="quarterly", icon="📊", title_label="Quarterly", state_key="quarterly_results",
        lookback_opts=[15, 20, 10, 25], default_bases=3, default_base_pct=50.0,
        default_legin_pct=50.0, legin_size_ratio=0.35, default_legout_pct=55.0,
        default_bo_pct=1.0, default_move_pct=12.0, within_pct=10.0,
        csv_prefix="Dhan_Quarterly_DZ", tsv_name="Dhan_Quarterly_DZ_GoogleSheets.tsv"
    )

with tab_half_yearly:
    render_htf_scanner_tab(
        tf_kind="half_yearly", icon="📈", title_label="Half-Yearly", state_key="half_yearly_results",
        lookback_opts=[20, 25, 15, 10], default_bases=2, default_base_pct=50.0,
        default_legin_pct=50.0, legin_size_ratio=0.35, default_legout_pct=55.0,
        default_bo_pct=1.0, default_move_pct=15.0, within_pct=12.0,
        csv_prefix="Dhan_HalfYearly_DZ", tsv_name="Dhan_HalfYearly_DZ_GoogleSheets.tsv"
    )

with tab_yearly:
    render_htf_scanner_tab(
        tf_kind="yearly", icon="🏛️", title_label="Yearly", state_key="yearly_results",
        lookback_opts=[25, 20, 15, 30], default_bases=2, default_base_pct=50.0,
        default_legin_pct=50.0, legin_size_ratio=0.35, default_legout_pct=55.0,
        default_bo_pct=1.0, default_move_pct=20.0, within_pct=15.0,
        csv_prefix="Dhan_Yearly_DZ", tsv_name="Dhan_Yearly_DZ_GoogleSheets.tsv"
    )

# =============================================================
# TAB 3: DAILY-IN-MONTHLY CONFLUENCE (1D + 1M)
# =============================================================
with tab_conf:
    st.subheader("🏔️ Daily DZ Inside / Up To +5% Above Monthly DZ")
    st.caption(
        f"Finds stocks with a strict untested **Daily Demand Zone** lying either **within a valid Monthly DZ** "
        f"(`M-Distal ≤ D-Distal < D-Proximal ≤ M-Proximal`) or with its **Daily Proximal up to X% above the Monthly Proximal**. "
        f"Uses the incremental Daily cache (resampled to completed Monthly candles)."
    )

    mc1, mc2, mc3, mc4 = st.columns([1.1, 1.1, 1.2, 1.4])
    with mc1:
        conf_years = st.selectbox("Monthly/Daily Lookback", [10, 15, 5], index=0, format_func=lambda x: f"{x} Years", key="conf_years")
        conf_max_above = st.number_input("Max Daily Prox Above M-Prox (%)", min_value=0.0, max_value=25.0, value=5.0, step=0.5, key="conf_max_above")
    with mc2:
        conf_d_bo = st.number_input("Daily Breakout ≥ %", value=1.0, step=0.25, key="conf_d_bo")
        conf_d_move = st.number_input("Daily Min Move ≥ %", value=7.0, step=0.5, key="conf_d_move")
    with mc3:
        conf_m_bases = st.selectbox("Max Monthly Base Candles", [3, 2, 1], index=0, key="conf_m_bases")
        conf_m_untested = st.checkbox(
            "Require 100% Untested Monthly DZ", value=True, key="conf_m_untested",
            help="On = Monthly DZ must never have been tapped. Off = also includes intact Monthly DZs that were tapped without closing below Monthly Distal and produced a fresh Daily DZ bounce."
        )
    with mc4:
        st.write("")
        st.write("")
        run_conf = st.button("🏔️ Scan Daily + Monthly Confluence", type="primary", use_container_width=True)

    with st.expander("⚙️ Monthly Demand Zone Quality Thresholds (MTFA Relaxed Defaults)"):
        mr1, mr2, mr3, mr4, mr5 = st.columns(5)
        with mr1:
            conf_m_base_pct = st.number_input("Monthly Base Body < %", value=50.0, step=5.0, key="conf_m_base_pct")
        with mr2:
            conf_m_legin_pct = st.number_input("Monthly Leg-In Body > %", value=50.0, step=5.0, key="conf_m_legin_pct")
        with mr3:
            conf_m_legout_pct = st.number_input("Monthly Leg-Out Body > %", value=55.0, step=5.0, key="conf_m_legout_pct")
        with mr4:
            conf_m_bo_pct = st.number_input("Monthly Breakout ≥ %", value=1.0, step=0.5, key="conf_m_bo_pct")
        with mr5:
            conf_m_move_pct = st.number_input("Monthly Min Move ≥ %", value=8.0, step=1.0, key="conf_m_move_pct")

    if run_conf:
        if not dhan_client_id or not dhan_access_token:
            st.error("Please log in using **🔑 Login with Dhan API Key** in the left sidebar first.")
        else:
            scan_universe = mapped_stocks[:max_stocks]
            sec_ids = [sid for _, sid in scan_universe]
            with st.spinner("Fetching live LTP quotes from DhanHQ & filtering by CMP..."):
                ltp_map = fetch_dhan_ltp_batch(sec_ids, dhan_client_id, dhan_access_token)
            eligible = eligible_by_price(scan_universe, ltp_map, min_cmp)
            total = max(1, len(eligible))

            now_dt = get_ist_now()
            from_dt = now_dt - timedelta(days=int(conf_years * 365 + 45))

            conf_kw = dict(
                min_price=min_cmp,
                d_base_ratio_max=base_body_pct / 100.0,
                d_leg_ratio_min=leg_body_pct / 100.0,
                d_bo_pct=conf_d_bo / 100.0,
                d_min_move_pct=conf_d_move,
                d_gap_up_pct=gap_up_min_pct / 100.0,
                d_buffer_pct=test_buffer_pct / 100.0,
                allow_pause=allow_pause_candle,
                m_max_bases=conf_m_bases,
                m_base_ratio_max=conf_m_base_pct / 100.0,
                m_legin_ratio_min=conf_m_legin_pct / 100.0,
                m_legin_size_ratio=0.35,
                m_legout_ratio_min=conf_m_legout_pct / 100.0,
                m_bo_pct=conf_m_bo_pct / 100.0,
                m_min_move_pct=conf_m_move_pct,
                require_untested_monthly=conf_m_untested,
                max_above_pct=conf_max_above
            )

            def conf_work(item):
                sym, sid = item
                try:
                    df_d, called = fetch_dhan_daily_incremental(sid, dhan_access_token, from_dt, now_dt)
                    hits = []
                    if df_d is not None and not df_d.empty:
                        live = ltp_map.get(sid)
                        cmp_ = live if live is not None else float(df_d['Close'].iloc[-1])
                        if cmp_ > min_cmp:
                            hits = detect_daily_in_monthly_zones(df_d, sym, cmp_, **conf_kw)
                    return sym, called, hits, None
                except Exception as e:
                    return sym, False, [], f"{sym}: {e}"

            progress = st.progress(0.0)
            status = st.empty()
            c_state = {"api": 0, "hits": [], "errs": []}
            t0 = time.time()
            LIMITER.retries = LIMITER.failures = LIMITER.auth_errors = 0

            def conf_progress(n, res):
                sym, called, hits, err = res
                c_state["api"] += 1 if called else 0
                c_state["hits"].extend(hits)
                if err:
                    c_state["errs"].append(err)
                if n % 5 == 0 or n == total:
                    progress.progress(min(1.0, n / total))
                    status.text(f"Confluence scan: {n}/{total} done • {len(c_state['hits'])} matches • {c_state['api']} API downloads • {time.time() - t0:.0f}s")

            run_pool(eligible, conf_work, conf_progress)
            msg = (f"Daily-in-Monthly scan complete in {time.time() - t0:.0f}s: {len(c_state['hits'])} confluence zones "
                   f"({c_state['api']} downloaded, {len(eligible) - c_state['api']} from cache).")
            if LIMITER.auth_errors:
                st.error(f"DhanHQ returned {LIMITER.auth_errors} authentication error(s) (HTTP 401/403). Your 24h API Key session may have expired—click **🔑 Login with Dhan API Key** in the left sidebar and retry.")
            if LIMITER.retries or LIMITER.failures:
                msg += f" Rate-limit retries: {LIMITER.retries}, failed requests: {LIMITER.failures}."
            status.success(msg)
            if c_state["errs"]:
                st.warning(f"{len(c_state['errs'])} stocks errored, e.g. {c_state['errs'][0]}")
            st.session_state.confluence_results = pd.DataFrame(c_state["hits"])

    if not st.session_state.confluence_results.empty:
        df_conf_all = st.session_state.confluence_results.sort_values(by="Required fall %", ascending=True).reset_index(drop=True)
        n_inside = int((df_conf_all["_align_cat"] == "Inside Monthly DZ").sum())
        n_above = int((df_conf_all["_align_cat"] == "Above Monthly Prox").sum())

        k1, k2, k3, k4 = st.columns(4)
        k1.markdown(f'<div class="metric-box"><div class="metric-val">{len(df_conf_all)}</div><div class="metric-lbl">Total Confluence Setups</div></div>', unsafe_allow_html=True)
        k2.markdown(f'<div class="metric-box"><div class="metric-val win-text">{n_inside}</div><div class="metric-lbl">Inside Monthly DZ</div></div>', unsafe_allow_html=True)
        k3.markdown(f'<div class="metric-box"><div class="metric-val">{n_above}</div><div class="metric-lbl">0–{conf_max_above:g}% Above M-Prox</div></div>', unsafe_allow_html=True)
        k4.markdown(f'<div class="metric-box"><div class="metric-val">{df_conf_all.iloc[0]["Gfinance ticket"]} ({df_conf_all.iloc[0]["Required fall %"]:.2f}%)</div><div class="metric-lbl">Closest to Daily Entry</div></div>', unsafe_allow_html=True)

        align_filter = st.radio(
            "Filter Alignment",
            ["All Confluence Setups", "Inside Monthly DZ only", f"0–{conf_max_above:g}% Above Monthly Prox only"],
            horizontal=True,
            key="conf_align_filter"
        )
        df_conf = filter_df_by_zone_age(df_conf_all, dz_age_filter, dz_age_mode)
        if align_filter == "Inside Monthly DZ only":
            df_conf = df_conf[df_conf["_align_cat"] == "Inside Monthly DZ"].reset_index(drop=True)
        elif align_filter.startswith("0–"):
            df_conf = df_conf[df_conf["_align_cat"] == "Above Monthly Prox"].reset_index(drop=True)
        else:
            df_conf = df_conf.reset_index(drop=True)

        conf_cols = [c for c in [
            "Gfinance ticket", "CMP", "Alignment", "Offset vs M-Prox %",
            "Daily Base Date", "Zone Age", "Daily Proximal", "Daily Distal", "Daily Legout / Move",
            "Monthly Base Date", "Monthly Proximal", "Monthly Distal", "Monthly Status",
            "Required fall %"
        ] if c in df_conf.columns]
        conf_colcfg = {
            "CMP": st.column_config.NumberColumn("CMP (₹)", format="%.2f"),
            "Offset vs M-Prox %": st.column_config.NumberColumn("Offset vs M-Prox (%)", format="%.2f"),
            "Daily Proximal": st.column_config.NumberColumn("Daily Prox (₹)", format="%.2f"),
            "Daily Distal": st.column_config.NumberColumn("Daily Dist (₹)", format="%.2f"),
            "Monthly Proximal": st.column_config.NumberColumn("Monthly Prox (₹)", format="%.2f"),
            "Monthly Distal": st.column_config.NumberColumn("Monthly Dist (₹)", format="%.2f"),
            "Required fall %": st.column_config.NumberColumn("Required fall (%)", format="%.2f"),
        }

        st.markdown("### 📋 Daily-in-Monthly Confluence Watchlist")
        if not df_conf.empty:
            st.dataframe(df_conf[conf_cols], column_config=conf_colcfg, use_container_width=True, height=460, hide_index=True)

            def _conf_tsv(df_s):
                sym_c = _col_letter(conf_cols.index("Gfinance ticket"))
                cmp_c = _col_letter(conf_cols.index("CMP"))
                prox_c = _col_letter(conf_cols.index("Daily Proximal"))
                lines = ["\t".join(conf_cols)]
                for r_i, r in df_s.iterrows():
                    rn = r_i + 2
                    vals = []
                    for col in conf_cols:
                        if col == "CMP":
                            vals.append(f'=GOOGLEFINANCE({sym_c}{rn}, "price")')
                        elif col == "Required fall %":
                            vals.append(f"=({cmp_c}{rn}-{prox_c}{rn})/{cmp_c}{rn}")
                        else:
                            vals.append(str(r[col]))
                    lines.append("\t".join(vals))
                return "\n".join(lines)

            dl1, dl2 = st.columns(2)
            with dl1:
                st.download_button(
                    "📥 Download Confluence CSV",
                    data=df_conf[conf_cols].to_csv(index=False).encode("utf-8"),
                    file_name=f"Dhan_Daily_in_Monthly_DZ_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
                    mime="text/csv", use_container_width=True
                )
            with dl2:
                st.download_button(
                    "📋 Download Google Sheets TSV (Confluence)",
                    data=_conf_tsv(df_conf),
                    file_name="Dhan_Daily_in_Monthly_GoogleSheets.tsv",
                    mime="text/tab-separated-values", use_container_width=True
                )
        else:
            st.info("No setups match the selected alignment filter.")
    else:
        st.info("Select your Stock Universe in the sidebar and click **'🏔️ Scan Daily + Monthly Confluence'**.")

# =============================================================
# TAB 4: WEEKLY + 75M / 125M CONFLUENCE
# =============================================================
with tab_wconf:
    st.subheader("🌊 75-Min / 125-Min DZ Inside or Up To +5% Above Weekly DZ")
    st.caption(
        "Finds stocks with a strict untested **75m and/or 125m Demand Zone** lying either **within a valid Weekly DZ** "
        "(`W-Distal ≤ LTF-Distal < LTF-Proximal ≤ W-Proximal`) or with its **LTF Proximal up to X% above the Weekly Proximal**. "
        "Both 75m (5 bars/day) and 125m (3 bars/day) are built from your cached 25m data, and stocks whose recent price never approached a Weekly DZ skip 25m downloads automatically."
    )

    wc1, wc2, wc3, wc4 = st.columns([1.15, 1.15, 1.2, 1.4])
    with wc1:
        wconf_ltf_mode = st.selectbox(
            "Lower Timeframe(s)",
            ["Both 75m & 125m", "75-Min (75m) only", "125-Min (125m) only"],
            index=0, key="wconf_ltf_mode"
        )
        wconf_max_above = st.number_input("Max LTF Prox Above W-Prox (%)", min_value=0.0, max_value=25.0, value=5.0, step=0.5, key="wconf_max_above")
    with wc2:
        wconf_w_years = st.selectbox("Weekly Lookback", [3, 5, 2, 10], index=0, format_func=lambda x: f"{x} Years", key="wconf_w_years")
        wconf_ltf_days = st.selectbox("75m/125m Lookback", [90, 180, 365], index=0, format_func=lambda x: f"Last {x} Days", key="wconf_ltf_days")
    with wc3:
        wconf_w_bases = st.selectbox("Max Weekly Base Candles", [2, 3, 1], index=0, key="wconf_w_bases")
        wconf_w_untested = st.checkbox(
            "Require 100% Untested Weekly DZ", value=True, key="wconf_w_untested",
            help="On = Weekly DZ must never have been tapped. Off = also includes intact Weekly DZs that were tapped without closing below Weekly Distal and formed a fresh 75m/125m DZ bounce."
        )
    with wc4:
        st.write("")
        st.write("")
        run_wconf = st.button("🌊 Scan Weekly + 75m/125m Confluence", type="primary", use_container_width=True)

    with st.expander("⚙️ Weekly & 75m/125m Quality Thresholds"):
        st.markdown("**Weekly Demand Zone (HTF)**")
        wr1, wr2, wr3, wr4, wr5 = st.columns(5)
        with wr1:
            wconf_w_base_pct = st.number_input("Weekly Base Body < %", value=45.0, step=5.0, key="wconf_w_base_pct")
        with wr2:
            wconf_w_legin_pct = st.number_input("Weekly Leg-In Body > %", value=55.0, step=5.0, key="wconf_w_legin_pct")
        with wr3:
            wconf_w_legout_pct = st.number_input("Weekly Leg-Out Body > %", value=60.0, step=5.0, key="wconf_w_legout_pct")
        with wr4:
            wconf_w_bo_pct = st.number_input("Weekly Breakout ≥ %", value=2.0, step=0.5, key="wconf_w_bo_pct")
        with wr5:
            wconf_w_move_pct = st.number_input("Weekly Min Move ≥ %", value=10.0, step=1.0, key="wconf_w_move_pct")

        st.markdown("**75m / 125m Demand Zone (LTF Execution — uses sidebar Base/Leg/Gap-Up/Buffer rules)**")
        lr1, lr2, lr3, lr4 = st.columns(4)
        with lr1:
            wconf_75_bo = st.number_input("75m Breakout ≥ %", value=0.5, step=0.1, key="wconf_75_bo")
        with lr2:
            wconf_75_move = st.number_input("75m Min Move ≥ %", value=3.0, step=0.25, key="wconf_75_move")
        with lr3:
            wconf_125_bo = st.number_input("125m Breakout ≥ %", value=0.5, step=0.1, key="wconf_125_bo")
        with lr4:
            wconf_125_move = st.number_input("125m Min Move ≥ %", value=3.5, step=0.25, key="wconf_125_move")

    if run_wconf:
        if not dhan_client_id or not dhan_access_token:
            st.error("Please log in using **🔑 Login with Dhan API Key** in the left sidebar first.")
        else:
            scan_universe = mapped_stocks[:max_stocks]
            sec_ids = [sid for _, sid in scan_universe]
            with st.spinner("Fetching live LTP quotes from DhanHQ & filtering by CMP..."):
                ltp_map = fetch_dhan_ltp_batch(sec_ids, dhan_client_id, dhan_access_token)
            eligible = eligible_by_price(scan_universe, ltp_map, min_cmp)
            total = max(1, len(eligible))

            now_dt = get_ist_now()
            w_from_dt = now_dt - timedelta(days=int(wconf_w_years * 365 + 21))
            ltf_from_dt = now_dt - timedelta(days=int(wconf_ltf_days))

            if wconf_ltf_mode == "75-Min (75m) only":
                ltf_targets = ("75m",)
            elif wconf_ltf_mode == "125-Min (125m) only":
                ltf_targets = ("125m",)
            else:
                ltf_targets = ("75m", "125m")

            w_kw = dict(
                max_bases=wconf_w_bases,
                base_ratio_max=wconf_w_base_pct / 100.0,
                legin_ratio_min=wconf_w_legin_pct / 100.0,
                legin_size_ratio=0.40,
                legout_ratio_min=wconf_w_legout_pct / 100.0,
                bo_pct=wconf_w_bo_pct / 100.0,
                min_move_pct=wconf_w_move_pct,
                allow_pause=allow_pause_candle,
                require_untested=wconf_w_untested
            )
            ltf_kw = dict(
                ltf_list=ltf_targets,
                min_price=min_cmp,
                ltf_base_ratio_max=base_body_pct / 100.0,
                ltf_leg_ratio_min=leg_body_pct / 100.0,
                bo_pct_75=wconf_75_bo / 100.0,
                move_pct_75=wconf_75_move,
                bo_pct_125=wconf_125_bo / 100.0,
                move_pct_125=wconf_125_move,
                ltf_gap_up_pct=gap_up_min_pct / 100.0,
                ltf_buffer_pct=test_buffer_pct / 100.0,
                allow_pause=allow_pause_candle,
                max_above_pct=wconf_max_above
            )

            def wconf_work(item):
                sym, sid = item
                try:
                    df_d, called_d = fetch_dhan_daily_incremental(sid, dhan_access_token, w_from_dt, now_dt)
                    api_hit = bool(called_d)
                    if df_d is None or len(df_d) < 30:
                        return sym, api_hit, False, [], None
                    live = ltp_map.get(sid)
                    cmp_ = live if live is not None else float(df_d['Close'].iloc[-1])
                    if cmp_ <= min_cmp:
                        return sym, api_hit, False, [], None

                    df_w, df_run = build_weekly_bars(df_d)
                    weekly_zones = extract_weekly_demand_zones(df_w, df_run, cmp_, **w_kw)
                    if not weekly_zones:
                        return sym, api_hit, True, [], None

                    # Lossless pre-filter: skip 25m fetch if recent Daily lows never reached any Weekly DZ ceiling
                    if not can_ltf_window_reach_weekly_zones(df_d, weekly_zones, ltf_from_dt, wconf_max_above):
                        return sym, api_hit, True, [], None

                    df_25, called_25 = fetch_dhan_intraday_incremental(sid, dhan_access_token, ltf_from_dt, now_dt, interval="25")
                    api_hit = api_hit or bool(called_25)
                    hits = detect_ltf_in_weekly_zones(df_25, weekly_zones, sym, cmp_, **ltf_kw)
                    return sym, api_hit, False, hits, None
                except Exception as e:
                    return sym, False, False, [], f"{sym}: {e}"

            progress = st.progress(0.0)
            status = st.empty()
            w_state = {"api": 0, "skipped_25m": 0, "hits": [], "errs": []}
            t0 = time.time()
            LIMITER.retries = LIMITER.failures = LIMITER.auth_errors = 0

            def wconf_progress(n, res):
                sym, called, skipped_i25, hits, err = res
                w_state["api"] += 1 if called else 0
                w_state["skipped_25m"] += 1 if skipped_i25 else 0
                w_state["hits"].extend(hits)
                if err:
                    w_state["errs"].append(err)
                if n % 5 == 0 or n == total:
                    progress.progress(min(1.0, n / total))
                    status.text(
                        f"Weekly+LTF scan: {n}/{total} done • {len(w_state['hits'])} matches • "
                        f"{w_state['skipped_25m']} 25m skipped • {w_state['api']} API downloads • {time.time() - t0:.0f}s"
                    )

            run_pool(eligible, wconf_work, wconf_progress)
            msg = (f"Weekly + 75m/125m scan complete in {time.time() - t0:.0f}s: {len(w_state['hits'])} confluence zones "
                   f"({w_state['api']} API downloads, {w_state['skipped_25m']} stocks skipped 25m via Weekly pre-filter).")
            if LIMITER.auth_errors:
                st.error(f"DhanHQ returned {LIMITER.auth_errors} authentication error(s) (HTTP 401/403). Your 24h API Key session may have expired—click **🔑 Login with Dhan API Key** in the left sidebar and retry.")
            if LIMITER.retries or LIMITER.failures:
                msg += f" Rate-limit retries: {LIMITER.retries}, failed requests: {LIMITER.failures}."
            status.success(msg)
            if w_state["errs"]:
                st.warning(f"{len(w_state['errs'])} stocks errored, e.g. {w_state['errs'][0]}")
            st.session_state.weekly_conf_results = pd.DataFrame(w_state["hits"])

    if not st.session_state.weekly_conf_results.empty:
        df_wconf_all = st.session_state.weekly_conf_results.sort_values(by="Required fall %", ascending=True).reset_index(drop=True)
        n_w_inside = int((df_wconf_all["_align_cat"] == "Inside Weekly DZ").sum())
        n_w_above = int((df_wconf_all["_align_cat"] == "Above Weekly Prox").sum())
        n_75 = int((df_wconf_all["LTF"] == "75m").sum())
        n_125 = int((df_wconf_all["LTF"] == "125m").sum())

        wk1, wk2, wk3, wk4 = st.columns(4)
        wk1.markdown(f'<div class="metric-box"><div class="metric-val">{len(df_wconf_all)}</div><div class="metric-lbl">Total Setups ({n_75} 75m / {n_125} 125m)</div></div>', unsafe_allow_html=True)
        wk2.markdown(f'<div class="metric-box"><div class="metric-val win-text">{n_w_inside}</div><div class="metric-lbl">Inside Weekly DZ</div></div>', unsafe_allow_html=True)
        wk3.markdown(f'<div class="metric-box"><div class="metric-val">{n_w_above}</div><div class="metric-lbl">0–{wconf_max_above:g}% Above W-Prox</div></div>', unsafe_allow_html=True)
        wk4.markdown(f'<div class="metric-box"><div class="metric-val">{df_wconf_all.iloc[0]["Gfinance ticket"]} ({df_wconf_all.iloc[0]["Required fall %"]:.2f}%)</div><div class="metric-lbl">Closest to LTF Entry</div></div>', unsafe_allow_html=True)

        wf1, wf2 = st.columns([1.4, 1.0])
        with wf1:
            w_align_filter = st.radio(
                "Filter Alignment",
                ["All Confluence Setups", "Inside Weekly DZ only", f"0–{wconf_max_above:g}% Above Weekly Prox only"],
                horizontal=True, key="wconf_align_filter"
            )
        with wf2:
            w_ltf_filter = st.radio(
                "Filter LTF",
                ["All", "75m only", "125m only"],
                horizontal=True, key="wconf_ltf_filter"
            )

        df_wconf = filter_df_by_zone_age(df_wconf_all, dz_age_filter, dz_age_mode).copy()
        if w_align_filter == "Inside Weekly DZ only":
            df_wconf = df_wconf[df_wconf["_align_cat"] == "Inside Weekly DZ"]
        elif w_align_filter.startswith("0–"):
            df_wconf = df_wconf[df_wconf["_align_cat"] == "Above Weekly Prox"]
        if w_ltf_filter == "75m only":
            df_wconf = df_wconf[df_wconf["LTF"] == "75m"]
        elif w_ltf_filter == "125m only":
            df_wconf = df_wconf[df_wconf["LTF"] == "125m"]
        df_wconf = df_wconf.reset_index(drop=True)

        wconf_cols = [c for c in [
            "Gfinance ticket", "LTF", "CMP", "Alignment", "Offset vs W-Prox %",
            "LTF Base Date", "Zone Age", "LTF Proximal", "LTF Distal", "LTF Legout / Move",
            "Weekly Base Date", "Weekly Proximal", "Weekly Distal", "Weekly Status",
            "Required fall %"
        ] if c in df_wconf.columns]
        wconf_colcfg = {
            "CMP": st.column_config.NumberColumn("CMP (₹)", format="%.2f"),
            "Offset vs W-Prox %": st.column_config.NumberColumn("Offset vs W-Prox (%)", format="%.2f"),
            "LTF Proximal": st.column_config.NumberColumn("LTF Prox (₹)", format="%.2f"),
            "LTF Distal": st.column_config.NumberColumn("LTF Dist (₹)", format="%.2f"),
            "Weekly Proximal": st.column_config.NumberColumn("Weekly Prox (₹)", format="%.2f"),
            "Weekly Distal": st.column_config.NumberColumn("Weekly Dist (₹)", format="%.2f"),
            "Required fall %": st.column_config.NumberColumn("Required fall (%)", format="%.2f"),
        }

        st.markdown("### 📋 Weekly + 75m/125m Confluence Watchlist")
        if not df_wconf.empty:
            st.dataframe(df_wconf[wconf_cols], column_config=wconf_colcfg, use_container_width=True, height=460, hide_index=True)

            def _wconf_tsv(df_s):
                sym_c = _col_letter(wconf_cols.index("Gfinance ticket"))
                cmp_c = _col_letter(wconf_cols.index("CMP"))
                prox_c = _col_letter(wconf_cols.index("LTF Proximal"))
                lines = ["\t".join(wconf_cols)]
                for r_i, r in df_s.iterrows():
                    rn = r_i + 2
                    vals = []
                    for col in wconf_cols:
                        if col == "CMP":
                            vals.append(f'=GOOGLEFINANCE({sym_c}{rn}, "price")')
                        elif col == "Required fall %":
                            vals.append(f"=({cmp_c}{rn}-{prox_c}{rn})/{cmp_c}{rn}")
                        else:
                            vals.append(str(r[col]))
                    lines.append("\t".join(vals))
                return "\n".join(lines)

            wdl1, wdl2 = st.columns(2)
            with wdl1:
                st.download_button(
                    "📥 Download Weekly+LTF Confluence CSV",
                    data=df_wconf[wconf_cols].to_csv(index=False).encode("utf-8"),
                    file_name=f"Dhan_Weekly_LTF_DZ_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
                    mime="text/csv", use_container_width=True
                )
            with wdl2:
                st.download_button(
                    "📋 Download Google Sheets TSV (Weekly+LTF)",
                    data=_wconf_tsv(df_wconf),
                    file_name="Dhan_Weekly_LTF_GoogleSheets.tsv",
                    mime="text/tab-separated-values", use_container_width=True
                )
        else:
            st.info("No setups match the selected filters.")
    else:
        st.info("Select your Stock Universe in the sidebar and click **'🌊 Scan Weekly + 75m/125m Confluence'**.")

# =============================================================
# TAB 5: STRATEGY BACKTESTER
# =============================================================
with tab_bt:
    st.subheader("🧪 Chronological Strategy Backtester (Standalone + M+D / W+75m/125m Confluence)")
    st.caption(
        f"Testing Universe: **{selected_universe}** (CMP > ₹{min_cmp:.0f}) • Zero Look-Ahead Point-in-Time HTF Confirmation • "
        f"Custom RR, Opposing-Zone RR & HTF–LTF Proximity Rules"
    )

    BT_STRATEGIES = [
        "Daily (1D)",
        "125-Min (125m)",
        "Monthly + Daily Confluence (1M + 1D)",
        "Weekly + 75m Confluence (1W + 75m)",
        "Weekly + 125m Confluence (1W + 125m)",
        "Weekly + 75m/125m Confluence (1W + 75m & 125m)"
    ]
    bt_col1, bt_col2, bt_col3, bt_col4 = st.columns([1.35, 1.05, 1.15, 1.55])
    with bt_col1:
        bt_tf = st.selectbox("Backtest Strategy / Timeframe", BT_STRATEGIES, index=0, key="bt_tf_select")
    is_bt_m_conf = (bt_tf == "Monthly + Daily Confluence (1M + 1D)")
    is_bt_w_conf = bt_tf.startswith("Weekly + ")
    is_bt_conf = is_bt_m_conf or is_bt_w_conf
    is_bt_intra = (bt_tf == "125-Min (125m)") or is_bt_w_conf

    with bt_col2:
        date_mode = st.radio("Entry Date Filter Mode", ["Specific Date", "Date Range"], index=1 if is_bt_conf else 0, horizontal=True, key="bt_date_mode")
    with bt_col3:
        risk_per_trade = st.number_input("Risk Per Trade (₹)", min_value=500, max_value=1000000, value=5000, step=500, key="bt_risk")
    with bt_col4:
        exit_options = [
            "1:1 Target",
            "1:2 Target",
            "1:2 or Exit at End of Day",
            "Zone-width RR (1:3 narrow, 1:2 wide)",
            "Zone-width RR (1:3 narrow, 1:2 wide) or Exit at End of Day",
            "Custom Fixed RR",
            "Custom Fixed RR or Exit at End of Day"
        ]
        default_exit_idx = 5 if is_bt_m_conf else 2
        exit_strategy = st.selectbox(
            "Exit / Target RR Strategy",
            exit_options,
            index=default_exit_idx,
            key=f"bt_exit_{'md' if is_bt_m_conf else 'std'}",
            help="Choose fixed RR (1:1, 1:2, Custom Fixed RR), dynamic Zone-width RR (1:3 narrow / 1:2 wide), with or without MIS End-of-Day square-off."
        )

    # --- Entry Rules Row: RR Rules & Execution Controls ---
    st.markdown("##### 🎯 Entry Rules: Risk-to-Reward (RR) & Execution")
    rr_c1, rr_c2, rr_c3, rr_c4 = st.columns([1.15, 1.15, 1.25, 1.45])
    with rr_c1:
        custom_rr = st.number_input(
            "Custom Target RR (1:X)", min_value=0.5, max_value=15.0, value=3.0, step=0.25,
            disabled=not exit_strategy.startswith("Custom Fixed RR"),
            key="bt_custom_rr",
            help="Active when Exit Strategy is 'Custom Fixed RR' or 'Custom Fixed RR or Exit at End of Day'."
        )
        zone_thr = st.number_input(
            "Zone Width Threshold % (Zone-width RR)", min_value=0.1, value=2.0, step=0.25,
            disabled=not exit_strategy.startswith("Zone-width RR"),
            key="bt_zone_thr"
        )
    with rr_c2:
        min_avail_rr = st.number_input(
            "Min Available RR to Opposing Zone (0 = Off)", min_value=0.0, max_value=15.0, value=0.0, step=0.5,
            key="bt_min_avail_rr",
            help="Pre-entry RR filter: skips entries if the room to the nearest intact opposing Supply/Demand zone is less than 1:X (Blue Sky always passes)."
        )
        rr_source_opts = (
            ["Nearest of HTF or LTF", "HTF Opposing Zone only", "LTF Opposing Zone only"]
            if is_bt_conf else ["LTF Opposing Zone only"]
        )
        rr_check_source = st.selectbox(
            "Opposing Zone for RR Check", rr_source_opts, index=0,
            key=f"bt_rr_src_{'conf' if is_bt_conf else 'std'}"
        )
    with rr_c3:
        max_risk_pct = st.number_input(
            "Max SL Risk Distance % (0 = Off)", min_value=0.0, max_value=25.0, value=0.0, step=0.5,
            key="bt_max_risk_pct",
            help="Skips setups whose Entry-to-Stop-Loss distance exceeds X% of Entry price."
        )
        is_eod_ui = exit_strategy.endswith("End of Day")
        eod_square_off = st.selectbox(
            "MIS Square-Off Time (EOD strategies)",
            ["15:10", "15:15", "15:20", "15:30 (Market Close)"],
            index=1, disabled=not is_eod_ui, key="bt_eod_sq"
        )
        latest_eod_entry = st.selectbox(
            "Latest Allowed Entry (EOD strategies)",
            ["12:30", "14:00", "14:30", "14:45", "15:00", "No Cutoff"],
            index=3, disabled=not is_eod_ui, key="bt_eod_cut"
        )
    with rr_c4:
        entry_before_1230 = st.checkbox(
            "Intraday LTF: entries before 12:30 PM only", value=False,
            disabled=not is_bt_intra, key="bt_before_1230",
            help="Applies to 75m and 125m backtests. Skips entries at or after 12:30 PM IST."
        )
        include_shorts = st.checkbox(
            "Also backtest SHORTS (supply zones)", value=False, key="bt_shorts",
            help="For Confluence strategies, pairs HTF Supply Zones with LTF Supply Zones using mirrored proximity rules."
        )
        use_1m_drilldown = st.checkbox("1-Min precision fills (prevent intra-bar bias)", value=True, key="bt_1m")
        no_overlapping_trades = st.checkbox("Prevent overlapping trades on same stock", value=True, key="bt_no_overlap")
        exclude_special_sessions = st.checkbox("Exclude weekend / Muhurat sessions", value=True, key="bt_no_muhurat")
        deduct_charges = st.checkbox(
            "Deduct Dhan Charges (Intraday MIS / Delivery)", value=True, key="bt_charges",
            help="Same-day trades deduct Dhan Intraday MIS charges; multi-day Longs automatically apply Dhan Equity Delivery charges (₹0 brokerage + 0.1% STT)."
        )
        slippage_pct = st.number_input("Slippage % per leg (optional)", min_value=0.0, max_value=1.0, value=0.0, step=0.02, key="bt_slip")

    # --- Confluence Proximity & HTF Rules (shown when M+D or W+75m/125m is selected) ---
    htf_years = 10 if is_bt_m_conf else 3
    ltf_days = 90
    htf_max_bases = 3 if is_bt_m_conf else 2
    htf_base_pct = 50.0 if is_bt_m_conf else 45.0
    htf_legin_pct = 50.0 if is_bt_m_conf else 55.0
    htf_legin_size = 0.35 if is_bt_m_conf else 0.40
    htf_legout_pct = 55.0 if is_bt_m_conf else 60.0
    htf_bo_pct_val = 1.0 if is_bt_m_conf else 2.0
    htf_move_pct_val = 8.0 if is_bt_m_conf else 10.0
    bt_bo_75 = 0.5
    bt_move_75 = 3.0
    bt_bo_125 = 0.5
    bt_move_125 = 3.5
    bt_d_bo_conf = 1.0
    bt_d_move_conf = 7.0
    proximity_mode = "Inside HTF Zone or up to +X% beyond HTF Proximal"
    max_beyond_pct = 5.0
    min_offset_pct = -100.0
    require_ltf_dist_inside_htf = True
    require_untested_htf = True
    sl_basis = "LTF Distal ± 1% (Tighter SL, Higher RR)"

    if is_bt_conf:
        htf_name_ui = "Monthly" if is_bt_m_conf else "Weekly"
        ltf_name_ui = "Daily" if is_bt_m_conf else ("75m" if "75m Confluence" in bt_tf else ("125m" if "125m Confluence" in bt_tf else "75m / 125m"))
        st.markdown(f"##### 🏔️ {htf_name_ui} ↔ {ltf_name_ui} Proximity & HTF Entry Rules")
        p_c1, p_c2, p_c3, p_c4 = st.columns([1.45, 1.05, 1.15, 1.35])
        with p_c1:
            proximity_mode = st.selectbox(
                f"Proximity of {ltf_name_ui} DZ w.r.t. {htf_name_ui} DZ",
                [
                    "Inside HTF Zone or up to +X% beyond HTF Proximal",
                    "Strictly Inside HTF Zone only",
                    "Custom Offset Band (Min % to Max % vs HTF Proximal)"
                ],
                index=0, key="bt_prox_mode",
                help="Offset % = (LTF Proximal - HTF Proximal) / HTF Proximal × 100 (≤ 0% means inside HTF zone; > 0% means above HTF proximal for longs)."
            )
            sl_basis = st.selectbox(
                "Stop-Loss Basis",
                ["LTF Distal ± 1% (Tighter SL, Higher RR)", "HTF Distal ± 1% (Wider HTF Floor SL)"],
                index=0, key="bt_sl_basis"
            )
        with p_c2:
            max_beyond_pct = st.number_input(
                "Max Offset Beyond HTF Prox (%)", min_value=-20.0, max_value=30.0, value=5.0, step=0.5,
                disabled=(proximity_mode == "Strictly Inside HTF Zone only"),
                key="bt_max_beyond"
            )
            if proximity_mode.startswith("Custom Offset Band"):
                min_offset_pct = st.number_input(
                    "Min Offset vs HTF Prox (%)", min_value=-50.0, max_value=20.0, value=-5.0, step=0.5,
                    key="bt_min_offset",
                    help="Negative % = inside the HTF zone below HTF Proximal (e.g., -5% to +5%)."
                )
        with p_c3:
            if is_bt_m_conf:
                htf_years = st.selectbox("Monthly Lookback", [10, 15, 5], index=0, format_func=lambda x: f"{x} Years", key="bt_m_years")
            else:
                htf_years = st.selectbox("Weekly Lookback", [3, 5, 2, 10], index=0, format_func=lambda x: f"{x} Years", key="bt_w_years")
                ltf_days = st.selectbox("75m/125m Pre-Window Lookback", [90, 180, 365], index=0, format_func=lambda x: f"{x} Days before From Date", key="bt_ltf_days")
        with p_c4:
            require_ltf_dist_inside_htf = st.checkbox(
                f"Require {ltf_name_ui} Distal inside {htf_name_ui} Distal", value=True, key="bt_req_dist_in",
                help="Ensures the LTF stop-loss floor stays protected above the HTF Distal line (or below HTF Distal ceiling for shorts)."
            )
            require_untested_htf = st.checkbox(
                f"Require Untested {htf_name_ui} Zone at Entry", value=True, key="bt_req_htf_untested",
                help="On = HTF zone must not have been tapped in any earlier completed month/week prior to entry. Off = also tests bounces off intact tapped HTF zones."
            )

        with st.expander(f"⚙️ {htf_name_ui} & {ltf_name_ui} Zone Quality Thresholds"):
            q1, q2, q3, q4, q5, q6 = st.columns(6)
            with q1:
                htf_max_bases = st.selectbox(f"Max {htf_name_ui} Bases", [3, 2, 1], index=(0 if is_bt_m_conf else 1), key=f"bt_hbases_{htf_name_ui}")
            with q2:
                htf_base_pct = st.number_input(f"{htf_name_ui} Base < %", value=(50.0 if is_bt_m_conf else 45.0), step=5.0, key=f"bt_hbase_{htf_name_ui}")
            with q3:
                htf_legin_pct = st.number_input(f"{htf_name_ui} Leg-In > %", value=(50.0 if is_bt_m_conf else 55.0), step=5.0, key=f"bt_hli_{htf_name_ui}")
            with q4:
                htf_legout_pct = st.number_input(f"{htf_name_ui} Leg-Out > %", value=(55.0 if is_bt_m_conf else 60.0), step=5.0, key=f"bt_hlo_{htf_name_ui}")
            with q5:
                htf_bo_pct_val = st.number_input(f"{htf_name_ui} BO ≥ %", value=(1.0 if is_bt_m_conf else 2.0), step=0.5, key=f"bt_hbo_{htf_name_ui}")
            with q6:
                htf_move_pct_val = st.number_input(f"{htf_name_ui} Move ≥ %", value=(8.0 if is_bt_m_conf else 10.0), step=1.0, key=f"bt_hmov_{htf_name_ui}")

            if is_bt_m_conf:
                lq1, lq2 = st.columns(2)
                with lq1:
                    bt_d_bo_conf = st.number_input("Daily Breakout ≥ %", value=1.0, step=0.25, key="bt_d_bo_conf")
                with lq2:
                    bt_d_move_conf = st.number_input("Daily Min Move ≥ %", value=7.0, step=0.5, key="bt_d_move_conf")
            else:
                lq1, lq2, lq3, lq4 = st.columns(4)
                with lq1:
                    bt_bo_75 = st.number_input("75m Breakout ≥ %", value=0.5, step=0.1, key="bt_bo_75")
                with lq2:
                    bt_move_75 = st.number_input("75m Min Move ≥ %", value=3.0, step=0.25, key="bt_move_75")
                with lq3:
                    bt_bo_125 = st.number_input("125m Breakout ≥ %", value=0.5, step=0.1, key="bt_bo_125")
                with lq4:
                    bt_move_125 = st.number_input("125m Min Move ≥ %", value=3.5, step=0.25, key="bt_move_125")

    d_col1, d_col2, d_col3 = st.columns([1.2, 1.2, 1.6])
    today_dt = get_ist_now().date()
    default_range_days = 180 if is_bt_m_conf else 30
    if date_mode == "Specific Date":
        with d_col1:
            specific_entry_date = st.date_input("Select Entry Date", value=today_dt - timedelta(days=5), max_value=today_dt, key="bt_spec_date")
            if isinstance(specific_entry_date, tuple):
                specific_entry_date = specific_entry_date[0] if specific_entry_date else today_dt
            if specific_entry_date is None:
                specific_entry_date = today_dt
            entry_start = datetime.combine(specific_entry_date, datetime.min.time())
            entry_end = datetime.combine(specific_entry_date, datetime.max.time())
        with d_col2:
            st.write("")
    else:
        with d_col1:
            start_entry_date = st.date_input("Entry From Date", value=today_dt - timedelta(days=default_range_days), max_value=today_dt, key=f"bt_start_{'md' if is_bt_m_conf else 'std'}")
        with d_col2:
            end_entry_date = st.date_input("Entry To Date", value=today_dt, max_value=today_dt, key="bt_end_date")
        if start_entry_date is None:
            start_entry_date = today_dt - timedelta(days=default_range_days)
        if end_entry_date is None:
            end_entry_date = today_dt
        entry_start = datetime.combine(start_entry_date, datetime.min.time())
        entry_end = datetime.combine(end_entry_date, datetime.max.time())

    with d_col3:
        st.write("")
        run_bt = st.button("🔬 Run Chronological Backtest", type="primary", use_container_width=True)

    if is_bt_m_conf:
        bt_bo, bt_move = bt_d_bo_conf / 100.0, bt_d_move_conf
    elif bt_tf == "Daily (1D)":
        bt_bo, bt_move = 0.01, 7.0
    else:
        bt_bo, bt_move = 0.005, 3.5

    if run_bt:
        if not dhan_client_id or not dhan_access_token:
            st.error("Please log in using **🔑 Login with Dhan API Key** in the left sidebar first.")
        elif entry_start > entry_end:
            st.error("'Entry From Date' cannot be after 'Entry To Date'.")
        elif is_bt_conf and proximity_mode.startswith("Custom Offset Band") and min_offset_pct > max_beyond_pct:
            st.error("'Min Offset vs HTF Prox (%)' cannot be greater than 'Max Offset Beyond HTF Prox (%)'.")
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
                        allow_pause=allow_pause_candle, zone_width_thr_pct=zone_thr,
                        custom_rr=custom_rr,
                        entry_before_1230=entry_before_1230, include_shorts=include_shorts,
                        use_1m_drilldown=use_1m_drilldown, no_overlapping_trades=no_overlapping_trades,
                        eod_square_off_str=eod_square_off, latest_eod_entry_str=latest_eod_entry,
                        exclude_special_sessions=exclude_special_sessions,
                        deduct_charges=deduct_charges, slippage_pct=slippage_pct,
                        min_avail_rr=min_avail_rr, rr_check_source=rr_check_source,
                        max_risk_pct=max_risk_pct,
                        htf_years=htf_years, ltf_days=ltf_days,
                        htf_max_bases=htf_max_bases, htf_base_ratio_max=htf_base_pct / 100.0,
                        htf_legin_ratio_min=htf_legin_pct / 100.0, htf_legin_size_ratio=htf_legin_size,
                        htf_legout_ratio_min=htf_legout_pct / 100.0, htf_bo_pct=htf_bo_pct_val / 100.0,
                        htf_min_move_pct=htf_move_pct_val,
                        bo_pct_75=bt_bo_75 / 100.0, move_pct_75=bt_move_75,
                        bo_pct_125=bt_bo_125 / 100.0, move_pct_125=bt_move_125,
                        proximity_mode=proximity_mode, max_beyond_pct=max_beyond_pct,
                        min_offset_pct=min_offset_pct,
                        require_ltf_dist_inside_htf=require_ltf_dist_inside_htf,
                        require_untested_htf=require_untested_htf, sl_basis=sl_basis
                    )
                    return sym, called, trades, None
                except Exception as e:
                    return sym, False, [], f"{sym}: {e}"

            progress = st.progress(0.0)
            status = st.empty()
            bt_state = {"api": 0, "trades": [], "errs": []}
            t0 = time.time()
            LIMITER.retries = LIMITER.failures = LIMITER.auth_errors = 0

            def bt_progress(n, res):
                sym, called, trades, err = res
                bt_state["api"] += 1 if called else 0
                bt_state["trades"].extend(trades)
                if err:
                    bt_state["errs"].append(err)
                if n % 5 == 0 or n == total:
                    progress.progress(min(1.0, n / total))
                    status.text(f"Backtest ({bt_tf}): {n}/{total} stocks • {len(bt_state['trades'])} trades • {bt_state['api']} API downloads • {time.time() - t0:.0f}s")

            run_pool(eligible, bt_work, bt_progress)
            msg = (f"Backtest complete in {time.time() - t0:.0f}s: {len(bt_state['trades'])} trades "
                   f"({bt_state['api']} downloaded, {len(eligible) - bt_state['api']} from cache).")
            if LIMITER.auth_errors:
                st.error(f"DhanHQ returned {LIMITER.auth_errors} authentication error(s) (HTTP 401/403). Your 24h API Key session may have expired—click **🔑 Login with Dhan API Key** in the left sidebar and retry.")
            if LIMITER.retries or LIMITER.failures:
                msg += f" Rate-limit retries: {LIMITER.retries}, failed requests: {LIMITER.failures}."
            status.success(msg)
            if bt_state["errs"]:
                st.warning(f"{len(bt_state['errs'])} stocks errored, e.g. {bt_state['errs'][0]}")
            st.session_state.bt_results = pd.DataFrame(bt_state["trades"])

    if not st.session_state.bt_results.empty:
        df_bt = st.session_state.bt_results

        total_trades = len(df_bt)
        successful_trades = int(df_bt["Status"].str.startswith("Successful").sum())
        unsuccessful_trades = int(df_bt["Status"].str.startswith("Unsuccessful").sum())
        open_trades = int(df_bt["Status"].str.startswith("Open").sum())
        other_trades = total_trades - successful_trades - unsuccessful_trades - open_trades
        gross_pnl_total = float(df_bt["Gross P&L (₹)"].sum()) if "Gross P&L (₹)" in df_bt.columns else float(df_bt["Net P&L (₹)"].sum())
        total_charges = float(df_bt["Charges (₹)"].sum()) if "Charges (₹)" in df_bt.columns else 0.0
        total_pnl = float(df_bt["Net P&L (₹)"].sum())
        win_rate_all = round(100.0 * successful_trades / (successful_trades + unsuccessful_trades), 1) if (successful_trades + unsuccessful_trades) else 0.0
        pnl_class = "win-text" if total_pnl >= 0 else "loss-text"

        s1, s2, s3, s4, s5, s6 = st.columns(6)
        s1.markdown(f'<div class="metric-box"><div class="metric-val">{total_trades}</div><div class="metric-lbl">Total Trades</div></div>', unsafe_allow_html=True)
        s2.markdown(f'<div class="metric-box"><div class="metric-val win-text">{successful_trades} ({win_rate_all}%)</div><div class="metric-lbl">Successful</div></div>', unsafe_allow_html=True)
        s3.markdown(f'<div class="metric-box"><div class="metric-val loss-text">{unsuccessful_trades}</div><div class="metric-lbl">Unsuccessful</div></div>', unsafe_allow_html=True)
        s4.markdown(f'<div class="metric-box"><div class="metric-val">{open_trades}</div><div class="metric-lbl">Still Open</div></div>', unsafe_allow_html=True)
        s5.markdown(f'<div class="metric-box"><div class="metric-val">₹{total_charges:,.2f}</div><div class="metric-lbl">Est. Charges</div></div>', unsafe_allow_html=True)
        s6.markdown(f'<div class="metric-box"><div class="metric-val {pnl_class}">₹{total_pnl:,.2f}</div><div class="metric-lbl">Net Profit / Loss</div></div>', unsafe_allow_html=True)

        cap_parts = [f"Gross P&L: **₹{gross_pnl_total:,.2f}**"]
        if other_trades > 0:
            cap_parts.append(f"Skipped / Breakeven / Unverified: **{other_trades}** (not counted as Open)")
        st.caption(" • ".join(cap_parts))

        def _summary_breakdown(df_in, col_name, title):
            rows = []
            for grp_val, g in df_in.groupby(col_name):
                w = int(g["Status"].str.startswith("Successful").sum())
                lo = int(g["Status"].str.startswith("Unsuccessful").sum())
                op = int(g["Status"].str.startswith("Open").sum())
                sk = len(g) - w - lo - op
                rows.append({
                    col_name: grp_val, "Trades": len(g), "Successful": w, "Unsuccessful": lo,
                    "Still Open": op, "Skipped/Other": sk,
                    "Win rate % (closed)": round(100.0 * w / (w + lo), 1) if (w + lo) else 0.0,
                    "Gross P&L (₹)": round(float(g["Gross P&L (₹)"].sum()), 2) if "Gross P&L (₹)" in g.columns else round(float(g["Net P&L (₹)"].sum()), 2),
                    "Charges (₹)": round(float(g["Charges (₹)"].sum()), 2) if "Charges (₹)" in g.columns else 0.0,
                    "Net P&L (₹)": round(float(g["Net P&L (₹)"].sum()), 2)
                })
            st.markdown(f"#### {title}")
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

        if "Side" in df_bt.columns and df_bt["Side"].nunique() > 1:
            _summary_breakdown(df_bt, "Side", "Long vs Short")

        if "Timeframe" in df_bt.columns and df_bt["Timeframe"].nunique() > 1:
            _summary_breakdown(df_bt, "Timeframe", "Timeframe Breakdown (75m vs 125m)")

        if "HTF Proximity" in df_bt.columns:
            df_prox_grp = df_bt.assign(
                Proximity=np.where(df_bt["HTF Proximity"] == "Inside HTF Zone", "Inside HTF Zone", "Beyond HTF Proximal")
            )
            if df_prox_grp["Proximity"].nunique() > 1:
                _summary_breakdown(df_prox_grp, "Proximity", "HTF Proximity Breakdown (Inside vs Beyond HTF Proximal)")

        n_unv = int(df_bt["Status"].str.startswith("Unverified").sum())
        if n_unv:
            st.warning(f"{n_unv} trade(s) could not be verified on 5-minute data (the zone looked touched on the coarser "
                       f"bars but no 5m touch exists, usually a gap in the 5m data). They are shown with zero P&L. "
                       f"Clear the 5m cache for that stock and re-run to retry the download.")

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
            "Stop Loss": st.column_config.NumberColumn("SL (₹)", format="%.2f"),
            "Target": st.column_config.NumberColumn("Target (₹)", format="%.2f"),
            "Zone Width %": st.column_config.NumberColumn("Zone Width (%)", format="%.2f"),
            "HTF Proximal": st.column_config.NumberColumn("HTF Prox (₹)", format="%.2f"),
            "HTF Distal": st.column_config.NumberColumn("HTF Dist (₹)", format="%.2f"),
            "Offset vs HTF Prox %": st.column_config.NumberColumn("Offset vs HTF (%)", format="%.2f"),
            "Exit Price": st.column_config.NumberColumn("Exit (₹)", format="%.2f"),
            "Gross P&L (₹)": st.column_config.NumberColumn("Gross P&L (₹)", format="%.2f"),
            "Charges (₹)": st.column_config.NumberColumn("Charges (₹)", format="%.2f"),
            "Net P&L (₹)": st.column_config.NumberColumn("Net P&L (₹)", format="%.2f"),
        }
        if len(df_bt) <= MAX_STYLED_ROWS:
            _style_fn = (
                lambda v: "color: #10b981; font-weight: bold;" if "Successful" in str(v) and "Unsuccessful" not in str(v)
                else ("color: #ef4444; font-weight: bold;" if "Unsuccessful" in str(v) else "")
            )
            styler = df_bt.style
            shown = styler.map(_style_fn, subset=["Status"]) if hasattr(styler, "map") else styler.applymap(_style_fn, subset=["Status"])
        else:
            shown = df_bt
            st.caption(f"Row colouring disabled for large ledgers (> {MAX_STYLED_ROWS} rows) to keep the page fast.")
        st.dataframe(shown, column_config=bt_cfg, use_container_width=True, height=460, hide_index=True)

        safe_tf_slug = bt_tf.split("(")[0].strip().replace(" ", "_").replace("+", "").replace("/", "_").replace("__", "_")
        st.download_button(
            "📥 Download Backtest Ledger CSV",
            data=df_bt.to_csv(index=False).encode('utf-8'),
            file_name=f"Dhan_DZ_Backtest_{safe_tf_slug}_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
            mime="text/csv", use_container_width=True)
    else:
        st.info("Configure your Stock Universe in the sidebar and your strategy, RR, and HTF–LTF proximity rules above, then click **'🔬 Run Chronological Backtest'**.")
