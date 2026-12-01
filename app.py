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
            "base_date": base_date_str,
            "proximal": float(proximal),
            "distal": float(distal),
            "legout_candles": legout_label,
            "pct_move": round(pct_move, 2),
            "side": side
        })

    return patterns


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
            confluences.append({
                "Gfinance ticket": f"NSE:{symbol}",
                "CMP": round(cmp, 2),
                "Alignment": align_label,
                "_align_cat": align_cat,
                "Offset vs M-Prox %": round(offset_pct, 2),
                "Daily Base Date": dp["base_date"],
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
                tf_hits.append({
                    "Gfinance ticket": f"NSE:{symbol}",
                    "LTF": tf_label,
                    "CMP": round(cmp, 2),
                    "Alignment": align_label,
                    "_align_cat": align_cat,
                    "Offset vs W-Prox %": round(offset_pct, 2),
                    "LTF Base Date": lp["base_date"],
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


def _parse_hhmm(hhmm_str, default_hm):
    if not hhmm_str or hhmm_str == "No Cutoff":
        return None
    try:
        tok = str(hhmm_str).split()[0]
        h, m = tok.split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return default_hm


def backtest_symbol_chronological(symbol, sid, access_token, timeframe,
                                  entry_start_dt, entry_end_dt,
                                  risk_per_trade, exit_strategy_choice,
                                  min_price, base_ratio_max, leg_ratio_min,
                                  bo_pct, min_move_pct, gap_up_pct,
                                  buffer_pct, allow_pause, zone_width_thr_pct=2.0,
                                  entry_before_1230=False, include_shorts=False, use_1m_drilldown=True,
                                  no_overlapping_trades=True,
                                  eod_square_off_str="15:15",
                                  latest_eod_entry_str="14:45",
                                  exclude_special_sessions=True,
                                  deduct_charges=True,
                                  slippage_pct=0.0):
    dynamic_rr = exit_strategy_choice.startswith("Zone-width RR")
    is_eod_exit = (exit_strategy_choice == "1:2 or Exit at End of Day"
                   or (dynamic_rr and exit_strategy_choice.endswith("End of Day")))
    rr_ratio = 1 if exit_strategy_choice == "1:1 Target" else 2
    sq_off_hm = _parse_hhmm(eod_square_off_str, 15 * 60 + 15) if is_eod_exit else None
    latest_entry_hm = _parse_hhmm(latest_eod_entry_str, 14 * 60 + 45) if is_eod_exit else None
    if is_eod_exit and sq_off_hm is not None:
        # Always require at least 5 minutes before MIS square-off
        hard_cap = sq_off_hm - 5
        latest_entry_hm = hard_cap if latest_entry_hm is None else min(latest_entry_hm, hard_cap)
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

    # Keep special-session candles (e.g., Sunday Diwali Muhurat) in df_tf so zones touched/broken
    # during Muhurat are still marked as tested and never re-trigger on Monday.
    special_dates = (
        get_special_session_dates(df_tf, check_start_time=is_intra)
        if exclude_special_sessions else set()
    )

    all_patterns = []
    for sd in (["long", "short"] if include_shorts else ["long"]):
        all_patterns.extend(extract_all_valid_dz_patterns(
            df_tf, min_price, base_ratio_max, leg_ratio_min, bo_pct,
            min_move_pct, gap_up_pct, allow_pause, is_intraday=is_intra, side=sd,
            excluded_dates=special_dates))
    if not all_patterns:
        return [], any_api_call

    # Shorts are evaluated by mirroring prices (x -1) so ONE entry/exit engine serves both sides:
    # a short's "High >= trigger" becomes "-High <= -trigger", its stop/target mirror the same way, and
    # (exit - entry) in mirrored prices is exactly the short's profit.
    n = len(df_tf)
    tf_o = df_tf['Open'].to_numpy(dtype=float)
    tf_h = df_tf['High'].to_numpy(dtype=float)
    tf_l = df_tf['Low'].to_numpy(dtype=float)
    tf_c = df_tf['Close'].to_numpy(dtype=float)
    tfa = {1.0: (tf_o, tf_l, tf_h, tf_c), -1.0: (-tf_o, -tf_h, -tf_l, -tf_c)}   # (open, low, high, close)
    tf_idx = df_tf.index
    tf_day = tf_idx.normalize().asi8
    fmt_tf = "%Y-%m-%d %H:%M" if is_intra else "%Y-%m-%d"

    m5_loaded = False
    has5 = False
    m5a = None
    idx5 = day5 = hm5 = None
    # Sort patterns chronologically by first_legout_idx so earlier zones claim the symbol first
    all_patterns.sort(key=lambda x: (x["first_legout_idx"], x["last_legout_idx"]))
    trades_found = []
    occupied_intervals = []  # list of (entry_ts, exit_ts) to prevent overlapping same-symbol positions

    for p in all_patterns:
        i = p["first_legout_idx"]
        last = p["last_legout_idx"]  # the zone only becomes valid once its LAST leg-out candle has closed
        if last + 1 >= n:
            continue

        is_short = p["side"] == "short"
        sign = -1.0 if is_short else 1.0
        tf_op, tf_lo, tf_hi, tf_cl = tfa[sign]

        # Round price levels to 2 decimals upfront so displayed prices and P&L math always agree exactly
        proximal_r = round(float(p["proximal"]), 2)
        distal_r = round(float(p["distal"]), 2)
        if is_short:
            sl_r = round(distal_r * 1.01, 2)        # SL is 1% above Distal line
            risk_per_share = round(sl_r - proximal_r, 4)
            tripwire_r = proximal_r * (1.0 - buffer_pct)
        else:
            sl_r = round(distal_r * 0.99, 2)        # SL is 1% below Distal line
            risk_per_share = round(proximal_r - sl_r, 4)
            tripwire_r = proximal_r * (1.0 + buffer_pct)
        if risk_per_share <= 0:
            continue
        width_pct = abs(distal_r - proximal_r) / proximal_r * 100.0
        if dynamic_rr:
            rr_ratio = 3 if width_pct < zone_width_thr_pct else 2
        target_r = round(proximal_r + sign * rr_ratio * risk_per_share, 2)

        # mirrored-space values (identical to the real ones for longs)
        proximal, distal = sign * proximal_r, sign * distal_r
        sl_price, target_price, tripwire = sign * sl_r, sign * target_r, sign * tripwire_r

        # Same rule as the live scanner: a zone that was touched/broken while still forming is not a valid zone
        if last > i and ((tf_cl[i + 1:last + 1] < distal).any() or (tf_lo[i + 1:last + 1] <= tripwire).any()):
            continue

        # Entries are only possible AFTER the leg-out sequence is complete (no look-ahead into the move that
        # confirms the zone)
        t = _first_true(tf_lo <= tripwire, last + 1)
        if t < 0:
            continue
        d = _first_true(tf_cl < distal, last + 1)
        if 0 <= d < t:
            continue  # zone destroyed before it was ever touched

        trigger_bar_ts = tf_idx[t]
        trigger_date_only = trigger_bar_ts.date()
        if exclude_special_sessions and trigger_date_only in special_dates:
            continue  # Zone was tapped on a special session (consumed), skip entry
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
                o5r = df5['Open'].to_numpy(dtype=float)
                l5r = df5['Low'].to_numpy(dtype=float)
                h5r = df5['High'].to_numpy(dtype=float)
                c5r = df5['Close'].to_numpy(dtype=float)
                m5a = {1.0: (o5r, l5r, h5r, c5r), -1.0: (-o5r, -h5r, -l5r, -c5r)}
                idx5 = df5.index
                day5 = idx5.normalize().asi8
                hm5 = np.asarray(idx5.hour * 60 + idx5.minute)

        # Effective entry time cutoff (combines 12:30 PM option + EOD latest entry cutoff)
        cutoff = (12 * 60 + 30) if (entry_before_1230 and is_intra) else None
        if latest_entry_hm is not None:
            cutoff = latest_entry_hm if cutoff is None else min(cutoff, latest_entry_hm)

        exact_entry_ts = trigger_bar_ts
        outcome = "Open (Active)"
        exit_ts_str = "-"
        exit_price = float(tf_cl[-1])
        fill_src = f"{'125m' if is_intra else 'Daily'} bars (no 5m data)"

        if has5:
            o5, l5, h5, c5 = m5a[sign]
            earliest = trigger_bar_ts if is_intra else pd.Timestamp(trigger_date_only).tz_localize(IST)
            s5 = int(idx5.searchsorted(earliest, side="left"))
            # Restrict first touch search to the trigger day so an unverified missing-5m day doesn't jump to a future date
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

                        # Detect genuine close-stamped 1m bars (09:16..15:30 or 09:16..15:15 on CAS stocks).
                        # Open-stamped 1m bars end at 15:29 (or 15:14 on CAS), even if 09:15 had no tick.
                        is_close_ts_1m = (
                            (idx1[0].hour == 9 and idx1[0].minute == 16)
                            and (idx1[-1].hour == 15 and idx1[-1].minute in (15, 30))
                        )
                        search_start_1m = (m5_touch_ts + pd.Timedelta(minutes=1)) if is_close_ts_1m else m5_touch_ts
                        # Bound 1m entry search strictly to the matching 5m candle window so a missing 09:15
                        # minute cannot falsely match a touch hours later.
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

                            # Effective EOD exit bar index on 1m (respects exact MIS square-off time & CAS 15:14 close).
                            # Open-stamped 1m bar HH:MM closes at HH:MM+1 (so 15:14 closes at 15:15:00);
                            # Close-stamped 1m bar HH:MM closes at HH:MM (so 15:15 closes at 15:15:00).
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
                                    outcome, exit_price = f"Successful (1:{rr_ratio} Target)", target_price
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
                                # Scan remainder of trigger day on 1m, then continue on 5m for subsequent days
                                kind, k = _scan_exit(l1, h1, sl_price, target_price, e1 + 1, len(l1))
                                if kind == "SL":
                                    outcome, exit_price = "Unsuccessful (SL Hit)", sl_price
                                    exit_ts_str = idx1[k].strftime("%Y-%m-%d %H:%M")
                                elif kind == "TP":
                                    outcome, exit_price = f"Successful (1:{rr_ratio} Target)", target_price
                                    exit_ts_str = idx1[k].strftime("%Y-%m-%d %H:%M")
                                else:
                                    next_day_s5 = int(np.searchsorted(day5, day5[e], side="right"))
                                    kind5, k5 = _scan_exit(l5, h5, sl_price, target_price, next_day_s5, len(l5))
                                    if kind5 == "SL":
                                        outcome, exit_price = "Unsuccessful (SL Hit)", sl_price
                                        exit_ts_str = idx5[k5].strftime("%Y-%m-%d %H:%M")
                                    elif kind5 == "TP":
                                        outcome, exit_price = f"Successful (1:{rr_ratio} Target)", target_price
                                        exit_ts_str = idx5[k5].strftime("%Y-%m-%d %H:%M")

                if not resolved_on_1m:
                    exact_entry_ts = m5_touch_ts
                    entry_hm = exact_entry_ts.hour * 60 + exact_entry_ts.minute
                    if cutoff is not None and entry_hm >= cutoff:
                        continue

                    day_end = int(np.searchsorted(day5, day5[e], side="right"))
                    if is_eod_exit and sq_off_hm is not None:
                        # 5m bars are open-stamped: a bar at T closes at T+5m, so cap at bars closing <= sq_off_hm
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

                    # Gap-through check on 5m fallback (mirrors 1m check so 09:15 gaps past SL are never booked as fills)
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
                            outcome, exit_price = f"Successful (1:{rr_ratio} Target)", target_price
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
                            outcome, exit_price = f"Successful (1:{rr_ratio} Target)", target_price
                            exit_ts_str = idx5[k].strftime("%Y-%m-%d %H:%M")
        else:
            # no 5-min data at all: fall back to the scan timeframe's own bars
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
                    outcome = f"Successful (1:{rr_ratio} Target)"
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

        # Resolve exit timestamp for overlap checking
        end_of_data_ts = idx5[-1] if has5 else tf_idx[-1]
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
            charges = (
                calc_dhan_intraday_charges(qty, proximal_r, exit_price_r, is_short=is_short, slippage_pct=slippage_pct)
                if deduct_charges else 0.0
            )
        net_pnl = round(gross_pnl - charges, 2)

        trades_found.append({
            "Symbol": f"NSE:{symbol}",
            "Side": "Short" if is_short else "Long",
            "Timeframe": timeframe,
            "Exit Strategy": exit_strategy_choice,
            "Base Date": p["base_date"],
            "Entry Timestamp": exact_entry_ts.strftime("%Y-%m-%d %H:%M"),
            "Entry (Proximal)": proximal_r,
            "Distal": distal_r,
            "Stop Loss": sl_r,
            "Zone Width %": round(width_pct, 2),
            "RR": f"1:{rr_ratio}",
            "Target": target_r,
            "Qty": qty,
            "Status": outcome,
            "Exit Timestamp": exit_ts_str,
            "Exit Price": exit_price_r,
            "Gross P&L (₹)": gross_pnl,
            "Charges (₹)": charges,
            "Net P&L (₹)": net_pnl,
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
        st.error(f"DhanHQ returned {LIMITER.auth_errors} authentication error(s) (HTTP 401/403). Your Access Token may be expired or invalid—please generate a fresh token and retry.")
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

for key in ("daily_results", "m125_results", "confluence_results", "weekly_conf_results", "bt_results"):
    if key not in st.session_state:
        st.session_state[key] = pd.DataFrame()

tab_daily, tab_125m, tab_conf, tab_wconf, tab_bt = st.tabs([
    "📅 Daily DZ (1D)",
    "⏱️ 125-Min DZ (125m)",
    "🏔️ Monthly + Daily Confluence",
    "🌊 Weekly + 75m/125m Confluence",
    "🧪 Strategy Backtester"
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
            st.error("Please enter your **Dhan Client ID** and **Dhan Access Token** in the left sidebar.")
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
                st.error(f"DhanHQ returned {LIMITER.auth_errors} authentication error(s) (HTTP 401/403). Your Access Token may be expired or invalid—please generate a fresh token and retry.")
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
        if align_filter == "Inside Monthly DZ only":
            df_conf = df_conf_all[df_conf_all["_align_cat"] == "Inside Monthly DZ"].reset_index(drop=True)
        elif align_filter.startswith("0–"):
            df_conf = df_conf_all[df_conf_all["_align_cat"] == "Above Monthly Prox"].reset_index(drop=True)
        else:
            df_conf = df_conf_all

        conf_cols = [
            "Gfinance ticket", "CMP", "Alignment", "Offset vs M-Prox %",
            "Daily Base Date", "Daily Proximal", "Daily Distal", "Daily Legout / Move",
            "Monthly Base Date", "Monthly Proximal", "Monthly Distal", "Monthly Status",
            "Required fall %"
        ]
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
                lines = ["\t".join(conf_cols)]
                for r_i, r in df_s.iterrows():
                    rn = r_i + 2
                    lines.append(
                        f"{r['Gfinance ticket']}\t=GOOGLEFINANCE(A{rn}, \"price\")\t{r['Alignment']}\t"
                        f"{r['Offset vs M-Prox %']}\t{r['Daily Base Date']}\t{r['Daily Proximal']}\t"
                        f"{r['Daily Distal']}\t{r['Daily Legout / Move']}\t{r['Monthly Base Date']}\t"
                        f"{r['Monthly Proximal']}\t{r['Monthly Distal']}\t{r['Monthly Status']}\t=(B{rn}-F{rn})/B{rn}"
                    )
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
            st.error("Please enter your **Dhan Client ID** and **Dhan Access Token** in the left sidebar.")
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
                st.error(f"DhanHQ returned {LIMITER.auth_errors} authentication error(s) (HTTP 401/403). Your Access Token may be expired or invalid—please generate a fresh token and retry.")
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

        df_wconf = df_wconf_all.copy()
        if w_align_filter == "Inside Weekly DZ only":
            df_wconf = df_wconf[df_wconf["_align_cat"] == "Inside Weekly DZ"]
        elif w_align_filter.startswith("0–"):
            df_wconf = df_wconf[df_wconf["_align_cat"] == "Above Weekly Prox"]
        if w_ltf_filter == "75m only":
            df_wconf = df_wconf[df_wconf["LTF"] == "75m"]
        elif w_ltf_filter == "125m only":
            df_wconf = df_wconf[df_wconf["LTF"] == "125m"]
        df_wconf = df_wconf.reset_index(drop=True)

        wconf_cols = [
            "Gfinance ticket", "LTF", "CMP", "Alignment", "Offset vs W-Prox %",
            "LTF Base Date", "LTF Proximal", "LTF Distal", "LTF Legout / Move",
            "Weekly Base Date", "Weekly Proximal", "Weekly Distal", "Weekly Status",
            "Required fall %"
        ]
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
                lines = ["\t".join(wconf_cols)]
                for r_i, r in df_s.iterrows():
                    rn = r_i + 2
                    lines.append(
                        f"{r['Gfinance ticket']}\t{r['LTF']}\t=GOOGLEFINANCE(A{rn}, \"price\")\t"
                        f"{r['Alignment']}\t{r['Offset vs W-Prox %']}\t{r['LTF Base Date']}\t"
                        f"{r['LTF Proximal']}\t{r['LTF Distal']}\t{r['LTF Legout / Move']}\t"
                        f"{r['Weekly Base Date']}\t{r['Weekly Proximal']}\t{r['Weekly Distal']}\t"
                        f"{r['Weekly Status']}\t=(C{rn}-G{rn})/C{rn}"
                    )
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
        eod_square_off = st.selectbox(
            "MIS Square-Off Time (EOD strategies)",
            ["15:10", "15:15", "15:20", "15:30 (Market Close)"],
            index=1,
            help="Realistic broker MIS auto-square-off cutoff (Dhan squares off MIS around 15:15-15:20 IST; CAS stocks close at 15:14).")
        latest_eod_entry = st.selectbox(
            "Latest Allowed Entry (EOD strategies)",
            ["12:30", "14:00", "14:30", "14:45", "15:00", "No Cutoff"],
            index=3,
            help="Skips late intraday entries close to MIS square-off. Always capped at least 5 mins before Square-Off Time.")
        deduct_charges = st.checkbox(
            "Deduct Dhan Intraday Charges (Brokerage + STT + GST)", value=True,
            help="Deducts Dhan intraday equity brokerage (min ₹20 or 0.03%/leg), STT (0.025% sell), NSE txn, SEBI, stamp duty, and 18% GST.")
        slippage_pct = st.number_input(
            "Slippage % per leg (optional)", min_value=0.0, max_value=1.0, value=0.0, step=0.02,
            help="Applied to both entry and exit value when Deduct Charges is checked (e.g., 0.05 = 0.05% per side).")
    with bt_col3:
        zone_thr = st.number_input("Zone width threshold % (Zone-width RR)", min_value=0.1, value=2.0, step=0.25)
        entry_before_1230 = st.checkbox("125m: entries before 12:30 PM only", value=False,
                                        help="Only for the 125-Min timeframe. Skips zones whose first touch happens at or after 12:30 PM IST.")
        include_shorts = st.checkbox("Also backtest SHORTS (supply zones)", value=False,
                                     help="Adds supply zones: big-body leg-in, small base, then bearish / gap-down leg-out(s). "
                                          "Short entry = price rising back to the zone's proximal line (lower edge of the base body); "
                                          "SL = Distal (base high) + 1%; target = RR x risk below entry. Short P&L is added to the totals.")
        use_1m_drilldown = st.checkbox("1-Min precision fills (prevent intra-bar look-ahead bias)", value=True,
                                       help="After a 5-min bar touches Proximal, fetches 1-min candles for that trading day "
                                            "to sequence exact entry, SL, target, and gap-through fills (falls back to 5m if unavailable).")
        no_overlapping_trades = st.checkbox("Prevent overlapping trades on same stock", value=True,
                                            help="Skips new zone entries on a stock while another trade on that same stock is still open.")
        exclude_special_sessions = st.checkbox("Exclude weekend / Muhurat sessions", value=True,
                                               help="Excludes Saturday/Sunday Muhurat trading and late-starting special sessions from both base formation and entries.")

    d_col1, d_col2, d_col3 = st.columns([1.2, 1.2, 1.6])
    today_dt = get_ist_now().date()
    if date_mode == "Specific Date":
        with d_col1:
            specific_entry_date = st.date_input("Select Entry Date", value=today_dt - timedelta(days=5), max_value=today_dt)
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
            start_entry_date = st.date_input("Entry From Date", value=today_dt - timedelta(days=30), max_value=today_dt)
        with d_col2:
            end_entry_date = st.date_input("Entry To Date", value=today_dt, max_value=today_dt)
        if start_entry_date is None:
            start_entry_date = today_dt - timedelta(days=30)
        if end_entry_date is None:
            end_entry_date = today_dt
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
                        allow_pause=allow_pause_candle, zone_width_thr_pct=zone_thr,
                        entry_before_1230=entry_before_1230, include_shorts=include_shorts,
                        use_1m_drilldown=use_1m_drilldown, no_overlapping_trades=no_overlapping_trades,
                        eod_square_off_str=eod_square_off, latest_eod_entry_str=latest_eod_entry,
                        exclude_special_sessions=exclude_special_sessions,
                        deduct_charges=deduct_charges, slippage_pct=slippage_pct)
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
                    status.text(f"Backtest: {n}/{total} stocks • {len(bt_state['trades'])} trades • {bt_state['api']} API downloads • {time.time() - t0:.0f}s")

            run_pool(eligible, bt_work, bt_progress)
            msg = (f"Backtest complete in {time.time() - t0:.0f}s: {len(bt_state['trades'])} trades "
                   f"({bt_state['api']} downloaded, {len(eligible) - bt_state['api']} from cache).")
            if LIMITER.auth_errors:
                st.error(f"DhanHQ returned {LIMITER.auth_errors} authentication error(s) (HTTP 401/403). Your Access Token may be expired or invalid—please generate a fresh token and retry.")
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
        pnl_class = "win-text" if total_pnl >= 0 else "loss-text"

        s1, s2, s3, s4, s5, s6 = st.columns(6)
        s1.markdown(f'<div class="metric-box"><div class="metric-val">{total_trades}</div><div class="metric-lbl">Total Trades</div></div>', unsafe_allow_html=True)
        s2.markdown(f'<div class="metric-box"><div class="metric-val win-text">{successful_trades}</div><div class="metric-lbl">Successful</div></div>', unsafe_allow_html=True)
        s3.markdown(f'<div class="metric-box"><div class="metric-val loss-text">{unsuccessful_trades}</div><div class="metric-lbl">Unsuccessful</div></div>', unsafe_allow_html=True)
        s4.markdown(f'<div class="metric-box"><div class="metric-val">{open_trades}</div><div class="metric-lbl">Still Open</div></div>', unsafe_allow_html=True)
        s5.markdown(f'<div class="metric-box"><div class="metric-val">₹{total_charges:,.2f}</div><div class="metric-lbl">Est. Charges</div></div>', unsafe_allow_html=True)
        s6.markdown(f'<div class="metric-box"><div class="metric-val {pnl_class}">₹{total_pnl:,.2f}</div><div class="metric-lbl">Net Profit / Loss</div></div>', unsafe_allow_html=True)

        cap_parts = [f"Gross P&L: **₹{gross_pnl_total:,.2f}**"]
        if other_trades > 0:
            cap_parts.append(f"Skipped / Breakeven / Unverified: **{other_trades}** (not counted as Open)")
        st.caption(" • ".join(cap_parts))

        if "Side" in df_bt.columns and df_bt["Side"].nunique() > 1:
            rows = []
            for sd, g in df_bt.groupby("Side"):
                w = int(g["Status"].str.startswith("Successful").sum())
                lo = int(g["Status"].str.startswith("Unsuccessful").sum())
                op = int(g["Status"].str.startswith("Open").sum())
                sk = len(g) - w - lo - op
                rows.append({"Side": sd, "Trades": len(g), "Successful": w, "Unsuccessful": lo,
                             "Still Open": op, "Skipped/Other": sk,
                             "Win rate % (closed)": round(100.0 * w / (w + lo), 1) if (w + lo) else 0.0,
                             "Gross P&L (₹)": round(float(g["Gross P&L (₹)"].sum()), 2) if "Gross P&L (₹)" in g.columns else round(float(g["Net P&L (₹)"].sum()), 2),
                             "Charges (₹)": round(float(g["Charges (₹)"].sum()), 2) if "Charges (₹)" in g.columns else 0.0,
                             "Net P&L (₹)": round(float(g["Net P&L (₹)"].sum()), 2)})
            st.markdown("#### Long vs Short")
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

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

        st.download_button(
            "📥 Download Backtest Ledger CSV",
            data=df_bt.to_csv(index=False).encode('utf-8'),
            file_name=f"Dhan_DZ_Backtest_{bt_tf.split()[0]}_{selected_universe.split()[0]}_{datetime.now().strftime('%Y-%m-%d')}.csv",
            mime="text/csv", use_container_width=True)
    else:
        st.info("Configure your Stock Universe in the sidebar and your backtest settings above, then click **'🔬 Run Chronological Backtest'**.")
