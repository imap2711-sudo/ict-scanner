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
    page_title="DhanHQ NSE Demand & Supply Zone Scanner",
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


def fetch_dhan_125m_incremental(security_id, access_token, req_from_dt, req_to_dt, force_refresh=False):
    df_25, api_called = fetch_dhan_intraday_incremental(
        security_id, access_token, req_from_dt, req_to_dt, interval="25", force_refresh=force_refresh
    )
    if df_25 is None or df_25.empty:
        return None, api_called
    return build_125m_bars(df_25), api_called


def fetch_dhan_75m_incremental(security_id, access_token, req_from_dt, req_to_dt, force_refresh=False):
    df_25, api_called = fetch_dhan_intraday_incremental(
        security_id, access_token, req_from_dt, req_to_dt, interval="25", force_refresh=force_refresh
    )
    if df_25 is None or df_25.empty:
        return None, api_called
    return build_75m_bars(df_25), api_called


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
# 3. TIMEFRAME CONFIG, HTF BUILDERS & UNIFIED A+ / A ZONE ENGINE
# -------------------------------------------------------------
ZONE_TYPES = ["Demand Zone (Long)", "Supply Zone (Short)"]
SCAN_TIMEFRAMES = [
    "75-Min (75m)",
    "125-Min (125m)",
    "Daily (1D)",
    "Weekly (1W)",
    "Monthly (1M)",
    "Quarterly (1Q)",
    "Half-Yearly (6M)",
    "Yearly (1Y)",
]

TF_CONFIG = {
    "75-Min (75m)": {
        "kind": "75m", "is_intraday": True, "unit": "Days", "lookback_opts": [90, 180, 365],
        "within_pct": 2.0, "default_recent_test": "Last 15 Days",
        "ap": {"max_bases": 2, "base_pct": 40.0, "legin_pct": 65.0, "legout_pct": 65.0, "size_pct": 50.0, "bo_pct": 0.5, "move_pct": 3.0, "gap_pct": 1.5, "min_lo": 1},
        "a":  {"max_bases": 3, "base_pct": 55.0, "legin_pct": 45.0, "legout_pct": 50.0, "size_pct": 25.0, "bo_pct": 0.25, "move_pct": 3.0, "gap_pct": 1.0, "min_lo": 1},
    },
    "125-Min (125m)": {
        "kind": "125m", "is_intraday": True, "unit": "Days", "lookback_opts": [90, 180, 365],
        "within_pct": 2.0, "default_recent_test": "Last 15 Days",
        "ap": {"max_bases": 2, "base_pct": 40.0, "legin_pct": 65.0, "legout_pct": 65.0, "size_pct": 50.0, "bo_pct": 0.5, "move_pct": 3.5, "gap_pct": 1.5, "min_lo": 1},
        "a":  {"max_bases": 3, "base_pct": 55.0, "legin_pct": 45.0, "legout_pct": 50.0, "size_pct": 25.0, "bo_pct": 0.25, "move_pct": 3.5, "gap_pct": 1.0, "min_lo": 1},
    },
    "Daily (1D)": {
        "kind": "daily", "is_intraday": False, "unit": "Years", "lookback_opts": [3, 5, 1, 10],
        "within_pct": 3.0, "default_recent_test": "Last 15 Days",
        "ap": {"max_bases": 2, "base_pct": 40.0, "legin_pct": 65.0, "legout_pct": 65.0, "size_pct": 50.0, "bo_pct": 1.0, "move_pct": 7.0, "gap_pct": 1.5, "min_lo": 1},
        "a":  {"max_bases": 3, "base_pct": 55.0, "legin_pct": 45.0, "legout_pct": 50.0, "size_pct": 25.0, "bo_pct": 0.25, "move_pct": 7.0, "gap_pct": 1.0, "min_lo": 1},
    },
    "Weekly (1W)": {
        "kind": "weekly", "is_intraday": False, "unit": "Years", "lookback_opts": [5, 3, 10, 2],
        "within_pct": 5.0, "default_recent_test": "Last 30 Days",
        "ap": {"max_bases": 2, "base_pct": 45.0, "legin_pct": 55.0, "legout_pct": 60.0, "size_pct": 40.0, "bo_pct": 2.0, "move_pct": 10.0, "gap_pct": 1.5, "min_lo": 1},
        "a":  {"max_bases": 3, "base_pct": 55.0, "legin_pct": 40.0, "legout_pct": 48.0, "size_pct": 20.0, "bo_pct": 0.5, "move_pct": 10.0, "gap_pct": 1.0, "min_lo": 1},
    },
    "Monthly (1M)": {
        "kind": "monthly", "is_intraday": False, "unit": "Years", "lookback_opts": [10, 15, 5, 20],
        "within_pct": 7.0, "default_recent_test": "Last 30 Days",
        "ap": {"max_bases": 2, "base_pct": 50.0, "legin_pct": 50.0, "legout_pct": 55.0, "size_pct": 35.0, "bo_pct": 1.0, "move_pct": 8.0, "gap_pct": 1.5, "min_lo": 1},
        "a":  {"max_bases": 3, "base_pct": 60.0, "legin_pct": 38.0, "legout_pct": 45.0, "size_pct": 20.0, "bo_pct": 0.25, "move_pct": 8.0, "gap_pct": 1.0, "min_lo": 1},
    },
    "Quarterly (1Q)": {
        "kind": "quarterly", "is_intraday": False, "unit": "Years", "lookback_opts": [15, 20, 10, 25],
        "within_pct": 10.0, "default_recent_test": "Last 60 Days",
        "ap": {"max_bases": 2, "base_pct": 50.0, "legin_pct": 50.0, "legout_pct": 55.0, "size_pct": 35.0, "bo_pct": 1.0, "move_pct": 12.0, "gap_pct": 1.5, "min_lo": 1},
        "a":  {"max_bases": 3, "base_pct": 60.0, "legin_pct": 38.0, "legout_pct": 45.0, "size_pct": 20.0, "bo_pct": 0.25, "move_pct": 12.0, "gap_pct": 1.0, "min_lo": 1},
    },
    "Half-Yearly (6M)": {
        "kind": "half_yearly", "is_intraday": False, "unit": "Years", "lookback_opts": [20, 25, 15, 10],
        "within_pct": 12.0, "default_recent_test": "Last 60 Days",
        "ap": {"max_bases": 2, "base_pct": 50.0, "legin_pct": 50.0, "legout_pct": 55.0, "size_pct": 35.0, "bo_pct": 1.0, "move_pct": 15.0, "gap_pct": 1.5, "min_lo": 1},
        "a":  {"max_bases": 3, "base_pct": 60.0, "legin_pct": 38.0, "legout_pct": 45.0, "size_pct": 20.0, "bo_pct": 0.25, "move_pct": 15.0, "gap_pct": 1.0, "min_lo": 1},
    },
    "Yearly (1Y)": {
        "kind": "yearly", "is_intraday": False, "unit": "Years", "lookback_opts": [25, 20, 15, 30],
        "within_pct": 15.0, "default_recent_test": "Last 90 Days",
        "ap": {"max_bases": 2, "base_pct": 50.0, "legin_pct": 50.0, "legout_pct": 55.0, "size_pct": 35.0, "bo_pct": 1.0, "move_pct": 20.0, "gap_pct": 1.5, "min_lo": 1},
        "a":  {"max_bases": 3, "base_pct": 60.0, "legin_pct": 38.0, "legout_pct": 45.0, "size_pct": 20.0, "bo_pct": 0.25, "move_pct": 20.0, "gap_pct": 1.0, "min_lo": 1},
    },
}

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
    "1 Month Old": 1, "2 Months Old": 2, "3 Months Old": 3, "4 Months Old": 4,
    "5 Months Old": 5, "6 Months Old": 6, "7 Months Old": 7, "8 Months Old": 8,
    "9 Months Old": 9, "10 Months Old": 10, "11 Months Old": 11, "1 Year Old (12 Months)": 12,
}
DZ_AGE_MODES = [
    "Up to selected age (≤ X mo)",
    "Exact age bucket ((X-1)–X mo)",
    "At least selected age (≥ X mo)",
]

RECENT_TEST_WINDOWS = {
    "Last 5 Days": 5,
    "Last 10 Days": 10,
    "Last 15 Days": 15,
    "Last 30 Days": 30,
    "Last 60 Days": 60,
    "Last 90 Days": 90,
    "All Tested (Intact)": None,
}


def format_zone_age(age_days):
    """Formats calendar age in days into a compact human-readable label."""
    d = max(0, int(age_days))
    if d < 30:
        return f"{d}d"
    if d <= 365:
        return f"{d / 30.4375:.1f} mo"
    return f"{d / 365.25:.1f} yr"


def filter_df_by_zone_age(df, age_choice, age_mode="Up to selected age (≤ X mo)"):
    """Filters any scanner DataFrame containing `_age_days` by the selected Zone Age option."""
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
        mask = ((days >= 0) & (days <= hi_days)) if m == 1 else ((days > lo_days) & (days <= hi_days))
    elif age_mode.startswith("At least"):
        mask = days >= hi_days
    else:
        mask = days <= hi_days
    return df[mask].reset_index(drop=True)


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


def build_weekly_bars(df_d):
    """Completed calendar NSE Weekly candles (Mon–Sun anchored, IST-aware)."""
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


def build_monthly_bars(df_d):
    """Completed calendar Monthly candles (IST-aware)."""
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    now_ist = get_ist_now()
    m_key = df_d.index.year * 100 + df_d.index.month
    curr_m = now_ist.year * 100 + now_ist.month
    return _aggregate_calendar_htf(df_d, m_key, curr_m)


def build_quarterly_bars(df_d):
    """Completed calendar Quarterly candles (Q1–Q4, IST-aware)."""
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    now_ist = get_ist_now()
    q_key = df_d.index.year * 10 + ((df_d.index.month - 1) // 3 + 1)
    curr_q = now_ist.year * 10 + ((now_ist.month - 1) // 3 + 1)
    return _aggregate_calendar_htf(df_d, q_key, curr_q)


def build_half_yearly_bars(df_d):
    """Completed calendar Half-Yearly candles (H1: Jan–Jun, H2: Jul–Dec, IST-aware)."""
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    now_ist = get_ist_now()
    h_key = df_d.index.year * 10 + ((df_d.index.month - 1) // 6 + 1)
    curr_h = now_ist.year * 10 + ((now_ist.month - 1) // 6 + 1)
    return _aggregate_calendar_htf(df_d, h_key, curr_h)


def build_yearly_bars(df_d):
    """Completed calendar Yearly candles (Jan–Dec, IST-aware)."""
    if df_d is None or df_d.empty:
        return None, pd.DataFrame()
    now_ist = get_ist_now()
    return _aggregate_calendar_htf(df_d, df_d.index.year, now_ist.year)


def _format_period_label(ts, tf_kind):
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
    """Extracts candidate Demand (side='long') or Supply (side='short') zones for a given rule set.
    Returns dict keyed by first_legout_idx -> pattern dict so A+ cleanly overrides A without duplicates."""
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

    with np.errstate(invalid='ignore', divide='ignore'):
        is_leg_in = ratio > legin_min
        is_base = ratio < base_max
        is_dir = (c < o) if short else (c > o)
        std_lo = is_dir & (ratio > legout_min)
        if gap_pct > 0:
            if short:
                gap_lo = is_dir & ~np.isnan(prev_close) & (o <= prev_close * (1.0 - gap_pct))
            else:
                gap_lo = is_dir & ~np.isnan(prev_close) & (o >= prev_close * (1.0 + gap_pct))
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

        if excluded_dates:
            if any(bar_dates[k] in excluded_dates for k in range(legin_idx, i + 1)):
                continue

        base_close = c[base_end]
        is_gap_first = bool(gap_lo[i])
        legin_range = rng[legin_idx]
        eff_lo_range = (
            max(h[i], base_close) - min(l[i], base_close) if is_gap_first else rng[i]
        )
        if np.isnan(legin_range) or np.isnan(eff_lo_range) or legin_range < size_min * eff_lo_range:
            continue

        if short:
            base_edge = float(np.min(l[base_start:i]))
            if c[i] > base_edge * (1.0 - bo_pct):
                continue
            proximal = float(np.min(np.minimum(o[base_start:i], c[base_start:i])))
            distal = float(np.max(h[base_start:i]))
            if proximal <= min_price or distal <= min_price or distal <= proximal:
                continue
        else:
            base_edge = float(np.max(h[base_start:i]))
            if c[i] < base_edge * (1.0 + bo_pct):
                continue
            proximal = float(np.max(np.maximum(o[base_start:i], c[base_start:i])))
            distal = float(np.min(l[base_start:i]))
            if proximal <= min_price or distal <= min_price or proximal <= distal:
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

        if total_legouts < min_lo:
            continue

        pct_move = (((base_close - c[curr]) if short else (c[curr] - base_close)) / base_close) * 100.0
        if pct_move < min_move:
            continue

        tags = []
        if pause_used:
            tags.append("incl. pause")
        if gap_used:
            tags.append("gap-down" if short else "gap-up")
        legout_label = f"{total_legouts} ({', '.join(tags)})" if tags else str(total_legouts)

        if matched_bc == 1:
            base_label = _format_period_label(idx[base_end], tf_kind)
        else:
            s_lbl = _format_period_label(idx[base_start], tf_kind)
            e_lbl = _format_period_label(idx[base_end], tf_kind)
            base_label = f"{s_lbl} to {e_lbl}"

        # Track actual metrics for transparent Grade A explanation
        max_base_body = float(np.nanmax(ratio[base_start:i])) * 100.0
        legin_body_val = float(ratio[legin_idx]) * 100.0
        legout_body_val = float(ratio[i]) * 100.0
        size_ratio_val = (legin_range / eff_lo_range) * 100.0 if eff_lo_range > 0 else 100.0
        bo_actual_pct = (
            ((base_edge - c[i]) / base_edge) * 100.0 if short
            else ((c[i] - base_edge) / base_edge) * 100.0
        )

        found[i] = {
            "first_legout_idx": i,
            "last_legout_idx": curr,
            "base_count": matched_bc,
            "base_end_ts": idx[base_end],
            "first_legout_ts": idx[i],
            "base_date": base_label,
            "proximal": float(proximal),
            "distal": float(distal),
            "legout_candles": legout_label,
            "pct_move": round(pct_move, 2),
            "max_base_body": max_base_body,
            "legin_body": legin_body_val,
            "legout_body": legout_body_val,
            "size_ratio": size_ratio_val,
            "bo_actual": bo_actual_pct,
            "is_gap_first": is_gap_first,
        }

    return found


def _describe_grade_a_reason(p, ap_rules):
    """Builds a concise tag explaining why a Grade A zone didn't meet strict A+ criteria."""
    reasons = []
    if p["base_count"] > int(ap_rules["max_bases"]):
        reasons.append(f"{p['base_count']} bases")
    if p["max_base_body"] >= float(ap_rules["base_pct"]):
        reasons.append("wider base body")
    if p["legin_body"] <= float(ap_rules["legin_pct"]):
        reasons.append("relaxed leg-in")
    if (not p["is_gap_first"]) and p["legout_body"] <= float(ap_rules["legout_pct"]):
        reasons.append("relaxed leg-out")
    if p["size_ratio"] < float(ap_rules["size_pct"]):
        reasons.append("smaller leg-in")
    if p["bo_actual"] < float(ap_rules["bo_pct"]):
        reasons.append("tighter BO")
    return ", ".join(reasons[:2]) if reasons else "relaxed sharp-move"


def detect_live_zones(df_primary, symbol, cmp, tf_kind, side,
                      min_price, ap_rules, a_rules,
                      include_grade_a=True, buffer_pct=0.0025,
                      allow_pause=True, strict_wick_break=False):
    """Unified live scanner returning (untested_rows, tested_rows) for both Demand & Supply Zones
    across all 8 timeframes (75m, 125m, Daily, Weekly, Monthly, Quarterly, Half-Yearly, Yearly),
    grading every intact zone as A+ (strict) or A (relaxed sharp-move)."""
    if df_primary is None or df_primary.empty or pd.isna(cmp) or cmp <= min_price:
        return [], []

    is_short = (side == "short")
    is_intraday = tf_kind in ("75m", "125m")
    is_htf = tf_kind in ("weekly", "monthly", "quarterly", "half_yearly", "yearly")

    df_d_ref = None
    df_running = pd.DataFrame()
    if is_htf:
        df_d_ref = df_primary
        htf_builders = {
            "weekly": build_weekly_bars,
            "monthly": build_monthly_bars,
            "quarterly": build_quarterly_bars,
            "half_yearly": build_half_yearly_bars,
            "yearly": build_yearly_bars,
        }
        df_tf, df_running = htf_builders[tf_kind](df_primary)
    else:
        df_tf = df_primary

    if df_tf is None or len(df_tf) < 4:
        return [], []

    special_dates = (
        get_special_session_dates(df_tf, check_start_time=is_intraday)
        if not is_htf else set()
    )

    o = df_tf['Open'].to_numpy(dtype=float)
    h = df_tf['High'].to_numpy(dtype=float)
    l = df_tf['Low'].to_numpy(dtype=float)
    c = df_tf['Close'].to_numpy(dtype=float)
    n = len(df_tf)
    idx = df_tf.index

    rng = h - l
    rng = np.where(rng == 0, np.nan, rng)
    with np.errstate(invalid='ignore', divide='ignore'):
        ratio = np.abs(c - o) / rng
    prev_close = np.empty(n)
    prev_close[0] = np.nan
    prev_close[1:] = c[:-1]

    # 1. Extract A+ (strict) patterns first, then Grade A (relaxed sharp-move) without duplicating A+ indices
    ap_map = _extract_patterns_for_grade(
        o, h, l, c, rng, ratio, prev_close, idx,
        tf_kind, side, min_price, ap_rules,
        allow_pause=allow_pause, excluded_dates=special_dates
    )
    candidates = []
    for k, pat in ap_map.items():
        pat["grade"] = "A+"
        pat["grade_note"] = "Strict A+"
        candidates.append(pat)

    if include_grade_a:
        a_map = _extract_patterns_for_grade(
            o, h, l, c, rng, ratio, prev_close, idx,
            tf_kind, side, min_price, a_rules,
            allow_pause=allow_pause, excluded_dates=special_dates
        )
        for k, pat in a_map.items():
            if k not in ap_map:
                pat["grade"] = "A"
                pat["grade_note"] = _describe_grade_a_reason(pat, ap_rules)
                candidates.append(pat)

    if not candidates:
        return [], []

    run_lows = df_running['Low'].to_numpy(dtype=float) if not df_running.empty else np.array([], dtype=float)
    run_highs = df_running['High'].to_numpy(dtype=float) if not df_running.empty else np.array([], dtype=float)
    run_closes = df_running['Close'].to_numpy(dtype=float) if not df_running.empty else np.array([], dtype=float)

    # Pre-extract daily arrays on HTF so Last Tested Date & Days Since Test are exact to the day
    if df_d_ref is not None and not df_d_ref.empty:
        d_idx = df_d_ref.index
        d_lows = df_d_ref['Low'].to_numpy(dtype=float)
        d_highs = df_d_ref['High'].to_numpy(dtype=float)
    else:
        d_idx = None
        d_lows = d_highs = None

    today_date = get_ist_now().date()
    today_str = today_date.strftime("%Y-%m-%d")
    ts_fmt = "%Y-%m-%d %H:%M" if is_intraday else "%Y-%m-%d"
    req_col = "Required rise %" if is_short else "Required fall %"

    untested_rows = []
    tested_rows = []

    for p in candidates:
        i = p["first_legout_idx"]
        proximal = p["proximal"]
        distal = p["distal"]
        zone_height = abs(proximal - distal)
        if zone_height <= 0:
            continue

        post_c = c[i + 1:] if (i + 1 < n) else np.array([], dtype=float)
        post_l = l[i + 1:] if (i + 1 < n) else np.array([], dtype=float)
        post_h = h[i + 1:] if (i + 1 < n) else np.array([], dtype=float)

        if is_short:
            tripwire = proximal * (1.0 - buffer_pct)
            # Invalidation check: closed (or wicked if strict) above Distal
            if strict_wick_break:
                broken = (
                    (post_h.size > 0 and (post_h > distal).any())
                    or (run_highs.size > 0 and (run_highs > distal).any())
                    or (cmp > distal)
                )
            else:
                broken = (
                    (post_c.size > 0 and (post_c > distal).any())
                    or (run_closes.size > 0 and (run_closes > distal).any())
                    or (cmp > distal)
                )
            if broken:
                continue

            hit_post = post_h.size > 0 and (post_h >= tripwire).any()
            hit_run = run_highs.size > 0 and (run_highs >= tripwire).any()
            hit_cmp = (cmp >= tripwire)
            was_tested = bool(hit_post or hit_run or hit_cmp)
            dist_from_prox = ((proximal - cmp) / cmp) * 100.0
        else:
            tripwire = proximal * (1.0 + buffer_pct)
            # Invalidation check: closed (or wicked if strict) below Distal
            if strict_wick_break:
                broken = (
                    (post_l.size > 0 and (post_l < distal).any())
                    or (run_lows.size > 0 and (run_lows < distal).any())
                    or (cmp < distal)
                )
            else:
                broken = (
                    (post_c.size > 0 and (post_c < distal).any())
                    or (run_closes.size > 0 and (run_closes < distal).any())
                    or (cmp < distal)
                )
            if broken:
                continue

            hit_post = post_l.size > 0 and (post_l <= tripwire).any()
            hit_run = run_lows.size > 0 and (run_lows <= tripwire).any()
            hit_cmp = (cmp <= tripwire)
            was_tested = bool(hit_post or hit_run or hit_cmp)
            dist_from_prox = ((cmp - proximal) / cmp) * 100.0

        age_days = max(0, (today_date - p["base_end_ts"].date()).days)

        if not was_tested:
            untested_rows.append({
                "Gfinance ticket": f"NSE:{symbol}",
                "Quality": p["grade"],
                "Quality Notes": p["grade_note"],
                "CMP": round(cmp, 2),
                "Base date": p["base_date"],
                "Zone Age": format_zone_age(age_days),
                "_age_days": age_days,
                "Proximal": round(proximal, 2),
                "Distal": round(distal, 2),
                "Legout candles": p["legout_candles"],
                "Legout % move": f"{p['pct_move']}%",
                req_col: round(dist_from_prox, 2),
            })
        else:
            # Compute exact Last Tested date/timestamp, Test Count, and Max Penetration Depth %
            last_test_ts = None
            test_count = 0
            deepest_val = cmp

            if is_htf and d_idx is not None:
                s_d = int(d_idx.searchsorted(p["first_legout_ts"], side="right"))
                if s_d < len(d_idx):
                    if is_short:
                        t_mask = d_highs[s_d:] >= tripwire
                        if t_mask.any():
                            pos_hits = np.flatnonzero(t_mask)
                            test_count = int(len(pos_hits))
                            last_test_ts = d_idx[s_d + int(pos_hits[-1])]
                            deepest_val = max(float(np.max(d_highs[s_d + pos_hits])), cmp)
                    else:
                        t_mask = d_lows[s_d:] <= tripwire
                        if t_mask.any():
                            pos_hits = np.flatnonzero(t_mask)
                            test_count = int(len(pos_hits))
                            last_test_ts = d_idx[s_d + int(pos_hits[-1])]
                            deepest_val = min(float(np.min(d_lows[s_d + pos_hits])), cmp)
            else:
                if i + 1 < n:
                    if is_short:
                        t_mask = post_h >= tripwire
                        if t_mask.any():
                            pos_hits = np.flatnonzero(t_mask)
                            test_count = int(len(pos_hits))
                            last_test_ts = idx[i + 1 + int(pos_hits[-1])]
                            deepest_val = max(float(np.max(post_h[pos_hits])), cmp)
                    else:
                        t_mask = post_l <= tripwire
                        if t_mask.any():
                            pos_hits = np.flatnonzero(t_mask)
                            test_count = int(len(pos_hits))
                            last_test_ts = idx[i + 1 + int(pos_hits[-1])]
                            deepest_val = min(float(np.min(post_l[pos_hits])), cmp)

            if hit_cmp:
                last_test_str = today_str if not is_intraday else get_ist_now().strftime(ts_fmt)
                days_since_test = 0
                test_count = max(1, test_count)
            elif last_test_ts is not None:
                last_test_str = last_test_ts.strftime(ts_fmt)
                days_since_test = max(0, (today_date - last_test_ts.date()).days)
            else:
                last_test_str = today_str
                days_since_test = 0
                test_count = max(1, test_count)

            if is_short:
                pen_pct = max(0.0, min(100.0, ((deepest_val - proximal) / zone_height) * 100.0))
                zone_state = "Inside Zone" if hit_cmp else "Rejected (Below Prox)"
            else:
                pen_pct = max(0.0, min(100.0, ((proximal - deepest_val) / zone_height) * 100.0))
                zone_state = "Inside Zone" if hit_cmp else "Bounced (Above Prox)"

            tested_rows.append({
                "Gfinance ticket": f"NSE:{symbol}",
                "Quality": p["grade"],
                "Quality Notes": p["grade_note"],
                "CMP": round(cmp, 2),
                "Zone State": zone_state,
                "Last Tested": last_test_str,
                "Tested Ago": format_zone_age(days_since_test),
                "_days_since_test": days_since_test,
                "Tests": test_count,
                "Max Depth %": round(pen_pct, 1),
                "Base date": p["base_date"],
                "Zone Age": format_zone_age(age_days),
                "_age_days": age_days,
                "Proximal": round(proximal, 2),
                "Distal": round(distal, 2),
                "Legout candles": p["legout_candles"],
                "Legout % move": f"{p['pct_move']}%",
                "Dist from Prox %": round(dist_from_prox, 2),
            })

    untested_rows.sort(key=lambda x: x[req_col])
    tested_rows.sort(key=lambda x: (x["_days_since_test"], abs(x["Dist from Prox %"])))
    return untested_rows, tested_rows


# -------------------------------------------------------------
# 4. PARALLEL RUNNER (workers never touch st.*; main thread updates UI)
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

# Apply any deferred widget updates BEFORE widgets are instantiated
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

_cb1, _cb2 = st.sidebar.columns(2)
with _cb1:
    if st.button("💾 Save Keys", use_container_width=True, help="Saves Client ID, API Key, and API Secret locally in .dhan_credentials.json."):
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
    f"Cached: **{d_cnt}** Daily | **{i25_cnt}** 25m files.\n"
    f"Latest expected trading day: `{get_expected_latest_market_date()}`."
)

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
    help="Applies across both Tested and Untested Zone scans."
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
st.sidebar.title("⚙️ Global Zone Settings")
test_buffer_pct = st.sidebar.number_input("Proximal Touch Buffer %", value=0.25, step=0.05, key="sb_buf_pct")
allow_pause_candle = st.sidebar.selectbox("Allow 1 Pause Base Candle", [True, False], index=0, key="sb_pause")

st.sidebar.markdown("---")
st.sidebar.title("⏳ Zone Age Filter")
dz_age_filter = st.sidebar.selectbox(
    "Age of Zone",
    DZ_AGE_OPTIONS,
    index=0,
    key="dz_age_filter",
    help="Filters both Tested and Untested zones instantaneously without re-scanning."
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
# 6. MAIN HOME SCREEN: ZONE TYPE & TIMEFRAME SELECTORS + 2 TABS
# -------------------------------------------------------------
st.title("🎯 NSE Demand & Supply Zone Engine")
st.caption(
    f"Universe: **{selected_universe}** (CMP > ₹{min_cmp:.0f}) • "
    f"A+ (Strict Best Quality) & A (Relaxed Sharp-Move) Grading • Intact Tested & Untested Zones"
)

if "scan_store" not in st.session_state:
    st.session_state["scan_store"] = {}

# Home Screen Controls
h1, h2, h3, h4 = st.columns([1.25, 1.25, 1.0, 1.35])
with h1:
    selected_zone_type = st.selectbox("1️⃣ Zone Type", ZONE_TYPES, index=0, key="home_zone_type")
with h2:
    selected_tf = st.selectbox("2️⃣ Timeframe", SCAN_TIMEFRAMES, index=2, key="home_tf")  # default Daily (1D)

_cfg = TF_CONFIG[selected_tf]
_tf_kind = _cfg["kind"]
_is_short = selected_zone_type.startswith("Supply")
_side = "short" if _is_short else "long"
_zone_noun = "Supply Zones" if _is_short else "Demand Zones"
_zone_short = "SZ" if _is_short else "DZ"

with h3:
    selected_lookback = st.selectbox(
        f"3️⃣ Lookback ({_cfg['unit']})",
        _cfg["lookback_opts"],
        index=0,
        format_func=lambda x: f"Last {x} {_cfg['unit']}" if _cfg["unit"] == "Days" else f"{x} {_cfg['unit']}",
        key=f"home_lb_{_tf_kind}"
    )
with h4:
    st.write("")
    run_scan = st.button(
        f"🚀 Scan {selected_tf.split()[0]} {_zone_noun}",
        type="primary",
        use_container_width=True,
        key="home_run_scan"
    )

# Quality & Invalidation Settings Expander (A+ Strict vs A Relaxed Sharp-Move)
with st.expander(f"⚙️ Zone Quality Rules ({selected_tf}) — A+ (Best Quality) vs A (Relaxed Sharp-Move)"):
    opt_c1, opt_c2, opt_c3 = st.columns([1.2, 1.4, 1.0])
    with opt_c1:
        include_grade_a = st.toggle(
            "Include Grade A (Relaxed Sharp-Move) Zones",
            value=True,
            key="home_incl_grade_a",
            help="Finds both A+ (strict best quality) and A (relaxed up to 3 base candles / softer body & leg-in during sharp moves) in a single scan."
        )
    with opt_c2:
        distal_rule = st.radio(
            "Distal Break Rule (Invalidation)",
            ["Close beyond Distal (Default)", "Wick beyond Distal (Strict)"],
            index=0,
            horizontal=True,
            key="home_distal_rule",
            help="Default keeps zones whose wick dipped past Distal as long as the candle closed inside/above Distal. Strict discards any wick breach."
        )
    with opt_c3:
        max_per_stock = st.selectbox(
            "Max Zones / Stock (Display)",
            [2, 3, 5, 0],
            index=0,
            format_func=lambda x: "All" if x == 0 else f"Top {x}",
            key="home_max_per_stock"
        )

    strict_wick_break = distal_rule.startswith("Wick")

    col_ap, col_a = st.columns(2)
    with col_ap:
        with st.container(border=True):
            st.markdown("##### ⭐ Grade A+ (Strict / Best Quality)")
            ap_def = _cfg["ap"]
            r1 = st.columns(4)
            ap_max_bases = r1[0].selectbox("Max Bases", [1, 2, 3], index=[1, 2, 3].index(ap_def["max_bases"]), key=f"ap_b_{_tf_kind}")
            ap_base_pct = r1[1].number_input("Base < %", min_value=10.0, max_value=80.0, value=ap_def["base_pct"], step=5.0, key=f"ap_bp_{_tf_kind}")
            ap_legin_pct = r1[2].number_input("Leg-In > %", min_value=20.0, max_value=95.0, value=ap_def["legin_pct"], step=5.0, key=f"ap_li_{_tf_kind}")
            ap_legout_pct = r1[3].number_input("Leg-Out > %", min_value=20.0, max_value=95.0, value=ap_def["legout_pct"], step=5.0, key=f"ap_lo_{_tf_kind}")
            r2 = st.columns(4)
            ap_size_pct = r2[0].number_input("Leg-In Size ≥ %", min_value=0.0, max_value=100.0, value=ap_def["size_pct"], step=5.0, key=f"ap_sz_{_tf_kind}")
            ap_bo_pct = r2[1].number_input("Breakout ≥ %", min_value=0.0, max_value=10.0, value=ap_def["bo_pct"], step=0.25, key=f"ap_bo_{_tf_kind}")
            ap_move_pct = r2[2].number_input("Min Move ≥ %", min_value=0.5, max_value=50.0, value=ap_def["move_pct"], step=0.5, key=f"ap_mv_{_tf_kind}")
            ap_gap_pct = r2[3].number_input("Gap ≥ %", min_value=0.0, max_value=10.0, value=ap_def["gap_pct"], step=0.25, key=f"ap_gp_{_tf_kind}")

    with col_a:
        with st.container(border=True):
            st.markdown("##### ⚡ Grade A (Relaxed — Sharp Move)")
            a_def = _cfg["a"]
            ra1 = st.columns(4)
            a_max_bases = ra1[0].selectbox("Max Bases", [2, 3, 4], index=[2, 3, 4].index(a_def["max_bases"]), disabled=not include_grade_a, key=f"a_b_{_tf_kind}")
            a_base_pct = ra1[1].number_input("Base < %", min_value=10.0, max_value=85.0, value=a_def["base_pct"], step=5.0, disabled=not include_grade_a, key=f"a_bp_{_tf_kind}")
            a_legin_pct = ra1[2].number_input("Leg-In > %", min_value=10.0, max_value=95.0, value=a_def["legin_pct"], step=5.0, disabled=not include_grade_a, key=f"a_li_{_tf_kind}")
            a_legout_pct = ra1[3].number_input("Leg-Out > %", min_value=20.0, max_value=95.0, value=a_def["legout_pct"], step=5.0, disabled=not include_grade_a, key=f"a_lo_{_tf_kind}")
            ra2 = st.columns(4)
            a_size_pct = ra2[0].number_input("Leg-In Size ≥ %", min_value=0.0, max_value=100.0, value=a_def["size_pct"], step=5.0, disabled=not include_grade_a, key=f"a_sz_{_tf_kind}")
            a_bo_pct = ra2[1].number_input("Breakout ≥ %", min_value=0.0, max_value=10.0, value=a_def["bo_pct"], step=0.25, disabled=not include_grade_a, key=f"a_bo_{_tf_kind}")
            a_move_pct = ra2[2].number_input("Min Move ≥ %", min_value=0.5, max_value=50.0, value=a_def["move_pct"], step=0.5, disabled=not include_grade_a, key=f"a_mv_{_tf_kind}")
            a_gap_pct = ra2[3].number_input("Gap ≥ %", min_value=0.0, max_value=10.0, value=a_def["gap_pct"], step=0.25, disabled=not include_grade_a, key=f"a_gp_{_tf_kind}")

ap_rules_live = {
    "max_bases": ap_max_bases, "base_pct": ap_base_pct, "legin_pct": ap_legin_pct,
    "legout_pct": ap_legout_pct, "size_pct": ap_size_pct, "bo_pct": ap_bo_pct,
    "move_pct": ap_move_pct, "gap_pct": ap_gap_pct, "min_lo": 1
}
a_rules_live = {
    "max_bases": a_max_bases, "base_pct": a_base_pct, "legin_pct": a_legin_pct,
    "legout_pct": a_legout_pct, "size_pct": a_size_pct, "bo_pct": a_bo_pct,
    "move_pct": a_move_pct, "gap_pct": a_gap_pct, "min_lo": 1
}

# Execute Scan (populates BOTH Tested Zones and Untested Zones in a single pass)
store_key = (selected_zone_type, selected_tf)
if run_scan:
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
        if _cfg["is_intraday"]:
            from_dt = now_dt - timedelta(days=int(selected_lookback))
            fetch_fn = (
                (lambda sid: fetch_dhan_75m_incremental(sid, dhan_access_token, from_dt, now_dt))
                if _tf_kind == "75m"
                else (lambda sid: fetch_dhan_125m_incremental(sid, dhan_access_token, from_dt, now_dt))
            )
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
                cmp_ = live if live is not None else float(df_raw['Close'].iloc[-1])
                if cmp_ <= min_cmp:
                    return sym, called, [], [], None
                untested, tested = detect_live_zones(
                    df_raw, sym, cmp_, tf_kind=_tf_kind, side=_side,
                    min_price=min_cmp, ap_rules=ap_rules_live, a_rules=a_rules_live,
                    include_grade_a=include_grade_a, buffer_pct=test_buffer_pct / 100.0,
                    allow_pause=allow_pause_candle, strict_wick_break=strict_wick_break
                )
                return sym, called, untested, tested, None
            except Exception as e:
                return sym, False, [], [], f"{sym}: {e}"

        progress = st.progress(0.0)
        status = st.empty()
        st_ = {"api": 0, "untested": [], "tested": [], "errs": []}
        t0 = time.time()
        LIMITER.retries = LIMITER.failures = LIMITER.auth_errors = 0

        def on_scan_progress(n, res):
            sym, called, u_rows, t_rows, err = res
            st_["api"] += 1 if called else 0
            st_["untested"].extend(u_rows)
            st_["tested"].extend(t_rows)
            if err:
                st_["errs"].append(err)
            if n % 5 == 0 or n == total:
                progress.progress(min(1.0, n / total))
                status.text(
                    f"{selected_tf} {_zone_noun}: {n}/{total} done • "
                    f"{len(st_['untested'])} untested | {len(st_['tested'])} tested intact • "
                    f"{st_['api']} API downloads • {time.time() - t0:.0f}s"
                )

        run_pool(eligible, scan_work, on_scan_progress)
        msg = (
            f"Scan complete ({selected_tf} {_zone_noun}) in {time.time() - t0:.0f}s: "
            f"**{len(st_['untested'])}** Untested & **{len(st_['tested'])}** Tested (Intact) zones "
            f"({st_['api']} downloaded, {len(eligible) - st_['api']} from cache)."
        )
        if LIMITER.auth_errors:
            st.error(
                f"DhanHQ returned {LIMITER.auth_errors} authentication error(s) (HTTP 401/403). "
                "Your 24h API Key session may have expired—click **🔑 Login with Dhan API Key** in the left sidebar and retry."
            )
        if LIMITER.retries or LIMITER.failures:
            msg += f" Rate-limit retries: {LIMITER.retries}, failed requests: {LIMITER.failures}."
        status.success(msg)
        if st_["errs"]:
            st.warning(f"{len(st_['errs'])} stocks errored, e.g. {st_['errs'][0]}")

        st.session_state["scan_store"][store_key] = {
            "untested": pd.DataFrame(st_["untested"]),
            "tested": pd.DataFrame(st_["tested"]),
            "scanned_at": get_ist_now().strftime("%Y-%m-%d %H:%M IST"),
        }


# -------------------------------------------------------------
# TABLE & EXPORT HELPERS
# -------------------------------------------------------------
def _col_letter(idx):
    return chr(ord("A") + idx)


def build_sheets_tsv(df_show, cols, is_short=False):
    sym_col = _col_letter(cols.index("Gfinance ticket"))
    cmp_col = _col_letter(cols.index("CMP"))
    prox_col = _col_letter(cols.index("Proximal"))
    dist_col_name = "Required rise %" if is_short else "Required fall %"
    lines = ["\t".join(cols)]
    for r_i, r in df_show.iterrows():
        rn = r_i + 2
        row_vals = []
        for c_nm in cols:
            if c_nm == "CMP":
                row_vals.append(f'=GOOGLEFINANCE({sym_col}{rn}, "price")')
            elif c_nm in (dist_col_name, "Dist from Prox %"):
                if is_short:
                    row_vals.append(f"=({prox_col}{rn}-{cmp_col}{rn})/{cmp_col}{rn}")
                else:
                    row_vals.append(f"=({cmp_col}{rn}-{prox_col}{rn})/{cmp_col}{rn}")
            else:
                row_vals.append(str(r[c_nm]))
        lines.append("\t".join(row_vals))
    return "\n".join(lines)


def _style_quality_df(df_disp):
    if len(df_disp) > MAX_STYLED_ROWS or "Quality" not in df_disp.columns:
        return df_disp
    _q_fn = (
        lambda v: "color: #10b981; font-weight: 700;" if str(v) == "A+"
        else ("color: #f59e0b; font-weight: 700;" if str(v) == "A" else "")
    )
    styler = df_disp.style
    return styler.map(_q_fn, subset=["Quality"]) if hasattr(styler, "map") else styler.applymap(_q_fn, subset=["Quality"])


# -------------------------------------------------------------
# TWO MAIN TABS: TESTED ZONES & UNTESTED ZONES
# -------------------------------------------------------------
cached_pair = st.session_state["scan_store"].get(store_key)
df_tested_raw = cached_pair["tested"] if cached_pair else pd.DataFrame()
df_untested_raw = cached_pair["untested"] if cached_pair else pd.DataFrame()

_t_badge = f" ({len(df_tested_raw)})" if not df_tested_raw.empty else ""
_u_badge = f" ({len(df_untested_raw)})" if not df_untested_raw.empty else ""

tab_tested, tab_untested = st.tabs([
    f"🔄 Tested Zones{_t_badge}",
    f"🎯 Untested Zones{_u_badge}",
])

# =============================================================
# TAB 1: TESTED ZONES (Recently Tested & Intact Above/Below Distal)
# =============================================================
with tab_tested:
    if df_tested_raw.empty:
        st.info(
            f"No **{selected_tf} {_zone_noun}** scanned yet (or 0 intact tested zones found). "
            f"Choose your Zone Type & Timeframe above and click **'🚀 Scan {selected_tf.split()[0]} {_zone_noun}'**."
        )
    else:
        tf_f1, tf_f2, tf_f3, tf_f4 = st.columns([1.2, 1.15, 1.15, 1.15])
        with tf_f1:
            t_grade_flt = st.radio(
                "Quality Grade", ["All (A+ & A)", "A+ Only", "A Only"],
                index=0, horizontal=True, key="t_grade_flt"
            )
        with tf_f2:
            rec_opts = list(RECENT_TEST_WINDOWS.keys())
            def_rec_idx = rec_opts.index(_cfg["default_recent_test"]) if _cfg["default_recent_test"] in rec_opts else 3
            t_recent_choice = st.selectbox(
                "Tested Within", rec_opts, index=def_rec_idx, key=f"t_recent_{_tf_kind}"
            )
        with tf_f3:
            state_opts = ["All Intact Tested", "Inside Zone Now", "Rejected (Below Prox)" if _is_short else "Bounced (Above Prox)"]
            t_state_f
