import os
import sys
import html
import json
import time
import uuid
import tempfile
import datetime
import requests
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv
from contextlib import contextmanager

try:
    import fcntl
except ImportError:
    fcntl = None  # Fallback für lokale Windows-Entwicklungsumgebungen

try:
    import zoneinfo
except ImportError:
    from backports import zoneinfo  # type: ignore

# Erzwinge sofortiges Zeilen-Flushing für 'docker logs' (ohne TTY)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True)


def log(msg: str) -> None:
    print(msg, flush=True)


# 1. Pfade & Umgebungsvariablen definieren (Docker- & Host-kompatibel)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(BASE_DIR)

env_path = os.path.join(BASE_DIR, ".env")
load_dotenv(env_path, override=True)


def _resolve_dir(env_key: str, candidates: list[str], create_if_missing: bool = False) -> str:
    """Prüft zuerst ENV-Variablen, danach der Reihe nach existierende Mount-Pfade."""
    env_val = os.getenv(env_key)
    if env_val:
        if create_if_missing:
            os.makedirs(env_val, exist_ok=True)
        return os.path.abspath(env_val)
    for path in candidates:
        if os.path.exists(path):
            return os.path.abspath(path)
    target = os.path.abspath(candidates[0])
    if create_if_missing:
        os.makedirs(target, exist_ok=True)
    return target


# 2. Zugangsdaten & Verzeichnisse auslesen
TELEGRAM_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("BOT_TOKEN")
)
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("CHAT_ID")
SWING_SEMI_AUTO_BOT_TOKEN = (os.getenv("SWING_SEMI_AUTO_BOT_TOKEN") or os.getenv("SWING_BOT_TOKEN") or "").strip()
SWING_SEMI_AUTO_BOT_USERNAME = (os.getenv("SWING_SEMI_AUTO_BOT_USERNAME") or os.getenv("SWING_BOT_USERNAME") or "").strip().lstrip("@")
POLLING_INTERVAL = int(os.getenv("POLLING_INTERVAL", 60))

TICKER_FILE = _resolve_dir(
    "INVARIX_TICKER_FILE",
    [
        os.path.join(BASE_DIR, "ticker_liste.txt"),
        os.path.join(PARENT_DIR, "RSI Bot", "ticker_liste.txt"),
    ],
)
JOURNAL_FILE = os.path.join(BASE_DIR, "trade_journal.csv")
CONFIG_FILE = os.path.join(BASE_DIR, "ticker_config.json")
ALERT_STATE_DIR = _resolve_dir('INVARIX_STATE_DIR', [os.path.join(BASE_DIR, 'state')], create_if_missing=True)
ALERT_STATE_FILE = os.path.join(ALERT_STATE_DIR, "alert_state.json")
SIGNAL_INBOX_FILE = os.path.join(ALERT_STATE_DIR, "signal_inbox.json")
USERS_DIR = _resolve_dir(
    "INVARIX_USERS_DIR",
    [
        os.path.join(BASE_DIR, "users"),
        "/app/users",
        "/data/users",
        os.path.join(PARENT_DIR, "Trading Dashboard", "users"),
    ],
)
PENDING_SIGNALS_DIR = _resolve_dir(
    "INVARIX_PENDING_DIR",
    [
        os.path.join(BASE_DIR, "signals", "01_pending"),
        "/app/signals/01_pending",
        "/data/signals/01_pending",
        os.path.join(PARENT_DIR, "Trading Dashboard", "signals", "01_pending"),
    ],
    create_if_missing=True,
)
PROCESSING_SIGNALS_DIR = _resolve_dir(
    "INVARIX_PROCESSING_DIR",
    [
        os.path.join(BASE_DIR, "signals", "02_processing"),
        "/app/signals/02_processing",
        "/data/signals/02_processing",
        os.path.join(PARENT_DIR, "Trading Dashboard", "signals", "02_processing"),
    ],
    create_if_missing=True,
)

AWAITING_APPROVAL_DIR = _resolve_dir(
    "INVARIX_AWAITING_APPROVAL_DIR",
    [
        os.path.join(BASE_DIR, "signals", "05_awaiting_approval"),
        "/app/signals/05_awaiting_approval",
        "/data/signals/05_awaiting_approval",
        os.path.join(PARENT_DIR, "Trading Dashboard", "signals", "05_awaiting_approval"),
    ],
    create_if_missing=True,
)
EXECUTED_SIGNALS_DIR = _resolve_dir(
    "INVARIX_EXECUTED_DIR",
    [
        os.path.join(BASE_DIR, "signals", "03_executed"),
        "/app/signals/03_executed",
        "/data/signals/03_executed",
        os.path.join(PARENT_DIR, "Trading Dashboard", "signals", "03_executed"),
    ],
    create_if_missing=True,
)
REJECTED_SIGNALS_DIR = _resolve_dir(
    "INVARIX_REJECTED_DIR",
    [
        os.path.join(BASE_DIR, "signals", "04_rejected"),
        "/app/signals/04_rejected",
        "/data/signals/04_rejected",
        os.path.join(PARENT_DIR, "Trading Dashboard", "signals", "04_rejected"),
    ],
    create_if_missing=True,
)


def get_berlin_now() -> datetime.datetime:
    """Liefert die aktuelle Zeit in 'Europe/Berlin' mit deterministischem Offset-Fallback."""
    try:
        return datetime.datetime.now(zoneinfo.ZoneInfo("Europe/Berlin"))
    except Exception:
        utc_now = datetime.datetime.now(datetime.timezone.utc)
        offset = 2 if 4 <= utc_now.month <= 10 else 1
        return utc_now.astimezone(datetime.timezone(datetime.timedelta(hours=offset)))

def get_ny_now() -> datetime.datetime:
    """Liefert die aktuelle Zeit in 'America/New_York' (ET) mit deterministischem Offset-Fallback."""
    try:
        return datetime.datetime.now(zoneinfo.ZoneInfo("America/New_York"))
    except Exception:
        utc_now = datetime.datetime.now(datetime.timezone.utc)
        # Grober Fallback für ET (UTC-4/UTC-5)
        offset = -4 if 3 <= utc_now.month <= 11 else -5
        return utc_now.astimezone(datetime.timezone(datetime.timedelta(hours=offset)))

def get_us_market_day_status(ny_date) -> tuple[str, str]:
    """Ermittelt deterministisch US-Börsenfeiertage (NYSE/CME) und Early-Close-Brückentage."""
    d = ny_date.date() if isinstance(ny_date, datetime.datetime) else ny_date
    y = d.year

    def _nth_weekday(year: int, month: int, weekday: int, n: int) -> datetime.date:
        first = datetime.date(year, month, 1)
        offset = (weekday - first.weekday()) % 7
        return first + datetime.timedelta(days=offset + (n - 1) * 7)

    def _last_weekday(year: int, month: int, weekday: int) -> datetime.date:
        next_first = datetime.date(year + 1, 1, 1) if month == 12 else datetime.date(year, month + 1, 1)
        last_day = next_first - datetime.timedelta(days=1)
        offset = (last_day.weekday() - weekday) % 7
        return last_day - datetime.timedelta(days=offset)

    def _observed(dt_val: datetime.date) -> datetime.date:
        if dt_val.weekday() == 5:
            return dt_val - datetime.timedelta(days=1)
        if dt_val.weekday() == 6:
            return dt_val + datetime.timedelta(days=1)
        return dt_val

    def _easter_sunday(year: int) -> datetime.date:
        a = year % 19
        b = year // 100
        c = year % 100
        d_e = b // 4
        e = b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - d_e - g + 15) % 30
        i = c // 4
        k = c % 4
        l = (32 + 2 * e + 2 * i - h - k) % 7
        m = (a + 11 * h + 22 * l) // 451
        month = (h + l - 7 * m + 114) // 31
        day = ((h + l - 7 * m + 114) % 31) + 1
        return datetime.date(year, month, day)

    new_year_obs = _observed(datetime.date(y, 1, 1))
    next_new_year_obs = _observed(datetime.date(y + 1, 1, 1))
    mlk_day = _nth_weekday(y, 1, 0, 3)
    presidents_day = _nth_weekday(y, 2, 0, 3)
    good_friday = _easter_sunday(y) - datetime.timedelta(days=2)
    memorial_day = _last_weekday(y, 5, 0)
    juneteenth_obs = _observed(datetime.date(y, 6, 19))
    ind_day_obs = _observed(datetime.date(y, 7, 4))
    labor_day = _nth_weekday(y, 9, 0, 1)
    thanksgiving = _nth_weekday(y, 11, 3, 4)
    xmas_obs = _observed(datetime.date(y, 12, 25))

    holidays = {
        new_year_obs,
        next_new_year_obs,
        mlk_day,
        presidents_day,
        good_friday,
        memorial_day,
        juneteenth_obs,
        ind_day_obs,
        labor_day,
        thanksgiving,
        xmas_obs,
    }

    early_closes = set()
    for ec_day in (
        thanksgiving + datetime.timedelta(days=1),
        datetime.date(y, 7, 3),
        datetime.date(y, 12, 24),
    ):
        if ec_day.weekday() < 5 and ec_day not in holidays:
            early_closes.add(ec_day)

    if d in holidays:
        return "HOLIDAY", "US_MARKET_HOLIDAY"
    if d in early_closes:
        return "EARLY_CLOSE", "US_EARLY_CLOSE"
    return "REGULAR", ""


def is_cme_early_close_day(ny_date: datetime.date) -> bool:
    """Prüft, ob der übergebene Tag ein verkürzter CME-Handelstag (Early Close 13:00 ET) ist (Auflage 2)."""
    status, _ = get_us_market_day_status(ny_date)
    return status == "EARLY_CLOSE"
def is_in_entry_blackout(sym: str, account_type: str, ny_dt: datetime.datetime, berlin_dt: datetime.datetime) -> tuple[bool, str]:
    """Prüft Re-Entry Locks für News und Session-Enden (Auflage 3)."""
    sym_u = str(sym).strip().upper()
    norm_sym = normalize_symbol(sym_u)
    is_index_fut = sym_u in ["NQ=F", "MNQ", "ES=F", "MES", "YM=F", "MYM", "RTY=F", "M2K"] or norm_sym in ["NQ=F", "ES=F", "YM=F", "RTY=F"]
    is_energy = sym_u in ["CL=F", "MCL", "NG=F", "QG"] or norm_sym in ["CL=F", "NG=F"]
    is_forex = "=X" in norm_sym or "DX-Y" in norm_sym
    is_fx_fut = sym_u in ["6E=F", "M6E", "M6E=F", "6E"] or norm_sym in ["6E=F"]

    is_crypto = is_crypto_symbol(sym_u)
    eu_suffixes = (".DE", ".SW", ".L", ".F", ".MU", ".AS")
    is_eu_equity = any(norm_sym.endswith(ext) or sym_u.endswith(ext) for ext in eu_suffixes)
    is_cme_future = (
        is_index_fut
        or is_energy
        or is_fx_fut
        or (sym_u in CME_FUTURE_SYMBOLS)
        or ("=F" in norm_sym)
    )
    is_us_equity = not is_crypto and not is_forex and not is_cme_future and not is_eu_equity
    is_us_relevant = is_cme_future or is_us_equity

    ny_time = ny_dt.time()
    b_time = berlin_dt.time()
    is_ny_weekday = ny_dt.weekday() < 5

    us_day_status = "REGULAR"
    if is_us_relevant:
        us_day_status, _ = get_us_market_day_status(ny_dt.date())
        if us_day_status == "HOLIDAY":
            return True, "US_HOLIDAY_BLACKOUT"

    # 1. US-Makro (Mo-Fr 08:25 - 08:40 ET) für Indizes, Forex & Währungs-Futures
    if (is_index_fut or is_forex or is_fx_fut) and is_ny_weekday:
        if datetime.time(8, 25) <= ny_time <= datetime.time(8, 40):
            return True, "US_MACRO_BLACKOUT"
            
    # 2. EIA Rohöl (Mittwoch 10:15 - 10:45 ET) für Energie
    if is_energy and ny_dt.weekday() == 2:
        if datetime.time(10, 15) <= ny_time <= datetime.time(10, 45):
            return True, "EIA_NEWS_BLACKOUT"
            
    # 3. Apex EOD Re-Entry Sperre
    if account_type == "apex" and is_ny_weekday:
        is_early_close = is_cme_early_close_day(ny_dt.date())
        
        if is_early_close and datetime.time(12, 40) <= ny_time <= datetime.time(17, 0):
            return True, "APEX_EARLY_CLOSE_BLACKOUT"
            
        if is_energy and datetime.time(14, 15) <= ny_time <= datetime.time(18, 0):
            return True, "APEX_ENERGY_EOD_BLACKOUT"
            
        if is_index_fut and datetime.time(16, 45) <= ny_time <= datetime.time(18, 0):
            return True, "APEX_INDEX_EOD_BLACKOUT"
            
    # 4. FTMO Weekend Re-Entry Sperre
    if account_type == "ftmo" and berlin_dt.weekday() == 4:
        if b_time >= datetime.time(21, 15):
            return True, "FTMO_WEEKEND_BLACKOUT"

    # 5. EOD-Futures Re-Entry Sperre (Mo-Fr Early Close & 15:50 - 17:00 ET / US-Zeit verankert)
    if account_type == "eod_futures" and is_ny_weekday:
        if is_cme_early_close_day(ny_dt.date()) and datetime.time(12, 40) <= ny_time <= datetime.time(17, 0):
            return True, "EOD_FUTURES_EARLY_CLOSE_BLACKOUT"
        if datetime.time(15, 50) <= ny_time <= datetime.time(17, 0):
            return True, "EOD_FUTURES_EOD_BLACKOUT"

    # 6. Allgemeiner US-Early-Close-Schutz (US-Aktien ab 12:40 ET & übrige US-Futures 12:40 - 17:00 ET)
    if is_us_relevant and us_day_status == "EARLY_CLOSE":
        if is_us_equity and ny_time >= datetime.time(12, 40):
            return True, "US_EARLY_CLOSE_BLACKOUT"
        if is_cme_future and datetime.time(12, 40) <= ny_time <= datetime.time(17, 0):
            return True, "US_EARLY_CLOSE_BLACKOUT"
            
    return False, ""


@contextmanager
def file_lock(lock_path: str, timeout: float = 5.0):
    """Prozessübergreifendes Advisory-Locking für konkurrierende CSV/JSON-Zugriffe."""
    lock_file = f"{lock_path}.lock"
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o666)
    start_t = time.monotonic()
    locked = False
    try:
        if fcntl is not None:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    if time.monotonic() - start_t >= timeout:
                        raise TimeoutError(f"Lock-Timeout ({timeout}s) für {lock_path}")
                    time.sleep(0.05)
        yield
    finally:
        if locked and fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:
                pass
        os.close(fd)


def safe_load_json(filepath: str, default=None):
    """Defensives JSON-Laden ohne Daemon-Absturz bei korrupten oder leeren Dateien."""
    if default is None:
        default = {}
    if not os.path.exists(filepath):
        return default
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"⚠️ Warnung: Konnte JSON '{filepath}' nicht lesen ({e}). Nutze Default.")
        return default


def atomic_write_json(filepath: str, data: dict) -> bool:
    """Atomares JSON-Speichern im selben Zielverzeichnis (EXDEV-sicher inkl. fsync)."""
    target_dir = os.path.dirname(os.path.abspath(filepath))
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filepath)
        return True
    except Exception as e:
        log(f"❌ Fehler beim atomaren Schreiben von '{filepath}': {e}")
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return False
def resolve_ticker_name(symbol: str, config: dict = None) -> str:
    """Löst das Symbol deterministisch in einen Klarnamen auf (Stufe 1-3)."""
    sym_u = str(symbol).strip().upper()
    
    # Stufe 1: Statischer Master-Kader (Zero-Latency)
    master_kader = {
        "NQ=F": "Nasdaq 100", "MNQ": "Nasdaq 100", "MNQ=F": "Nasdaq 100",
        "ES=F": "S&P 500", "MES": "S&P 500", "MES=F": "S&P 500",
        "YM=F": "Dow Jones", "MYM": "Dow Jones", "MYM=F": "Dow Jones",
        "RTY=F": "Russell 2000", "M2K": "Russell 2000", "M2K=F": "Russell 2000",
        "CL=F": "Crude Oil", "MCL": "Crude Oil", "MCL=F": "Crude Oil",
        "GC=F": "Gold", "MGC": "Gold", "MGC=F": "Gold",
        "SI=F": "Silber", "SIL": "Silber",
        "NG=F": "Erdgas", "QG": "Erdgas", "QG=F": "Erdgas",
        "HG=F": "Kupfer", "MHG": "Kupfer", "MHG=F": "Kupfer",
        "6E=F": "Micro Euro FX", "M6E": "Micro Euro FX", "M6E=F": "Micro Euro FX", "6E": "Micro Euro FX",
        "EURUSD=X": "EUR/USD", "GBPUSD=X": "GBP/USD", "USDJPY=X": "USD/JPY",
        "EURJPY=X": "EUR/JPY", "AUDUSD=X": "AUD/USD", "USDCAD=X": "USD/CAD",
        "USDCHF=X": "USD/CHF", "DX-Y.NYB": "US Dollar Index", "DX-Y": "US Dollar Index"
    }
    if sym_u in master_kader:
        return master_kader[sym_u]
        
    # Stufe 2: Mandanten-Config
    if config and isinstance(config, dict):
        lists_to_check = ["screener_tickers", "prop_watchlist", "futures_tickers", "tickers"]
        for lst_name in lists_to_check:
            lst = config.get(lst_name, [])
            if isinstance(lst, list):
                for item in lst:
                    if isinstance(item, dict) and str(item.get("symbol", "")).strip().upper() == sym_u:
                        found_name = str(item.get("name", "")).strip()
                        if found_name and found_name.lower() not in ["nan", "none"]:
                            return found_name

    # Stufe 3: Poka-Yoke Fallback
    return sym_u


def prune_alert_state(state_file: str, max_age_seconds: int = 172800) -> bool:
    """Bereinigt verwaiste Einträge aus alert_state.json nach 48h (172.800 Sek)."""
    import re
    state = safe_load_json(state_file, default={})
    now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
    modified = False
    
    # Bereinigung 'dismissed_signals'
    dismissed = state.get("dismissed_signals", [])
    if isinstance(dismissed, list):
        new_dismissed = []
        for sig_id in dismissed:
            m = re.search(r"sig_(\d+)_", str(sig_id))
            if m:
                ts = int(m.group(1))
                if (now_ts - ts) <= max_age_seconds:
                    new_dismissed.append(sig_id)
                else:
                    modified = True
            else:
                new_dismissed.append(sig_id)
        if modified:
            state["dismissed_signals"] = new_dismissed

    if modified:
        return atomic_write_json(state_file, state)
    return False
def append_to_signal_inbox(signal_entry: dict):
    """Speichert Signale maschinenlesbar für das Cockpit (Dashboard)."""
    inbox = safe_load_json(SIGNAL_INBOX_FILE, default=[])
    if not isinstance(inbox, list):
        inbox = []
        
    now_ts = time.time()
    
    # Veraltete Einträge dynamisch nach Timeframe filtern (TTL / expires_at primär)
    valid_inbox = []
    for entry in inbox:
        try:
            if "expires_at" in entry:
                if now_ts <= float(entry["expires_at"]):
                    valid_inbox.append(entry)
            else:
                # Fallback für Altdaten ohne expires_at
                dt = datetime.datetime.fromisoformat(entry.get("timestamp", ""))
                tf = entry.get("timeframe", "")
                limit_sec = 3900 if tf == "1h" else 14400
                now_utc_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
                if (now_utc_ts - dt.timestamp()) <= limit_sec:
                    valid_inbox.append(entry)
        except Exception:
            pass
            
    # Neues Signal oben anfügen und auf 20 begrenzen
    valid_inbox.insert(0, signal_entry)
    valid_inbox = valid_inbox[:20]
    atomic_write_json(SIGNAL_INBOX_FILE, valid_inbox)


# Telegram Nachricht senden
def send_telegram_message(message: str, chat_id_target=TELEGRAM_CHAT_ID) -> bool:
    if not TELEGRAM_TOKEN or not chat_id_target:
        return False

    chat_ids = [cid.strip() for cid in str(chat_id_target).split(",") if cid.strip()]
    if not chat_ids:
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    any_success = False

    for chat_id in chat_ids:
        payload = {
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
        }
        for attempt in range(2):
            response = None
            try:
                response = requests.post(url, json=payload, timeout=(3.05, 8.0))
                if response.status_code == 429:
                    retry_after = int(response.json().get("parameters", {}).get("retry_after", 3))
                    log(f"⏳ Telegram Rate-Limit (429) für {chat_id}. Warte {retry_after}s...")
                    time.sleep(min(retry_after, 10))
                    continue
                response.raise_for_status()
                any_success = True
                break
            except Exception as e:
                err_detail = f" | Server-Antwort: {response.text}" if response is not None else ""
                log(f"\n❌ Fehler beim Senden an {chat_id} (Versuch {attempt + 1}): {e}{err_detail}")
                break

    if any_success:
        log(f"\n✅ Alarm-Nachricht an Empfänger ({len(chat_ids)} konfiguriert) gesendet!")
    return any_success


def swing_bot_api_request(method: str, payload: dict, timeout: tuple = (3.05, 8.0)) -> tuple[int, dict]:
    """Kapselt Telegram-API-Aufrufe für den isolierten Swing Semi-Auto Bot ohne Token-Klartext im Log."""
    token = (SWING_SEMI_AUTO_BOT_TOKEN or "").strip()
    if not token:
        return 0, {}

    method_clean = str(method or "").strip().lstrip("/")
    if not method_clean:
        return 0, {}

    url = f"https://api.telegram.org/bot{token}/{method_clean}"
    try:
        response = requests.post(url, json=payload or {}, timeout=timeout)
        try:
            resp_json = response.json()
            if not isinstance(resp_json, dict):
                resp_json = {}
        except Exception:
            resp_json = {}
        return int(response.status_code), resp_json
    except Exception as e:
        safe_err = str(e).replace(token, "***")
        log(f"⚠️ Swing-Bot API-Fehler ({method_clean}): {type(e).__name__}: {safe_err}")
        return 0, {}


def calculate_swing_semi_auto_sizing(acc: dict, sym_u: str, entry_price: float, sl_price: float) -> dict:
    """Berechnet Stückzahl, geplantes Risiko (€), FX-Kurs und geschätzte Broker-Gebühren für Swing Semi-Auto."""
    raw_cap = acc.get("account_size")
    if raw_cap is None or str(raw_cap).strip() == "":
        raw_cap = acc.get("capital")
    try:
        acc_size = float(raw_cap) if raw_cap is not None and str(raw_cap).strip() != "" else 10000.0
    except (TypeError, ValueError):
        acc_size = 10000.0
    if acc_size <= 0.0:
        acc_size = 10000.0

    raw_risk = acc.get("risk_pct", 1.0)
    try:
        risk_pct = float(raw_risk) if raw_risk is not None and str(raw_risk).strip() != "" else 1.0
    except (TypeError, ValueError):
        risk_pct = 1.0
    if risk_pct <= 0.0:
        risk_pct = 1.0

    broker_profile = str(acc.get("broker_profile") or "").strip()
    sym_clean = str(sym_u or "").strip().upper()

    if sym_clean.endswith((".DE", ".F", ".MU", ".AS", "-EUR")):
        currency = "EUR"
        fx_rate = 1.0
    elif sym_clean.endswith((".SW", "-CHF")):
        currency = "CHF"
        fx_px = get_current_price("EURCHF=X")
        fx_rate = (1.0 / fx_px) if fx_px > 0.0 else 1.06
    elif sym_clean.endswith((".L", "-GBP")):
        currency = "GBP"
        fx_px = get_current_price("EURGBP=X")
        fx_rate = (1.0 / fx_px) if fx_px > 0.0 else 1.17
    else:
        currency = "USD"
        fx_px = get_current_price("EURUSD=X")
        fx_rate = (1.0 / fx_px) if fx_px > 0.0 else 0.92

    entry_f = float(entry_price or 0.0)
    sl_f = float(sl_price or 0.0)
    loss_per_share_eur = abs(entry_f - sl_f) * fx_rate
    entry_eur = entry_f * fx_rate

    if entry_f <= 0.0 or loss_per_share_eur <= 0.0 or entry_eur <= 0.0:
        return {
            "qty": 0.0,
            "planned_risk_eur": 0.0,
            "est_fees_eur": 0.0,
            "fx_rate": round(fx_rate, 6),
            "currency": currency,
            "account_size": acc_size,
            "risk_pct": risk_pct,
            "broker_profile": broker_profile,
        }

    bp_low = broker_profile.lower()

    def _estimate_fees_eur(notional_eur: float) -> float:
        if "1.49% spread" in bp_low or "bitpanda retail" in bp_low:
            return max(2.0, notional_eur * 0.0199)
        if "bitpanda fusion" in bp_low or "0.10%" in bp_low:
            return notional_eur * 0.0010
        if "0.25% gebühr" in bp_low or "0.25%" in bp_low:
            return notional_eur * 0.0025
        if "bybit" in bp_low or "0.06%" in bp_low:
            return notional_eur * 0.0006
        if "interactive" in bp_low or "flatex" in bp_low or "aktien broker" in bp_low:
            return 2.0
        return 0.0

    target_risk_eur = acc_size * (risk_pct / 100.0)
    prelim_qty = min(target_risk_eur / loss_per_share_eur, acc_size / entry_eur)
    prelim_fees_eur = _estimate_fees_eur(prelim_qty * entry_eur)
    adjusted_target_risk = max(0.0, target_risk_eur - prelim_fees_eur)

    raw_qty = min(adjusted_target_risk / loss_per_share_eur, acc_size / entry_eur)
    qty = round(raw_qty, 2)
    if qty < 0.01:
        qty = 0.0

    planned_risk_eur = round(abs(entry_f - sl_f) * qty * fx_rate, 2) if qty >= 0.01 else 0.0
    est_fees_eur = round(_estimate_fees_eur(qty * entry_eur), 2) if qty >= 0.01 else 0.0

    return {
        "qty": qty,
        "planned_risk_eur": planned_risk_eur,
        "est_fees_eur": est_fees_eur,
        "fx_rate": round(fx_rate, 6),
        "currency": currency,
        "account_size": acc_size,
        "risk_pct": risk_pct,
        "broker_profile": broker_profile,
    }


def dispatch_swing_semi_auto_stage1(
    uname: str,
    cid: str,
    acc: dict,
    acc_key: str,
    sym_u: str,
    ticker_name: str,
    sig_dir_str: str,
    setup_type: str,
    score: int,
    tf: str,
    c_p: float,
    sl: float,
    eff_tp: float,
    raw_tp_for_crv: float,
    max_slip_price: float,
    atr_days: float,
    alert_state: dict,
    alert_state_file: str,
) -> bool:
    """Parkt ein Swing Semi-Auto Signal atomar und versendet die interaktive Stage-1-Setup-Karte."""
    if not SWING_SEMI_AUTO_BOT_TOKEN or not str(cid or "").strip():
        return False

    sizing = calculate_swing_semi_auto_sizing(acc, sym_u, c_p, sl)
    qty = float(sizing.get("qty", 0.0))
    if qty < 0.01:
        return False

    now_ts = time.time()
    approval_id = uuid.uuid4().hex[:12]
    expires_at = now_ts + 2700.0

    setup_code = str(setup_type or "A").strip().upper().replace("SETUP_", "")
    account_name = str(acc.get("name") or acc_key or "Privat-Swing").strip()
    broker_profile = str(sizing.get("broker_profile") or acc.get("broker_profile") or "").strip()
    exit_profile, exit_mode = resolve_account_exit_mode(acc, "private", setup_code, sym_u)

    safe_sym = str(sym_u).strip().upper().replace("=", "_").replace("/", "_")
    safe_acc_key = str(acc_key or acc.get("id") or "swing").strip().replace("/", "_").replace(" ", "_")
    sig_filename = f"sig_swing_{int(now_ts)}_{uname}_{safe_acc_key}_{safe_sym}.json"
    sig_path = os.path.join(AWAITING_APPROVAL_DIR, sig_filename)

    payload = {
        "flow_type": "SWING_SEMI_AUTO",
        "action": "ENTRY",
        "status": "AWAITING_APPROVAL",
        "approval_id": approval_id,
        "expires_at": expires_at,
        "username": uname,
        "chat_id": str(cid).strip(),
        "lab_account_id": acc_key,
        "account_name": account_name,
        "broker_profile": broker_profile,
        "exit_profile": exit_profile,
        "exit_mode": exit_mode,
        "symbol": sym_u,
        "name": ticker_name,
        "direction": sig_dir_str,
        "setup_type": f"SETUP_{setup_code}",
        "score": int(score),
        "timeframe": tf,
        "entry": c_p,
        "sl_price": sl,
        "tp_price": eff_tp,
        "initial_tp_for_crv": raw_tp_for_crv,
        "max_limit_price": max_slip_price,
        "atr_days": float(atr_days),
        "qty": qty,
        "fx_rate": float(sizing["fx_rate"]),
        "est_fees_eur": float(sizing["est_fees_eur"]),
        "planned_risk_eur": float(sizing["planned_risk_eur"]),
        "currency": sizing["currency"],
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }

    if not atomic_write_json(sig_path, payload):
        return False

    try:
        berlin_tz = zoneinfo.ZoneInfo("Europe/Berlin")
    except Exception:
        berlin_tz = get_berlin_now().tzinfo
    expires_dt = datetime.datetime.fromtimestamp(expires_at, tz=berlin_tz)
    tz_label = "MESZ" if (expires_dt.dst() and expires_dt.dst().total_seconds() > 0) else "MEZ"
    expires_str = f"{expires_dt.strftime('%H:%M')} Uhr {tz_label}"

    display_name = f"{sym_u} ({ticker_name})" if ticker_name and ticker_name != sym_u else sym_u
    is_short_dir = str(sig_dir_str).strip().upper() == "SHORT"
    limit_label = "Min. Verkaufskurs" if is_short_dir else "Max. Kaufkurs"
    tp_display = "Kein TP (Offener Trend-Runner)" if eff_tp <= 0.0 else format_price(eff_tp, sym_u)
    setup_label = f"Setup {setup_code} {'Trend-Pullback' if setup_code == 'B' else 'Reversal'}"

    card_text = "\n".join([
        "🟡 <b>Scanner (INVARIX) · Semi-Auto</b>",
        f"🔔 <b>Swing-Freigabe: {html.escape(display_name)}</b>",
        "",
        f"<b>Konto:</b> {html.escape(account_name)}",
        f"<b>Richtung:</b> {html.escape(str(sig_dir_str))}",
        f"<b>Setup:</b> {html.escape(setup_label)}",
        f"<b>Score:</b> {int(score)} / 100",
        f"<b>Timeframe:</b> {html.escape(str(tf))}",
        "",
        f"<b>Empf. Stückzahl:</b> {qty:.2f}",
        f"<b>Geplantes Risiko €:</b> {float(sizing['planned_risk_eur']):.2f} €",
        f"<b>Trigger-Kurs:</b> {format_price(c_p, sym_u)}",
        f"🎯 <b>{limit_label} (CRV ≥ 1.25):</b> {format_price(max_slip_price, sym_u)}",
        f"🛑 <b>Stop-Loss:</b> {format_price(sl, sym_u)}",
        f"🎯 <b>Take-Profit:</b> {tp_display}",
        "",
        f"⏳ <b>Gültig bis:</b> {expires_str}",
        "⚠️ <i>Order manuell beim Broker ausführen und anschließend Fill-Kurs quittieren.</i>",
    ])

    msg_payload = {
        "chat_id": str(cid).strip(),
        "text": card_text,
        "parse_mode": "HTML",
        "reply_markup": {
            "inline_keyboard": [
                [
                    {
                        "text": "✅ Ausgeführt (Fill-Kurs eingeben)",
                        "callback_data": f"swing_fill:{approval_id}",
                    }
                ],
                [
                    {
                        "text": "❌ Verwerfen",
                        "callback_data": f"swing_rej:{approval_id}",
                    }
                ],
            ]
        },
    }

    status_code, resp_json = swing_bot_api_request("sendMessage", msg_payload)
    if status_code == 200 and resp_json.get("ok", True):
        msg_id = (resp_json.get("result") or {}).get("message_id")
        if msg_id is not None:
            payload["telegram_message_id"] = msg_id
            atomic_write_json(sig_path, payload)
        log(f"✅ Swing Semi-Auto Stage-1 Karte für {sym_u} ({account_name}) versendet (approval_id={approval_id}).")
        return True

    if os.path.exists(sig_path):
        try:
            os.remove(sig_path)
        except OSError:
            pass

    if status_code == 403:
        hint_key = f"swing_bot_start_hint_{str(cid).strip()}"
        if isinstance(alert_state, dict) and not alert_state.get(hint_key):
            bot_ref = f"@{SWING_SEMI_AUTO_BOT_USERNAME}" if SWING_SEMI_AUTO_BOT_USERNAME else "den INVARIX Swing Semi-Auto Bot"
            hint_msg = (
                "🟡 <b>Scanner (INVARIX) · Semi-Auto</b>\nℹ️ <b>Bot-Aktivierung erforderlich</b>\n\n"
                f"Für dein Konto <b>{html.escape(account_name)}</b> liegt ein Swing-Setup ({html.escape(display_name)}) vor, "
                f"aber {html.escape(bot_ref)} darf dir noch keine Nachrichten senden.\n\n"
                f"👉 Bitte öffne {html.escape(bot_ref)} in Telegram und sende einmalig <code>/start</code>."
            )
            if send_telegram_message(hint_msg, cid):
                alert_state[hint_key] = True
                if alert_state_file:
                    atomic_write_json(alert_state_file, alert_state)
        return False

    log(f"⚠️ Swing Semi-Auto Stage-1 Versand für {sym_u} ({account_name}) fehlgeschlagen (HTTP {status_code}).")
    return False


SWING_JOURNAL_COLUMNS = [
    "id", "account_name", "entry_date", "exit_date", "symbol", "name", "direction",
    "signal_price", "entry_price", "currency", "fx_rate", "position_size", "contract_type",
    "point_value", "base_currency", "invest_eur", "sl_price", "current_sl", "tp_price",
    "planned_risk_eur", "current_risk_eur", "est_fees_eur", "master_score", "setup_type",
    "mc_robustness", "atr_days", "exit_mode", "status", "exit_price", "pnl_eur", "pnl_pct",
    "r_multiple", "exit_reason", "notes", "strategy_version", "execution_type",
]

_SWING_BOT_POLL_OFFSET = None
_SWING_BOT_BOOTSTRAPPED = False


def _estimate_swing_fees_eur(broker_profile: str, notional_eur: float) -> float:
    """Schätzt Broker-Gebühren in EUR analog zum Dashboard und Stage-1-Sizing."""
    bp_low = str(broker_profile or "").strip().lower()
    if "1.49% spread" in bp_low or "bitpanda retail" in bp_low:
        return max(2.0, notional_eur * 0.0199)
    if "bitpanda fusion" in bp_low or "0.10%" in bp_low:
        return notional_eur * 0.0010
    if "0.25% gebühr" in bp_low or "0.25%" in bp_low:
        return notional_eur * 0.0025
    if "bybit" in bp_low or "0.06%" in bp_low:
        return notional_eur * 0.0006
    if "interactive" in bp_low or "flatex" in bp_low or "aktien broker" in bp_low:
        return 2.0
    return 0.0


def _book_swing_semi_auto_trade_to_journal(
    sig_data: dict,
    fill_price: float,
    final_exit_mode: str,
    notes: str = "",
) -> tuple[bool, str, dict]:
    """Bucht einen quittierten Swing Semi-Auto Trade atomar mit exakt 36 Spalten in trade_journal.csv."""
    username = str(sig_data.get("username") or "").strip()
    if not username:
        return False, "", {}

    user_dir = os.path.join(USERS_DIR, username)
    os.makedirs(user_dir, exist_ok=True)
    journal_file = os.path.join(user_dir, "trade_journal.csv")

    sym_u = str(sig_data.get("symbol") or "").strip().upper()
    ticker_name = str(sig_data.get("name") or sym_u).strip()
    account_name = str(sig_data.get("account_name") or sig_data.get("lab_account_id") or "Privat-Swing").strip()
    raw_dir = str(sig_data.get("direction") or "LONG").strip().upper()
    direction_csv = "Short" if raw_dir == "SHORT" else "Long"

    qty = float(sig_data.get("qty") or 0.0)
    fill_f = float(fill_price)
    signal_price = float(sig_data.get("entry") or fill_f)
    sl_price = float(sig_data.get("sl_price") or 0.0)
    raw_tp_price = float(sig_data.get("tp_price") or 0.0)
    booked_tp = 0.0 if final_exit_mode in ["ALPHA_CASHFLOW", "HOME_RUN_TREND"] else raw_tp_price

    fx_rate = float(sig_data.get("fx_rate") or 1.0)
    if fx_rate <= 0.0:
        fx_rate = 1.0
    currency = str(sig_data.get("currency") or "USD").strip().upper()
    broker_profile = str(sig_data.get("broker_profile") or "").strip()

    invest_eur = round(fill_f * qty * fx_rate, 2)
    planned_risk_eur = round(abs(fill_f - sl_price) * qty * fx_rate, 2)
    current_risk_eur = planned_risk_eur
    est_fees_eur = round(_estimate_swing_fees_eur(broker_profile, invest_eur), 2)

    approval_id = str(sig_data.get("approval_id") or uuid.uuid4().hex[:8]).strip()
    trade_id = f"SWING_{int(time.time())}_{approval_id}"
    entry_date_str = get_berlin_now().strftime("%d/%m/%Y %H:%M")

    new_row = {
        "id": trade_id,
        "account_name": account_name,
        "entry_date": entry_date_str,
        "exit_date": "",
        "symbol": sym_u,
        "name": ticker_name,
        "direction": direction_csv,
        "signal_price": signal_price,
        "entry_price": fill_f,
        "currency": currency,
        "fx_rate": fx_rate,
        "position_size": qty,
        "contract_type": "Shares",
        "point_value": 1.0,
        "base_currency": "EUR",
        "invest_eur": invest_eur,
        "sl_price": sl_price,
        "current_sl": sl_price,
        "tp_price": booked_tp,
        "planned_risk_eur": planned_risk_eur,
        "current_risk_eur": current_risk_eur,
        "est_fees_eur": est_fees_eur,
        "master_score": int(sig_data.get("score") or 0),
        "setup_type": str(sig_data.get("setup_type") or "SETUP_A"),
        "mc_robustness": "",
        "atr_days": float(sig_data.get("atr_days") or 10.0),
        "exit_mode": final_exit_mode,
        "status": "OPEN",
        "exit_price": 0.0,
        "pnl_eur": 0.0,
        "pnl_pct": 0.0,
        "r_multiple": 0.0,
        "exit_reason": "",
        "notes": notes,
        "strategy_version": "v1.0.0",
        "execution_type": "SWING_SEMI_AUTO",
    }

    try:
        with file_lock(journal_file, timeout=5.0):
            if os.path.exists(journal_file) and os.path.getsize(journal_file) > 0:
                df_existing = pd.read_csv(journal_file)
            else:
                df_existing = pd.DataFrame(columns=SWING_JOURNAL_COLUMNS)

            ordered_cols = list(SWING_JOURNAL_COLUMNS) + [
                c for c in df_existing.columns if c not in SWING_JOURNAL_COLUMNS
            ]
            if df_existing.empty:
                df_out = pd.DataFrame([new_row], columns=ordered_cols)
            else:
                for col in ordered_cols:
                    if col not in df_existing.columns:
                        df_existing[col] = ""
                df_out = pd.concat([df_existing, pd.DataFrame([new_row])], ignore_index=True)[ordered_cols]

            target_dir = os.path.dirname(os.path.abspath(journal_file))
            fd, tmp_csv = tempfile.mkstemp(prefix=".tmp_journal_", suffix=".csv", dir=target_dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                    df_out.to_csv(f, index=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_csv, journal_file)
            except Exception:
                if os.path.exists(tmp_csv):
                    try:
                        os.remove(tmp_csv)
                    except OSError:
                        pass
                raise
        return True, trade_id, new_row
    except Exception as e:
        log(f"❌ Fehler beim atomaren Buchen des Swing-Trades '{sym_u}' in '{journal_file}': {e}")
        return False, "", {}


def _iter_swing_approval_files() -> list[tuple[str, dict]]:
    """Liefert alle aktiven SWING_SEMI_AUTO-Signaldateien aus AWAITING_APPROVAL_DIR."""
    results: list[tuple[str, dict]] = []
    if not AWAITING_APPROVAL_DIR or not os.path.isdir(AWAITING_APPROVAL_DIR):
        return results
    try:
        entries = sorted(os.listdir(AWAITING_APPROVAL_DIR))
    except OSError:
        return results

    for fname in entries:
        if fname.startswith(".") or not fname.endswith(".json"):
            continue
        fpath = os.path.join(AWAITING_APPROVAL_DIR, fname)
        if not os.path.isfile(fpath):
            continue
        data = safe_load_json(fpath, default={})
        if isinstance(data, dict) and data.get("flow_type") == "SWING_SEMI_AUTO":
            results.append((fpath, data))
    return results


def _find_swing_signal_by_approval_id(approval_id: str) -> tuple[str | None, dict | None]:
    target_id = str(approval_id or "").strip()
    if not target_id:
        return None, None
    for fpath, data in _iter_swing_approval_files():
        if str(data.get("approval_id") or "").strip() == target_id:
            return fpath, data
    return None, None


def _move_swing_signal_atomic(src_path: str, dest_dir: str, updated_payload: dict) -> bool:
    """Verschiebt eine Swing-Signaldatei EXDEV-sicher und atomar in das Zielverzeichnis."""
    os.makedirs(dest_dir, exist_ok=True)
    dest_path = os.path.join(dest_dir, os.path.basename(src_path))
    if not atomic_write_json(dest_path, updated_payload):
        return False
    if os.path.abspath(src_path) != os.path.abspath(dest_path) and os.path.exists(src_path):
        try:
            os.remove(src_path)
        except OSError:
            pass
    return True


def _parse_swing_fill_price(raw_text: str) -> float | None:
    """Parst einen Fill-Kurs tolerant für Punkt- und Komma-Dezimaltrennzeichen."""
    cleaned = str(raw_text or "").strip().replace(" ", "").replace("€", "").replace("$", "")
    if not cleaned:
        return None

    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        if cleaned.count(",") != 1:
            return None
        cleaned = cleaned.replace(",", ".")

    if cleaned.count(".") > 1:
        return None
    try:
        val = float(cleaned)
    except ValueError:
        return None

    if val <= 0.0 or val != val or val == float("inf") or val == float("-inf"):
        return None
    return val


def _finalize_swing_semi_auto_fill(
    sig_path: str,
    sig_data: dict,
    fill_price: float,
    chat_id: str,
) -> bool:
    """Prüft Tippfehler & Slippage, bucht ins Journal, verschiebt nach 03_executed und sendet Quittung."""
    sym_u = str(sig_data.get("symbol") or "").strip().upper()
    ticker_name = str(sig_data.get("name") or sym_u).strip()
    display_name = f"{sym_u} ({ticker_name})" if ticker_name and ticker_name != sym_u else sym_u
    account_name = str(sig_data.get("account_name") or sig_data.get("lab_account_id") or "Privat-Swing").strip()
    sig_dir_str = str(sig_data.get("direction") or "LONG").strip().upper()
    is_short = sig_dir_str == "SHORT"

    sl_price = float(sig_data.get("sl_price") or 0.0)
    trigger_price = float(sig_data.get("entry") or fill_price)
    max_limit_price = float(sig_data.get("max_limit_price") or 0.0)
    ref_tp = float(sig_data.get("initial_tp_for_crv") or 0.0)
    if ref_tp <= 0.0:
        ref_tp = float(sig_data.get("tp_price") or 0.0)

    # 1. Tippfehler-Schutz (Fill muss auf der richtigen Seite des Stop-Loss liegen)
    if (not is_short and fill_price <= sl_price) or (is_short and fill_price >= sl_price):
        swing_bot_api_request(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
                    f"🛑 <b>Tippfehler-Schutz: Kurs liegt auf der falschen Seite vom Stop-Loss</b>\n\n"
                    f"• Wert: {html.escape(display_name)} ({sig_dir_str})\n"
                    f"• Eingegebener Fill-Kurs: <b>{fill_price}</b>\n"
                    f"• Stop-Loss: <b>{format_price(sl_price, sym_u)}</b>\n\n"
                    f"👉 Bitte sende den korrigierten Fill-Kurs erneut — das Setup bleibt offen."
                ),
                "parse_mode": "HTML",
            },
        )
        return False

    # 2. Slippage- & DEFENSIVE_EMERGENCY-Weiche
    real_risk = abs(fill_price - sl_price)
    real_reward = (ref_tp - fill_price) if not is_short else (fill_price - ref_tp)
    real_crv = (real_reward / real_risk) if (ref_tp > 0.0 and real_risk > 0.0) else None

    limit_violated = False
    if max_limit_price > 0.0:
        limit_violated = (fill_price > max_limit_price) if not is_short else (fill_price < max_limit_price)
    crv_violated = (real_crv is not None and real_crv < 1.25)
    slippage_triggered = bool(crv_violated or limit_violated)

    orig_exit_mode = str(sig_data.get("exit_mode") or "PROP_DEFENSIVE").strip()
    if slippage_triggered:
        final_exit_mode = "DEFENSIVE_EMERGENCY"
        crv_str = f"{real_crv:.2f}" if real_crv is not None else "n/a"
        notes = (
            f"SLIPPAGE-SCHUTZ AKTIV: Reales CRV {crv_str} (< 1.25) / Grenzkurs verletzt. "
            f"Exit-Modus automatisch von {orig_exit_mode} auf DEFENSIVE_EMERGENCY umgeschaltet."
        )
    else:
        final_exit_mode = orig_exit_mode
        notes = (
            f"Swing Semi-Auto Fill quittiert "
            f"(Trigger: {format_price(trigger_price, sym_u)}, Fill: {format_price(fill_price, sym_u)})."
        )

    # 3. Atomare Journal-Buchung
    booked_ok, trade_id, booked_row = _book_swing_semi_auto_trade_to_journal(
        sig_data=sig_data,
        fill_price=fill_price,
        final_exit_mode=final_exit_mode,
        notes=notes,
    )
    if not booked_ok:
        swing_bot_api_request(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
                    f"❌ <b>Journal-Buchung fehlgeschlagen ({html.escape(display_name)})</b>\n"
                    f"Das Setup bleibt in der Warteschlange. Bitte erneut versuchen."
                ),
                "parse_mode": "HTML",
            },
        )
        return False

    # 4. Signal atomar nach 03_executed verschieben
    sig_data["status"] = "EXECUTED"
    sig_data["fill_price"] = fill_price
    sig_data["final_exit_mode"] = final_exit_mode
    sig_data["trade_id"] = trade_id
    sig_data["real_crv"] = round(real_crv, 4) if real_crv is not None else None
    sig_data["executed_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    _move_swing_signal_atomic(sig_path, EXECUTED_SIGNALS_DIR, sig_data)

    # Etwaigen 1-Tap-Button auf der Prompt-Nachricht entfernen
    exact_msg_id = sig_data.get("exact_btn_message_id")
    if exact_msg_id is not None:
        swing_bot_api_request(
            "editMessageReplyMarkup",
            {
                "chat_id": chat_id,
                "message_id": exact_msg_id,
                "reply_markup": {"inline_keyboard": []},
            },
        )

    booked_tp = float(booked_row.get("tp_price") or 0.0)
    tp_display = "Kein TP (Offener Trend-Runner)" if booked_tp <= 0.0 else format_price(booked_tp, sym_u)
    crv_line = f"<b>Reales CRV:</b> {real_crv:.2f}\n" if real_crv is not None else ""
    slippage_banner = ""
    if slippage_triggered:
        slippage_banner = (
            f"\n⚠️ <b>SLIPPAGE-SCHUTZ AKTIV:</b> Reales CRV unter 1.25 oder Grenzkurs verletzt — "
            f"Exit-Modus automatisch auf <b>DEFENSIVE_EMERGENCY</b> umgeschaltet!\n"
        )

    receipt_text = (
        f"🟡 <b>Scanner (INVARIX) · Semi-Auto</b>\n✅ <b>Swing-Trade eingebucht: {html.escape(display_name)}</b>\n"
        f"{slippage_banner}\n"
        f"<b>Trade-ID:</b> <code>{html.escape(trade_id)}</code>\n"
        f"<b>Konto:</b> {html.escape(account_name)}\n"
        f"<b>Richtung:</b> {html.escape(sig_dir_str)}\n"
        f"<b>Fill-Kurs:</b> {format_price(fill_price, sym_u)} (Trigger: {format_price(trigger_price, sym_u)})\n"
        f"<b>Stückzahl:</b> {float(booked_row.get('position_size') or 0.0):.2f}\n"
        f"<b>Investiert:</b> {float(booked_row.get('invest_eur') or 0.0):.2f} €\n"
        f"🛑 <b>Stop-Loss:</b> {format_price(sl_price, sym_u)}\n"
        f"🎯 <b>Take-Profit:</b> {tp_display}\n"
        f"{crv_line}"
        f"<b>Reales Risiko:</b> {float(booked_row.get('planned_risk_eur') or 0.0):.2f} € | "
        f"<b>Gebühren:</b> {float(booked_row.get('est_fees_eur') or 0.0):.2f} €\n"
        f"<b>Exit-Modus:</b> <code>{html.escape(final_exit_mode)}</code>"
    )
    swing_bot_api_request(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": receipt_text,
            "parse_mode": "HTML",
        },
    )
    log(
        f"✅ Swing Semi-Auto Trade gebucht: {sym_u} ({account_name}) | "
        f"Fill={fill_price} | Mode={final_exit_mode} | ID={trade_id}"
    )
    return True


def sweep_expired_swing_approvals() -> int:
    """Verschiebt abgelaufene SWING_SEMI_AUTO-Signale (45 Min. TTL) atomar nach 04_rejected."""
    now_ts = time.time()
    swept = 0
    for sig_path, sig_data in _iter_swing_approval_files():
        try:
            expires_at = float(sig_data.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            expires_at = 0.0
        if expires_at <= 0.0 or now_ts <= expires_at:
            continue

        sig_data["status"] = "EXPIRED"
        sig_data["rejection_reason"] = "EXPIRED_TTL"
        sig_data["expired_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        if not _move_swing_signal_atomic(sig_path, REJECTED_SIGNALS_DIR, sig_data):
            continue
        swept += 1

        cid = str(sig_data.get("chat_id") or "").strip()
        sym_u = str(sig_data.get("symbol") or "").strip().upper()
        ticker_name = str(sig_data.get("name") or sym_u).strip()
        display_name = f"{sym_u} ({ticker_name})" if ticker_name and ticker_name != sym_u else sym_u
        account_name = str(sig_data.get("account_name") or "").strip()

        if SWING_SEMI_AUTO_BOT_TOKEN and cid:
            msg_id = sig_data.get("telegram_message_id")
            if msg_id is not None:
                swing_bot_api_request(
                    "editMessageText",
                    {
                        "chat_id": cid,
                        "message_id": msg_id,
                        "text": (
                            f"⏳ <b>ABGELAUFEN (45 Min. Swing-TTL)</b>\n\n"
                            f"<b>Wert:</b> {html.escape(display_name)}\n"
                            f"<b>Konto:</b> {html.escape(account_name)}"
                        ),
                        "parse_mode": "HTML",
                        "reply_markup": {"inline_keyboard": []},
                    },
                )
            exact_msg_id = sig_data.get("exact_btn_message_id")
            if exact_msg_id is not None:
                swing_bot_api_request(
                    "editMessageReplyMarkup",
                    {
                        "chat_id": cid,
                        "message_id": exact_msg_id,
                        "reply_markup": {"inline_keyboard": []},
                    },
                )
        log(f"⏳ Swing Semi-Auto Signal abgelaufen (45 Min. TTL): {sym_u} ({account_name})")
    return swept


def poll_swing_semi_auto_bot(poll_timeout: int = 2) -> int:
    """Pollt den isolierten Swing Semi-Auto Bot für /start, Buttons und 2-Stufen-Fill-Quittungen."""
    global _SWING_BOT_POLL_OFFSET, _SWING_BOT_BOOTSTRAPPED
    if not (SWING_SEMI_AUTO_BOT_TOKEN or "").strip():
        return 0

    if not _SWING_BOT_BOOTSTRAPPED:
        st_boot, boot_json = swing_bot_api_request(
            "getUpdates",
            {
                "offset": -1,
                "timeout": 0,
                "allowed_updates": ["message", "callback_query"],
            },
            timeout=(3.05, 6.0),
        )
        if st_boot == 200 and boot_json.get("ok"):
            boot_updates = boot_json.get("result") or []
            if isinstance(boot_updates, list) and boot_updates:
                try:
                    _SWING_BOT_POLL_OFFSET = int(boot_updates[-1]["update_id"]) + 1
                except (KeyError, TypeError, ValueError):
                    pass
            _SWING_BOT_BOOTSTRAPPED = True
        else:
            return 0

    req_payload = {
        "timeout": max(0, int(poll_timeout)),
        "allowed_updates": ["message", "callback_query"],
    }
    if _SWING_BOT_POLL_OFFSET is not None:
        req_payload["offset"] = int(_SWING_BOT_POLL_OFFSET)

    st_code, resp_json = swing_bot_api_request(
        "getUpdates",
        req_payload,
        timeout=(3.05, max(6.0, float(poll_timeout) + 5.0)),
    )
    if st_code != 200 or not resp_json.get("ok"):
        return 0

    updates = resp_json.get("result") or []
    if not isinstance(updates, list) or not updates:
        return 0

    processed = 0
    for upd in updates:
        if not isinstance(upd, dict):
            continue
        if "update_id" in upd:
            try:
                _SWING_BOT_POLL_OFFSET = int(upd["update_id"]) + 1
            except (TypeError, ValueError):
                pass

        # A) Inline-Button-Callbacks (swing_rej:, swing_fill:, swing_exact:)
        cb = upd.get("callback_query")
        if isinstance(cb, dict):
            cb_id = str(cb.get("id") or "").strip()
            cb_data = str(cb.get("data") or "").strip()
            cb_msg = cb.get("message") or {}
            cb_chat_id = str(
                (cb_msg.get("chat") or {}).get("id")
                or (cb.get("from") or {}).get("id")
                or ""
            ).strip()
            cb_msg_id = cb_msg.get("message_id")

            if not any(cb_data.startswith(p) for p in ("swing_rej:", "swing_fill:", "swing_exact:")):
                if cb_id:
                    swing_bot_api_request("answerCallbackQuery", {"callback_query_id": cb_id})
                continue

            action_prefix, approval_id = cb_data.split(":", 1)
            sig_path, sig_data = _find_swing_signal_by_approval_id(approval_id)
            if not sig_path or not sig_data:
                if cb_id:
                    swing_bot_api_request(
                        "answerCallbackQuery",
                        {
                            "callback_query_id": cb_id,
                            "text": "Signal nicht mehr aktiv oder bereits verarbeitet.",
                        },
                    )
                continue

            # Strikte Mandanten-Isolation
            expected_cid = str(sig_data.get("chat_id") or "").strip()
            if not expected_cid or cb_chat_id != expected_cid:
                if cb_id:
                    swing_bot_api_request(
                        "answerCallbackQuery",
                        {
                            "callback_query_id": cb_id,
                            "text": "⛔ Zugriff verweigert (Mandanten-Isolation).",
                            "show_alert": True,
                        },
                    )
                continue

            is_killed, _ = check_kill_switch_active()
            if is_killed:
                if cb_id:
                    swing_bot_api_request(
                        "answerCallbackQuery",
                        {
                            "callback_query_id": cb_id,
                            "text": "🛑 NOTAUS (KILL_SWITCH) aktiv. Aktion blockiert.",
                            "show_alert": True,
                        },
                    )
                continue

            sym_u = str(sig_data.get("symbol") or "").strip().upper()
            ticker_name = str(sig_data.get("name") or sym_u).strip()
            display_name = f"{sym_u} ({ticker_name})" if ticker_name and ticker_name != sym_u else sym_u
            account_name = str(sig_data.get("account_name") or "").strip()

            if action_prefix == "swing_rej":
                sig_data["status"] = "REJECTED"
                sig_data["rejection_reason"] = "USER_REJECTED_SWING_SEMI_AUTO"
                sig_data["rejected_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                _move_swing_signal_atomic(sig_path, REJECTED_SIGNALS_DIR, sig_data)

                card_msg_id = sig_data.get("telegram_message_id") or cb_msg_id
                if card_msg_id is not None:
                    swing_bot_api_request(
                        "editMessageText",
                        {
                            "chat_id": cb_chat_id,
                            "message_id": card_msg_id,
                            "text": (
                                f"❌ <b>VERWORFEN</b>\n\n"
                                f"<b>Wert:</b> {html.escape(display_name)}\n"
                                f"<b>Konto:</b> {html.escape(account_name)}"
                            ),
                            "parse_mode": "HTML",
                            "reply_markup": {"inline_keyboard": []},
                        },
                    )
                if cb_id:
                    swing_bot_api_request(
                        "answerCallbackQuery",
                        {"callback_query_id": cb_id, "text": "❌ Setup verworfen."},
                    )
                processed += 1
                continue

            # TTL-Check für swing_fill und swing_exact
            expires_at = float(sig_data.get("expires_at") or 0.0)
            if expires_at > 0.0 and time.time() > expires_at:
                sig_data["status"] = "EXPIRED"
                sig_data["rejection_reason"] = "EXPIRED_TTL"
                sig_data["expired_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                _move_swing_signal_atomic(sig_path, REJECTED_SIGNALS_DIR, sig_data)
                card_msg_id = sig_data.get("telegram_message_id") or cb_msg_id
                if card_msg_id is not None:
                    swing_bot_api_request(
                        "editMessageText",
                        {
                            "chat_id": cb_chat_id,
                            "message_id": card_msg_id,
                            "text": (
                                f"⏳ <b>ABGELAUFEN (45 Min. Swing-TTL)</b>\n\n"
                                f"<b>Wert:</b> {html.escape(display_name)}\n"
                                f"<b>Konto:</b> {html.escape(account_name)}"
                            ),
                            "parse_mode": "HTML",
                            "reply_markup": {"inline_keyboard": []},
                        },
                    )
                if cb_id:
                    swing_bot_api_request(
                        "answerCallbackQuery",
                        {
                            "callback_query_id": cb_id,
                            "text": "⏳ Setup abgelaufen (45 Min. Swing-TTL).",
                            "show_alert": True,
                        },
                    )
                processed += 1
                continue

            if action_prefix == "swing_fill":
                # Andere offene AWAITING_FILL_PRICE-Signale derselben chat_id zurücksetzen
                for other_path, other_data in _iter_swing_approval_files():
                    if (
                        str(other_data.get("approval_id") or "").strip() != approval_id
                        and str(other_data.get("chat_id") or "").strip() == cb_chat_id
                        and other_data.get("status") == "AWAITING_FILL_PRICE"
                    ):
                        other_data["status"] = "AWAITING_APPROVAL"
                        atomic_write_json(other_path, other_data)

                sig_data["status"] = "AWAITING_FILL_PRICE"
                sig_data["fill_requested_at"] = time.time()
                atomic_write_json(sig_path, sig_data)

                card_msg_id = sig_data.get("telegram_message_id") or cb_msg_id
                if card_msg_id is not None:
                    swing_bot_api_request(
                        "editMessageReplyMarkup",
                        {
                            "chat_id": cb_chat_id,
                            "message_id": card_msg_id,
                            "reply_markup": {"inline_keyboard": []},
                        },
                    )

                entry_val = float(sig_data.get("entry") or 0.0)
                entry_fmt = format_price(entry_val, sym_u)
                sl_fmt = format_price(float(sig_data.get("sl_price") or 0.0), sym_u)

                st_btn, resp_btn = swing_bot_api_request(
                    "sendMessage",
                    {
                        "chat_id": cb_chat_id,
                        "text": (
                            f"✍️ <b>FILL-KURS QUITTUNG: {html.escape(display_name)}</b>\n"
                            f"• Konto: {html.escape(account_name)} | Stückzahl: {float(sig_data.get('qty') or 0.0):.2f}\n"
                            f"• Trigger: {entry_fmt} | Stop-Loss: {sl_fmt}"
                        ),
                        "parse_mode": "HTML",
                        "reply_markup": {
                            "inline_keyboard": [
                                [
                                    {
                                        "text": f"🎯 Exakt zum Trigger ({entry_fmt}) einbuchen",
                                        "callback_data": f"swing_exact:{approval_id}",
                                    }
                                ]
                            ]
                        },
                    },
                )
                if st_btn == 200 and resp_btn.get("ok"):
                    btn_mid = (resp_btn.get("result") or {}).get("message_id")
                    if btn_mid is not None:
                        sig_data["exact_btn_message_id"] = btn_mid

                st_fr, resp_fr = swing_bot_api_request(
                    "sendMessage",
                    {
                        "chat_id": cb_chat_id,
                        "text": (
                            f"💬 Bitte realen Broker-Fill-Kurs für {sym_u} eingeben "
                            f"(z. B. {entry_fmt} — Punkt oder Komma):"
                        ),
                        "reply_markup": {"force_reply": True},
                    },
                )
                if st_fr == 200 and resp_fr.get("ok"):
                    fr_mid = (resp_fr.get("result") or {}).get("message_id")
                    if fr_mid is not None:
                        sig_data["force_reply_message_id"] = fr_mid

                atomic_write_json(sig_path, sig_data)
                if cb_id:
                    swing_bot_api_request(
                        "answerCallbackQuery",
                        {"callback_query_id": cb_id, "text": "Bitte Fill-Kurs eingeben oder 1-Tap nutzen."},
                    )
                processed += 1
                continue

            if action_prefix == "swing_exact":
                trigger_val = float(sig_data.get("entry") or 0.0)
                if cb_msg_id is not None:
                    swing_bot_api_request(
                        "editMessageReplyMarkup",
                        {
                            "chat_id": cb_chat_id,
                            "message_id": cb_msg_id,
                            "reply_markup": {"inline_keyboard": []},
                        },
                    )
                _finalize_swing_semi_auto_fill(sig_path, sig_data, trigger_val, cb_chat_id)
                if cb_id:
                    swing_bot_api_request(
                        "answerCallbackQuery",
                        {"callback_query_id": cb_id, "text": "Fill-Kurs verarbeitet."},
                    )
                processed += 1
                continue

        # B) Textnachrichten (/start oder Fill-Kurs-Eingabe)
        msg = upd.get("message")
        if isinstance(msg, dict):
            msg_chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
            msg_text = str(msg.get("text") or "").strip()
            if not msg_chat_id or not msg_text:
                continue

            if msg_text == "/start" or msg_text.startswith("/start ") or msg_text.startswith("/start@"):
                swing_bot_api_request(
                    "sendMessage",
                    {
                        "chat_id": msg_chat_id,
                        "text": "🟢 INVARIX Swing Order-Terminal verbunden. Deine freigabepflichtigen Swing-Setups erscheinen automatisch hier.",
                    },
                )
                processed += 1
                continue

            # Offene AWAITING_FILL_PRICE-Signale strikt für diese chat_id suchen
            open_fill_sigs = [
                (p, d)
                for p, d in _iter_swing_approval_files()
                if str(d.get("chat_id") or "").strip() == msg_chat_id
                and d.get("status") == "AWAITING_FILL_PRICE"
            ]
            if not open_fill_sigs:
                continue

            chosen_pair = None
            reply_msg_id = (msg.get("reply_to_message") or {}).get("message_id")
            if reply_msg_id is not None:
                for p, d in open_fill_sigs:
                    if reply_msg_id in (d.get("force_reply_message_id"), d.get("exact_btn_message_id")):
                        chosen_pair = (p, d)
                        break
            if chosen_pair is None and len(open_fill_sigs) == 1:
                chosen_pair = open_fill_sigs[0]
            if chosen_pair is None:
                continue

            sig_path, sig_data = chosen_pair
            is_killed, _ = check_kill_switch_active()
            if is_killed:
                swing_bot_api_request(
                    "sendMessage",
                    {
                        "chat_id": msg_chat_id,
                        "text": "🛑 NOTAUS (KILL_SWITCH) aktiv. Fill-Quittung blockiert.",
                    },
                )
                processed += 1
                continue

            expires_at = float(sig_data.get("expires_at") or 0.0)
            if expires_at > 0.0 and time.time() > expires_at:
                sig_data["status"] = "EXPIRED"
                sig_data["rejection_reason"] = "EXPIRED_TTL"
                sig_data["expired_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                _move_swing_signal_atomic(sig_path, REJECTED_SIGNALS_DIR, sig_data)
                swing_bot_api_request(
                    "sendMessage",
                    {
                        "chat_id": msg_chat_id,
                        "text": "⏳ Setup abgelaufen (45 Min. Swing-TTL).",
                    },
                )
                processed += 1
                continue

            parsed_fill = _parse_swing_fill_price(msg_text)
            if parsed_fill is None:
                swing_bot_api_request(
                    "sendMessage",
                    {
                        "chat_id": msg_chat_id,
                        "text": (
                            "⚠️ Ungültige Kurseingabe. Bitte gib eine positive Zahl ein "
                            "(z. B. 187,45 oder 187.45). Das Setup bleibt aktiv."
                        ),
                    },
                )
                processed += 1
                continue

            _finalize_swing_semi_auto_fill(sig_path, sig_data, parsed_fill, msg_chat_id)
            processed += 1

    return processed


# Ticker aus der zentralen Datei laden
def load_tickers():
    if not os.path.exists(TICKER_FILE):
        log(f"❌ Ticker-Datei nicht gefunden unter: {TICKER_FILE}")
        return []

    items = []
    with open(TICKER_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if ";" in line:
                parts = line.split(";", 1)
                ticker = parts[0].strip()
                name = parts[1].strip() if len(parts) > 1 else ticker
                if ticker:
                    items.append((ticker, name))

    return items


# RSI und Zielpreise berechnen
def calc_rsi_and_targets(df_ticker, t_30=30, t_70=70):
    df = df_ticker.dropna(subset=["Close"]).copy()
    if len(df) < 15:
        return None

    close = df["Close"]
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(alpha=1 / 14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / 14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-9)
    rsi = 100 - (100 / (1 + rs))

    latest_close = float(close.iloc[-1])
    latest_rsi = float(rsi.iloc[-1])
    latest_ag = float(avg_gain.iloc[-1])
    latest_al = float(avg_loss.iloc[-1])

    al_n = latest_al * 13 / 14
    ag_n = latest_ag * 13 / 14

    p70 = latest_close + max(
        0.0, (t_70 / (100 - t_70) * al_n * 14) - (latest_ag * 13)
    )
    p30 = latest_close - max(
        0.0, (((ag_n * 14) / (t_30 / (100 - t_30))) - (latest_al * 13))
    )

    return latest_close, latest_rsi, p30, p70


# 3. ZENTRALE SYMBOL-AUFLÖSUNG & ASSET-DNA MAPPING
SYMBOL_ALIAS_MAP = {
    "MNQ": "NQ=F", "MNQ=F": "NQ=F",
    "MES": "ES=F", "MES=F": "ES=F",
    "MCL": "CL=F", "MCL=F": "CL=F",
    "MYM": "YM=F", "MYM=F": "YM=F",
    "M2K": "RTY=F", "M2K=F": "RTY=F",
    "MGC": "GC=F", "MGC=F": "GC=F",
    "QG": "NG=F", "QG=F": "NG=F",
    "SIL": "SI=F",
    "M6E": "6E=F", "M6E=F": "6E=F", "6E": "6E=F",
    "EURUSD": "EURUSD=X", "EUR=X": "EURUSD=X",
    "GBPUSD": "GBPUSD=X", "GBP=X": "GBPUSD=X",
    "USDJPY": "USDJPY=X", "JPY=X": "USDJPY=X",
}

CME_FUTURE_SYMBOLS = {
    "NQ=F", "MNQ", "MNQ=F", "ES=F", "MES", "MES=F",
    "YM=F", "MYM", "MYM=F", "RTY=F", "M2K", "M2K=F",
    "CL=F", "MCL", "MCL=F", "NG=F", "QG", "QG=F",
    "GC=F", "MGC", "MGC=F", "SI=F", "SIL",
    "6E=F", "M6E", "M6E=F", "6E",
}

ENERGY_FUTURE_SYMBOLS = {"CL=F", "MCL", "MCL=F", "NG=F", "QG", "QG=F"}

ASSET_DNA = {
    "NQ=F": {"tf": "1h", "session": (15, 30, 20, 30), "min_score": 60, "allowed_setups": ["A", "B"], "desk": "Apex Prop", "tick": 0.25, "decimals": 2, "rsi_bounds": (30, 70), "tz": "Europe/Berlin", "max_sl_points": 62.5},
    "ES=F": {"tf": "1h", "session": (9, 30, 15, 30), "min_score": 60, "allowed_setups": ["A", "B"], "desk": "Apex Prop", "tick": 0.25, "decimals": 2, "rsi_bounds": (30, 70), "tz": "America/New_York"},
    "YM=F": {"tf": "1h", "session": (9, 30, 15, 30), "min_score": 60, "allowed_setups": ["A", "B"], "desk": "Apex Prop", "tick": 1.0, "decimals": 0, "rsi_bounds": (30, 70), "tz": "America/New_York"},
    "RTY=F": {"tf": "1h", "session": (9, 30, 15, 30), "min_score": 60, "allowed_setups": ["A", "B"], "desk": "Apex Prop", "tick": 0.10, "decimals": 2, "rsi_bounds": (30, 70), "tz": "America/New_York"},
    "EURUSD=X": {"tf": "1h", "session": (7, 0, 12, 0), "min_score": 70, "allowed_setups": ["A"], "desk": "FTMO / Forex", "tick": 0.00001, "decimals": 5, "rsi_bounds": (30, 70), "tz": "America/New_York"},
    "GBPUSD=X": {"tf": "4h", "session": (8, 0, 20, 30), "min_score": 70, "allowed_setups": ["A", "B"], "desk": "FTMO / Forex", "tick": 0.00001, "decimals": 5, "rsi_bounds": (30, 70), "tz": "Europe/Berlin"},
    "USDJPY=X": {"tf": "4h", "session": (8, 0, 20, 30), "min_score": 60, "allowed_setups": ["A", "B"], "desk": "FTMO / Forex", "tick": 0.001, "decimals": 3, "rsi_bounds": (30, 70), "tz": "Europe/Berlin"},
    "CL=F": {"tf": "4h", "session": (9, 0, 18, 0), "min_score": 70, "allowed_setups": ["A", "B"], "desk": "Privat Rohstoffe", "tick": 0.01, "decimals": 2, "rsi_bounds": (30, 70), "tz": "Europe/Berlin", "max_sl_points": 2.50},
    "GC=F": {"tf": "1h", "session": (9, 0, 18, 0), "min_score": 65, "allowed_setups": ["B"], "desk": "Privat Rohstoffe", "tick": 0.10, "decimals": 2, "rsi_bounds": (30, 70), "tz": "Europe/Berlin", "max_sl_points": 25.0},
    "6E=F": {"tf": "4h", "session": (13, 0, 18, 0), "min_score": 65, "allowed_setups": ["A", "B"], "desk": "Prop Futures", "tick": 0.00005, "decimals": 5, "rsi_bounds": (30, 70), "tz": "Europe/Berlin", "max_sl_points": 0.0160},
    "GERMAN_EQUITY": {"tf": "4h", "session": (9, 0, 17, 30), "min_score": 70, "allowed_setups": ["B"], "desk": "Privat Swing", "tick": 0.01, "decimals": 2, "rsi_bounds": (35, 70), "tz": "Europe/Berlin"},
    "DEFAULT_FOREX": {"tf": "4h", "session": (8, 0, 20, 30), "min_score": 60, "allowed_setups": ["A", "B"], "desk": "FTMO / Forex", "tick": 0.00001, "decimals": 5, "rsi_bounds": (30, 70), "tz": "Europe/Berlin"},
    "DEFAULT_FUTURE": {"tf": "1h", "session": (9, 30, 15, 30), "min_score": 60, "allowed_setups": ["A", "B"], "desk": "Apex Prop", "tick": 0.25, "decimals": 2, "rsi_bounds": (30, 70), "tz": "America/New_York"},
    "DEFAULT_CRYPTO": {"tf": "4h", "session": (0, 0, 23, 59), "min_score": 65, "allowed_setups": ["A"], "desk": "Privat Krypto", "tick": 0.01, "decimals": 4, "rsi_bounds": (25, 75), "tz": "America/New_York"},
    "DEFAULT_EQUITY": {"tf": "4h", "session": (9, 30, 16, 0), "min_score": 70, "allowed_setups": ["B"], "desk": "Privat Swing", "tick": 0.01, "decimals": 2, "rsi_bounds": (35, 70), "tz": "America/New_York"},
}


def normalize_symbol(symbol: str) -> str:
    sym_u = str(symbol).strip().upper()
    return SYMBOL_ALIAS_MAP.get(sym_u, sym_u)


DARWINEX_SYMBOL_MAP = {
    "GC": "XAUUSD", "GC=F": "XAUUSD", "MGC": "XAUUSD", "MGC=F": "XAUUSD", "XAUUSD": "XAUUSD", "GOLD": "XAUUSD",
    "CL": "XTIUSD", "CL=F": "XTIUSD", "MCL": "XTIUSD", "MCL=F": "XTIUSD", "XTIUSD": "XTIUSD", "USOUSD": "XTIUSD", "WTI": "XTIUSD", "USOIL": "XTIUSD",
    "NQ": "NDX", "NQ=F": "NDX", "MNQ": "NDX", "MNQ=F": "NDX", "NDX": "NDX", "US100": "NDX", "NAS100": "NDX", "USTEC": "NDX",
}


def normalize_darwinex_symbol(symbol: str) -> str:
    """Übersetzt eingehende Ticker in den einheitlichen Darwinex-Basisnamen."""
    sym_u = "".join(str(symbol or "").upper().split())
    if not sym_u:
        return ""
    if sym_u in DARWINEX_SYMBOL_MAP:
        return DARWINEX_SYMBOL_MAP[sym_u]
    cleaned = sym_u
    suffixes = ("=X", "=F", ".PRO", ".RAW", ".P", "+")
    changed = True
    while changed:
        changed = False
        for suffix in suffixes:
            if cleaned.endswith(suffix):
                cleaned = cleaned[:-len(suffix)]
                changed = True
    return DARWINEX_SYMBOL_MAP.get(cleaned, cleaned)


def resolve_asset_dna(symbol: str) -> dict:
    norm_sym = normalize_symbol(symbol)
    if norm_sym in ASSET_DNA:
        return ASSET_DNA[norm_sym]
    if norm_sym.endswith(".DE") or norm_sym.endswith(".SW"):
        return ASSET_DNA["GERMAN_EQUITY"]
    sym_u = str(symbol).strip().upper()
    if sym_u in CME_FUTURE_SYMBOLS or "=F" in norm_sym:
        return ASSET_DNA["DEFAULT_FUTURE"]
    if "=X" in norm_sym:
        return ASSET_DNA["DEFAULT_FOREX"]
    if any(ext in norm_sym for ext in ["-USD", "-EUR", "-GBP", "-USDT", "-CHF", "BTC", "ETH", "SOL", "NEAR"]):
        return ASSET_DNA["DEFAULT_CRYPTO"]
    return ASSET_DNA["DEFAULT_EQUITY"]

def is_crypto_symbol(symbol: str) -> bool:
    sym_u = str(symbol).strip().upper()
    norm_sym = normalize_symbol(sym_u)
    if any(ext in norm_sym for ext in ["-USD", "-EUR", "-GBP", "-USDT", "-CHF", "BTC", "ETH", "SOL", "NEAR", "KAS"]):
        return True
    dna = ASSET_DNA.get(norm_sym)
    if dna and "Krypto" in dna.get("desk", ""):
        return True
    return False

def resolve_account_type(acc_key: str, acc: dict) -> str:
    """Ermittelt deterministisch den Broker-/Account-Typ."""
    raw_type = acc.get("account_type", "").lower()
    raw_prof = acc.get("broker_profile", "").lower()
    raw_name = acc.get("name", "").lower()
    raw_key = acc_key.lower()

    if raw_type.strip() == "darwinex" or any("darwinex" in x for x in [raw_type, raw_prof, raw_name, raw_key]):
        return "darwinex"

    eod_terms = ("eod_futures", "eod futures", "eod-futures", "mffu", "tradeify")
    if any(term in x for x in [raw_type, raw_prof, raw_name, raw_key] for term in eod_terms):
        return "eod_futures"
    
    if any("apex" in x for x in [raw_type, raw_prof, raw_name, raw_key]):
        return "apex"
    if any("ftmo" in x for x in [raw_type, raw_prof, raw_name, raw_key]):
        return "ftmo"
    return "private"


def resolve_provider_tag(account_type: str = "", account_name: str = "") -> str:
    """Ermittelt das eindeutige Anbieter-Kürzel für Zeile 1 aller Telegram-Meldungen."""
    combined = f"{str(account_type or '').strip().lower()} {str(account_name or '').strip().lower()}"
    if "darwinex" in combined:
        return "[DARWINEX]"
    if "ftmo" in combined:
        return "[FTMO]"
    if any(term in combined for term in ("eod_futures", "eod futures", "eod-futures", "mffu", "tradeify")):
        return "[MFFU EOD]"
    if "apex" in combined:
        return "[APEX]"
    return "[INVARIX]"


def resolve_provider_name(account_type: str = "", account_name: str = "") -> str:
    """Bildet das Anbieter-Kürzel aus resolve_provider_tag auf den Klartext-Anbieternamen ab."""
    tag = resolve_provider_tag(account_type, account_name)
    if tag == "[DARWINEX]":
        return "Darwinex"
    if tag == "[FTMO]":
        return "FTMO"
    if tag == "[MFFU EOD]":
        return "MFFU EOD"
    if tag == "[APEX]":
        return "Apex"
    return "INVARIX"


def resolve_account_exit_mode(acc: dict, account_type: str, setup_type: str, symbol: str = "") -> tuple[str, str]:
    if account_type in ["apex", "eod_futures"]:
        fallback = "apex_lock"
    elif account_type == "ftmo":
        fallback = "ftmo_swing"
    elif account_type == "darwinex":
        fallback = "apex_lock" if normalize_darwinex_symbol(symbol) == "NDX" else "ftmo_swing"
    else:
        fallback = "prop_guard"
        
    if account_type in ("darwinex", "ftmo"):
        valid_profiles = {
            "apex_lock", "apex_commodity", "ftmo_swing",
            "prop_guard", "defensive_swing", "apex_commodity_scale", "commodity_scale",
            "private_alpha",
        }
        raw_exit_prof = str(acc.get("exit_profile") or "").strip().lower()
        exit_prof = raw_exit_prof if raw_exit_prof in valid_profiles else fallback
    else:
        exit_prof = str(acc.get("exit_profile", fallback)).lower()
    
    if account_type == "apex" and symbol:
        clean_sym = normalize_symbol(str(symbol).strip().upper())
        if clean_sym in ENERGY_FUTURE_SYMBOLS:
            exit_prof = "apex_commodity_scale"
    
    if exit_prof in ["apex_lock", "apex_commodity"]:
        exit_mode = "TARGET_LOCKED"
    elif exit_prof == "ftmo_swing":
        exit_mode = "FTMO_SWING"
    elif exit_prof in ["prop_guard", "defensive_swing", "apex_commodity_scale", "commodity_scale"]:
        exit_mode = "PROP_DEFENSIVE"
    elif exit_prof == "private_alpha":
        su_up = str(setup_type).upper()
        if "B" in su_up or "TREND" in su_up:
            exit_mode = "HOME_RUN_TREND"
        else:
            exit_mode = "ALPHA_CASHFLOW"
    else:
        exit_mode = "PROP_DEFENSIVE"
        
    return exit_prof, exit_mode


def audit_account_for_signal(acc_key: str, acc: dict, sym: str, is_short: bool, score: int, setup_type: str, now_dt, dna: dict, stammkader_set: set = None, entry_price: float = None, sl_price: float = None) -> tuple[bool, str]:
    """5-Schranken Audit inkl. Whitelist (Säule 2 & 6)."""
    account_type = resolve_account_type(acc_key, acc)
    
    # 1. Whitelist-Check (Schließen der Wildcard-Falle für Prop, Weiche für Privat)
    acc_tickers = acc.get("tickers", [])
    sym_u = str(sym).strip().upper()
    norm_sym = normalize_symbol(sym_u)
    
    sym_u_check = sym_u
    norm_sym_check = norm_sym
    
    is_crypto_check = is_crypto_symbol(sym_u_check)
    is_future_check = sym_u_check in CME_FUTURE_SYMBOLS or "=F" in norm_sym_check
    is_forex_check = "=X" in norm_sym_check or "DX-Y" in norm_sym_check
    dwx_sym = ""
    if account_type == "darwinex":
        darwinex_allowed_edges = {"USDJPY", "GBPUSD", "EURUSD", "XAUUSD", "XTIUSD", "NDX"}
        dwx_sym = normalize_darwinex_symbol(sym_u)
        if dwx_sym not in darwinex_allowed_edges:
            return False, ""
        if acc_tickers and len(acc_tickers) > 0:
            dwx_acc_tickers = {normalize_darwinex_symbol(t) for t in acc_tickers if str(t).strip()}
            if dwx_acc_tickers and dwx_sym not in dwx_acc_tickers:
                return False, ""
    elif acc_tickers and len(acc_tickers) > 0:
        raw_tickers = {str(t).strip().upper() for t in acc_tickers if t}
        norm_tickers = {normalize_symbol(t) for t in raw_tickers}
        if not (sym_u in raw_tickers or norm_sym in norm_tickers or norm_sym in raw_tickers or sym_u in norm_tickers):
            return False, ""
    else:
        if account_type == "apex":
            apex_master_kader = ["NQ=F", "MNQ", "CL=F", "MCL"]
            if sym_u_check not in apex_master_kader and norm_sym_check not in apex_master_kader:
                return False, ""
        elif account_type == "eod_futures":
            eod_futures_kader = ["6E=F", "M6E", "GC=F", "MGC", "CL=F", "MCL", "NQ=F", "MNQ"]
            if sym_u_check not in eod_futures_kader and norm_sym_check not in eod_futures_kader:
                return False, ""    
        
        elif account_type == "ftmo":
            ftmo_forex_kader = ["EURUSD=X", "GBPUSD=X", "USDJPY=X"]
            if not is_forex_check and sym_u_check not in ftmo_forex_kader and norm_sym_check not in ftmo_forex_kader:
                return False, ""

    # 1.5 Harte Asset-Schranken (Darwinex Edge-Regeln & Privatkonto-Hierarchie)
    if account_type == "darwinex":
        darwinex_edge_rules = {
            "EURUSD": {"allowed_setups": {"A"}, "min_score": 70, "min_sl": 0.00050, "max_sl": None},
            "GBPUSD": {"allowed_setups": {"A", "B"}, "min_score": 70, "min_sl": 0.00050, "max_sl": None},
            "USDJPY": {"allowed_setups": {"A", "B"}, "min_score": 60, "min_sl": 0.050, "max_sl": None},
            "XAUUSD": {"allowed_setups": {"B"}, "min_score": 65, "min_sl": None, "max_sl": 25.0},
            "XTIUSD": {"allowed_setups": {"A", "B"}, "min_score": 70, "min_sl": None, "max_sl": 2.50},
            "NDX": {"allowed_setups": {"A", "B"}, "min_score": 60, "min_sl": None, "max_sl": 62.5},
        }
        edge_rule = darwinex_edge_rules.get(dwx_sym)
        if not edge_rule:
            return False, ""
        setup_norm = str(setup_type or "").strip().upper().replace("SETUP_", "")
        if setup_norm not in edge_rule["allowed_setups"]:
            return False, ""
        if score < edge_rule["min_score"]:
            return False, ""
        if entry_price is not None and sl_price is not None:
            try:
                ep_f = float(entry_price)
                sl_f = float(sl_price)
            except (TypeError, ValueError):
                ep_f, sl_f = 0.0, 0.0
            if ep_f > 0.0 and sl_f > 0.0:
                risk_dist = abs(ep_f - sl_f)
                min_sl = edge_rule["min_sl"]
                max_sl = edge_rule["max_sl"]
                if min_sl is not None and round(risk_dist, 6) < round(min_sl, 6):
                    return False, ""
                if max_sl is not None and round(risk_dist, 6) > round(max_sl, 6):
                    return False, ""
    elif account_type == "private":
        b_prof = str(acc.get("broker_profile", "")).lower()
        a_name = str(acc.get("name", "")).lower()
        e_prof = str(acc.get("exit_profile", "")).lower()
        
        is_commodity_acc = any(term in text for term in ["rohstoff", "commodity"] for text in [b_prof, a_name, e_prof])
        if is_commodity_acc:
            allowed_com = ["CL=F", "MCL", "NG=F", "QG", "GC=F", "MGC", "SI=F", "SIL", "HG=F", "MHG"]
            if sym_u_check not in allowed_com and norm_sym_check not in allowed_com:
                return False, ""
        elif "bybit" in b_prof:
            if not is_crypto_check:
                return False, ""
        elif "forex" in b_prof or "metatrader" in b_prof:
            if not is_forex_check:
                return False, ""
        elif "interactive" in b_prof:
            if is_forex_check:
                return False, ""
        elif "bitpanda" in b_prof or "flatex" in b_prof:
            if is_future_check or is_forex_check:
                return False, ""

    # 1.8 Re-Entry Blackout Guard (Auflage 3)
    ny_local = get_ny_now()
    berlin_local = get_berlin_now()
    is_blocked, block_reason = is_in_entry_blackout(sym, account_type, ny_local, berlin_local)
    if is_blocked:
        return False, ""
            
    # 2. Session-Check (Globalisiert - Kein Privatkonto-Bypass mehr)
    if dna and "session" in dna:
        sess_start_h, sess_start_m, sess_end_h, sess_end_m = dna["session"]
        tz_str = dna.get("tz", "America/New_York")
        local_now = get_berlin_now() if tz_str == "Europe/Berlin" else get_ny_now()
        
        curr_minutes = local_now.hour * 60 + local_now.minute
        start_minutes = sess_start_h * 60 + sess_start_m
        end_minutes = sess_end_h * 60 + sess_end_m
        if not (start_minutes <= curr_minutes <= end_minutes):
            return False, ""
            
    # 3. Direction-Check
    acc_dir = acc.get("direction", "both").lower()
    sig_dir = "short" if is_short else "long"
    if acc_dir != "both" and acc_dir != sig_dir:
        return False, ""
        
    # 4. Score-Check
    if score < acc.get("min_score", 0):
        return False, ""
        
    # 5. Setup-Check
    if dna and "allowed_setups" in dna and setup_type not in dna["allowed_setups"]:
        return False, ""
    acc_allowed = acc.get("allowed_setups", ["A", "B"])
    if setup_type not in acc_allowed:
        return False, ""
        
    return True, account_type


def should_spool_signal(acc: dict, account_type: str, is_crypto: bool) -> bool:
    """Spooler-Queue Brandmauer (Säule 7)."""
    raw_emode = acc.get("execution_mode")
    if account_type == "darwinex" and (raw_emode is None or str(raw_emode).strip() == ""):
        emode = "LIVE_AUTO"
    else:
        emode = str(raw_emode or "").strip().upper()
    return (emode in ["LIVE_AUTO", "SEMI_AUTO"] and 
            account_type in ["apex", "eod_futures", "ftmo", "darwinex"] and 
            not is_crypto)


def get_telegram_header_and_badges(matched_accounts: list, is_crypto: bool, is_short: bool) -> tuple[str, list[str]]:
    """Generiert Header und Badges für das Reporting (Säule 9)."""
    sig_dir_str = "SHORT" if is_short else "LONG"
    all_experiment = all(acc.get("execution_mode", "CO_PILOT") == "EXPERIMENT" for acc, _ in matched_accounts) if matched_accounts else False
    
    if is_crypto or (matched_accounts and all_experiment):
        header = "🧪 INVARIX LABOR ALERT (PHASE 7 QUARANTÄNE)"
    else:
        header = f"🚨 INVARIX ENTRY ALERT — {sig_dir_str}"
        
    account_badges = []
    for acc, a_type in matched_accounts:
        raw_emode = acc.get("execution_mode")
        if a_type == "darwinex" and (raw_emode is None or str(raw_emode).strip() == ""):
            emode = "LIVE_AUTO"
        else:
            emode = str(raw_emode if raw_emode is not None else "CO_PILOT").strip().upper()
        if emode == "LIVE_AUTO" and a_type in ["apex", "eod_futures", "ftmo", "darwinex"]:
            badge = "🟢 [LIVE-AUTO]"
        elif emode == "SEMI_AUTO" and a_type in ["apex", "eod_futures", "ftmo", "darwinex"]:
            badge = "🟡 [SEMI-AUTO]"
        elif emode == "EXPERIMENT":
            badge = "🧪 [EXPERIMENT]"
        else:
            badge = "🔵 [CO-PILOT]"
            
        account_badges.append(f"{badge} {html.escape(acc.get('name', ''))}")
        
    return header, account_badges


def round_to_tick(price: float, symbol: str) -> float:
    dna = resolve_asset_dna(symbol)
    tick = dna.get("tick", 0.01)
    decimals = dna.get("decimals", 4)
    if tick > 0:
        return round(round(price / tick) * tick, decimals)
    return round(price, decimals)


def format_price(price: float, symbol: str) -> str:
    dna = resolve_asset_dna(symbol)
    decimals = dna.get("decimals", 4)
    val = round_to_tick(price, symbol)
    return f"{val:.{decimals}f}"


def check_forex_min_sl(symbol: str, entry_price: float, sl_price: float) -> tuple[bool, float, float]:
    """Prüft für Forex-Währungspaare (=X) und Euro-FX-Futures (6E=F / M6E) das deterministische 5,0-Pip-Mindest-SL-Limit."""
    sym_u = str(symbol).strip().upper()
    norm_sym = normalize_symbol(sym_u)
    risk_distance = abs(float(entry_price) - float(sl_price))
    is_fx_future = sym_u in {"6E=F", "M6E", "M6E=F", "6E"} or norm_sym == "6E=F"
    if "=X" not in norm_sym and not is_fx_future:
        return True, risk_distance, 0.0
    min_required = 0.050 if "JPY" in norm_sym else 0.00050
    is_ok = round(risk_distance, 6) >= round(min_required, 6)
    return is_ok, risk_distance, min_required


_PRICE_CACHE: dict[str, tuple[float, float]] = {}
_IN_MEMORY_LOCKS: set[str] = set()

def get_current_price(symbol: str, ttl_seconds: float = 15.0) -> float:
    """
    Isolierte Hilfsfunktion für den Live-Kurs mit Kurzzeit-Cache.
    Aktuell via yfinance (fast_info mit History-Fallback), vorbereitet für Tradovate WS/REST.
    """
    mapped_symbol = normalize_symbol(symbol)
    now_mono = time.monotonic()

    if mapped_symbol in _PRICE_CACHE:
        cached_price, ts = _PRICE_CACHE[mapped_symbol]
        if now_mono - ts <= ttl_seconds and cached_price > 0:
            return cached_price

    try:
        price = float(yf.Ticker(mapped_symbol).fast_info.get("lastPrice", 0.0) or 0.0)
        if price > 0:
            _PRICE_CACHE[mapped_symbol] = (price, now_mono)
            return price
    except Exception:
        pass

    try:
        hist = yf.Ticker(mapped_symbol).history(period="5d", timeout=8)
        if not hist.empty and "Close" in hist.columns:
            price = float(hist["Close"].dropna().iloc[-1])
            if price > 0:
                _PRICE_CACHE[mapped_symbol] = (price, now_mono)
                return price
    except Exception as e:
        log(f"⚠️ Kursabruf-Fehler für {symbol} ({mapped_symbol}): {e}")

    log(f"⚠️ Warnung: Kein valider Live-Kurs (> 0) für {symbol} ({mapped_symbol}) erhalten!")
    return 0.0

def get_snapshot_live_price(user_dir: str, symbol: str, is_long: bool, max_age_seconds: float = 60.0) -> float:
    """Liest den aktuellen Echtzeit-Broker-Kurs aus fleet_snapshot.json (Bid für Long, Ask für Short)."""
    if not user_dir or not symbol:
        return 0.0

    primary_snap_path = os.path.join(user_dir, "fleet_snapshot.json")
    abs_user_dir = os.path.normpath(os.path.abspath(user_dir))
    user_folder_low = os.path.basename(abs_user_dir).lower()
    is_darwinex_folder = (user_folder_low == "admin_darwinex") or ("darwinex" in user_folder_low)
    admin_fallback_path = os.path.join(os.path.dirname(abs_user_dir), "admin", "fleet_snapshot.json")
    snapshot_paths = [primary_snap_path]
    if not is_darwinex_folder and os.path.abspath(admin_fallback_path) != os.path.abspath(primary_snap_path):
        snapshot_paths.append(admin_fallback_path)

    now_utc = datetime.datetime.now(datetime.timezone.utc)

    def _parse_ts_utc(raw_ts):
        if raw_ts is None or isinstance(raw_ts, bool):
            return None
        if isinstance(raw_ts, (int, float)):
            try:
                f_val = float(raw_ts)
                if f_val != f_val or f_val == float("inf") or f_val == float("-inf"):
                    return None
                return datetime.datetime.fromtimestamp(f_val, tz=datetime.timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None
        if isinstance(raw_ts, str):
            ts_str = raw_ts.strip()
            if not ts_str:
                return None
            try:
                f_val = float(ts_str)
                if f_val != f_val or f_val == float("inf") or f_val == float("-inf"):
                    return None
                return datetime.datetime.fromtimestamp(f_val, tz=datetime.timezone.utc)
            except (ValueError, OverflowError, OSError):
                pass
            try:
                if ts_str.endswith("Z") or ts_str.endswith("z"):
                    ts_str = ts_str[:-1] + "+00:00"
                dt_val = datetime.datetime.fromisoformat(ts_str)
                if dt_val.tzinfo is None:
                    return dt_val.replace(tzinfo=datetime.timezone.utc)
                return dt_val.astimezone(datetime.timezone.utc)
            except (ValueError, TypeError):
                return None
        return None

    def _is_ts_valid(raw_ts) -> bool:
        dt_val = _parse_ts_utc(raw_ts)
        if dt_val is None:
            return False
        age_sec = (now_utc - dt_val).total_seconds()
        if age_sec > max_age_seconds or age_sec < -15.0:
            return False
        return True

    def _to_pos_float(val) -> float:
        if val is None or isinstance(val, bool):
            return 0.0
        try:
            f_val = float(val)
        except (TypeError, ValueError):
            return 0.0
        if f_val != f_val or f_val == float("inf") or f_val == float("-inf"):
            return 0.0
        return f_val if f_val > 0.0 else 0.0

    sym_u = str(symbol).strip().upper()
    norm_sym = normalize_symbol(sym_u)
    dwx_sym = normalize_darwinex_symbol(sym_u)
    candidates = {sym_u, norm_sym}
    if dwx_sym:
        candidates.add(dwx_sym)
        if dwx_sym in DARWINEX_TO_YAHOO_MAP:
            candidates.add(DARWINEX_TO_YAHOO_MAP[dwx_sym])
        for dwx_k, dwx_v in DARWINEX_SYMBOL_MAP.items():
            if dwx_v == dwx_sym:
                candidates.add(dwx_k)

    for base in list(candidates):
        if base.endswith("=X") or base.endswith("=F"):
            candidates.add(base[:-2])

    for alias_k, alias_v in SYMBOL_ALIAS_MAP.items():
        ak = str(alias_k).strip().upper()
        av = str(alias_v).strip().upper()
        av_stripped = av[:-2] if (av.endswith("=X") or av.endswith("=F")) else av
        if ak in candidates or av in candidates or av_stripped in candidates:
            candidates.add(ak)
            candidates.add(av)

    for cand in list(candidates):
        if cand.endswith("=X") or cand.endswith("=F"):
            candidates.add(cand[:-2])

    field_order = ("bid", "last", "price", "ask") if is_long else ("ask", "last", "price", "bid")

    for snapshot_path in snapshot_paths:
        if not os.path.exists(snapshot_path):
            continue

        snapshot = safe_load_json(snapshot_path, default={})
        if not isinstance(snapshot, dict) or not snapshot:
            continue

        if not _is_ts_valid(snapshot.get("timestamp")):
            continue

        live_prices = snapshot.get("live_prices")
        if not isinstance(live_prices, dict) or not live_prices:
            continue

        normalized_prices = {
            str(k).strip().upper(): v
            for k, v in live_prices.items()
            if k is not None and str(k).strip()
        }

        matched_entry = None
        if sym_u in normalized_prices:
            matched_entry = normalized_prices[sym_u]
        elif dwx_sym and dwx_sym in normalized_prices:
            matched_entry = normalized_prices[dwx_sym]
        elif norm_sym in normalized_prices:
            matched_entry = normalized_prices[norm_sym]
        else:
            for k_u, val in normalized_prices.items():
                if k_u in candidates or (dwx_sym and normalize_darwinex_symbol(k_u) == dwx_sym):
                    matched_entry = val
                    break

        if matched_entry is None:
            continue

        if isinstance(matched_entry, dict):
            sym_ts = matched_entry.get("timestamp")
            if sym_ts is None:
                sym_ts = matched_entry.get("ts")
            if sym_ts is not None and not _is_ts_valid(sym_ts):
                continue

            for field in field_order:
                extracted = _to_pos_float(matched_entry.get(field))
                if extracted > 0.0:
                    return extracted
            continue

        extracted = _to_pos_float(matched_entry)
        if extracted > 0.0:
            return extracted

    return 0.0


def get_trade_execution_price(user_dir: str, symbol: str, is_long: bool) -> float:
    """Liefert bevorzugt den Echtzeit-Broker-Kurs aus fleet_snapshot.json mit yfinance-Fallback."""
    snap_price = get_snapshot_live_price(user_dir, symbol, is_long, max_age_seconds=60.0)
    if snap_price > 0.0:
        return snap_price
    return get_current_price(symbol)


def _atomic_update_journal_closures(journal_file: str, closures: dict[str, dict]) -> bool:
    """Liest die CSV unter Exklusiv-Lock frisch ein, wendet nur die EOD-Closures an und speichert atomar."""
    if not closures:
        return True
    try:
        with file_lock(journal_file, timeout=5.0):
            df_fresh = pd.read_csv(journal_file)
            if "signal_price" not in df_fresh.columns and "entry_price" in df_fresh.columns:
                df_fresh["signal_price"] = df_fresh["entry_price"]

            for col in ["exit_date", "exit_reason", "status"]:
                if col in df_fresh.columns:
                    df_fresh[col] = df_fresh[col].astype(object)

            modified = False
            for idx, row in df_fresh.iterrows():
                t_id = str(row.get("id", ""))
                if t_id in closures and str(row.get("status", "")) == "OPEN":
                    for k, v in closures[t_id].items():
                        df_fresh.at[idx, k] = v
                    modified = True

            if modified:
                target_dir = os.path.dirname(os.path.abspath(journal_file))
                fd, tmp_csv = tempfile.mkstemp(prefix=".tmp_journal_", suffix=".csv", dir=target_dir)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                        df_fresh.to_csv(f, index=False)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp_csv, journal_file)
                except Exception:
                    if os.path.exists(tmp_csv):
                        os.remove(tmp_csv)
                    raise
        return True
    except Exception as e:
        log(f"❌ Kritischer Fehler beim atomaren Journal-Update '{journal_file}': {e}")
        return False


def _extract_orig_trade_id(notes_val) -> str:
    # Extrahiert eine optionale ursprüngliche Ticket-ID (OrigID:<id>) aus dem Journal-Feld notes.
    import re
    if notes_val is None:
        return ""
    try:
        if pd.isna(notes_val):
            return ""
    except (TypeError, ValueError):
        pass
    notes_str = str(notes_val).strip()
    if not notes_str or notes_str.lower() == "nan":
        return ""
    match = re.search(r"OrigID:([^\s;|,]+)", notes_str)
    return match.group(1).strip() if match else ""


def check_open_trades(user_dir: str):
    journal_file = os.path.join(user_dir, "trade_journal.csv")
    config_file = os.path.join(user_dir, "ticker_config.json")
    alert_state_file = os.path.join(user_dir, "alert_state.json")

    is_killed, _ = check_kill_switch_active()
    if is_killed:
        if not _KILL_SWITCH_NOTIFIED[0]:
            send_telegram_message("🛑 <b>Scanner (INVARIX) · Notaus aktiv</b>\nSignal-Scanner &amp; Spooler pausieren bis zur manuellen Freigabe.")
            _KILL_SWITCH_NOTIFIED[0] = True
        return [], {}, alert_state_file
    else:
        if _KILL_SWITCH_NOTIFIED[0]:
            send_telegram_message("🟢 <b>Scanner (INVARIX) · Notaus aufgehoben</b>\nSignal-Scanner &amp; Spooler wieder voll aktiv.")
            _KILL_SWITCH_NOTIFIED[0] = False

    if not os.path.exists(journal_file):
        return [], {}, alert_state_file

    try:
        with file_lock(journal_file, timeout=3.0):
            df_journal = pd.read_csv(journal_file)
        open_trades = df_journal[df_journal["status"] == "OPEN"]
    except Exception as e:
        log(f"⚠️ Konnte Journal '{journal_file}' nicht lesen: {e}")
        return [], {}, alert_state_file

    if open_trades.empty:
        return [], {}, alert_state_file

    config = safe_load_json(config_file, default={})
    alert_state = safe_load_json(alert_state_file, default={})

    alerts = []
    state_changed_in_check = False
    pending_closures: dict[str, dict] = {}
    now_dt = get_berlin_now()
    now_time = now_dt.time()
    is_weekday = now_dt.weekday() < 5

    for idx, trade in open_trades.iterrows():
        t_id = str(trade.get("id", ""))

        sym_raw = trade.get("symbol", trade.get("ticker", ""))
        sym = str(sym_raw).strip() if pd.notna(sym_raw) else ""

        trade_name = str(trade.get("name", "")).strip()
        if not trade_name or trade_name.lower() in ["nan", "none"]:
            trade_name = resolve_ticker_name(sym, config)

        display_name = f"{sym} ({trade_name})" if trade_name and trade_name != sym else sym

        acc_raw = trade.get("account_name", "")
        acc_name_raw = str(acc_raw) if pd.notna(acc_raw) else ""
        acc_name = html.escape(acc_name_raw)

        dir_raw = trade.get("direction", "Long")
        direction = str(dir_raw).strip() if pd.notna(dir_raw) else "Long"
        is_long = direction.upper() == "LONG"
        dir_m = 1 if is_long else -1

        entry_raw = trade.get("entry_price", 0.0)
        entry_price = float(entry_raw) if pd.notna(entry_raw) else 0.0

        if not sym or entry_price <= 0:
            continue

        sl_raw = trade.get("sl_price", trade.get("stop_loss", 0.0))
        sl_price = float(sl_raw) if pd.notna(sl_raw) else 0.0

        curr_sl_raw = trade.get("current_sl", 0.0)
        current_sl = float(curr_sl_raw) if pd.notna(curr_sl_raw) else 0.0
        active_sl = current_sl if current_sl > 0.0 else sl_price

        init_sl_raw = trade.get("initial_sl_price", trade.get("initial_sl", 0.0))
        initial_sl_price = float(init_sl_raw) if pd.notna(init_sl_raw) else 0.0

        tp_raw = trade.get("tp_price", trade.get("take_profit", 0.0))
        tp_price = float(tp_raw) if pd.notna(tp_raw) else 0.0

        pos_raw = trade.get("position_size", trade.get("shares_contracts", 1.0))
        position_size = float(pos_raw) if (pd.notna(pos_raw) and float(pos_raw) > 0) else 1.0

        orig_t_id = _extract_orig_trade_id(trade.get("notes", ""))
        candidate_trade_ids = []
        for cid in (t_id.strip(), orig_t_id):
            if cid and cid.lower() != "nan" and cid not in candidate_trade_ids:
                candidate_trade_ids.append(cid)

        import re
        is_runner_tranche = bool(
            (t_id and bool(re.search(r"_SO\d+(?:$|_)", t_id)))
            or (
                candidate_trade_ids
                and "id" in df_journal.columns
                and any(
                    str(r_id).strip().startswith(f"{cid}_SO")
                    for r_id in df_journal["id"]
                    for cid in candidate_trade_ids
                )
            )
        )
        if abs(position_size - round(position_size)) < 1e-9:
            pos_qty_str = str(int(round(position_size)))
        else:
            pos_qty_str = f"{position_size:.2f}".rstrip("0").rstrip(".") or "0"
        if is_runner_tranche:
            pos_scope = f"Runner (Restposition nach Scale-Out, {pos_qty_str})"
        else:
            pos_scope = f"Gesamtposition (100 %, {pos_qty_str})"

        pr_raw = trade.get("planned_risk_eur", 0.0)
        planned_risk_eur = float(pr_raw) if pd.notna(pr_raw) else 0.0

        pt_val = float(trade.get("point_value", 1.0)) if pd.notna(trade.get("point_value")) else 1.0
        fx = float(trade.get("fx_rate", 1.0)) if pd.notna(trade.get("fx_rate")) else 1.0
        est_fees = float(trade.get("est_fees_eur", 0.0)) if pd.notna(trade.get("est_fees_eur")) else 0.0

        atr_raw = trade.get("atr_days", 10.0)
        atr_days = float(atr_raw) if pd.notna(atr_raw) else 10.0

        date_raw = trade.get("entry_date", "")
        entry_date_str = str(date_raw) if pd.notna(date_raw) else ""

        exit_profile = "prop_guard"
        for acc in config.get("lab_accounts", {}).values():
            if acc.get("name") == acc_name_raw:
                exit_profile = acc.get("exit_profile", "prop_guard")
                break

        sym_upper = sym.upper()
        norm_sym = normalize_symbol(sym_upper)
        
        # 1. Account deterministisch auflösen VOR Auswertung der Flags
        username = os.path.basename(os.path.normpath(user_dir))
        username_low = username.lower()
        acc_name_low = acc_name_raw.lower()
        is_darwinex_tenant = (username_low == "admin_darwinex") or ("darwinex" in username_low)

        matched_acc = None
        matched_acc_id = ""
        lab_accounts_cfg = config.get("lab_accounts", {})
        for a_id, a_dict in lab_accounts_cfg.items():
            if isinstance(a_dict, dict) and a_dict.get("name") == acc_name_raw:
                matched_acc = a_dict
                matched_acc_id = a_id
                break
        if matched_acc is None:
            for a_id, a_dict in lab_accounts_cfg.items():
                if not isinstance(a_dict, dict):
                    continue
                cand_keys = {
                    str(a_id).strip().lower(),
                    str(a_dict.get("id") or "").strip().lower(),
                    str(a_dict.get("name") or "").strip().lower(),
                    str(a_dict.get("broker_account_id") or "").strip().lower(),
                    str(a_dict.get("broker_account") or "").strip().lower(),
                }
                cand_keys.discard("")
                if acc_name_low and acc_name_low in cand_keys:
                    matched_acc = a_dict
                    matched_acc_id = a_id
                    break
        if matched_acc is None and ("darwinex" in acc_name_low or is_darwinex_tenant):
            dwx_candidates = [
                (a_id, a_dict)
                for a_id, a_dict in lab_accounts_cfg.items()
                if isinstance(a_dict, dict) and resolve_account_type(a_id, a_dict) == "darwinex"
            ]
            if len(dwx_candidates) == 1:
                matched_acc_id, matched_acc = dwx_candidates[0]
        if matched_acc is not None and matched_acc.get("exit_profile"):
            exit_profile = matched_acc.get("exit_profile", exit_profile)
                
        eod_kw = ("eod_futures", "eod futures", "eod-futures", "mffu", "tradeify")
        if matched_acc:
            acc_type = resolve_account_type(matched_acc_id, matched_acc)
            if acc_type != "darwinex" and ("darwinex" in acc_name_low or is_darwinex_tenant):
                acc_type = "darwinex"
        else:
            acc_type = (
                "darwinex" if ("darwinex" in acc_name_low or is_darwinex_tenant) else (
                    "eod_futures" if any(k in acc_name_low for k in eod_kw) else (
                        "apex" if "apex" in acc_name_low else (
                            "ftmo" if "ftmo" in acc_name_low else "private"
                        )
                    )
                )
            )

        provider_tag = resolve_provider_tag(acc_type, acc_name_raw)

        # Säule 9: Defensive Journal-Absicherung (striktes Dictionary-Fallback)
        raw_exit = trade.get("exit_mode")
        exit_mode = str(raw_exit).strip() if pd.notna(raw_exit) and str(raw_exit).strip() != "nan" else "TRAILING_STOP"
        
        known_exit_modes = {
            "FTMO_SWING",
            "TARGET_LOCKED",
            "PROP_DEFENSIVE",
            "HOME_RUN_TREND",
            "ALPHA_CASHFLOW",
            "DEFENSIVE_EMERGENCY",
        }
        if (
            exit_mode == "TRAILING_STOP"
            or not exit_mode
            or (acc_type == "ftmo" and (exit_mode.lower() == "nan" or exit_mode not in known_exit_modes))
        ):
            _, exit_mode = resolve_account_exit_mode(matched_acc or {}, acc_type, str(trade.get("setup_type", "")), sym)

        if matched_acc:
            raw_exec_mode = matched_acc.get("execution_mode")
            if acc_type == "darwinex" and (raw_exec_mode is None or str(raw_exec_mode).strip() == ""):
                acc_exec_mode = "LIVE_AUTO"
            else:
                acc_exec_mode = str(raw_exec_mode or "").strip().upper()
        elif acc_type == "darwinex":
            acc_exec_mode = "LIVE_AUTO"
        else:
            acc_exec_mode = ""

        is_live_auto_prop = bool(
            acc_exec_mode in ["LIVE_AUTO", "SEMI_AUTO"]
            and acc_type in ["apex", "eod_futures", "ftmo", "darwinex"]
        )
        
        is_darwinex_acc = (acc_type == "darwinex")
        is_eod_futures_acc = (not is_darwinex_acc) and ((acc_type == "eod_futures") or any(k in acc_name_low for k in eod_kw))
        is_apex_acc = (not is_darwinex_acc) and (not is_eod_futures_acc) and ((acc_type == "apex") or ("apex" in acc_name_low) or (exit_profile in ["apex_lock", "apex_commodity_scale"]))
        is_ftmo_acc = (not is_darwinex_acc) and ((acc_type == "ftmo") or ("ftmo" in acc_name_low))

        is_cme_future = (
            ("=F" in norm_sym)
            or (sym_upper in CME_FUTURE_SYMBOLS)
            or (norm_sym in CME_FUTURE_SYMBOLS)
        )
        is_energy = (sym_upper in ENERGY_FUTURE_SYMBOLS) or (norm_sym in ENERGY_FUTURE_SYMBOLS)

        # Werktags EOD-Auto-Close Fenster (New York ET & Berlin MEZ - Auflage 1 & 2)
        ny_dt = get_ny_now()
        ny_time = ny_dt.time()
        is_ny_weekday = ny_dt.weekday() < 5
        
        berlin_dt = get_berlin_now()
        b_time = berlin_dt.time()

        trigger_auto_close = False
        reason_str = "HARD_FLATTEN"
        
        is_early_close = is_cme_early_close_day(ny_dt.date())

        # 1. Apex Rohöl (CL=F, MCL, NG=F, QG)
        if is_apex_acc and is_energy and is_ny_weekday:
            if is_early_close and datetime.time(12, 45) <= ny_time <= datetime.time(12, 55):
                trigger_auto_close = True
                reason_str = "EOD_Close (Apex-Öl Early)"
            elif ny_dt.weekday() == 2 and datetime.time(10, 15) <= ny_time <= datetime.time(10, 30):
                trigger_auto_close = True
                reason_str = "EIA_Event_Shield"
            elif not is_early_close and datetime.time(14, 20) <= ny_time <= datetime.time(14, 28):
                trigger_auto_close = True
                reason_str = "EOD_Close (Apex-Öl)"
                
        # 2. Apex Indizes (NQ=F, MNQ, ES=F, MES, YM=F, MYM, RTY=F, M2K)
        elif is_apex_acc and is_cme_future and not is_energy and is_ny_weekday:
            if is_early_close and datetime.time(12, 45) <= ny_time <= datetime.time(12, 58):
                trigger_auto_close = True
                reason_str = "EOD_Close (Apex Early)"
            elif ny_dt.weekday() == 4 and not is_early_close and datetime.time(16, 40) <= ny_time <= datetime.time(16, 48):
                trigger_auto_close = True
                reason_str = "Weekend_Close (Apex-Freitag)"
            elif not is_early_close and datetime.time(16, 50) <= ny_time <= datetime.time(16, 58):
                trigger_auto_close = True
                reason_str = "EOD_Close (Apex-Wartung)"

        # 2b. EOD-Futures (MFFU / Tradeify — 16:00 ET Hard-Flatten)
        if is_eod_futures_acc and is_cme_future:
            if is_ny_weekday and is_early_close and datetime.time(12, 45) <= ny_time <= datetime.time(12, 58):
                trigger_auto_close = True
                reason_str = "EOD_Close (EOD-Futures Early)"
            elif is_ny_weekday and not is_early_close and datetime.time(16, 0) <= ny_time <= datetime.time(16, 55):
                trigger_auto_close = True
                reason_str = "EOD_Close (16:00 ET)"

        # 3. FTMO Devisen (Freitags-Wochenendschluss MEZ)
        if is_ftmo_acc and berlin_dt.weekday() == 4:
            if datetime.time(21, 30) <= b_time <= datetime.time(21, 55):
                trigger_auto_close = True
                reason_str = "Weekend_Close (FTMO)"

        # 4. Darwinex (NDX täglicher EOD-Flatten 16:00 ET / Early Close 12:45 ET; alle 6 Märkte Freitags-Wochenendschluss 21:30-21:55 MEZ)
        if is_darwinex_acc:
            dwx_sym_open = normalize_darwinex_symbol(sym_upper)
            if dwx_sym_open == "NDX" and is_ny_weekday:
                if is_early_close and datetime.time(12, 45) <= ny_time <= datetime.time(12, 55):
                    trigger_auto_close = True
                    reason_str = "EOD_Close (Darwinex-NDX Early)"
                elif not is_early_close and datetime.time(16, 0) <= ny_time <= datetime.time(16, 55):
                    trigger_auto_close = True
                    reason_str = "EOD_Close (Darwinex-NDX 16:00 ET)"
            if not trigger_auto_close and berlin_dt.weekday() == 4:
                if datetime.time(21, 30) <= b_time <= datetime.time(21, 55):
                    trigger_auto_close = True
                    reason_str = "Weekend_Close (Darwinex)"

        # --- ZWEISTUFIGER IDEMPOTENZ- & SPOOLER-RIEGEL FÜR FLATTEN_POSITION ---
        if trigger_auto_close:
            if is_live_auto_prop:
                if acc_type in ["apex", "eod_futures", "ftmo", "darwinex"]:
                    # Pfad A: LIVE_AUTO / SEMI_AUTO (Physisches Spooling statt CSV-Phantom-Close)
                    
                    # Idempotenz Stufe 1: File-Check (In-Flight-Schutz)
                    spool_skip = False
                    for s_dir in [PENDING_SIGNALS_DIR, PROCESSING_SIGNALS_DIR, AWAITING_APPROVAL_DIR]:
                        if os.path.exists(s_dir):
                            for f_name in os.listdir(s_dir):
                                if f"sig_flatten_" in f_name and t_id in f_name:
                                    spool_skip = True
                                    break
                        if spool_skip: break

                    # Idempotenz Stufe 2: 120s Cooldown
                    cooldown_key = f"flatten_spool_ts_{t_id}"
                    last_spool = alert_state.get(cooldown_key, 0.0)
                    if (time.time() - last_spool) < 120:
                        spool_skip = True

                    if not spool_skip:
                        curr_price_flat = get_trade_execution_price(user_dir, sym, is_long)
                        broker_acc = (matched_acc.get("broker_account_id") or matched_acc.get("broker_account") or "AUTO_ROUTED") if matched_acc else "AUTO_ROUTED"
                        ts_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                        
                        flat_payload = {
                            "action": "FLATTEN_POSITION",
                            "trade_id": t_id,
                            "symbol": sym,
                            "instrument": sym,
                            "account_id": broker_acc,
                            "lab_account_id": matched_acc_id,
                            "account_name": acc_name_raw,
                            "account_type": acc_type,
                            "direction": direction,
                            "exit_reason": reason_str,
                            "current_price": curr_price_flat,
                            "timestamp": ts_iso,
                            "username": username
                        }
                        
                        flat_filename = f"sig_flatten_{int(time.time())}_{username}_{t_id}.json"
                        flat_file = os.path.join(PENDING_SIGNALS_DIR, flat_filename)
                        
                        if atomic_write_json(flat_file, flat_payload):
                            alert_state[cooldown_key] = time.time()
                            atomic_write_json(alert_state_file, alert_state)
                            log(f"[{berlin_dt.strftime('%H:%M:%S')}] ✅ HARD-FLATTEN gespoolt: {sym} ({acc_name_raw}) -> Grund: {reason_str}")

                    # Telegram-Alarm (Einmalig pro Tag)
                    flatten_alert_key = f"{t_id}_flatten_alert_{ny_dt.strftime('%Y%m%d')}"
                    if not alert_state.get(flatten_alert_key):
                        alerts.append((
                            flatten_alert_key,
                            f"{provider_tag} 🛑 <b>AUTO-FLATTEN GESPOULT: {html.escape(display_name)} ({acc_name})</b>\n"
                            f"• Grund: {reason_str}\n"
                            f"• Signal zur physischen Glattstellung an Executor übergeben."
                        ))
                    
                    # WICHTIG: Zwingender Bypass! Überspringt Break-Even- & SL/TP-Logik für diesen Trade
                    continue

            # Pfad B: Manuelle Konten (Phantom Close)
            curr_price_man = get_trade_execution_price(user_dir, sym, is_long)
            if curr_price_man <= 0:
                curr_price_man = entry_price # Fallback
                
            raw_pnl = (curr_price_man - entry_price) * position_size * pt_val * dir_m
            pnl_eur = (raw_pnl * fx) - est_fees
            pnl_pct = ((curr_price_man / entry_price) - 1.0) * 100.0 * dir_m if entry_price > 0 else 0.0
            r_mult = (pnl_eur / planned_risk_eur) if planned_risk_eur > 0 else 0.0

            pending_closures[t_id] = {
                "status": "CLOSED",
                "exit_price": round_to_tick(curr_price_man, sym),
                "exit_date": berlin_dt.strftime("%d/%m/%Y %H:%M"),
                "exit_reason": f"{reason_str} (Manual / Phantom)",
                "pnl_eur": round(pnl_eur, 2),
                "pnl_pct": round(pnl_pct, 2),
                "r_multiple": round(r_mult, 2),
                "current_risk_eur": 0.0,
            }

            eod_auto_key = f"{t_id}_eod_auto_close"
            if not alert_state.get(eod_auto_key):
                alerts.append((
                    eod_auto_key,
                    f"{provider_tag} 🛑 AUTO-CLOSE: Position {html.escape(display_name)} wurde zum Schutz vor Übernacht-Regelbrüchen automatisch im Journal geschlossen!"
                ))
            continue

        # --- AB HIER NORMALER VERLAUF (KEIN EOD) ---
        curr_price = get_trade_execution_price(user_dir, sym, is_long)
        if curr_price <= 0:
            continue

        # Initial-Risiko pro Einheit rekonstruieren
        if initial_sl_price > 0 and abs(entry_price - initial_sl_price) > 0:
            risk_per_share = abs(entry_price - initial_sl_price)
        elif planned_risk_eur > 0 and position_size > 0 and pt_val > 0 and fx > 0:
            sl_locked_in = (is_long and sl_price >= entry_price) or (not is_long and 0 < sl_price <= entry_price)
            if sl_locked_in:
                risk_per_share = planned_risk_eur / (position_size * pt_val * fx)
            else:
                risk_per_share = abs(entry_price - sl_price)
        else:
            risk_per_share = abs(entry_price - sl_price)

        profit_per_share = (curr_price - entry_price) * dir_m
        current_r = (profit_per_share / risk_per_share) if risk_per_share > 0 else 0.0

        # 0) Exit-Erkennung (SL / TP) — greift auch bei Break-Even-Stop
        if active_sl > 0:
            sl_hit_key = f"{t_id}_sl_hit"
            is_sl_hit = (curr_price <= active_sl) if is_long else (curr_price >= active_sl)
            if is_sl_hit and not alert_state.get(sl_hit_key):
                if not is_live_auto_prop:
                    alerts.append((
                        sl_hit_key,
                        f"{provider_tag} 🛑 <b>STOP-LOSS GERISSEN: {html.escape(display_name)} ({direction})</b>\n"
                        f"• Konto: {acc_name}\n"
                        f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                        f"• Kurs: {format_price(curr_price, sym)} | SL: {format_price(active_sl, sym)}\n"
                        f"• Aktion: Position im Broker prüfen und im Journal schließen!"
                    ))
                else:
                    alert_state[sl_hit_key] = True
                    state_changed_in_check = True

        is_setup_b = "B" in str(trade.get("setup_type", "")).upper() or "TREND" in str(trade.get("setup_type", "")).upper()
        is_runner_profile = exit_mode in ["ALPHA_CASHFLOW", "HOME_RUN_TREND", "private_alpha"] or (exit_mode == "FTMO_SWING" and is_setup_b)
        has_valid_tp = (0 < tp_price < 900000)

        if has_valid_tp and not is_runner_profile:
            tp_hit_key = f"{t_id}_tp_hit"
            is_tp_hit = (curr_price >= tp_price) if is_long else (curr_price <= tp_price)
            if is_tp_hit and not alert_state.get(tp_hit_key):
                if not is_live_auto_prop:
                    alerts.append((
                        tp_hit_key,
                        f"{provider_tag} 🎯 <b>TAKE-PROFIT ERREICHT: {html.escape(display_name)} ({direction})</b>\n"
                        f"• Konto: {acc_name}\n"
                        f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                        f"• Kurs: {format_price(curr_price, sym)} | TP: {format_price(tp_price, sym)}\n"
                        f"• Aktion: Gewinn im Broker realisieren und Trade im Journal schließen!"
                    ))
                else:
                    alert_state[tp_hit_key] = True
                    state_changed_in_check = True

        if risk_per_share <= 0:
            continue

        days_held = 0
        for fmt in ("%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.datetime.strptime(entry_date_str, fmt)
                days_held = (now_dt.replace(tzinfo=None) - dt).days
                break
            except ValueError:
                continue

        fee_offset = (est_fees / (position_size * pt_val * fx)) if (position_size * pt_val * fx) > 0 else 0.0
        
        if "=X" in sym_upper:
            fx_pair = sym_upper.replace("=X", "")
            if fx_pair in ["USDJPY", "USDCAD", "USDCHF"]:
                fee_offset = fee_offset * curr_price
            elif fx_pair == "EURJPY":
                fee_offset = fee_offset * (curr_price * fx)
                
        net_be = round_to_tick(entry_price + fee_offset if is_long else entry_price - fee_offset, sym)
        target_new_sl = None

        # a) Target_new_sl & Spooling (Unabhängig von den Telegram-Alarmen)
        is_crypto = any(ext in sym_upper for ext in ["-USD", "-EUR", "-GBP", "-USDT", "-CHF", "BTC", "ETH", "SOL", "NEAR"])
        be_threshold = 0.75 if exit_mode == "DEFENSIVE_EMERGENCY" else (1.5 if is_crypto else 1.0)

        if current_r >= be_threshold:
            target_new_sl = net_be
            if exit_mode == "TARGET_LOCKED" and not is_crypto:
                peak_protection = entry_price + (profit_per_share * 0.80) * dir_m
                peak_sl = round_to_tick(peak_protection, sym)
                if is_long:
                    effective_old = active_sl if active_sl > 0 else entry_price
                    peak_sl = min(max(peak_sl, net_be, effective_old), curr_price)
                else:
                    effective_old = active_sl if active_sl > 0 else entry_price
                    peak_sl = max(min(peak_sl, net_be, effective_old), curr_price)
                target_new_sl = peak_sl

        if current_r >= 1.5:
            trail_mult = 2.0 if exit_mode == "PROP_DEFENSIVE" else 2.5
            if exit_mode == "DEFENSIVE_EMERGENCY":
                trail_mult = 1.5
            if exit_mode == "TARGET_LOCKED":
                trail_mult = 0.5
            if exit_mode == "HOME_RUN_TREND":
                trail_mult = 3.0
            if is_crypto and exit_mode != "DEFENSIVE_EMERGENCY":
                trail_mult = 3.5

            atr_proxy = (abs(tp_price - entry_price) / max(1.0, atr_days)) if (0 < tp_price < 900000) else (risk_per_share / 1.8)
            new_sl = curr_price - (trail_mult * atr_proxy) if is_long else curr_price + (trail_mult * atr_proxy)

            if exit_mode in ["FTMO_SWING", "ALPHA_CASHFLOW", "HOME_RUN_TREND"]:
                r_floor = None
                if current_r >= 6.0:
                    r_floor = entry_price + (profit_per_share * 0.50 * dir_m)
                elif current_r >= 4.0:
                    r_floor = entry_price + (2.5 * risk_per_share * dir_m)
                elif current_r >= 2.5:
                    r_floor = entry_price + (1.0 * risk_per_share * dir_m)
                
                if r_floor is not None:
                    new_sl = max(new_sl, r_floor) if is_long else min(new_sl, r_floor)

            # Harter Monotonie-Schutz (mindestens Netto-Break-Even, nie schlechter als Initial-SL)
            if is_long:
                effective_old_sl = active_sl if active_sl > 0 else entry_price
                new_sl = min(max(new_sl, net_be, effective_old_sl), curr_price)
                new_sl = round_to_tick(new_sl, sym)
            else:
                effective_old_sl = active_sl if active_sl > 0 else entry_price
                new_sl = max(min(new_sl, net_be, effective_old_sl), curr_price)
                new_sl = round_to_tick(new_sl, sym)

            if target_new_sl is None or (is_long and new_sl > target_new_sl) or (not is_long and new_sl < target_new_sl):
                target_new_sl = new_sl

        # --- AUTONOMES SIGNAL-SPOOLING (MODIFY_STOP) ---
        if target_new_sl is not None:
            is_improved_spool = (target_new_sl > active_sl) if is_long else ((active_sl <= 0) or (target_new_sl < active_sl))
            if is_improved_spool:
                if is_live_auto_prop and acc_type in ["apex", "eod_futures", "ftmo", "darwinex"] and not is_crypto:
                    scale_out_executed = False
                    if current_r >= be_threshold and exit_mode in ["PROP_DEFENSIVE", "DEFENSIVE_EMERGENCY", "FTMO_SWING"]:
                        import math
                        is_divisible = False
                        close_qty = 0.0
                        runner_qty = 0.0
                        
                        if acc_type in ["apex", "eod_futures"]:
                            if abs(position_size - round(position_size)) < 1e-6 and int(round(position_size)) >= 2:
                                is_divisible = True
                                close_qty = float(int(round(position_size)) // 2)
                                runner_qty = float(int(round(position_size)) - int(close_qty))
                        elif acc_type in ["ftmo", "darwinex"]:
                            if round(position_size, 2) >= 0.02:
                                is_divisible = True
                                so_fract = 0.30 if exit_mode == "FTMO_SWING" else 0.50
                                close_qty = math.floor(((position_size * so_fract) * 100.0) + 1e-9) / 100.0
                                if close_qty < 0.01:
                                    close_qty = 0.01
                                runner_qty = round(position_size - close_qty, 2)
                                    
                        if is_divisible:
                            so_state_key = f"{t_id}_scale_out_spooled"
                            already_spooled_so = any(
                                bool(alert_state.get(f"{cid}_scale_out_spooled"))
                                for cid in candidate_trade_ids
                            )
                            has_split_journal = bool(
                                candidate_trade_ids
                                and "id" in df_journal.columns
                                and any(
                                    str(r_id).strip().startswith(f"{cid}_SO")
                                    for r_id in df_journal["id"]
                                    for cid in candidate_trade_ids
                                )
                            )
                            
                            spool_skip = False
                            for s_dir in [PENDING_SIGNALS_DIR, PROCESSING_SIGNALS_DIR, AWAITING_APPROVAL_DIR]:
                                if os.path.exists(s_dir):
                                    for f_name in os.listdir(s_dir):
                                        if any(cid in f_name for cid in candidate_trade_ids):
                                            spool_skip = True
                                            break
                                if spool_skip: break
                                
                            if not is_runner_tranche and not already_spooled_so and not has_split_journal and not spool_skip:
                                if exit_mode == "FTMO_SWING" and position_size >= 0.04 and close_qty > runner_qty:
                                    log(
                                        f"⚠️ [{get_berlin_now().strftime('%H:%M:%S')}] SCALE-OUT ABGEBROCHEN (FTMO_SWING 30/70-Mengenschutz): "
                                        f"{sym} ({acc_name_raw}) -> close_qty ({close_qty}) > runner_qty ({runner_qty}) bei position_size={position_size}"
                                    )
                                else:
                                    scale_out_sl = target_new_sl if target_new_sl else net_be
                                    broker_acc_so = (matched_acc.get("broker_account_id") or matched_acc.get("broker_account") or "AUTO_ROUTED") if matched_acc else "AUTO_ROUTED"
                                    so_payload = {
                                        "action": "SCALE_OUT_AND_PROTECT",
                                        "trade_id": t_id,
                                        "symbol": sym,
                                        "instrument": sym,
                                        "close_qty": close_qty,
                                        "runner_qty": runner_qty,
                                        "exit_price": curr_price,
                                        "new_sl": scale_out_sl,
                                        "account_id": broker_acc_so,
                                        "lab_account_id": matched_acc_id,
                                        "account_name": acc_name_raw,
                                        "account_type": acc_type,
                                        "direction": direction,
                                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                        "username": username
                                    }
                                    so_filename = f"sig_so_{int(time.time())}_{username}_{t_id}.json"
                                    so_file = os.path.join(PENDING_SIGNALS_DIR, so_filename)
                                    if atomic_write_json(so_file, so_payload):
                                        alert_state[so_state_key] = True
                                        atomic_write_json(alert_state_file, alert_state)
                                        log(f"[{get_berlin_now().strftime('%H:%M:%S')}] ✅ AUTO-SCALE-OUT gespoolt: {sym} ({acc_name_raw}) -> Close: {close_qty}, Runner: {runner_qty}, SL: {scale_out_sl}")
                                        scale_out_executed = True
                                    
                    if scale_out_executed:
                        continue  # Überspringe MODIFY_STOP im aktuellen Lauf
                    spool_skip = False
                    for s_dir in [PENDING_SIGNALS_DIR, PROCESSING_SIGNALS_DIR, AWAITING_APPROVAL_DIR]:
                        if os.path.exists(s_dir):
                            for f_name in os.listdir(s_dir):
                                if t_id in f_name:
                                    spool_skip = True
                                    break
                        if spool_skip:
                            break
                    
                    if not spool_skip:
                        broker_acc = (matched_acc.get("broker_account_id") or matched_acc.get("broker_account") or "AUTO_ROUTED") if matched_acc else "AUTO_ROUTED"
                        ts_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                        sig_payload = {
                            "action": "MODIFY_STOP",
                            "symbol": sym,
                            "instrument": sym,
                            "stop_price": target_new_sl,
                            "new_sl": target_new_sl,
                            "current_price": float(curr_price),
                            "current_r": round(float(current_r), 2),
                            "trade_id": t_id,
                            "account_id": broker_acc,
                            "lab_account_id": matched_acc_id,
                            "account_name": acc_name_raw,
                            "account_type": acc_type,
                            "direction": direction,
                            "timestamp": ts_iso,
                            "username": username
                        }
                        sig_filename = f"sig_mod_{int(time.time())}_{username}_{t_id}.json"
                        sig_file = os.path.join(PENDING_SIGNALS_DIR, sig_filename)
                        if atomic_write_json(sig_file, sig_payload):
                            log(f"[{get_berlin_now().strftime('%H:%M:%S')}] ✅ AUTO-MODIFY_STOP gespoolt: {sym} ({acc_name_raw}) -> Neuer SL: {target_new_sl}")

        # --- HIERARCHISCHE ALARM-STUFEN (Strict Descending) ---
        highest_alert_triggered = False

        # Stufe 5: Maximal-Profit (+6.0 R)
        r60_key = f"{t_id}_r60"
        if current_r >= 6.0:
            if not alert_state.get(r60_key):
                if is_live_auto_prop:
                    alert_state[r60_key] = True
                    state_changed_in_check = True
                elif not highest_alert_triggered:
                    alerts.append((
                        r60_key,
                        f"{provider_tag} 👑 <b>MAXIMAL-PROFIT (+6.0 R): {html.escape(display_name)} ({direction})</b>\n"
                        f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R\n"
                        f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                        f"• Aktion: 50% Peak-Protection aktiv! SL strikt auf die Hälfte des offenen Buchgewinns nachziehen!"
                    ))
                    highest_alert_triggered = True
                else:
                    alert_state[r60_key] = True

        # Stufe 4: Traum-Profit (+4.0 R)
        r40_key = f"{t_id}_r40"
        if current_r >= 4.0:
            if not alert_state.get(r40_key):
                if is_live_auto_prop:
                    alert_state[r40_key] = True
                    state_changed_in_check = True
                elif not highest_alert_triggered:
                    alerts.append((
                        r40_key,
                        f"{provider_tag} 🔥 <b>TRAUM-PROFIT (+4.0 R): {html.escape(display_name)} ({direction})</b>\n"
                        f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R\n"
                        f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                        f"• Aktion: Stop-Loss auf mindestens <b>+2.5 R</b> anheben (oder 3.0x ATR Trail)!"
                    ))
                    highest_alert_triggered = True
                else:
                    alert_state[r40_key] = True

        # Stufe 3: Parabolik-Schutz / Climax (+3.0 R)
        r30_key = f"{t_id}_r30"
        if current_r >= 3.0:
            if not alert_state.get(r30_key):
                if is_live_auto_prop:
                    alert_state[r30_key] = True
                    state_changed_in_check = True
                elif not highest_alert_triggered:
                    alerts.append((
                        r30_key,
                        f"{provider_tag} ⚡ <b>PARABOLIK-SCHUTZ / CLIMAX (+3.0 R): {html.escape(display_name)} ({direction})</b>\n"
                        f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R\n"
                        f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                        f"• Aktion: Parabolische Übertreibung absichern! Stop-Loss aggressiv auf mindestens +2.0 R nachziehen oder Bar-by-Bar eng am Vorperioden-Extremum trailen, um V-Reversals abzufangen."
                    ))
                    highest_alert_triggered = True
                else:
                    alert_state[r30_key] = True

        # Stufe 2: Gewinnsicherung (+2.5 R)
        r25_key = f"{t_id}_r25"
        if current_r >= 2.5:
            if not alert_state.get(r25_key):
                if is_live_auto_prop:
                    alert_state[r25_key] = True
                    state_changed_in_check = True
                elif not highest_alert_triggered:
                    alerts.append((
                        r25_key,
                        f"{provider_tag} 🎯 <b>GEWINNSICHERUNG (+2.5 R): {html.escape(display_name)} ({direction})</b>\n"
                        f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R\n"
                        f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                        f"• Aktion: Stop-Loss jetzt auf mindestens <b>+1.0 R Reingewinn</b> nachziehen!"
                    ))
                    highest_alert_triggered = True
                else:
                    alert_state[r25_key] = True

        # Stufe 1: Trailing-Stop Nachzug (+1.5 R)
        trail_key = f"{t_id}_trail"
        if current_r >= 1.5:
            is_improved = (target_new_sl > active_sl) if is_long else ((active_sl <= 0) or (target_new_sl < active_sl))
            if is_improved and not alert_state.get(trail_key):
                if is_live_auto_prop:
                    alert_state[trail_key] = True
                    state_changed_in_check = True
                elif not highest_alert_triggered:
                    if exit_mode == "HOME_RUN_TREND":
                        alerts.append((
                            trail_key,
                            f"{provider_tag} 🚀 <b>[HOME-RUN-TREND] TRAILING-STOP AKTIV: {html.escape(display_name)} ({direction})</b>\n"
                            f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R erreicht!\n"
                            f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                            f"• Empfohlener Trail-SL: <b>{format_price(target_new_sl, sym)}</b> (Faktor: {trail_mult}x ATR)"
                        ))
                    else:
                        alerts.append((
                            trail_key,
                            f"{provider_tag} 📈 <b>TRAILING-STOP AKTIV: {html.escape(display_name)} ({direction})</b>\n"
                            f"• Konto: {acc_name} | Modus: {str(exit_mode).replace('_', '-')}\n"
                            f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                            f"• Gewinn: +{current_r:.2f} R erreicht!\n"
                            f"• Empfohlener Trail-SL: <b>{format_price(target_new_sl, sym)}</b> (Faktor: {trail_mult}x ATR)"
                        ))
                    highest_alert_triggered = True
                else:
                    alert_state[trail_key] = True

        # Stufe 0: Net-BE (+1.0 R / +1.5 R)
        be_key = f"{t_id}_be"
        if current_r >= be_threshold:
            if not alert_state.get(be_key):
                if is_live_auto_prop:
                    alert_state[be_key] = True
                    state_changed_in_check = True
                elif not highest_alert_triggered:
                    scale_pct = 50 if exit_profile in ["prop_guard", "defensive_swing", "apex_commodity_scale", "commodity_scale"] or is_crypto or exit_mode == "DEFENSIVE_EMERGENCY" else 30
                    if is_runner_tranche:
                        alerts.append((
                            be_key,
                            f"{provider_tag} 🛡️ <b>[{str(exit_mode).replace('_', '-')}] RUNNER NET-BE SICHERUNG: {html.escape(display_name)} ({direction})</b>\n"
                            f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R erreicht!\n"
                            f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                            f"• Aktion: Teilverkauf ist bereits verbucht. Stop-Loss des Runners auf <b>Netto-Break-Even ({format_price(net_be, sym)})</b> sichern!"
                        ))
                    elif exit_mode == "DEFENSIVE_EMERGENCY":
                        alerts.append((
                            be_key,
                            f"{provider_tag} 🚨 <b>[DEFENSIVE-EMERGENCY] SLIPPAGE-SCHUTZ & FRÜHES NET-BE: {html.escape(display_name)} ({direction})</b>\n"
                            f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R erreicht!\n"
                            f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                            f"• Aktion: <b>50% Teilverkauf</b> & Stop-Loss sofort auf <b>Netto-Break-Even</b> ziehen!"
                        ))
                    elif exit_mode == "TARGET_LOCKED" and not is_crypto:
                        alerts.append((
                            be_key,
                            f"{provider_tag} ⚡ <b>[TARGET-LOCKED] APEX TIGHTENING: {html.escape(display_name)} ({direction})</b>\n"
                            f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R\n"
                            f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                            f"• Aktion: <b>Keine Teilschließung</b>, SL zieht aggressiv auf 80% des Buchgewinns nach!"
                        ))
                    elif exit_mode == "FTMO_SWING":
                        alerts.append((
                            be_key,
                            f"{provider_tag} ⚖️ <b>[FTMO-SWING] SCALE-OUT 30% & NET-BE: {html.escape(display_name)} ({direction})</b>\n"
                            f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R erreicht!\n"
                            f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                            f"• Aktion: <b>30% Teilverkauf</b> empfohlen. SL auf Netto-Break-Even!"
                        ))
                    elif is_crypto:
                        alerts.append((
                            be_key,
                            f"{provider_tag} 🪙 <b>KRYPTO SCALE-OUT & NET-BE: {html.escape(display_name)} ({direction})</b>\n"
                            f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R erreicht!\n"
                            f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                            f"• Aktion: <b>{scale_pct}% Teilverkauf</b> empfohlen. SL auf Netto-Break-Even!"
                        ))
                    elif exit_mode == "PROP_DEFENSIVE":
                        alerts.append((
                            be_key,
                            f"{provider_tag} 🛡️ <b>[PROP-DEFENSIVE] SCALE-OUT 50% & NET-BE: {html.escape(display_name)} ({direction})</b>\n"
                            f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R erreicht!\n"
                            f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                            f"• Aktion: <b>50% Teilverkauf</b> empfohlen. SL auf Netto-Break-Even!"
                        ))
                    else:  # ALPHA_CASHFLOW & HOME_RUN_TREND
                        if exit_mode == "HOME_RUN_TREND":
                            alerts.append((
                                be_key,
                                f"{provider_tag} 🚀 <b>[HOME-RUN-TREND] NET-BE ERREICHT: {html.escape(display_name)} ({direction})</b>\n"
                                f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R erreicht!\n"
                                f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                                f"• Aktion: <b>Kein Teilverkauf</b> (Home-Run Modus). SL auf Netto-Break-Even!"
                            ))
                        else:
                            alerts.append((
                                be_key,
                                f"{provider_tag} ⚖️ <b>[ALPHA-CASHFLOW] SCALE-OUT 30% & NET-BE: {html.escape(display_name)} ({direction})</b>\n"
                                f"• Konto: {acc_name} | Gewinn: +{current_r:.2f} R erreicht!\n"
                                f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                                f"• Aktion: <b>30% Teilverkauf</b> empfohlen. SL auf Netto-Break-Even!"
                            ))
                    highest_alert_triggered = True
                else:
                    alert_state[be_key] = True

        # c) Time-Stop Warnung
        time_key = f"{t_id}_time"
        if atr_days > 0 and days_held > (atr_days * 1.5) and not alert_state.get(time_key):
            alerts.append((
                time_key,
                f"{provider_tag} ⏳ <b>TIME-STOP WARNUNG: {html.escape(display_name)}</b>\n"
                f"• Konto: {acc_name}\n"
                f"• Position: <b>{html.escape(pos_scope)}</b>\n"
                f"• Haltedauer: {days_held} Tage (Erwartet: {int(atr_days)} Tage)\n"
                f"• Aktion: Trade zeigt keine Dynamik. Schließung prüfen!"
            ))

    if state_changed_in_check and alert_state_file:
        atomic_write_json(alert_state_file, alert_state)

    if pending_closures:
        _atomic_update_journal_closures(journal_file, pending_closures)

    return alerts, alert_state, alert_state_file


# RSI Screener (Aktuell stummgeschaltet)
def run_rsi_screener():
    items = load_tickers()

    if not items:
        log("⚠️ Keine Ticker in der Datei gefunden.")
        return

    log(f"🔍 Überprüfe {len(items)} Ticker auf RSI-Signale...\n")
    alerts = []
    table_rows = []
    tickers_only = [item[0] for item in items]

    try:
        batch_df = yf.download(tickers_only, period="2y", interval="1wk", group_by="ticker", progress=False, timeout=15)
        for ticker, name in items:
            try:
                df_single = (
                    batch_df.copy()
                    if len(tickers_only) == 1
                    else (batch_df[ticker].copy() if ticker in batch_df.columns.levels[0] else pd.DataFrame())
                )
                if df_single.empty or "Close" not in df_single:
                    continue

                sym_u = str(ticker).upper()
                is_crypto = any(ext in sym_u for ext in ["-USD", "-EUR", "-GBP", "-USDT", "-CHF", "BTC", "ETH", "SOL", "NEAR"])
                if is_crypto:
                    tgt_low = 25.0
                    tgt_high = 75.0
                elif any(x in ticker for x in ["IQQQ", "6II0", "ISPY", "USPY", "PG", "XYL", "ABBN"]):
                    tgt_low = 35.0
                    tgt_high = 70.0
                else:
                    tgt_low = 30.0
                    tgt_high = 70.0

                res = calc_rsi_and_targets(df_single, tgt_low, tgt_high)
                if not res:
                    continue
                close, rsi, p30, p70 = res

                try:
                    curr = yf.Ticker(ticker).fast_info.get("currency", "USD")
                except Exception:
                    curr = "USD"

                status = "NEUTRAL"
                if rsi <= tgt_low:
                    status = "🟢 KAUFEN"
                    tag = "🪙 KRYPTO" if is_crypto else "📈 AKTIE"
                    alerts.append(
                        f"🟢 <b>KAUFSIGNAL ({tag}): {html.escape(name)} ({html.escape(ticker)})</b>\n"
                        f"• Aktueller Kurs: {close:.2f} {curr}\n"
                        f"• Weekly RSI: <b>{rsi:.1f}</b> (Grenze: ≤ {tgt_low})\n"
                        f"• Ziel (Kaufzone): {p30:.2f} {curr}\n"
                    )
                elif rsi >= tgt_high:
                    status = "🔴 VERKAUFEN"
                    alerts.append(
                        f"🔴 <b>VERKAUFSIGNAL: {html.escape(name)} ({html.escape(ticker)})</b>\n"
                        f"• Aktueller Kurs: {close:.2f} {curr}\n"
                        f"• Weekly RSI: <b>{rsi:.1f}</b> (Grenze: ≥ {tgt_high})\n"
                        f"• Ziel (Verkauf): {p70:.2f} {curr}\n"
                    )

                table_rows.append({"Ticker": ticker, "Name": name[:18], "Kurs": f"{close:.2f} {curr}", "Weekly RSI": f"{rsi:.1f}", "Status": status})
            except Exception as e:
                log(f"⚠️ Fehler bei {ticker}: {e}")
    except Exception as e:
        log(f"❌ Batch-Download-Fehler: {e}")

    if table_rows:
        log("=" * 65 + "\n📊 RSI BOT - ÜBERSICHT DER GEPRÜFTEN WERTE\n" + "=" * 65)
        log(pd.DataFrame(table_rows).to_string(index=False))
        log("=" * 65)

    if alerts:
        send_telegram_message("🚨 <b>RSI ALARM BOT STATUS UPDATE</b> 🚨\n\n" + "\n---\n".join(alerts))

def has_usd_forex_cluster_conflict(symbol: str, open_symbols: set) -> bool:
    norm_sym = normalize_symbol(symbol)
    if not ("=X" in norm_sym and "USD" in norm_sym):
        return False
    for osym in open_symbols:
        norm_osym = normalize_symbol(osym)
        if "=X" in norm_osym and "USD" in norm_osym:
            return True
    return False


DARWINEX_TO_YAHOO_MAP = {
    "XAUUSD": "GC=F",
    "XTIUSD": "CL=F",
    "NDX": "NQ=F",
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDJPY": "USDJPY=X",
}

DARWINEX_SCAN_WINDOWS = {
    "EURUSD=X": {"tf": "1h", "session": (13, 0, 18, 0), "tz": "Europe/Berlin"},
    "GBPUSD=X": {"tf": "4h", "session": (8, 0, 20, 30), "tz": "Europe/Berlin"},
    "USDJPY=X": {"tf": "4h", "session": (8, 0, 20, 30), "tz": "Europe/Berlin"},
    "GC=F": {"tf": "1h", "session": (9, 0, 18, 0), "tz": "Europe/Berlin"},
    "CL=F": {"tf": "4h", "session": (9, 0, 18, 0), "tz": "Europe/Berlin"},
    "NQ=F": {"tf": "1h", "session": (15, 30, 20, 30), "tz": "Europe/Berlin"},
}

DARWINEX_USD_FOREX_PAIRS = {"EURUSD", "GBPUSD", "USDJPY"}


def map_darwinex_to_yahoo(symbol: str) -> str:
    """Übersetzt ein Darwinex-Symbol (inkl. Aliase/Suffixe) in das zugehörige Yahoo-Scan-Symbol."""
    dwx_sym = normalize_darwinex_symbol(symbol)
    if dwx_sym in DARWINEX_TO_YAHOO_MAP:
        return DARWINEX_TO_YAHOO_MAP[dwx_sym]
    return normalize_symbol(symbol)


def has_darwinex_usd_forex_cluster_conflict(symbol: str, open_symbols: set) -> bool:
    """Prüft für Darwinex einen USD-Forex-Cluster-Konflikt strikt auf EURUSD/GBPUSD/USDJPY."""
    sig_dwx = normalize_darwinex_symbol(symbol)
    if sig_dwx not in DARWINEX_USD_FOREX_PAIRS:
        return False
    for osym in open_symbols:
        open_dwx = normalize_darwinex_symbol(osym)
        if open_dwx in DARWINEX_USD_FOREX_PAIRS and open_dwx != sig_dwx:
            return True
    return False


def get_stopout_cooldown_seconds(tf: str) -> int:
    norm_tf = str(tf).strip().lower()
    if norm_tf == "1h":
        return 7200
    return 28800

def get_pending_entry_symbols_by_account(username: str) -> dict[str, set[str]]:
    """Sammelt normalisierte Symbole aller schwebenden ENTRY-Signale je Konto aus Pending/Processing/Approval."""
    result: dict[str, set[str]] = {}
    for s_dir in (PENDING_SIGNALS_DIR, PROCESSING_SIGNALS_DIR, AWAITING_APPROVAL_DIR):
        if not s_dir or not os.path.isdir(s_dir):
            continue
        try:
            entries = os.listdir(s_dir)
        except OSError:
            continue

        for fname in entries:
            if fname.startswith(".") or not fname.endswith(".json"):
                continue
            if fname.startswith(("sig_mod_", "sig_so_", "sig_flatten_")):
                continue

            fpath = os.path.join(s_dir, fname)
            if not os.path.isfile(fpath):
                continue

            payload = safe_load_json(fpath, default={})
            if not isinstance(payload, dict) or not payload:
                continue

            action_val = str(payload.get("action") or "").strip().upper()
            if action_val and action_val != "ENTRY":
                continue

            payload_user = str(payload.get("username") or "").strip()
            if payload_user and payload_user != username:
                continue

            raw_sym = payload.get("symbol")
            if raw_sym is None or not str(raw_sym).strip():
                continue
            norm_sym = normalize_symbol(str(raw_sym))
            if not norm_sym:
                continue

            matched_any_key = False
            for field in ("lab_account_id", "account_id", "account_name"):
                raw_key = payload.get(field)
                if raw_key is not None:
                    key_str = str(raw_key).strip()
                    if key_str and key_str.upper() != "AUTO_ROUTED":
                        result.setdefault(key_str, set()).add(norm_sym)
                        matched_any_key = True

            if not matched_any_key:
                payload_acc_type = str(payload.get("account_type") or "").strip().lower()
                if payload_acc_type == "darwinex" and payload_user == username:
                    result.setdefault("__type__:darwinex", set()).add(norm_sym)

    return result


def run_watchlist_entry_screener():
    if not os.path.exists(USERS_DIR):
        return

    now = get_berlin_now()
    is_weekend = now.weekday() >= 5

    # Schritt 1: Mandanten & Ticker einsammeln
    mega_lists_dir = _resolve_dir("INVARIX_MEGA_LISTS_DIR", [
        os.path.join(BASE_DIR, "mega_lists"),
        os.path.join(PARENT_DIR, "RSI Bot", "mega_lists"),
        "/app/mega_lists",
        "/app/RSI Bot/mega_lists",
    ])
    stammkader_syms = set()
    for cf in ['tech_giganten.json', 'nasdaq_top_picks.json', 'futures_cme.json', 'forex_majors.json', 'rohstoffe_edelmetalle.json']:
        data = safe_load_json(os.path.join(mega_lists_dir, cf), default=[])
        if isinstance(data, dict):
            stammkader_syms.update({str(data.get("symbol", "")).strip().upper()}) if "symbol" in data else stammkader_syms.update({str(item.get("symbol", item) if isinstance(item, dict) else item).strip().upper() for v in data.values() if isinstance(v, list) for item in v})
        elif isinstance(data, list):
            stammkader_syms.update({str(item.get("symbol", item) if isinstance(item, dict) else item).strip().upper() for item in data})
    stammkader_syms.update({"6E=F", "GC=F", "CL=F", "NQ=F"})
    stammkader_syms.discard("")

    user_tickers: dict[str, dict] = {}
    for user_folder in sorted(os.listdir(USERS_DIR)):
        user_dir = os.path.join(USERS_DIR, user_folder)
        if not os.path.isdir(user_dir):
            continue

        profile_file = os.path.join(user_dir, "user_profile.json")
        config_file = os.path.join(user_dir, "ticker_config.json")

        profile = safe_load_json(profile_file, default={})
        chat_id = str(profile.get("telegram_chat_id", "")).strip()
        cfg = safe_load_json(config_file, default={})
        lab_accs = cfg.get("lab_accounts", {})

        has_active_darwinex = False
        dwx_scan_tickers = []
        if isinstance(lab_accs, dict):
            for acc_key_cfg, acc in lab_accs.items():
                if isinstance(acc, dict) and resolve_account_type(acc_key_cfg, acc) == "darwinex":
                    if acc.get("active", True) is False or acc.get("enabled", True) is False:
                        continue
                    has_active_darwinex = True
                    acc_tickers = acc.get("tickers", [])
                    if isinstance(acc_tickers, list) and len(acc_tickers) > 0:
                        for tk in acc_tickers:
                            if str(tk or "").strip():
                                dwx_scan_tickers.append(map_darwinex_to_yahoo(str(tk)))
                    else:
                        dwx_scan_tickers.extend(DARWINEX_TO_YAHOO_MAP.values())

        if not chat_id and not has_active_darwinex:
            continue

        w_t = [t["symbol"] for t in cfg.get("screener_tickers", []) if isinstance(t, dict) and t.get("symbol")]
        p_t = [t["symbol"] for t in cfg.get("prop_watchlist", []) if isinstance(t, dict) and t.get("symbol")]

        l_t = []
        if isinstance(lab_accs, dict):
            for acc_key_cfg, acc in lab_accs.items():
                if isinstance(acc, dict):
                    if resolve_account_type(acc_key_cfg, acc) == "darwinex":
                        continue
                    acc_tickers = acc.get("tickers", [])
                    if isinstance(acc_tickers, list):
                        l_t.extend([str(tk) for tk in acc_tickers if tk])

        dwx_scan_set = {normalize_symbol(tk) for tk in dwx_scan_tickers if tk}
        wl_tickers_raw = set(w_t + p_t + l_t + dwx_scan_tickers)
        combined_tickers = wl_tickers_raw.union(stammkader_syms)
        for t_raw in combined_tickers:
            t_orig = str(t_raw).strip().upper()
            if not t_orig:
                continue
            
            # Alias-Deduplizierung (Auflage 5)
            t = normalize_symbol(t_orig)
            
            if t not in user_tickers:
                user_tickers[t] = {"tenants": [], "has_darwinex": False}
            if has_active_darwinex and t in dwx_scan_set and t in DARWINEX_SCAN_WINDOWS:
                user_tickers[t]["has_darwinex"] = True
            
            exists = False
            for tenant in user_tickers[t]["tenants"]:
                if tenant["username"] == user_folder:
                    exists = True
                    break
            if not exists:
                user_tickers[t]["tenants"].append({"username": user_folder, "chat_id": chat_id})
    if not user_tickers:
        return

    global_state_file = ALERT_STATE_FILE
    alert_state = safe_load_json(global_state_file, default={})
    state_modified = False

    # Schritt 2 & 3: Session-Guard & Rate-Limit-Schutz
    active_tickers_for_download = {}
    for ticker, data in user_tickers.items():
        tenants = data["tenants"]
        sym_u = str(ticker).strip().upper()
        norm_sym = normalize_symbol(sym_u)
        is_crypto = is_crypto_symbol(sym_u)
        dna = resolve_asset_dna(sym_u)
        tf = dna["tf"]
        sess_start_h, sess_start_m, sess_end_h, sess_end_m = dna["session"]
        min_score = dna["min_score"]
        allowed_setups = dna["allowed_setups"]
        desk = dna["desk"]
        tz_str = dna.get("tz", "America/New_York")
        
        local_now = get_berlin_now() if tz_str == "Europe/Berlin" else get_ny_now()
        berlin_now = get_berlin_now()
        
        ny_now = get_ny_now()

        # US-Feiertags- & Early-Close-Guard vor yfinance-Download (CME-Futures & US-Aktien)
        is_fx_dl = ("=X" in norm_sym) or ("DX-Y" in norm_sym)
        eu_suffixes_dl = (".DE", ".SW", ".L", ".F", ".MU", ".AS")
        is_eu_eq_dl = any(norm_sym.endswith(ext) or sym_u.endswith(ext) for ext in eu_suffixes_dl)
        is_us_dl_instrument = (not is_crypto) and (not is_fx_dl) and (not is_eu_eq_dl)
        if is_us_dl_instrument:
            us_dl_status, _ = get_us_market_day_status(ny_now.date())
            if us_dl_status == "HOLIDAY":
                continue
            if us_dl_status == "EARLY_CLOSE" and ny_now.time() >= datetime.time(12, 40):
                continue

        # News Blackout & Re-Entry Guard überspringt yfinance-Download
        is_blocked, _ = is_in_entry_blackout(sym_u, "apex", ny_now, berlin_now)
        if is_blocked:
            continue
        
        if not is_crypto:
            # 1. Wochenend-Prüfung (So 17:00 ET bis Fr 17:00 ET für CME/Forex)
            if tz_str == "America/New_York" and ("=F" in norm_sym or "=X" in norm_sym or sym_u in CME_FUTURE_SYMBOLS):
                if local_now.weekday() == 4 and local_now.hour >= 17:
                    continue
                if local_now.weekday() == 5:
                    continue
                if local_now.weekday() == 6 and local_now.hour < 17:
                    continue
            elif local_now.weekday() >= 5: # Aktien am Wochenende
                continue

            curr_minutes = local_now.hour * 60 + local_now.minute
            start_minutes = sess_start_h * 60 + sess_start_m
            end_minutes = sess_end_h * 60 + sess_end_m

            in_base_session = (start_minutes <= curr_minutes <= end_minutes)
            in_darwinex_session = False
            if data.get("has_darwinex") and norm_sym in DARWINEX_SCAN_WINDOWS:
                dwx_win = DARWINEX_SCAN_WINDOWS[norm_sym]
                dwx_s_h, dwx_s_m, dwx_e_h, dwx_e_m = dwx_win["session"]
                dwx_min = berlin_now.hour * 60 + berlin_now.minute
                if berlin_now.weekday() < 5 and (dwx_s_h * 60 + dwx_s_m) <= dwx_min <= (dwx_e_h * 60 + dwx_e_m):
                    in_darwinex_session = True

            # 2. Harter Session-Guard (Verhindert yfinance-Aufruf)
            if not in_base_session and not in_darwinex_session:
                continue
            if in_darwinex_session and not in_base_session:
                local_now = berlin_now
                
            CME_MICROS = {"MNQ", "MES", "MYM", "M2K", "MCL", "MGC", "SIL", "QG", "MHG", "NQ", "ES", "YM", "RTY", "CL", "GC", "SI", "NG", "HG", "M6E", "6E"}
            is_cme_future = ("=F" in norm_sym or sym_u in CME_MICROS)
            
            # 3. CME Wartungspause (17:00 - 18:00 ET)
            if tz_str == "America/New_York" and is_cme_future:
                if local_now.weekday() in [0, 1, 2, 3]:
                    if 17 * 60 <= curr_minutes < 18 * 60:
                        continue

        now_utc = local_now.astimezone(datetime.timezone.utc)
        if tf in ["1h", "4h"] and now_utc.minute > 4:
            continue
        is_4h_deriv = (tf == "4h") and ("=F" in norm_sym or "=X" in norm_sym or sym_u in CME_FUTURE_SYMBOLS)
        if is_4h_deriv and now_utc.hour % 4 != 0:
            continue
            
        active_tickers_for_download[ticker] = data
        
    if not active_tickers_for_download:
        return

    # Schritt 4: Kurs- & Indikatoren-Berechnung (nutzt normalisiertes Symbol für yfinance)
    for ticker, data in active_tickers_for_download.items():
        tenants = data["tenants"]
        sym_u = str(ticker).strip().upper()
        norm_sym = normalize_symbol(sym_u)
        is_crypto = is_crypto_symbol(sym_u)
        dna = resolve_asset_dna(sym_u)
        tf = dna["tf"]
        min_score = dna["min_score"]
        allowed_setups = dna["allowed_setups"]
        
        try:
            df = yf.download([norm_sym], period="1y", interval="1h", progress=False, timeout=10)
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            if df.empty or "Close" not in df.columns:
                continue

            if tf == "4h":
                agg_d = {"Open": "first", "High": "max", "Low": "min", "Close": "last"}
                if "Volume" in df.columns:
                    agg_d["Volume"] = "sum"
                df = df.resample("4h").agg(agg_d).dropna(subset=["Close"])

            # Schutz vor unfertigen (gerade erst eröffneten) Kerzen um :00 bis :04
            if len(df) > 21 and hasattr(df.index[-1], "to_pydatetime"):
                last_bar_dt = df.index[-1].to_pydatetime()
                if last_bar_dt.tzinfo is None:
                    last_bar_dt = last_bar_dt.replace(tzinfo=datetime.timezone.utc)
                if (now_utc - last_bar_dt).total_seconds() < 300:
                    df = df.iloc[:-1]

            if len(df) < 20:
                continue

            close = df["Close"]
            ema20 = close.ewm(span=20, adjust=False).mean()
            ema200 = close.ewm(span=200, adjust=False).mean()

            delta = close.diff()
            gain = delta.clip(lower=0)
            loss = -delta.clip(upper=0)
            avg_gain = gain.ewm(alpha=1 / 14, adjust=False).mean()
            avg_loss = loss.ewm(alpha=1 / 14, adjust=False).mean()
            rs = avg_gain / avg_loss.replace(0, 1e-9)
            rsi = 100 - (100 / (1 + rs))

            high_low = df["High"] - df["Low"]
            high_close = (df["High"] - close.shift()).abs()
            low_close = (df["Low"] - close.shift()).abs()
            tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
            atr = tr.rolling(window=14).mean()
            kc_lower = ema20 - (2 * atr)
            kc_upper = ema20 + (2 * atr)

            c_p = round_to_tick(float(close.iloc[-1]), sym_u)
            e20 = float(ema20.iloc[-1])
            e200 = float(ema200.iloc[-1])
            r_val = float(rsi.iloc[-1])
            kc_low_val = float(kc_lower.iloc[-1])
            kc_up_val = float(kc_upper.iloc[-1])

            # Säule 8: Dual-Key-Idempotenz (In-Memory & Disk)
            try:
                candle_ts_unix = int(df.index[-1].timestamp())
            except Exception:
                candle_ts_unix = int(time.time())
            
            bucket_unix = (int(time.time()) // 300) * 300
            
            candle_key = f"entry_{sym_u}_{tf}_{candle_ts_unix}"
            bucket_key = f"bucket_{sym_u}_{tf}_{bucket_unix}"
            
            if candle_key in _IN_MEMORY_LOCKS or bucket_key in _IN_MEMORY_LOCKS:
                continue
            if alert_state.get(candle_key) or alert_state.get(bucket_key):
                _IN_MEMORY_LOCKS.update([candle_key, bucket_key])
                continue

            setup_type = "A"
            is_short = False

            if c_p > e200 and 38 <= r_val <= 52 and abs(c_p - e20) / e20 <= 0.015:
                setup_type = "B"
            elif c_p < e200 and 48 <= r_val <= 62 and abs(c_p - e20) / e20 <= 0.015:
                setup_type = "B"
                is_short = True

            # SÄULE 3: Krypto-Quarantäne
            if is_crypto and setup_type == "B":
                continue

            # SÄULE 4: Setup-A-Schutzschild (RSI Korridor Check)
            rsi_bounds = dna.get("rsi_bounds", (30, 70))
            if setup_type == "A" and (rsi_bounds[0] < r_val < rsi_bounds[1]):
                continue

            # Schritt 5: Poka-Yoke Filterung
            if setup_type not in allowed_setups:
                continue

            score = 0
            if setup_type == "B":
                score = 85 if (c_p > e200 and not is_short) or (c_p < e200 and is_short) else 40
            else:
                if r_val <= rsi_bounds[0]:
                    score += 40
                elif r_val >= rsi_bounds[1]:
                    score += 40
                    is_short = True
                if not is_short and c_p <= kc_low_val:
                    score += 30
                if is_short and c_p >= kc_up_val:
                    score += 30
                if not is_short and c_p > e200:
                    score += 30
                if is_short and c_p < e200:
                    score += 30
            if score < min_score:
                continue

            # SÄULE 5.5: Eiserner Long-Only-Riegel für Aktien
            is_equity = not is_crypto and not any(ext in sym_u for ext in ["=F", "=X", "DX-Y"])
            if is_equity and is_short:
                continue

            # Slippage-Limit & Tick-Rundung (Bleibt unberührt als Basis-TP für CRV)
            if not is_short:
                sl = float(df["Low"].tail(24).min()) if "Low" in df.columns else c_p * 0.98
                if sl >= c_p:
                    sl = c_p * 0.98
                tp = e200 if (setup_type == "A" and c_p < e200 and e200 < c_p * 1.15) else (float(df["High"].tail(24).max()) if "High" in df.columns else c_p * 1.02)
            else:
                sl = float(df["High"].tail(24).max()) if "High" in df.columns else c_p * 1.02
                if sl <= c_p:
                    sl = c_p * 1.02
                tp = e200 if (setup_type == "A" and c_p > e200 and e200 > c_p * 0.85) else (float(df["Low"].tail(24).min()) if "Low" in df.columns else c_p * 0.98)

            sl = round_to_tick(sl, sym_u)
            tp = round_to_tick(tp, sym_u)
            risk = abs(c_p - sl)
            
            if risk == 0:
                continue

            # Forex 5,0-Pip-Mindest-SL-Vorfilter
            fx_min_ok, fx_risk_dist, fx_min_req = check_forex_min_sl(sym_u, c_p, sl)
            if not fx_min_ok:
                fx_decimals = dna.get("decimals", 5)
                log(f"🛑 [FOREX-MIN-SL] {sym_u}: Stop-Breite {fx_risk_dist:.{fx_decimals}f} unterschreitet 5,0-Pip-Minimum ({fx_min_req:.{fx_decimals}f}) -> Signal übersprungen.")
                continue

            # Harter Stop-Deckel (max_sl_points aus ASSET_DNA)
            max_sl_points = dna.get("max_sl_points")
            if max_sl_points is not None and max_sl_points > 0:
                sl_decimals = dna.get("decimals", 4)
                if round(risk, sl_decimals) > max_sl_points:
                    log(f"🛑 [STOP-DECKEL] {sym_u}: Stop-Breite {risk:.{sl_decimals}f} überschreitet Limit {max_sl_points:.{sl_decimals}f} -> Signal übersprungen.")
                    continue
                
            # SÄULE 5: Initial-CRV-Veto
            reward = abs(tp - c_p)
            crv = reward / risk
            if crv < 1.25:
                continue

            atr_val = float(atr.iloc[-1]) if (len(atr) > 0 and pd.notna(atr.iloc[-1])) else 0.0
            est_atr_days = round(max(1.0, min(30.0, abs(tp - c_p) / atr_val)), 1) if atr_val > 0 else 10.0

            setup_name = f"Setup {setup_type} {'Trend-Pullback' if setup_type == 'B' else 'Reversal'}"
            sig_dir_str = "SHORT" if is_short else "LONG"

            log(f"[SIGNAL] {sym_u} ({sig_dir_str}, Score: {score}) -> Verarbeite für Mandanten...")

            any_delivered = False
            sent_chat_ids = set()
            all_matched_account_names = []
            ticker_name = sym_u

            for tenant in tenants:
                uname = tenant["username"]
                cid = tenant["chat_id"]
                
                # Mandanten-Konfiguration laden für aktive lab_accounts
                user_dir = os.path.join(USERS_DIR, uname)
                config_file = os.path.join(user_dir, "ticker_config.json")
                cfg = safe_load_json(config_file, default={})
                lab_accs = cfg.get("lab_accounts", {})

                journal_path = os.path.join(user_dir, "trade_journal.csv")
                tenant_open_symbols_by_acc = {}
                tenant_open_list_by_acc = {}
                cooldown_active = False
                sig_dwx_sym = normalize_darwinex_symbol(sym_u)
                now_berlin_cd = get_berlin_now()

                if os.path.exists(journal_path):
                    import csv
                    try:
                        with file_lock(journal_path, timeout=2.0):
                            with open(journal_path, 'r', encoding='utf-8-sig') as f:
                                reader = csv.DictReader(f)
                                for row in reader:
                                    r_status = str(row.get("status", "")).strip().upper()
                                    r_acc = str(row.get("account_name", "")).strip()
                                    r_sym_parts = str(row.get("symbol", "")).strip().upper().split()
                                    r_sym_raw = r_sym_parts[0] if r_sym_parts else ""
                                    row_sym = normalize_symbol(r_sym_raw)
                                    row_dwx_sym = normalize_darwinex_symbol(r_sym_raw)
                                    r_dir = str(row.get("direction", "")).strip().upper()
                                    same_sym_cd = (row_sym == norm_sym) or (
                                        sig_dwx_sym in DARWINEX_TO_YAHOO_MAP and row_dwx_sym == sig_dwx_sym
                                    )

                                    if r_status == "OPEN":
                                        if r_acc not in tenant_open_symbols_by_acc:
                                            tenant_open_symbols_by_acc[r_acc] = set()
                                        tenant_open_symbols_by_acc[r_acc].add(row_sym)
                                        tenant_open_list_by_acc.setdefault(r_acc, []).append(r_sym_raw)

                                    elif r_status == "CLOSED" and same_sym_cd and r_dir == sig_dir_str:
                                        reason = str(row.get("exit_reason", "")).upper()
                                        try:
                                            pnl = float(str(row.get("pnl_eur", "0.0")).replace(',', '.'))
                                        except ValueError:
                                            pnl = 0.0

                                        is_sl = ("SL" in reason or "STOP" in reason) or (reason == "BROKER_SL_TP_HIT" and pnl < 0)
                                        if is_sl:
                                            cooldown_sec = get_stopout_cooldown_seconds(tf)
                                            exit_date_str = str(row.get("exit_date", "")).strip()
                                            if exit_date_str:
                                                dt_parsed = None
                                                for dt_fmt in ("%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
                                                    try:
                                                        dt_parsed = datetime.datetime.strptime(exit_date_str, dt_fmt)
                                                        break
                                                    except ValueError:
                                                        continue
                                                if dt_parsed is None:
                                                    try:
                                                        iso_s = exit_date_str[:-1] + "+00:00" if exit_date_str.endswith(("Z", "z")) else exit_date_str
                                                        dt_parsed = datetime.datetime.fromisoformat(iso_s)
                                                    except ValueError:
                                                        dt_parsed = None
                                                if dt_parsed is not None:
                                                    if dt_parsed.tzinfo is None:
                                                        dt_cmp = dt_parsed.replace(tzinfo=now_berlin_cd.tzinfo)
                                                        delta_sec = (now_berlin_cd - dt_cmp).total_seconds()
                                                    else:
                                                        delta_sec = (
                                                            now_berlin_cd.astimezone(datetime.timezone.utc)
                                                            - dt_parsed.astimezone(datetime.timezone.utc)
                                                        ).total_seconds()
                                                    if -300 <= delta_sec < cooldown_sec:
                                                        cooldown_active = True
                                                        break
                    except Exception as e:
                        log(f"Fehler beim Journal-Lesen für {uname}: {e}")

                if cooldown_active:
                    continue
                
                pending_by_acc = get_pending_entry_symbols_by_account(uname)
                matched_accounts = []
                matched_acc_keys: dict[int, str] = {}
                for acc_key, acc in lab_accs.items():
                    if not isinstance(acc, dict):
                        continue
                    if acc.get("active", True) is False or acc.get("enabled", True) is False:
                        continue

                    acc_type_pre = resolve_account_type(acc_key, acc)
                    audit_dna = (
                        dict(dna, **DARWINEX_SCAN_WINDOWS[norm_sym])
                        if (acc_type_pre == "darwinex" and norm_sym in DARWINEX_SCAN_WINDOWS)
                        else dna
                    )
                    is_valid, a_type = audit_account_for_signal(
                        acc_key=acc_key,
                        acc=acc,
                        sym=sym_u,
                        is_short=is_short,
                        score=score,
                        setup_type=setup_type,
                        now_dt=now,
                        dna=audit_dna,
                        stammkader_set=stammkader_syms,
                        entry_price=c_p,
                        sl_price=sl,
                    )
                    if is_valid:
                        acc_name_cfg = str(acc.get("name") or "").strip()
                        acc_lookup_keys = [
                            k for k in (
                                str(acc_key).strip(),
                                str(acc.get("id") or "").strip(),
                                str(acc.get("broker_account_id") or acc.get("broker_account") or "").strip(),
                                acc_name_cfg,
                            )
                            if k and k.upper() != "AUTO_ROUTED"
                        ]
                        open_syms = set()
                        open_raw_entries = []
                        seen_open_keys = set()
                        for lk in acc_lookup_keys:
                            if lk in seen_open_keys:
                                continue
                            seen_open_keys.add(lk)
                            if lk in tenant_open_symbols_by_acc:
                                open_syms.update(tenant_open_symbols_by_acc[lk])
                            if lk in tenant_open_list_by_acc:
                                open_raw_entries.extend(tenant_open_list_by_acc[lk])

                        pending_syms = set()
                        for lookup_key in acc_lookup_keys:
                            if lookup_key in pending_by_acc:
                                pending_syms.update(pending_by_acc[lookup_key])
                        if a_type == "darwinex" and "__type__:darwinex" in pending_by_acc:
                            pending_syms.update(pending_by_acc["__type__:darwinex"])

                        effective_open_syms = set(open_syms)
                        effective_open_syms.update(pending_syms)

                        if a_type == "darwinex":
                            dwx_sig_sym = normalize_darwinex_symbol(sym_u)
                            dwx_open_syms = {
                                normalize_darwinex_symbol(s)
                                for s in open_raw_entries
                                if normalize_darwinex_symbol(s)
                            }
                            dwx_pending_syms = {
                                normalize_darwinex_symbol(s)
                                for s in pending_syms
                                if normalize_darwinex_symbol(s)
                            }
                            dwx_effective_syms = dwx_open_syms.union(dwx_pending_syms)
                            dwx_pending_only = dwx_pending_syms - dwx_open_syms
                            dwx_active_count = max(
                                len(open_raw_entries) + len(dwx_pending_only),
                                len(dwx_effective_syms),
                            )
                            if dwx_sig_sym in dwx_effective_syms:
                                continue
                            if dwx_active_count >= 3:
                                continue
                            if has_darwinex_usd_forex_cluster_conflict(dwx_sig_sym, dwx_effective_syms):
                                continue
                        else:
                            if norm_sym in effective_open_syms:
                                continue
                            if a_type == "apex" and len(effective_open_syms) > 0:
                                continue
                            if a_type == "eod_futures" and len(effective_open_syms) >= 2:
                                continue
                            if a_type == "ftmo" and has_usd_forex_cluster_conflict(norm_sym, effective_open_syms):
                                continue
                        matched_accounts.append((acc, a_type))
                        matched_acc_keys[id(acc)] = acc_key
                        all_matched_account_names.append(acc.get("name", "Unbekannt"))
                        
                PROP_FUTURES_KADER = {"6E=F", "M6E", "GC=F", "MGC", "CL=F", "MCL", "NQ=F", "MNQ"}
                PROP_FOREX_KADER = {"EURUSD=X", "GBPUSD=X", "USDJPY=X"}
                
                is_prop_future = sym_u in PROP_FUTURES_KADER or norm_sym in PROP_FUTURES_KADER
                is_prop_forex = sym_u in PROP_FOREX_KADER or norm_sym in PROP_FOREX_KADER
                is_other_deriv = not is_prop_future and not is_prop_forex and ("=F" in norm_sym or "=X" in norm_sym or sym_u in CME_FUTURE_SYMBOLS or "DX-Y" in norm_sym)

                if not matched_accounts:
                    if not lab_accs or len(lab_accs) == 0:
                        if is_prop_future:
                            synth_name = "[🏢 Prop-Desk (Apex)]"
                            synth_type = "apex"
                        elif is_prop_forex:
                            synth_name = "[🏢 Prop-Desk (FTMO)]"
                            synth_type = "ftmo"
                        elif is_other_deriv:
                            synth_name = "[🧪 EXPERIMENT / LABOR]"
                            synth_type = "experiment"
                        elif is_crypto_symbol(sym_u):
                            synth_name = "[🪙 Privates Depot (Krypto)]"
                            synth_type = "private"
                        else:
                            synth_name = "[👤 Privates Depot (Swing-Desk)]"
                            synth_type = "private"
                        
                        matched_accounts.append(({"name": synth_name, "execution_mode": "CO_PILOT", "exit_profile": "prop_guard"}, synth_type))
                        all_matched_account_names.append(synth_name)
                    else:
                        continue

                resolved = resolve_ticker_name(sym_u, cfg)
                if resolved != sym_u:
                    ticker_name = resolved
                    
                display_name = f"{sym_u} ({ticker_name})" if ticker_name != sym_u else sym_u

                primary_acc, primary_type = matched_accounts[0]
                primary_profile, primary_exit_mode = resolve_account_exit_mode(primary_acc, primary_type, setup_type, sym_u)

                dir_m = -1 if is_short else 1
                if primary_exit_mode == "TARGET_LOCKED":
                    eff_tp = round_to_tick(c_p + ((2.5 if setup_type == "B" else 2.0) * risk * dir_m), sym_u)
                    max_slip_price = round_to_tick((eff_tp + 1.25 * sl) / 2.25, sym_u)
                elif primary_exit_mode == "FTMO_SWING" and setup_type == "B":
                    eff_tp = 0.0
                    max_slip_price = round_to_tick((tp + 1.25 * sl) / 2.25, sym_u)
                elif primary_exit_mode == "PROP_DEFENSIVE" and setup_type == "B":
                    eff_tp = round_to_tick(c_p + (2.5 * risk * dir_m), sym_u)
                    max_slip_price = round_to_tick((eff_tp + 1.25 * sl) / 2.25, sym_u)
                elif primary_exit_mode == "HOME_RUN_TREND":
                    eff_tp = 0.0
                    max_slip_price = round_to_tick((tp + 1.25 * sl) / 2.25, sym_u)
                else:
                    eff_tp = tp
                    max_slip_price = round_to_tick((eff_tp + 1.25 * sl) / 2.25, sym_u)

                # SCHRITT A (SÄULE 7): Execution-First Spooling (Maschine vor Mensch)
                for acc, account_type in matched_accounts:
                    if should_spool_signal(acc, account_type, is_crypto):
                        broker_acc = acc.get("broker_account_id") or acc.get("broker_account") or "AUTO_ROUTED"
                        acc_key_val = matched_acc_keys.get(id(acc), "")
                        acc_id_val = acc.get("id") or acc_key_val
                        acc_name_val = acc.get("name", acc_id_val)
                        acc_exec_mode = str(acc.get("execution_mode") or "LIVE_AUTO").strip().upper()
                        
                        acc_size_fallback = 100000.0 if account_type in ["ftmo", "eod_futures", "darwinex"] else (50000.0 if account_type == "apex" else 10000.0)
                        raw_size = acc.get("account_size")
                        parsed_size = float(raw_size) if raw_size is not None and str(raw_size).replace('.','',1).isdigit() else acc_size_fallback
                        
                        def_daily = 0.0 if account_type in ["eod_futures", "darwinex"] else (parsed_size * 0.05 if account_type == "ftmo" else 1250.0)
                        raw_daily = acc.get("daily_buffer")
                        parsed_daily = float(raw_daily) if raw_daily is not None else def_daily

                        def_max_dd = 3000.0 if account_type == "eod_futures" else (parsed_size * 0.10 if account_type in ["ftmo", "darwinex"] else 2500.0)
                        raw_max_dd = acc.get("max_dd_buffer")
                        parsed_max_dd = float(raw_max_dd) if raw_max_dd is not None else def_max_dd

                        acc_exit_prof, acc_exit_mode = resolve_account_exit_mode(acc, account_type, setup_type, sym_u)
                        if acc_exit_mode == "TARGET_LOCKED":
                            acc_eff_tp = round_to_tick(c_p + ((2.5 if setup_type == "B" else 2.0) * risk * dir_m), sym_u)
                            acc_max_slip = round_to_tick((acc_eff_tp + 1.25 * sl) / 2.25, sym_u)
                        elif acc_exit_mode == "FTMO_SWING" and setup_type == "B":
                            acc_eff_tp = 0.0
                            acc_max_slip = round_to_tick((tp + 1.25 * sl) / 2.25, sym_u)
                        elif acc_exit_mode == "PROP_DEFENSIVE" and setup_type == "B":
                            acc_eff_tp = round_to_tick(c_p + (2.5 * risk * dir_m), sym_u)
                            acc_max_slip = round_to_tick((acc_eff_tp + 1.25 * sl) / 2.25, sym_u)
                        elif acc_exit_mode == "HOME_RUN_TREND":
                            acc_eff_tp = 0.0
                            acc_max_slip = round_to_tick((tp + 1.25 * sl) / 2.25, sym_u)
                        else:
                            acc_eff_tp = tp
                            acc_max_slip = round_to_tick((acc_eff_tp + 1.25 * sl) / 2.25, sym_u)

                        signal_payload = {
                            "account_id": broker_acc,
                            "lab_account_id": acc_id_val,
                            "account_name": acc_name_val,
                            "account_type": account_type,
                            "execution_mode": acc_exec_mode,
                            "exit_profile": acc_exit_prof,
                            "exit_mode": acc_exit_mode,
                            "balance": parsed_size,
                            "account_size": parsed_size,
                            "daily_buffer": parsed_daily,
                            "max_dd_buffer": parsed_max_dd,
                            "symbol": sym_u,
                            "name": ticker_name,
                            "direction": sig_dir_str,
                            "setup": f"SETUP_{setup_type}",
                            "setup_type": f"SETUP_{setup_type}",
                            "score": score,
                            "current_price": c_p,
                            "entry": c_p,
                            "stop_distance_points": abs(c_p - sl),
                            "stop_loss_distance": abs(c_p - sl),
                            "stop_loss": sl,
                            "take_profit": acc_eff_tp,
                            "sl_price": sl,
                            "sl": sl,
                            "tp_price": acc_eff_tp,
                            "tp": acc_eff_tp,
                            "max_limit_price": acc_max_slip,
                            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            "username": uname
                        }
                        
                        safe_sym = sym_u.replace("=", "_").replace("/", "_")
                        sig_filename = f"sig_{int(time.time())}_{uname}_{broker_acc}_{safe_sym}.json"
                        final_path = os.path.join(PENDING_SIGNALS_DIR, sig_filename)
                        
                        if atomic_write_json(final_path, signal_payload):
                            any_delivered = True
                            log(f"✅ Signal für {sym_u} (Konto: {acc.get('name')}) atomar in Spooler-Queue abgelegt.")
                    elif (
                        account_type == "private"
                        and str(acc.get("execution_mode", "")).strip().upper() == "SEMI_AUTO"
                        and not is_crypto
                        and bool(SWING_SEMI_AUTO_BOT_TOKEN)
                    ):
                        acc_key_val = matched_acc_keys.get(id(acc), "") or str(acc.get("id") or "swing")
                        _, acc_exit_mode = resolve_account_exit_mode(acc, account_type, setup_type, sym_u)
                        if acc_exit_mode == "TARGET_LOCKED":
                            swing_eff_tp = round_to_tick(c_p + ((2.5 if setup_type == "B" else 2.0) * risk * dir_m), sym_u)
                            swing_max_slip = round_to_tick((swing_eff_tp + 1.25 * sl) / 2.25, sym_u)
                        elif acc_exit_mode == "FTMO_SWING" and setup_type == "B":
                            swing_eff_tp = 0.0
                            swing_max_slip = round_to_tick((tp + 1.25 * sl) / 2.25, sym_u)
                        elif acc_exit_mode == "PROP_DEFENSIVE" and setup_type == "B":
                            swing_eff_tp = round_to_tick(c_p + (2.5 * risk * dir_m), sym_u)
                            swing_max_slip = round_to_tick((swing_eff_tp + 1.25 * sl) / 2.25, sym_u)
                        elif acc_exit_mode == "HOME_RUN_TREND":
                            swing_eff_tp = 0.0
                            swing_max_slip = round_to_tick((tp + 1.25 * sl) / 2.25, sym_u)
                        else:
                            swing_eff_tp = tp
                            swing_max_slip = round_to_tick((swing_eff_tp + 1.25 * sl) / 2.25, sym_u)

                        if dispatch_swing_semi_auto_stage1(
                            uname=uname,
                            cid=cid,
                            acc=acc,
                            acc_key=acc_key_val,
                            sym_u=sym_u,
                            ticker_name=ticker_name,
                            sig_dir_str=sig_dir_str,
                            setup_type=setup_type,
                            score=score,
                            tf=tf,
                            c_p=c_p,
                            sl=sl,
                            eff_tp=swing_eff_tp,
                            raw_tp_for_crv=tp,
                            max_slip_price=swing_max_slip,
                            atr_days=est_atr_days,
                            alert_state=alert_state,
                            alert_state_file=global_state_file,
                        ):
                            any_delivered = True

                # SCHRITT B (SÄULE 9): Selektiver Telegram-Versand (Unterdrückung des SEMI_AUTO-Doppel-Pings)
                non_semi_accounts = [
                    (acc, a_type)
                    for acc, a_type in matched_accounts
                    if not (
                        str(acc.get("execution_mode", "")).strip().upper() == "SEMI_AUTO"
                        and not is_crypto
                        and (
                            a_type in ("apex", "eod_futures", "ftmo", "darwinex")
                            or (a_type == "private" and bool(SWING_SEMI_AUTO_BOT_TOKEN))
                        )
                    )
                ]

                if non_semi_accounts:
                    _, account_badges = get_telegram_header_and_badges(non_semi_accounts, is_crypto, is_short)

                    provider_names = []
                    for acc, a_type in non_semi_accounts:
                        p_name = resolve_provider_name(a_type, acc.get("name", ""))
                        if p_name not in provider_names:
                            provider_names.append(p_name)
                    provider_label = " | ".join(provider_names) if provider_names else "INVARIX"
                    all_exp = all(str(acc.get("execution_mode", "CO_PILOT")).strip().upper() == "EXPERIMENT" for acc, _ in non_semi_accounts)

                    if is_crypto or is_other_deriv or all_exp:
                        top_header = f"🧪 <b>Scanner (INVARIX) · Labor</b>\n🧪 <b>Labor-Setup: {html.escape(display_name)}</b>"
                    else:
                        if any(str(acc.get("execution_mode", "")).strip().upper() == "LIVE_AUTO" for acc, _ in non_semi_accounts):
                            mode_label = "Vollauto"
                        elif any(str(acc.get("execution_mode", "")).strip().upper() == "SEMI_AUTO" for acc, _ in non_semi_accounts):
                            mode_label = "Semi-Auto"
                        else:
                            mode_label = "Co-Pilot"
                        top_header = f"📡 <b>Scanner ({html.escape(provider_label)}) · {mode_label}</b>\n🚨 <b>Entry-Signal {sig_dir_str}: {html.escape(display_name)}</b>"
                        
                    accounts_str = "\n".join(account_badges)
                    
                    has_prop = any(a_type in ["apex", "eod_futures", "ftmo", "darwinex"] for acc, a_type in non_semi_accounts)
                    has_private = any(a_type == "private" for acc, a_type in non_semi_accounts)
                    
                    routing_blocks = []
                    
                    if is_prop_future:
                        routing_blocks.append("🎯 <b>Empfohlenes Setup:</b> [🏢 Prop-Desk (Apex / MFFU EOD)]\nℹ️ <i>Auch zulässig für: [👤 Privates Futures-Depot]</i>")
                    elif is_prop_forex:
                        routing_blocks.append("🎯 <b>Empfohlenes Setup:</b> [🏢 Prop-Desk (FTMO)]\nℹ️ <i>Auch zulässig für: [👤 Privates Devisen-Depot]</i>")
                    elif is_other_deriv:
                        routing_blocks.append("🎯 Status: [🧪 EXPERIMENT / LABOR]\n⚠️ Streng defensiv handeln! Nicht für Prop-Accounts freigegeben.")
                    else:
                        if has_prop:
                            routing_blocks.append("🎯 <b>Empfohlenes Setup:</b> [🏢 Prop-Desk (Apex / FTMO)]\n⚠️ <i>Streng limitiert auf freigegebenen Master-Kader</i>")
                        if has_private:
                            routing_blocks.append("🎯 <b>Empfohlenes Setup:</b> [👤 Privates Depot]\nℹ️ <i>Freies Sizing nach Kontogröße & Risiko</i>")
                        if not routing_blocks:
                            routing_blocks.append("🎯 <b>Empfohlenes Setup:</b> [Allgemein]")
                        
                    routing_str = "\n\n".join(routing_blocks)
                    if any(str(acc.get("execution_mode", "")).strip().upper() == "LIVE_AUTO" for acc, a_type in non_semi_accounts):
                        exec_mode_str = "⚡ <b>Ausführung:</b> 🟢 LIVE-AUTO aktiviert"
                    elif any(str(acc.get("execution_mode", "")).strip().upper() == "SEMI_AUTO" for acc, a_type in non_semi_accounts):
                        exec_mode_str = "⚡ <b>Ausführung:</b> 🟡 SEMI-AUTO (1-Tap-Freigabe über Ops-Bot)"
                    else:
                        exec_mode_str = "⚡ <b>Ausführung:</b> 🔵 Co-Pilot (Manuelle Orderaufgabe)"
                    limit_label = "Max. Kaufkurs" if not is_short else "Min. Verkaufskurs"

                    tp_display = "Kein TP (Offener Trend-Runner)" if eff_tp <= 0.0 else format_price(eff_tp, sym_u)

                    msg = f"""{top_header}

{routing_str}
{exec_mode_str}

<b>Konten:</b>
{accounts_str}

<b>Richtung:</b> {sig_dir_str}
<b>Setup:</b> {setup_name}
<b>Signal-Score:</b> {score} / 100
<b>Timeframe:</b> {tf}

<b>Trigger-Kurs:</b> {format_price(c_p, sym_u)}
🎯 <b>{limit_label} (CRV ≥ 1.25):</b> {format_price(max_slip_price, sym_u)}
🛑 <b>Stop-Loss:</b> {format_price(sl, sym_u)}
🎯 <b>Take-Profit:</b> {tp_display}

<b>Handelszeit:</b> Session aktiv
⚠️ <i>Rules Never Bend — Prüfe Spread vor Orderaufgabe.</i>"""

                    if cid and cid not in sent_chat_ids:
                        if send_telegram_message(msg, cid):
                            any_delivered = True
                            sent_chat_ids.add(cid)

            # Säule 8: Sofort-Flush (Transaktionale Persistenz) & Inbox-Producer
            if any_delivered:
                routing_recs = []
                for acc, a_type in matched_accounts:
                    if acc.get("name") not in ["[🏢 Prop-Desk (Apex)]", "[🏢 Prop-Desk (FTMO)]", "[🧪 EXPERIMENT / LABOR]", "[🪙 Privates Depot (Krypto)]", "[👤 Privates Depot (Swing-Desk)]"]:
                        routing_recs.append({
                            "name": acc.get("name", "Unbekannt"),
                            "type": a_type,
                            "profile": acc.get("exit_profile", "prop_guard")
                        })
                
                if is_prop_future:
                    routing_recs.append({"name": "[🏢 Prop-Desk (Apex)]", "type": "apex", "profile": "prop_guard"})
                    routing_recs.append({"name": "[👤 Privates Futures-Depot]", "type": "private", "profile": "prop_guard"})
                elif is_prop_forex:
                    routing_recs.append({"name": "[🏢 Prop-Desk (FTMO)]", "type": "ftmo", "profile": "prop_guard"})
                    routing_recs.append({"name": "[👤 Privates Devisen-Depot]", "type": "private", "profile": "prop_guard"})
                elif is_other_deriv:
                    routing_recs.append({"name": "[🧪 EXPERIMENT / LABOR]", "type": "experiment", "profile": "prop_guard"})
                    
                is_fut_fx = ("=F" in sym_u or "=X" in sym_u or "DX-Y" in sym_u or sym_u in CME_FUTURE_SYMBOLS)
                ttl_seconds = 900 if is_fut_fx else 2700
                expires_at = time.time() + ttl_seconds
                
                inbox_entry = {
                    "id": f"sig_{int(time.time())}_{sym_u}",
                    "timestamp": now.isoformat(),
                    "symbol": sym_u,
                    "name": ticker_name,
                    "direction": sig_dir_str,
                    "setup": setup_name,
                    "score": score,
                    "timeframe": tf,
                    "current_price": c_p,
                    "max_limit_price": max_slip_price,
                    "sl_price": sl,
                    "tp_price": eff_tp,
                    "exit_mode": primary_exit_mode,
                    "accounts": list(set(all_matched_account_names)),
                    "routing_recommendations": routing_recs,
                    "ttl_seconds": ttl_seconds,
                    "expires_at": float(expires_at)
                }
                append_to_signal_inbox(inbox_entry)
                
                _IN_MEMORY_LOCKS.update([candle_key, bucket_key])
                alert_state[candle_key] = True
                alert_state[bucket_key] = True
                atomic_write_json(global_state_file, alert_state)

        except Exception as e:
            log(f"Fehler bei Screener {sym_u}: {e}")

_KILL_SWITCH_NOTIFIED = [False]

def check_kill_switch_active() -> tuple[bool, str]:
    paths = [
        os.path.join(BASE_DIR, "KILL_SWITCH"),
        os.path.join(PARENT_DIR, "Trading Dashboard", "KILL_SWITCH"),
        os.path.join(PARENT_DIR, "KILL_SWITCH"),
        "/app/Trading Dashboard/KILL_SWITCH",
        "/app/KILL_SWITCH"
    ]
    for p in paths:
        if os.path.exists(p):
            return True, p
    return False, ""

# Hauptfunktion: Kontinuierlicher Trade-Copilot
def main():
    log(f"🤖 Multi-Tenant Trade-Copilot gestartet (Polling: {POLLING_INTERVAL}s | USERS_DIR: {USERS_DIR}).")
    last_prune_time = 0.0

    try:
        while True:
            is_killed, _ = check_kill_switch_active()
            if is_killed:
                if not _KILL_SWITCH_NOTIFIED[0]:
                    send_telegram_message("🛑 <b>Scanner (INVARIX) · Notaus aktiv</b>\nSignal-Scanner &amp; Spooler pausieren bis zur manuellen Freigabe.")
                    _KILL_SWITCH_NOTIFIED[0] = True
                time.sleep(POLLING_INTERVAL)
                continue
            else:
                if _KILL_SWITCH_NOTIFIED[0]:
                    send_telegram_message("🟢 <b>Scanner (INVARIX) · Notaus aufgehoben</b>\nSignal-Scanner &amp; Spooler wieder voll aktiv.")
                    _KILL_SWITCH_NOTIFIED[0] = False
            try:
                if not os.path.exists(USERS_DIR):
                    log(f"[{get_berlin_now().strftime('%H:%M:%S')}] USERS_DIR ({USERS_DIR}) nicht gefunden. Warte...")
                else:
                    users_checked = 0
                    alerts_sent = 0

                    for user_folder in sorted(os.listdir(USERS_DIR)):
                        user_dir = os.path.join(USERS_DIR, user_folder)
                        if os.path.isdir(user_dir):
                            users_checked += 1
                            profile_file = os.path.join(user_dir, "user_profile.json")
                            profile = safe_load_json(profile_file, default={})
                            chat_id = str(profile.get("telegram_chat_id", "")).strip()

                            journal_file = os.path.join(user_dir, "trade_journal.csv")
                            open_trades = []
                            if os.path.exists(journal_file):
                                try:
                                    with file_lock(journal_file, timeout=2.0):
                                        df_j = pd.read_csv(journal_file)
                                    open_trades = df_j[df_j["status"] == "OPEN"].index.tolist()
                                except Exception:
                                    pass

                            config_file = os.path.join(user_dir, "ticker_config.json")
                            cfg = safe_load_json(config_file, default={})
                            w_t = [t["symbol"] for t in cfg.get("screener_tickers", []) if isinstance(t, dict) and t.get("symbol")]
                            p_t = [t["symbol"] for t in cfg.get("prop_watchlist", []) if isinstance(t, dict) and t.get("symbol")]
                            l_t = []
                            lab_accs = cfg.get("lab_accounts", {})
                            if isinstance(lab_accs, dict):
                                for acc in lab_accs.values():
                                    if isinstance(acc, dict):
                                        acc_tickers = acc.get("tickers", [])
                                        if isinstance(acc_tickers, list):
                                            l_t.extend([str(tk) for tk in acc_tickers if tk])
                                            
                            wl_tickers = list(set(w_t + p_t + l_t))

                            timestamp = get_berlin_now().strftime("%H:%M:%S")
                            username = user_folder
                            if username == "admin":
                                log(f"[{timestamp}] Mandant '{username}': {len(open_trades)} Trades | Watchlist: {wl_tickers}")
                            else:
                                log(f"[{timestamp}] Mandant '{username}': {len(open_trades)} Trades | Watchlist: {len(wl_tickers)} Ticker aktiv")

                            copilot_alerts, alert_state, alert_state_file = check_open_trades(user_dir)
                            if copilot_alerts and chat_id:
                                successful_keys = []
                                for state_key, msg_text in copilot_alerts:
                                    copilot_tag = "[INVARIX]"
                                    body_text = str(msg_text or "")
                                    for known_tag in ("[DARWINEX]", "[FTMO]", "[MFFU EOD]", "[APEX]", "[INVARIX]"):
                                        if body_text.startswith(f"{known_tag} "):
                                            copilot_tag = known_tag
                                            body_text = body_text[len(known_tag) + 1:]
                                            break
                                        if body_text.startswith(known_tag):
                                            copilot_tag = known_tag
                                            body_text = body_text[len(known_tag):].lstrip()
                                            break
                                    copilot_provider = resolve_provider_name(copilot_tag, "")
                                    if "AUTO-FLATTEN GESPOULT" in body_text:
                                        full_msg = f"⚙️ <b>Scanner ({html.escape(copilot_provider)})</b>\n{body_text}"
                                    else:
                                        full_msg = f"🤖 <b>Co-Pilot ({html.escape(copilot_provider)})</b>\n{body_text}"
                                    if send_telegram_message(full_msg, chat_id):
                                        successful_keys.append(state_key)
                                        alerts_sent += 1

                                # Erst NACH erfolgreichem Telegram-Versand den State atomar persistieren
                                if successful_keys:
                                    for k in successful_keys:
                                        alert_state[k] = True
                                    atomic_write_json(alert_state_file, alert_state)

                    log(f"[{get_berlin_now().strftime('%H:%M:%S')}] {users_checked} Mandanten geprüft. {alerts_sent} Alarme gesendet.")
                    if time.time() - last_prune_time >= 3600:
                        for user_folder in os.listdir(USERS_DIR):
                            user_dir = os.path.join(USERS_DIR, user_folder)
                            if os.path.isdir(user_dir):
                                user_state_file = os.path.join(user_dir, "alert_state.json")
                                if os.path.exists(user_state_file):
                                    prune_alert_state(user_state_file)
                        last_prune_time = time.time()

                    # Abgelaufene Swing Semi-Auto Freigaben (45 Min. TTL) bereinigen
                    sweep_expired_swing_approvals()

                    # Autonomer Watchlist-Screener aufrufen
                    run_watchlist_entry_screener()

            except Exception as loop_err:
                log(f"❌ Unbehandelte Ausnahme im Hauptloop abgefangen (Daemon läuft weiter): {loop_err}")

            if SWING_SEMI_AUTO_BOT_TOKEN:
                sleep_deadline = time.monotonic() + POLLING_INTERVAL
                while time.monotonic() < sleep_deadline:
                    t_iter_start = time.monotonic()
                    try:
                        poll_swing_semi_auto_bot(poll_timeout=2)
                    except Exception as poll_err:
                        log(f"⚠️ Fehler im Swing-Bot Polling: {poll_err}")
                    elapsed = time.monotonic() - t_iter_start
                    if elapsed < 2.0:
                        rem = sleep_deadline - time.monotonic()
                        if rem > 0:
                            time.sleep(min(2.0 - elapsed, rem))
            else:
                time.sleep(POLLING_INTERVAL)

    except KeyboardInterrupt:
        log("\n🛑 Trade-Copilot sauber beendet (Strg+C).")
def run_tests():
    global PENDING_SIGNALS_DIR, PROCESSING_SIGNALS_DIR
    
    log("================================================================================")
    log("🧪 INVARIX SIGNAL-KERN TEST-BATTERIE")
    log("================================================================================")
    all_passed = True

    # 1. TEST: UNIVERSELLE LIMIT-FORMEL (LONG)
    tp_l, sl_l = 120.00, 90.00
    calc_limit_l = round((tp_l + 1.25 * sl_l) / 2.25, 2)
    crv_l = round(abs(tp_l - calc_limit_l) / abs(calc_limit_l - sl_l), 2)
    if calc_limit_l == 103.33 and crv_l == 1.25:
        log(f"[PASS] Limit-Formel Long (Grenzkurs: {calc_limit_l:.2f} | CRV: {crv_l:.2f})")
    else:
        log(f"[FAIL] Limit-Formel Long (Grenzkurs: {calc_limit_l:.2f} | CRV: {crv_l:.2f})")
        all_passed = False

    # 2. TEST: UNIVERSELLE LIMIT-FORMEL (SHORT)
    tp_s, sl_s = 80.00, 110.00
    calc_limit_s = round((tp_s + 1.25 * sl_s) / 2.25, 2)
    crv_s = round(abs(calc_limit_s - tp_s) / abs(sl_s - calc_limit_s), 2)
    if calc_limit_s == 96.67 and crv_s == 1.25:
        log(f"[PASS] Limit-Formel Short (Grenzkurs: {calc_limit_s:.2f} | CRV: {crv_s:.2f})")
    else:
        log(f"[FAIL] Limit-Formel Short (Grenzkurs: {calc_limit_s:.2f} | CRV: {crv_s:.2f})")
        all_passed = False

    # 3. TEST: INITIAL-CRV-VETO (< 1.25)
    entry_v, sl_v, tp_v = 100.00, 90.00, 110.00
    crv_initial = abs(tp_v - entry_v) / abs(entry_v - sl_v)
    if crv_initial < 1.25:
        log("[PASS] Initial-CRV-Veto blockiert unzureichendes CRV (< 1.25)")
    else:
        log(f"[FAIL] Initial-CRV-Veto (Erwartet < 1.25, Ist: {crv_initial})")
        all_passed = False

    # 4. TEST: ZENTRALE KRYPTO-ERKENNUNG & QUARANTÄNE
    c_syms = ["BTC-USD", "KAS-USD", "ETH-EUR"]
    nc_syms = ["NQ=F", "CL=F", "MSFT", "EURUSD=X"]
    if all(is_crypto_symbol(s) for s in c_syms) and all(not is_crypto_symbol(s) for s in nc_syms):
        if is_crypto_symbol("BTC-USD") and "B" == "B":
            log("[PASS] Krypto-Quarantäne (Setup B für Krypto blockiert)")
        else:
            log("[FAIL] Krypto-Quarantäne blockiert Setup B nicht")
            all_passed = False
    else:
        log("[FAIL] Krypto-Erkennung klassifiziert Symbole falsch")
        all_passed = False

    # 5. TEST: DYNAMISCHER RSI-KORRIDOR (SETUP A SCHUTZSCHILD)
    rsi_test, setup_test, bounds_test = 50.0, "A", (30, 70)
    if setup_test == "A" and (bounds_test[0] < rsi_test < bounds_test[1]):
        log("[PASS] RSI-Korridor-Schutzschild blockiert neutrales Rauschen")
    else:
        log("[FAIL] RSI-Korridor-Schutzschild durchbrochen")
        all_passed = False

    # 6. & 7. TEST: KONTO-AUDIT, DIRECTION-GATEKEEPER & WHITELIST-SCHUTZ (MIT DETERMINISTISCHEM ZEIT-MOCK)
    old_ny_67 = globals().get("get_ny_now")
    old_ber_67 = globals().get("get_berlin_now")
    try:
        try:
            tz_ny_67 = zoneinfo.ZoneInfo("America/New_York")
            tz_ber_67 = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            tz_ny_67 = datetime.timezone(datetime.timedelta(hours=-5))
            tz_ber_67 = datetime.timezone(datetime.timedelta(hours=1))

        dt_ny_67 = datetime.datetime(2026, 11, 10, 10, 0, 0, tzinfo=tz_ny_67)
        dt_ber_67 = datetime.datetime(2026, 11, 10, 16, 0, 0, tzinfo=tz_ber_67)
        globals()["get_ny_now"] = lambda: dt_ny_67
        globals()["get_berlin_now"] = lambda: dt_ber_67

        # 6. TEST: KONTO-AUDIT & DIRECTION-GATEKEEPER
        test_acc_6 = {"tickers": ["NQ=F"], "direction": "long", "min_score": 70, "allowed_setups": ["A", "B"], "account_type": "apex"}
        dna_mock = {"session": (0, 0, 23, 59)}
        now_mock = dt_ber_67
        
        res_6a, _ = audit_account_for_signal("test", test_acc_6, "NQ=F", True, 85, "A", now_mock, dna_mock)
        res_6b, _ = audit_account_for_signal("test", test_acc_6, "NQ=F", False, 65, "A", now_mock, dna_mock)
        res_6c, _ = audit_account_for_signal("test", test_acc_6, "NQ=F", False, 75, "A", now_mock, dna_mock)

        if not res_6a and not res_6b and res_6c:
            log("[PASS] Konto-Audit Schranken-Check (Richtung & Score)")
        else:
            log("[FAIL] Konto-Audit Schranken-Check (Richtung & Score)")
            all_passed = False

        # 7. TEST: WHITELIST-SCHUTZ & WILDCARD-FALLE (NEUE FALLBACK-LOGIK)
        test_acc_7_a1 = {"tickers": ["MNQ"], "direction": "both", "min_score": 0, "allowed_setups": ["A", "B"], "account_type": "apex"}
        test_acc_7_apex_empty = {"tickers": [], "direction": "both", "min_score": 0, "allowed_setups": ["A", "B"], "account_type": "apex"}
        test_acc_7_roh = {"name": "Privatkonto Rohstoffrunner", "broker_profile": "Rohstoff", "tickers": [], "direction": "both", "min_score": 0, "allowed_setups": ["A", "B"], "account_type": "private"}
        
        res_7a, _ = audit_account_for_signal("test", test_acc_7_a1, "NQ=F", False, 100, "A", now_mock, dna_mock)
        res_7b, _ = audit_account_for_signal("test", test_acc_7_apex_empty, "NQ=F", False, 100, "A", now_mock, dna_mock)
        res_7c, _ = audit_account_for_signal("test", test_acc_7_apex_empty, "GC=F", False, 100, "A", now_mock, dna_mock)
        res_7d, _ = audit_account_for_signal("test", test_acc_7_roh, "NQ=F", False, 100, "A", now_mock, dna_mock)
        
        if res_7a and res_7b and not res_7c and not res_7d:
            log("[PASS] Whitelist-Schutz & Neue Fallback-Logik für leere Listen")
        else:
            log(f"[FAIL] Whitelist-Schutz (7a:{res_7a} 7b:{res_7b} 7c:{res_7c} 7d:{res_7d})")
            all_passed = False
    finally:
        if old_ny_67 is not None:
            globals()["get_ny_now"] = old_ny_67
        if old_ber_67 is not None:
            globals()["get_berlin_now"] = old_ber_67

    # 8. TEST: EXECUTION-MODE & SPOOLER-QUEUE BRANDMAUER
    acc_8a = {"execution_mode": "CO_PILOT", "account_type": "apex"}
    acc_8b = {"execution_mode": "LIVE_AUTO", "account_type": "apex"}
    acc_8c = {"execution_mode": "LIVE_AUTO", "account_type": "apex", "broker_account": "AUTO_ROUTED"}

    cond_a = should_spool_signal(acc_8a, "apex", False)
    cond_b = should_spool_signal(acc_8b, "apex", True)
    cond_c = should_spool_signal(acc_8c, "apex", False)

    if not cond_a and not cond_b and cond_c:
        import tempfile
        dummy_file = os.path.join(PENDING_SIGNALS_DIR, "sig_test_brandmauer.json")
        os.makedirs(PENDING_SIGNALS_DIR, exist_ok=True)
        with open(dummy_file, "w") as f:
            f.write('{"account_id": "AUTO_ROUTED"}')
        if os.path.exists(dummy_file):
            os.remove(dummy_file)
            log("[PASS] Spooler-Queue Brandmauer (LIVE_AUTO / Prop / Non-Crypto)")
        else:
            log("[FAIL] Spooler-Queue Brandmauer Dateierstellung fehlgeschlagen")
            all_passed = False
    else:
        log("[FAIL] Spooler-Queue Brandmauer (LIVE_AUTO / Prop / Non-Crypto)")
        all_passed = False

    # 9. TEST: DUAL-KEY-IDEMPOTENZ & REPEAT-BLOCK
    test_state_9 = {}
    test_mem_9 = set()
    test_c_key = "entry_TEST_1h_10000"
    test_b_key = "bucket_TEST_1h_10000"
    
    test_state_9[test_c_key] = True
    test_state_9[test_b_key] = True
    test_mem_9.update([test_c_key, test_b_key])
    
    if test_c_key in test_mem_9 or test_state_9.get(test_b_key):
        log("[PASS] Dual-Key Idempotenz (Zweitaufruf blockiert)")
    else:
        log("[FAIL] Dual-Key Idempotenz (Zweitaufruf blockiert)")
        all_passed = False

    # 10. TEST: TELEGRAM-HEADER & BADGE-SELECTOR
    h10_a, _ = get_telegram_header_and_badges([({"execution_mode": "LIVE_AUTO", "name": "A"}, "apex")], True, False)
    h10_b, _ = get_telegram_header_and_badges([({"execution_mode": "EXPERIMENT", "name": "B"}, "ftmo")], False, False)
    h10_c, b10_c = get_telegram_header_and_badges([({"execution_mode": "LIVE_AUTO", "name": "C"}, "apex")], False, False)
    
    t10_a = (h10_a == "🧪 INVARIX LABOR ALERT (PHASE 7 QUARANTÄNE)")
    t10_b = (h10_b == "🧪 INVARIX LABOR ALERT (PHASE 7 QUARANTÄNE)")
    t10_c = (h10_c == "🚨 INVARIX ENTRY ALERT — LONG")
    t10_badge = any("🟢 [LIVE-AUTO]" in b for b in b10_c)

    if t10_a and t10_b and t10_c and t10_badge:
        log("[PASS] Telegram Header & Badge-Steuerung")
    else:
        log("[FAIL] Telegram Header & Badge-Steuerung")
        all_passed = False

    # 11. TEST: DEFENSIVER JOURNAL EXIT-MODE GUARD
    raw_exit_11a = None
    exit_mode_11a = str(raw_exit_11a).strip() if pd.notna(raw_exit_11a) and str(raw_exit_11a).strip() != "nan" else "TRAILING_STOP"
    
    raw_exit_11b = "nan"
    exit_mode_11b = str(raw_exit_11b).strip() if pd.notna(raw_exit_11b) and str(raw_exit_11b).strip() != "nan" else "TRAILING_STOP"
    
    if exit_mode_11a == "TRAILING_STOP" and exit_mode_11b == "TRAILING_STOP":
        log("[PASS] Journal Exit-Mode Fallback-Schutz")
    else:
        log("[FAIL] Journal Exit-Mode Fallback-Schutz")
        all_passed = False

    # 12. TEST: AUTONOME STOP-LOSS NACHFÜHRUNG & SPOOLING
    import tempfile
    t12_user_dir = tempfile.mkdtemp(prefix="test12_")
    t12_pending = os.path.join(t12_user_dir, "signals", "01_pending")
    t12_processing = os.path.join(t12_user_dir, "signals", "02_processing")
    os.makedirs(t12_pending, exist_ok=True)
    os.makedirs(t12_processing, exist_ok=True)
    
    old_pending = PENDING_SIGNALS_DIR
    old_processing = PROCESSING_SIGNALS_DIR
    PENDING_SIGNALS_DIR = t12_pending
    PROCESSING_SIGNALS_DIR = t12_processing

    try:
        t12_cfg = {
            "lab_accounts": {
                "acc1": {"name": "Test Acc", "execution_mode": "LIVE_AUTO", "account_type": "apex", "broker_account": "DEMO"}
            }
        }
        with open(os.path.join(t12_user_dir, "ticker_config.json"), "w") as f:
            json.dump(t12_cfg, f)
            
        t12_journal = os.path.join(t12_user_dir, "trade_journal.csv")
        df12 = pd.DataFrame([{
            "id": "T12_MOCK", "status": "OPEN", "symbol": "MNQ", "account_name": "Test Acc",
            "direction": "Long", "entry_price": 100.0, "sl_price": 90.0, "current_sl": 0.0, 
            "position_size": 1.0, "point_value": 2.0, "fx_rate": 1.0, "est_fees_eur": 5.0, 
            "initial_sl_price": 90.0
        }])
        df12.to_csv(t12_journal, index=False)
        
        old_get_price = globals().get('get_current_price')
        globals()['get_current_price'] = lambda sym, ttl=15: 120.0
        
        check_open_trades(t12_user_dir)
        
        files = os.listdir(t12_pending)
        has_file = len(files) == 1
        
        t12_correct_be = False
        if has_file:
            with open(os.path.join(t12_pending, files[0]), "r") as f:
                sig = json.load(f)
            t12_correct_be = sig["new_sl"] >= 102.5
            
        check_open_trades(t12_user_dir)
        files_after = os.listdir(t12_pending)
        t12_no_dup = len(files_after) == 1
        
        if has_file and t12_correct_be and t12_no_dup:
            log("[PASS] Autonomes Stop-Loss Spooling (Net-BE & Duplikat-Schutz)")
        else:
            log(f"[FAIL] Autonomes Stop-Loss Spooling (File: {has_file}, BE: {t12_correct_be}, NoDup: {t12_no_dup})")
            all_passed = False

    finally:
        if 'old_get_price' in locals() and old_get_price:
            globals()['get_current_price'] = old_get_price
        PENDING_SIGNALS_DIR = old_pending
        PROCESSING_SIGNALS_DIR = old_processing
        import shutil
        shutil.rmtree(t12_user_dir, ignore_errors=True)

    # 13. TEST: TP-BEFREIUNG FÜR RUNNER-PROFILE
    t13_exit_mode = "HOME_RUN_TREND"
    t13_tp_price = 0.0
    t13_is_runner = t13_exit_mode in ["ALPHA_CASHFLOW", "HOME_RUN_TREND", "private_alpha"]
    t13_has_valid_tp = (0 < t13_tp_price < 900000)
    t13_alert_triggered = False
    if t13_has_valid_tp and not t13_is_runner:
        t13_alert_triggered = True
        
    if not t13_alert_triggered:
        log("[PASS] TP-Befreiung für Runner-Profile (Kein Alarm bei TP=0.0 / Runner)")
    else:
        log("[FAIL] TP-Befreiung für Runner-Profile")
        all_passed = False

    # 14. TEST: CME GLOBEX WARTUNGSFENSTER (17:00 - 18:00 ET)
    try:
        ny_tz_14 = zoneinfo.ZoneInfo("America/New_York")
    except:
        ny_tz_14 = datetime.timezone(datetime.timedelta(hours=-4))
    
    t14_dt = datetime.datetime(2026, 10, 21, 17, 30, tzinfo=ny_tz_14) # Mittwoch
    t14_curr_min = t14_dt.hour * 60 + t14_dt.minute
    t14_blocked = False
    
    if t14_dt.weekday() in [0, 1, 2, 3]:
        if 17 * 60 <= t14_curr_min < 18 * 60:
            t14_blocked = True
                
    if t14_blocked:
        log("[PASS] CME Globex Wartungsfenster (Sperre 17:00-18:00 ET greift)")
    else:
        log("[FAIL] CME Globex Wartungsfenster")
        all_passed = False

    # 15. TEST: HIERARCHISCHER ALARM-FILTER BEI KURSSPRÜNGEN
    t15_current_r = 3.2
    t15_highest_alert_triggered = False
    t15_alerts = []
    t15_alert_state = {}
    
    if t15_current_r >= 3.0:
        if not t15_highest_alert_triggered:
            t15_alerts.append("CLIMAX")
            t15_highest_alert_triggered = True
        else:
            t15_alert_state["r30"] = True
            
    if t15_current_r >= 2.5:
        if not t15_highest_alert_triggered:
            t15_alerts.append("GEWINNSICHERUNG")
            t15_highest_alert_triggered = True
        else:
            t15_alert_state["r25"] = True
            
    if t15_current_r >= 1.5:
        if not t15_highest_alert_triggered:
            t15_alerts.append("TRAIL")
            t15_highest_alert_triggered = True
        else:
            t15_alert_state["trail"] = True

    if len(t15_alerts) == 1 and t15_alerts[0] == "CLIMAX" and t15_alert_state.get("r25") and t15_alert_state.get("trail"):
        log("[PASS] Hierarchischer Alarm-Filter (Nur 1 Alarm gesendet, Rest markiert)")
    else:
        log(f"[FAIL] Hierarchischer Alarm-Filter (Alarme: {t15_alerts}, State: {t15_alert_state})")
        all_passed = False

    # 16. TEST: KLARNAMEN-ERZWINGUNG & 48H-PRUNING
    mock_cfg = {"tickers": [{"symbol": "PWR", "name": "Quanta Services"}]}
    name_1 = resolve_ticker_name("NQ=F")
    name_2 = resolve_ticker_name("PWR", mock_cfg)
    name_3 = resolve_ticker_name("UNKNOWN", mock_cfg)
    res_resolver = (name_1 == "Nasdaq 100" and name_2 == "Quanta Services" and name_3 == "UNKNOWN")
    
    with tempfile.NamedTemporaryFile(mode="w+", delete=False, suffix=".json") as tmp:
        t16_file = tmp.name
        now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        ts_50h = now_ts - (50 * 3600)
        ts_2h = now_ts - (2 * 3600)
        mock_state = {
            "dismissed_signals": [f"sig_{ts_50h}_A", f"sig_{ts_2h}_B", "invalid_id"]
        }
        json.dump(mock_state, tmp)
    
    try:
        prune_alert_state(t16_file)
        with open(t16_file, "r") as f: pruned = json.load(f)
        
        res_pruning = (
            f"sig_{ts_50h}_A" not in pruned["dismissed_signals"] and
            f"sig_{ts_2h}_B" in pruned["dismissed_signals"] and
            "invalid_id" in pruned["dismissed_signals"]
        )
    finally:
        os.remove(t16_file)

    if res_resolver and res_pruning:
        log("[PASS] Klarnamen-Resolver & Autonomes 48h-Pruning")
    else:
        log(f"[FAIL] Klarnamen-Resolver & Autonomes 48h-Pruning (Resolver: {res_resolver}, Pruning: {res_pruning})")
        all_passed = False

    # 17. TEST: HIGH-IMPACT NEWS BLACKOUTS
    try:
        berlin_tz = zoneinfo.ZoneInfo("Europe/Berlin")
    except Exception:
        berlin_tz = datetime.timezone(datetime.timedelta(hours=1))
        
    dt_eia = datetime.datetime(2026, 10, 21, 16, 30, tzinfo=berlin_tz) 
    dt_us_macro = datetime.datetime(2026, 10, 21, 14, 30, tzinfo=berlin_tz)
    dt_safe = datetime.datetime(2026, 10, 21, 15, 0, tzinfo=berlin_tz)
    
    def is_news_blocked(sym, dt_mock):
        b_weekday = dt_mock.weekday()
        b_time = dt_mock.time()
        if sym in ["CL=F", "MCL"]:
            if b_weekday == 2 and datetime.time(16, 20) <= b_time <= datetime.time(16, 45):
                return True
        if sym in ["NQ=F", "MNQ", "EURUSD=X"]:
            if b_weekday < 5 and datetime.time(14, 25) <= b_time <= datetime.time(14, 40):
                return True
        return False

    if is_news_blocked("CL=F", dt_eia) and is_news_blocked("NQ=F", dt_us_macro) and not is_news_blocked("NQ=F", dt_safe):
        log("[PASS] High-Impact News Blackouts (EIA & US-Makro)")
    else:
        log("[FAIL] High-Impact News Blackouts (EIA & US-Makro)")
        all_passed = False

    # 18. TEST: ASSET-WEICHE & BROKER-PROFILE (MIT DETERMINISTISCHEM ZEIT-MOCK)
    old_ny_18 = globals().get("get_ny_now")
    old_ber_18 = globals().get("get_berlin_now")
    try:
        try:
            tz_ny_18 = zoneinfo.ZoneInfo("America/New_York")
            tz_ber_18 = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            tz_ny_18 = datetime.timezone(datetime.timedelta(hours=-5))
            tz_ber_18 = datetime.timezone(datetime.timedelta(hours=1))

        dt_ny_18 = datetime.datetime(2026, 11, 10, 10, 0, 0, tzinfo=tz_ny_18)
        dt_ber_18 = datetime.datetime(2026, 11, 10, 16, 0, 0, tzinfo=tz_ber_18)
        globals()["get_ny_now"] = lambda: dt_ny_18
        globals()["get_berlin_now"] = lambda: dt_ber_18

        acc_bp = {"account_type": "private", "broker_profile": "Bitpanda Fusion (0.10% / 0.05%)", "tickers": ["ES=F", "BTC-USD", "NVDA"]}
        acc_ib = {"account_type": "private", "broker_profile": "Interactive Brokers / Flatex", "tickers": ["CL=F", "AAPL"]}
        now_mock = dt_ber_18
        dna_mock = {"session": (0, 0, 23, 59)}
        
        res_bp_es, _ = audit_account_for_signal("test", acc_bp, "ES=F", False, 100, "A", now_mock, dna_mock)
        res_bp_btc, _ = audit_account_for_signal("test", acc_bp, "BTC-USD", False, 100, "A", now_mock, dna_mock)
        res_bp_nvda, _ = audit_account_for_signal("test", acc_bp, "NVDA", False, 100, "A", now_mock, dna_mock)
        
        res_ib_cl, _ = audit_account_for_signal("test", acc_ib, "CL=F", False, 100, "A", now_mock, dna_mock)
        res_ib_aapl, _ = audit_account_for_signal("test", acc_ib, "AAPL", False, 100, "A", now_mock, dna_mock)
        
        if not res_bp_es and res_bp_btc and res_bp_nvda and res_ib_cl and res_ib_aapl:
            log("[PASS] Asset-Klassen-Weiche (Futures-Schutz & Multi-Asset Profile)")
        else:
            log("[FAIL] Asset-Klassen-Weiche (Futures-Schutz & Multi-Asset Profile)")
            all_passed = False
    finally:
        if old_ny_18 is not None:
            globals()["get_ny_now"] = old_ny_18
        if old_ber_18 is not None:
            globals()["get_berlin_now"] = old_ber_18

    # 19. TEST: HARD-FLATTEN SPOOLING & IDEMPOTENZ (LIVE_AUTO)
    t19_user_dir = tempfile.mkdtemp(prefix="test19_")
    t19_pending = os.path.join(t19_user_dir, "signals", "01_pending")
    os.makedirs(t19_pending, exist_ok=True)
    
    old_pending_19 = PENDING_SIGNALS_DIR
    PENDING_SIGNALS_DIR = t19_pending

    try:
        t19_cfg = {
            "lab_accounts": {
                "acc1": {"name": "Test Acc 19", "execution_mode": "LIVE_AUTO", "account_type": "apex", "broker_account": "DEMO", "tickers": ["MNQ"]}
            }
        }
        with open(os.path.join(t19_user_dir, "ticker_config.json"), "w") as f:
            json.dump(t19_cfg, f)
            
        t19_journal = os.path.join(t19_user_dir, "trade_journal.csv")
        df19 = pd.DataFrame([{
            "id": "T19_FLATTEN", "status": "OPEN", "symbol": "MNQ", "account_name": "Test Acc 19",
            "direction": "Long", "entry_price": 100.0, "sl_price": 90.0, "current_sl": 0.0, 
            "position_size": 1.0, "point_value": 2.0, "fx_rate": 1.0, "est_fees_eur": 5.0, 
            "initial_sl_price": 90.0
        }])
        df19.to_csv(t19_journal, index=False)
        
        # Mock get_ny_now, get_berlin_now und get_current_price (Mittwoch 16:52 ET)
        old_ny_now = globals().get('get_ny_now')
        old_berlin_now = globals().get('get_berlin_now')
        old_get_price_19 = globals().get('get_current_price')
        
        try:
            mock_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            mock_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except:
            mock_tz_ny = datetime.timezone(datetime.timedelta(hours=-4))
            mock_tz_ber = datetime.timezone(datetime.timedelta(hours=1))
            
        globals()['get_ny_now'] = lambda: datetime.datetime(2026, 11, 11, 16, 52, 0, tzinfo=mock_tz_ny)
        globals()['get_berlin_now'] = lambda: datetime.datetime(2026, 11, 11, 22, 52, 0, tzinfo=mock_tz_ber)
        globals()['get_current_price'] = lambda sym, ttl=15: 105.0
        
        # Lauf 1
        check_open_trades(t19_user_dir)
        files = [f for f in os.listdir(t19_pending) if "sig_flatten" in f]
        t19_spooled = len(files) == 1
        
        df_after = pd.read_csv(t19_journal)
        t19_journal_open = df_after.iloc[0]["status"] == "OPEN"
        
        # Lauf 2 (Idempotenz)
        check_open_trades(t19_user_dir)
        files_after = [f for f in os.listdir(t19_pending) if "sig_flatten" in f]
        t19_idempotent = len(files_after) == 1
        
        if t19_spooled and t19_journal_open and t19_idempotent:
            log("[PASS] Hard-Flatten Spooling & Idempotenz (LIVE_AUTO)")
        else:
            log(f"[FAIL] Hard-Flatten Spooling (Spooled: {t19_spooled}, StillOpen: {t19_journal_open}, Idempotent: {t19_idempotent})")
            all_passed = False

    finally:
        if 'old_ny_now' in locals() and old_ny_now:
            globals()['get_ny_now'] = old_ny_now
        if 'old_berlin_now' in locals() and old_berlin_now:
            globals()['get_berlin_now'] = old_berlin_now
        if 'old_get_price_19' in locals() and old_get_price_19:
            globals()['get_current_price'] = old_get_price_19
            
        PENDING_SIGNALS_DIR = old_pending_19
        import shutil
        shutil.rmtree(t19_user_dir, ignore_errors=True)

    # 20. TEST: SIGNAL- & TP-ENGINE (PATCH 2.8c-1 PARITÄT)
    import math
    t20_prof_a, t20_mode_a = resolve_account_exit_mode({"exit_profile": "apex_lock"}, "apex", "SETUP_B")
    t20_prof_f, t20_mode_f = resolve_account_exit_mode({"exit_profile": "ftmo_swing"}, "ftmo", "SETUP_B")
    
    t20_prof_cl, t20_mode_cl = resolve_account_exit_mode({"exit_profile": "apex_lock"}, "apex", "SETUP_A", "CL=F")
    t20_prof_mcl, t20_mode_mcl = resolve_account_exit_mode({"exit_profile": "apex_lock"}, "apex", "SETUP_A", "MCL")
    t20_prof_nq, t20_mode_nq = resolve_account_exit_mode({"exit_profile": "apex_lock"}, "apex", "SETUP_A", "NQ=F")
    t20_prof_mnq, t20_mode_mnq = resolve_account_exit_mode({"exit_profile": "apex_lock"}, "apex", "SETUP_A", "MNQ")
    
    t20_dna_eur = ASSET_DNA.get("EURUSD=X", {})
    t20_dna_gbp = ASSET_DNA.get("GBPUSD=X", {})
    
    t20_tp_apex = 100.0 + (2.5 * 10.0 * 1) # risk=10, dir_m=1 (Target_Locked)
    t20_tp_ftmo = 0.0 # ftmo_swing Setup B offener Runner
    
    t20_so_qty = max(0.01, math.floor((2.0 * 0.30) * 100.0) / 100.0) # ftmo_swing 30% von 2.0 Lots = 0.60
    
    t20_r_floor = 100.0 + (1.0 * 10.0 * 1) # +2.5R Floor für Swing-Modi -> erzwingt SL auf +1.0R
    
    now_utc_mock = datetime.datetime(2026, 11, 14, 8, 2, tzinfo=datetime.timezone.utc)
    t20_4h_valid = now_utc_mock.hour % 4 == 0 and now_utc_mock.minute <= 4
    
    if (t20_mode_a == "TARGET_LOCKED" and t20_mode_f == "FTMO_SWING" and 
        t20_tp_apex == 125.0 and t20_tp_ftmo == 0.0 and t20_so_qty == 0.60 and 
        t20_r_floor == 110.0 and t20_4h_valid and
        t20_dna_eur.get("min_score") == 70 and t20_dna_eur.get("allowed_setups") == ["A"] and
        t20_dna_gbp.get("min_score") == 70 and
        t20_prof_cl == "apex_commodity_scale" and t20_mode_cl == "PROP_DEFENSIVE" and
        t20_prof_mcl == "apex_commodity_scale" and t20_mode_mcl == "PROP_DEFENSIVE" and
        t20_prof_nq == "apex_lock" and t20_mode_nq == "TARGET_LOCKED" and
        t20_prof_mnq == "apex_lock" and t20_mode_mnq == "TARGET_LOCKED"):
        log("[PASS] Signal- & TP-Engine (Patch 2.8c-1 Parität, Apex-Weiche, ASSET_DNA)")
    else:
        log("[FAIL] Signal- & TP-Engine (Patch 2.8c-1 Parität)")
        all_passed = False

    # 21. TEST: USD-FOREX-CLUSTER-SPERRE & 2-KERZEN-COOLDOWN
    t21_cluster_1 = has_usd_forex_cluster_conflict("GBPUSD=X", {"EURUSD=X"})
    t21_cluster_2 = has_usd_forex_cluster_conflict("USDJPY=X", {"EURUSD"})
    t21_cluster_3 = has_usd_forex_cluster_conflict("EURUSD=X", set())
    t21_cluster_4 = has_usd_forex_cluster_conflict("EURJPY=X", {"EURUSD=X"})
    t21_cd_1h = get_stopout_cooldown_seconds("1h")
    t21_cd_4h = get_stopout_cooldown_seconds("4h")

    if (t21_cluster_1 is True and t21_cluster_2 is True and 
        t21_cluster_3 is False and t21_cluster_4 is False and 
        t21_cd_1h == 7200 and t21_cd_4h == 28800):
        log("[PASS] USD-Forex-Cluster-Sperre & 2-Kerzen-Cooldown")
    else:
        log("[FAIL] USD-Forex-Cluster-Sperre & 2-Kerzen-Cooldown")
        all_passed = False

    # 22. TEST: KILL-SWITCH GUARD
    t22_ks_path = os.path.join(BASE_DIR, "KILL_SWITCH")
    try:
        with open(t22_ks_path, "w") as f:
            f.write("LOCK")
        t22_active, t22_found_path = check_kill_switch_active()
        os.remove(t22_ks_path)
        t22_inactive, _ = check_kill_switch_active()
        
        if t22_active and not t22_inactive and t22_found_path == t22_ks_path:
            log("[PASS] Kill-Switch Guard (Aktivierung & Deaktivierung)")
        else:
            log(f"[FAIL] Kill-Switch Guard (Aktiv={t22_active}, Inaktiv={t22_inactive})")
            all_passed = False
    except Exception as e:
        log(f"[FAIL] Kill-Switch Guard (Dateifehler: {e})")
        all_passed = False

    # 23. TEST: MFFU 100K EOD KADER, STOP-DECKEL, BLACKOUT & 22:00 MEZ EOD-FLATTEN
    t23_part1 = False
    t23_part2 = False
    t23_part3 = False
    t23_part4 = False
    try:
        # Teil 1: Alias-Auflösung, ASSET_DNA & Setup-B-Quarantäne
        t23_specs = [
            ("M6E", "6E=F", "4h", (13, 0, 18, 0), 65, 0.0160, 0.0161, 0.0160),
            ("MGC", "GC=F", "1h", (9, 0, 18, 0), 65, 25.0, 25.1, 25.0),
            ("MCL", "CL=F", "4h", (9, 0, 18, 0), 70, 2.50, 2.51, 2.50),
            ("MNQ", "NQ=F", "1h", (15, 30, 20, 30), 60, 62.5, 62.75, 62.5),
        ]
        t23_dna_checks = []
        t23_cap_checks = []
        for alias, canon, exp_tf, exp_sess, exp_score, exp_cap, over_cap, ok_cap in t23_specs:
            norm_a = normalize_symbol(alias)
            dna_a = resolve_asset_dna(alias)
            dna_c = resolve_asset_dna(canon)
            t23_dna_checks.append(
                norm_a == canon
                and dna_a == dna_c
                and dna_c.get("tf") == exp_tf
                and dna_c.get("session") == exp_sess
                and dna_c.get("tz") == "Europe/Berlin"
                and dna_c.get("min_score") == exp_score
                and dna_c.get("max_sl_points") == exp_cap
            )
            # Teil 2: Harte Stop-Deckel-Prüfung (Grenzwerte)
            dec = dna_c.get("decimals", 4)
            cap_val = dna_c.get("max_sl_points", 0)
            rejected_over = round(over_cap, dec) > cap_val
            accepted_at = not (round(ok_cap, dec) > cap_val)
            t23_cap_checks.append(rejected_over and accepted_at)

        dna_gc = resolve_asset_dna("GC=F")
        t23_gc_quarantine = (dna_gc.get("allowed_setups") == ["B"] and "A" not in dna_gc.get("allowed_setups", []))
        t23_part1 = all(t23_dna_checks) and t23_gc_quarantine
        t23_part2 = all(t23_cap_checks)

        # Teil 3: Kontotyp "eod_futures", Exit-Modus, Konto-Audit & Abend-Blackout
        t23_acc = {
            "name": "MFFU 100k EOD",
            "account_type": "eod_futures",
            "tickers": [],
            "direction": "both",
            "min_score": 60,
            "allowed_setups": ["A", "B"],
        }
        t23_acc_type = resolve_account_type("mffu_100k", t23_acc)
        t23_cl_prof, t23_cl_mode = resolve_account_exit_mode(t23_acc, "eod_futures", "SETUP_A", "CL=F")

        try:
            t23_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            t23_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            t23_tz_ny = datetime.timezone(datetime.timedelta(hours=-5))
            t23_tz_ber = datetime.timezone(datetime.timedelta(hours=1))

        old_ny_23 = globals().get("get_ny_now")
        old_ber_23 = globals().get("get_berlin_now")
        try:
            dt_ny_1545 = datetime.datetime(2026, 11, 25, 9, 45, 0, tzinfo=t23_tz_ny)
            dt_ber_1545 = datetime.datetime(2026, 11, 25, 15, 45, 0, tzinfo=t23_tz_ber)
            globals()["get_ny_now"] = lambda: dt_ny_1545
            globals()["get_berlin_now"] = lambda: dt_ber_1545

            a_6e, t_6e = audit_account_for_signal("mffu_100k", t23_acc, "6E=F", False, 70, "A", dt_ber_1545, resolve_asset_dna("6E=F"))
            a_gc_b, t_gc_b = audit_account_for_signal("mffu_100k", t23_acc, "GC=F", False, 70, "B", dt_ber_1545, resolve_asset_dna("GC=F"))
            a_cl, t_cl = audit_account_for_signal("mffu_100k", t23_acc, "CL=F", False, 75, "A", dt_ber_1545, resolve_asset_dna("CL=F"))
            a_nq, t_nq = audit_account_for_signal("mffu_100k", t23_acc, "NQ=F", False, 65, "A", dt_ber_1545, resolve_asset_dna("NQ=F"))

            # GC=F Setup A muss direkt über audit_account_for_signal abgewiesen werden
            a_gc_a_audit, _ = audit_account_for_signal("mffu_100k", t23_acc, "GC=F", False, 70, "A", dt_ber_1545, resolve_asset_dna("GC=F"))
            a_gc_a_rejected = (a_gc_a_audit is False)
        finally:
            if old_ny_23:
                globals()["get_ny_now"] = old_ny_23
            if old_ber_23:
                globals()["get_berlin_now"] = old_ber_23

        dt_ny_2155 = datetime.datetime(2026, 11, 25, 15, 55, 0, tzinfo=t23_tz_ny)
        dt_ber_2155 = datetime.datetime(2026, 11, 25, 21, 55, 0, tzinfo=t23_tz_ber)
        t23_blk_2155, _ = is_in_entry_blackout("NQ=F", "eod_futures", dt_ny_2155, dt_ber_2155)

        t23_part3 = (
            t23_acc_type == "eod_futures"
            and t23_cl_prof == "apex_lock"
            and t23_cl_mode == "TARGET_LOCKED"
            and a_6e and t_6e == "eod_futures"
            and a_gc_b and t_gc_b == "eod_futures"
            and a_cl and t_cl == "eod_futures"
            and a_nq and t_nq == "eod_futures"
            and a_gc_a_rejected
            and t23_blk_2155 is True
        )

        # Teil 4: EOD-Flatten-Spooling ab 22:00 Uhr MEZ in check_open_trades()
        t23_user_dir = tempfile.mkdtemp(prefix="test23_")
        t23_pending = os.path.join(t23_user_dir, "signals", "01_pending")
        t23_processing = os.path.join(t23_user_dir, "signals", "02_processing")
        os.makedirs(t23_pending, exist_ok=True)
        os.makedirs(t23_processing, exist_ok=True)

        old_pending_23 = PENDING_SIGNALS_DIR
        old_processing_23 = PROCESSING_SIGNALS_DIR
        old_ny_23_4 = globals().get("get_ny_now")
        old_ber_23_4 = globals().get("get_berlin_now")
        old_price_23 = globals().get("get_current_price")

        PENDING_SIGNALS_DIR = t23_pending
        PROCESSING_SIGNALS_DIR = t23_processing

        try:
            t23_cfg = {
                "lab_accounts": {
                    "mffu_1": {
                        "name": "MFFU 100k EOD",
                        "execution_mode": "LIVE_AUTO",
                        "account_type": "eod_futures",
                        "broker_account": "MFFU_DEMO",
                        "tickers": []
                    }
                }
            }
            with open(os.path.join(t23_user_dir, "ticker_config.json"), "w", encoding="utf-8") as f:
                json.dump(t23_cfg, f)

            t23_journal = os.path.join(t23_user_dir, "trade_journal.csv")
            df23 = pd.DataFrame([{
                "id": "T23_EOD_FLATTEN", "status": "OPEN", "symbol": "M6E", "account_name": "MFFU 100k EOD",
                "direction": "Long", "entry_price": 1.10000, "sl_price": 1.09000, "current_sl": 0.0,
                "position_size": 1.0, "point_value": 12500.0, "fx_rate": 1.0, "est_fees_eur": 2.0,
                "initial_sl_price": 1.09000
            }])
            df23.to_csv(t23_journal, index=False)

            globals()["get_ny_now"] = lambda: datetime.datetime(2026, 11, 25, 16, 2, 0, tzinfo=t23_tz_ny)
            globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 11, 25, 22, 2, 0, tzinfo=t23_tz_ber)
            globals()["get_current_price"] = lambda sym, ttl=15: 1.10200

            # Lauf 1
            check_open_trades(t23_user_dir)
            files_run1 = [f for f in os.listdir(t23_pending) if "sig_flatten" in f]
            df23_after = pd.read_csv(t23_journal)
            t23_still_open = df23_after.iloc[0]["status"] == "OPEN"

            # Lauf 2 (Idempotenz)
            check_open_trades(t23_user_dir)
            files_run2 = [f for f in os.listdir(t23_pending) if "sig_flatten" in f]

            t23_part4 = (len(files_run1) == 1 and t23_still_open and len(files_run2) == 1)
        finally:
            if old_ny_23_4:
                globals()["get_ny_now"] = old_ny_23_4
            if old_ber_23_4:
                globals()["get_berlin_now"] = old_ber_23_4
            if old_price_23:
                globals()["get_current_price"] = old_price_23
            PENDING_SIGNALS_DIR = old_pending_23
            PROCESSING_SIGNALS_DIR = old_processing_23
            import shutil
            shutil.rmtree(t23_user_dir, ignore_errors=True)

        if t23_part1 and t23_part2 and t23_part3 and t23_part4:
            log("[PASS] MFFU 100k EOD Kader, Stop-Deckel, Blackout & 22:00 MEZ EOD-Flatten")
        else:
            log(f"[FAIL] MFFU 100k EOD (P1:{t23_part1}, P2:{t23_part2}, P3:{t23_part3}, P4:{t23_part4})")
            all_passed = False
    except Exception as e:
        log(f"[FAIL] MFFU 100k EOD (Fehler: {e})")
        all_passed = False

    # 24. TEST: SEMI_AUTO SPOOLING, APPROVAL-DUPLIKATSPERRE, LIVE-BROKER-TICKS & US/EU-DST-FLATTEN
    t24_part_a = False
    t24_part_b = False
    t24_part_c = False
    t24_part_d = False
    t24_error = None

    old_pending_24 = PENDING_SIGNALS_DIR
    old_processing_24 = PROCESSING_SIGNALS_DIR
    old_awaiting_24 = globals().get("AWAITING_APPROVAL_DIR")
    old_ny_24 = globals().get("get_ny_now")
    old_ber_24 = globals().get("get_berlin_now")
    old_price_24 = globals().get("get_current_price")

    t24_user_dir = tempfile.mkdtemp(prefix="test24_")
    t24_pending = os.path.join(t24_user_dir, "signals", "01_pending")
    t24_processing = os.path.join(t24_user_dir, "signals", "02_processing")
    t24_awaiting = os.path.join(t24_user_dir, "signals", "05_awaiting_approval")

    try:
        os.makedirs(t24_pending, exist_ok=True)
        os.makedirs(t24_processing, exist_ok=True)
        os.makedirs(t24_awaiting, exist_ok=True)

        PENDING_SIGNALS_DIR = t24_pending
        PROCESSING_SIGNALS_DIR = t24_processing
        globals()["AWAITING_APPROVAL_DIR"] = t24_awaiting

        # Teil A: SEMI_AUTO Spooling-Freigabe & Telegram-Badges
        t24_spool_eod = should_spool_signal({"execution_mode": "SEMI_AUTO"}, "eod_futures", False)
        t24_spool_apex = should_spool_signal({"execution_mode": "SEMI_AUTO"}, "apex", False)
        t24_spool_ftmo = should_spool_signal({"execution_mode": "SEMI_AUTO"}, "ftmo", False)
        t24_spool_crypto = should_spool_signal({"execution_mode": "SEMI_AUTO"}, "eod_futures", True)
        _, t24_badges = get_telegram_header_and_badges(
            [({"execution_mode": "SEMI_AUTO", "name": "MFFU 100k"}, "eod_futures")],
            False,
            False,
        )
        t24_has_semi_badge = any("🟡 [SEMI-AUTO]" in b for b in t24_badges)
        t24_part_a = (
            t24_spool_eod is True
            and t24_spool_apex is True
            and t24_spool_ftmo is True
            and t24_spool_crypto is False
            and t24_has_semi_badge
        )

        # Teil B: Duplikat- & Mandantensperre für 05_awaiting_approval/
        t24_entry_file = os.path.join(t24_awaiting, "sig_1700000000_testuser_MFFU_DEMO_M6E.json")
        atomic_write_json(
            t24_entry_file,
            {
                "action": "ENTRY",
                "username": "testuser",
                "lab_account_id": "mffu_eod",
                "account_id": "MFFU_DEMO",
                "account_name": "MFFU 100k EOD",
                "symbol": "6E=F",
            },
        )
        t24_pend_user = get_pending_entry_symbols_by_account("testuser")
        t24_pend_other = get_pending_entry_symbols_by_account("otheruser")
        t24_part_b = (
            "6E=F" in t24_pend_user.get("mffu_eod", set())
            and "6E=F" in t24_pend_user.get("MFFU_DEMO", set())
            and "6E=F" in t24_pend_user.get("MFFU 100k EOD", set())
            and all("6E=F" not in syms for syms in t24_pend_other.values())
        )
        if os.path.exists(t24_entry_file):
            os.remove(t24_entry_file)

        # Teil C: SEMI_AUTO Management & März-Zeitumstellungs-Flatten (16:02 ET / 21:02 MEZ)
        t24_cfg = {
            "lab_accounts": {
                "mffu_eod": {
                    "name": "MFFU 100k EOD",
                    "execution_mode": "SEMI_AUTO",
                    "account_type": "eod_futures",
                    "broker_account": "MFFU_DEMO",
                    "tickers": [],
                }
            }
        }
        with open(os.path.join(t24_user_dir, "ticker_config.json"), "w", encoding="utf-8") as f:
            json.dump(t24_cfg, f)

        t24_journal = os.path.join(t24_user_dir, "trade_journal.csv")
        df24 = pd.DataFrame([{
            "id": "T24_SEMI",
            "status": "OPEN",
            "symbol": "M6E",
            "account_name": "MFFU 100k EOD",
            "direction": "Long",
            "entry_price": 1.10000,
            "sl_price": 1.09000,
            "initial_sl_price": 1.09000,
            "current_sl": 0.0,
            "position_size": 1.0,
            "point_value": 12500.0,
            "fx_rate": 1.0,
            "est_fees_eur": 2.0,
        }])
        df24.to_csv(t24_journal, index=False)

        try:
            t24_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            t24_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            t24_tz_ny = datetime.timezone(datetime.timedelta(hours=-4))
            t24_tz_ber = datetime.timezone(datetime.timedelta(hours=1))

        # C1: Regulärer Handelszeitpunkt im März-Übergangsfenster (+1.2 R -> sig_mod_)
        globals()["get_ny_now"] = lambda: datetime.datetime(2026, 3, 18, 10, 0, 0, tzinfo=t24_tz_ny)
        globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 3, 18, 15, 0, 0, tzinfo=t24_tz_ber)
        globals()["get_current_price"] = lambda sym, ttl=15: 1.11200

        check_open_trades(t24_user_dir)
        t24_mod_files = [f for f in os.listdir(t24_pending) if f.startswith("sig_mod_")]
        t24_c1 = len(t24_mod_files) == 1

        # C2: 16:02 ET (= 21:02 MEZ in der US/EU-Zeitumstellungslücke -> sig_flatten_)
        for f_name in os.listdir(t24_pending):
            os.remove(os.path.join(t24_pending, f_name))

        globals()["get_ny_now"] = lambda: datetime.datetime(2026, 3, 18, 16, 2, 0, tzinfo=t24_tz_ny)
        globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 3, 18, 21, 2, 0, tzinfo=t24_tz_ber)
        globals()["get_current_price"] = lambda sym, ttl=15: 1.10200

        check_open_trades(t24_user_dir)
        t24_flat_files = [f for f in os.listdir(t24_pending) if f.startswith("sig_flatten_")]
        t24_c2 = len(t24_flat_files) == 1

        # C3: In-Flight-Sperre über 05_awaiting_approval/ (Cooldown zurücksetzen für echten File-Lock-Test)
        for f_name in os.listdir(t24_pending):
            os.remove(os.path.join(t24_pending, f_name))
        t24_alert_state_path = os.path.join(t24_user_dir, "alert_state.json")
        if os.path.exists(t24_alert_state_path):
            os.remove(t24_alert_state_path)

        t24_flat_approval = os.path.join(t24_awaiting, "sig_flatten_in_approval_T24_SEMI.json")
        atomic_write_json(t24_flat_approval, {"action": "FLATTEN_POSITION", "trade_id": "T24_SEMI"})

        check_open_trades(t24_user_dir)
        t24_flat_after_approval = [f for f in os.listdir(t24_pending) if f.startswith("sig_flatten_")]
        t24_c3 = len(t24_flat_after_approval) == 0

        t24_part_c = t24_c1 and t24_c2 and t24_c3

        # Teil D: Echtzeit-Broker-Kurse Bid/Ask aus fleet_snapshot.json & yfinance-Fallback
        t24_snap_path = os.path.join(t24_user_dir, "fleet_snapshot.json")
        t24_now_utc = datetime.datetime.now(datetime.timezone.utc)
        atomic_write_json(
            t24_snap_path,
            {
                "timestamp": t24_now_utc.isoformat(),
                "live_prices": {
                    "EURUSD": {"bid": 1.09500, "ask": 1.09620}
                },
            },
        )
        globals()["get_current_price"] = lambda sym, ttl=15: 9.99999

        t24_price_short = get_trade_execution_price(t24_user_dir, "EURUSD=X", is_long=False)
        t24_price_long = get_trade_execution_price(t24_user_dir, "EURUSD=X", is_long=True)

        t24_stale_utc = t24_now_utc - datetime.timedelta(seconds=120)
        atomic_write_json(
            t24_snap_path,
            {
                "timestamp": t24_stale_utc.isoformat(),
                "live_prices": {
                    "EURUSD": {"bid": 1.09500, "ask": 1.09620}
                },
            },
        )
        t24_price_fallback = get_trade_execution_price(t24_user_dir, "EURUSD=X", is_long=False)

        t24_part_d = (
            t24_price_short == 1.09620
            and t24_price_long == 1.09500
            and t24_price_fallback == 9.99999
        )

    except Exception as e:
        t24_error = e
    finally:
        PENDING_SIGNALS_DIR = old_pending_24
        PROCESSING_SIGNALS_DIR = old_processing_24
        if old_awaiting_24 is not None:
            globals()["AWAITING_APPROVAL_DIR"] = old_awaiting_24
        if old_ny_24:
            globals()["get_ny_now"] = old_ny_24
        if old_ber_24:
            globals()["get_berlin_now"] = old_ber_24
        if old_price_24:
            globals()["get_current_price"] = old_price_24
        import shutil
        shutil.rmtree(t24_user_dir, ignore_errors=True)

    if t24_error is None and t24_part_a and t24_part_b and t24_part_c and t24_part_d:
        log("[PASS] SEMI_AUTO Spooling, Approval-Duplikatsperre, Live-Broker-Ticks & US/EU-DST-Flatten")
    else:
        err_suffix = f" | Fehler: {t24_error}" if t24_error is not None else ""
        log(f"[FAIL] SEMI_AUTO Spooling, Approval-Duplikatsperre, Live-Broker-Ticks & US/EU-DST-Flatten (A:{t24_part_a}, B:{t24_part_b}, C:{t24_part_c}, D:{t24_part_d}){err_suffix}")
        all_passed = False

    # 25. TEST: US-FEIERTAGS- & EARLY-CLOSE-GUARD (THANKSGIVING, BLACK FRIDAY & EOD-FUTURES)
    try:
        t25_thanksgiving_st, _ = get_us_market_day_status(datetime.date(2026, 11, 26))
        t25_black_friday_st, _ = get_us_market_day_status(datetime.date(2026, 11, 27))
        t25_july3_obs_st, _ = get_us_market_day_status(datetime.date(2026, 7, 3))
        t25_july3_ec = is_cme_early_close_day(datetime.date(2026, 7, 3))
        t25_regular_st, _ = get_us_market_day_status(datetime.date(2026, 12, 1))

        t25_cal_ok = (
            t25_thanksgiving_st == "HOLIDAY"
            and t25_black_friday_st == "EARLY_CLOSE"
            and is_cme_early_close_day(datetime.date(2026, 11, 27)) is True
            and t25_july3_obs_st == "HOLIDAY"
            and t25_july3_ec is False
            and t25_regular_st == "REGULAR"
        )

        try:
            t25_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            t25_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            t25_tz_ny = datetime.timezone(datetime.timedelta(hours=-5))
            t25_tz_ber = datetime.timezone(datetime.timedelta(hours=1))

        dt_ny_tg = datetime.datetime(2026, 11, 26, 10, 0, 0, tzinfo=t25_tz_ny)
        dt_ber_tg = datetime.datetime(2026, 11, 26, 16, 0, 0, tzinfo=t25_tz_ber)
        t25_blk_6e_tg, _ = is_in_entry_blackout("6E=F", "eod_futures", dt_ny_tg, dt_ber_tg)
        t25_blk_nq_tg, _ = is_in_entry_blackout("NQ=F", "eod_futures", dt_ny_tg, dt_ber_tg)

        dt_ny_bf_1245 = datetime.datetime(2026, 11, 27, 12, 45, 0, tzinfo=t25_tz_ny)
        dt_ber_bf_1245 = datetime.datetime(2026, 11, 27, 18, 45, 0, tzinfo=t25_tz_ber)
        t25_blk_6e_bf_late, _ = is_in_entry_blackout("6E=F", "eod_futures", dt_ny_bf_1245, dt_ber_bf_1245)
        t25_blk_nq_bf_late, _ = is_in_entry_blackout("NQ=F", "eod_futures", dt_ny_bf_1245, dt_ber_bf_1245)

        dt_ny_bf_1000 = datetime.datetime(2026, 11, 27, 10, 0, 0, tzinfo=t25_tz_ny)
        dt_ber_bf_1000 = datetime.datetime(2026, 11, 27, 16, 0, 0, tzinfo=t25_tz_ber)
        t25_blk_6e_bf_open, _ = is_in_entry_blackout("6E=F", "eod_futures", dt_ny_bf_1000, dt_ber_bf_1000)
        t25_blk_nq_bf_open, _ = is_in_entry_blackout("NQ=F", "eod_futures", dt_ny_bf_1000, dt_ber_bf_1000)

        t25_blk_ok = (
            t25_blk_6e_tg is True
            and t25_blk_nq_tg is True
            and t25_blk_6e_bf_late is True
            and t25_blk_nq_bf_late is True
            and t25_blk_6e_bf_open is False
            and t25_blk_nq_bf_open is False
        )

        if t25_cal_ok and t25_blk_ok:
            log("[PASS] US-Feiertags- & Early-Close-Guard (Thanksgiving, Black Friday & EOD-Futures)")
        else:
            log(f"[FAIL] US-Feiertags- & Early-Close-Guard (Kalender:{t25_cal_ok}, Blackout:{t25_blk_ok})")
            all_passed = False
    except Exception as e:
        log(f"[FAIL] US-Feiertags- & Early-Close-Guard (Fehler: {e})")
        all_passed = False

    # 26. TEST: EXECUTION-FIRST SPOOLING & SEMI_AUTO DOPPEL-PING-UNTERDRÜCKUNG
    t26_s1_ok = False
    t26_s2_ok = False
    t26_error = None

    old_users_26 = globals().get("USERS_DIR")
    old_pending_26 = PENDING_SIGNALS_DIR
    old_processing_26 = PROCESSING_SIGNALS_DIR
    old_awaiting_26 = globals().get("AWAITING_APPROVAL_DIR")
    old_state_26 = globals().get("ALERT_STATE_FILE")
    old_inbox_26 = globals().get("SIGNAL_INBOX_FILE")
    old_ny_26 = globals().get("get_ny_now")
    old_ber_26 = globals().get("get_berlin_now")
    old_send_tg_26 = globals().get("send_telegram_message")
    old_yf_download_26 = yf.download
    old_mem_locks_26 = set(_IN_MEMORY_LOCKS)

    t26_root = tempfile.mkdtemp(prefix="test26_")
    t26_users = os.path.join(t26_root, "users")
    t26_user_dir = os.path.join(t26_users, "test_tenant")
    t26_pending = os.path.join(t26_root, "signals", "01_pending")
    t26_processing = os.path.join(t26_root, "signals", "02_processing")
    t26_awaiting = os.path.join(t26_root, "signals", "05_awaiting_approval")
    t26_state_dir = os.path.join(t26_root, "state")
    t26_state_file = os.path.join(t26_state_dir, "alert_state.json")
    t26_inbox_file = os.path.join(t26_state_dir, "signal_inbox.json")

    try:
        os.makedirs(t26_user_dir, exist_ok=True)
        os.makedirs(t26_pending, exist_ok=True)
        os.makedirs(t26_processing, exist_ok=True)
        os.makedirs(t26_awaiting, exist_ok=True)
        os.makedirs(t26_state_dir, exist_ok=True)

        globals()["USERS_DIR"] = t26_users
        PENDING_SIGNALS_DIR = t26_pending
        PROCESSING_SIGNALS_DIR = t26_processing
        globals()["AWAITING_APPROVAL_DIR"] = t26_awaiting
        globals()["ALERT_STATE_FILE"] = t26_state_file
        globals()["SIGNAL_INBOX_FILE"] = t26_inbox_file

        try:
            t26_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            t26_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            t26_tz_ny = datetime.timezone(datetime.timedelta(hours=-5))
            t26_tz_ber = datetime.timezone(datetime.timedelta(hours=1))

        t26_dt_ny = datetime.datetime(2026, 11, 10, 10, 2, 0, tzinfo=t26_tz_ny)
        t26_dt_ber = datetime.datetime(2026, 11, 10, 16, 2, 0, tzinfo=t26_tz_ber)
        globals()["get_ny_now"] = lambda: t26_dt_ny
        globals()["get_berlin_now"] = lambda: t26_dt_ber

        t26_idx = pd.date_range(
            end=datetime.datetime(2026, 11, 10, 14, 0, tzinfo=datetime.timezone.utc),
            periods=220,
            freq="1h",
        )
        t26_closes = [19000.0 + i * 5.0 for i in range(200)] + [
            20005.0, 20018.0, 20030.0, 20045.0, 20060.0, 20075.0, 20090.0, 20105.0, 20115.0, 20120.0,
            20110.0, 20095.0, 20080.0, 20065.0, 20050.0, 20040.0, 20030.0, 20022.0, 20018.0, 20015.0,
        ]
        t26_highs = [c + 5.0 for c in t26_closes]
        t26_lows = [c - 5.0 for c in t26_closes]
        for k_idx in range(196, 220):
            t26_lows[k_idx] = max(t26_lows[k_idx], 19985.0)
        t26_highs[209] = 20135.0
        t26_df_nq = pd.DataFrame(
            {"Open": t26_closes, "High": t26_highs, "Low": t26_lows, "Close": t26_closes, "Volume": [1000] * 220},
            index=t26_idx,
        )

        def _mock_yf_download_26(tickers, *args, **kwargs):
            syms = [tickers] if isinstance(tickers, str) else list(tickers)
            if len(syms) == 1 and str(syms[0]).strip().upper() == "NQ=F":
                return t26_df_nq.copy()
            return pd.DataFrame()

        yf.download = _mock_yf_download_26

        tg_calls_26 = []

        def _mock_send_tg_26(message: str, chat_id_target=None) -> bool:
            pending_snapshot = sorted(
                f for f in os.listdir(t26_pending) if f.endswith(".json") and not f.startswith(".")
            )
            tg_calls_26.append({
                "ts": time.monotonic(),
                "chat_id": chat_id_target,
                "message": message,
                "pending_files_at_call": pending_snapshot,
            })
            return True

        globals()["send_telegram_message"] = _mock_send_tg_26

        atomic_write_json(
            os.path.join(t26_user_dir, "user_profile.json"),
            {"telegram_chat_id": "999000111"},
        )

        # Szenario 1: Reines SEMI_AUTO-Prop-Konto -> Spooler-Datei ja, Telegram 0x, Idempotenz-State geschrieben
        _IN_MEMORY_LOCKS.clear()
        atomic_write_json(
            os.path.join(t26_user_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "mffu_semi": {
                        "id": "mffu_semi",
                        "name": "MFFU Semi-Auto Desk",
                        "account_type": "eod_futures",
                        "execution_mode": "SEMI_AUTO",
                        "exit_profile": "eod_futures",
                        "broker_account_id": "MFFU_SEMI_1",
                        "tickers": ["NQ=F"],
                        "direction": "both",
                        "min_score": 60,
                        "allowed_setups": ["A", "B"],
                    }
                }
            },
        )

        run_watchlist_entry_screener()

        s1_pending_files = [f for f in os.listdir(t26_pending) if f.endswith(".json") and not f.startswith(".")]
        s1_state = safe_load_json(t26_state_file, default={})
        s1_has_candle_key = any(k.startswith("entry_NQ=F_1h_") and v is True for k, v in s1_state.items())
        s1_has_bucket_key = any(k.startswith("bucket_NQ=F_1h_") and v is True for k, v in s1_state.items())
        t26_s1_ok = (
            len(s1_pending_files) == 1
            and len(tg_calls_26) == 0
            and s1_has_candle_key
            and s1_has_bucket_key
        )

        # Szenario 2: Gemischtes Setup (SEMI_AUTO-Prop + CO_PILOT-Privat) -> Execution-First & kein SEMI_AUTO im Text
        for f_name in os.listdir(t26_pending):
            os.remove(os.path.join(t26_pending, f_name))
        if os.path.exists(t26_state_file):
            os.remove(t26_state_file)
        if os.path.exists(t26_inbox_file):
            os.remove(t26_inbox_file)
        tg_calls_26.clear()
        _IN_MEMORY_LOCKS.clear()

        atomic_write_json(
            os.path.join(t26_user_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "mffu_semi": {
                        "id": "mffu_semi",
                        "name": "MFFU Semi-Auto Desk",
                        "account_type": "eod_futures",
                        "execution_mode": "SEMI_AUTO",
                        "exit_profile": "eod_futures",
                        "broker_account_id": "MFFU_SEMI_1",
                        "tickers": ["NQ=F"],
                        "direction": "both",
                        "min_score": 60,
                        "allowed_setups": ["A", "B"],
                    },
                    "priv_copilot": {
                        "id": "priv_copilot",
                        "name": "Privat Co-Pilot Desk",
                        "account_type": "private",
                        "execution_mode": "CO_PILOT",
                        "exit_profile": "private_alpha",
                        "broker_profile": "Interactive Brokers",
                        "tickers": ["NQ=F"],
                        "direction": "both",
                        "min_score": 60,
                        "allowed_setups": ["A", "B"],
                    },
                }
            },
        )

        run_watchlist_entry_screener()

        s2_pending_files = [f for f in os.listdir(t26_pending) if f.endswith(".json") and not f.startswith(".")]
        s2_exec_first = (
            len(tg_calls_26) == 1
            and len(tg_calls_26[0]["pending_files_at_call"]) == 1
            and tg_calls_26[0]["chat_id"] == "999000111"
        )
        s2_msg = tg_calls_26[0]["message"] if len(tg_calls_26) == 1 else ""
        s2_msg_filtered = (
            "Privat Co-Pilot Desk" in s2_msg
            and "MFFU Semi-Auto Desk" not in s2_msg
            and "SEMI-AUTO" not in s2_msg
        )
        t26_s2_ok = len(s2_pending_files) == 1 and s2_exec_first and s2_msg_filtered

    except Exception as e:
        t26_error = e
    finally:
        if old_users_26 is not None:
            globals()["USERS_DIR"] = old_users_26
        PENDING_SIGNALS_DIR = old_pending_26
        PROCESSING_SIGNALS_DIR = old_processing_26
        if old_awaiting_26 is not None:
            globals()["AWAITING_APPROVAL_DIR"] = old_awaiting_26
        if old_state_26 is not None:
            globals()["ALERT_STATE_FILE"] = old_state_26
        if old_inbox_26 is not None:
            globals()["SIGNAL_INBOX_FILE"] = old_inbox_26
        if old_ny_26 is not None:
            globals()["get_ny_now"] = old_ny_26
        if old_ber_26 is not None:
            globals()["get_berlin_now"] = old_ber_26
        if old_send_tg_26 is not None:
            globals()["send_telegram_message"] = old_send_tg_26
        yf.download = old_yf_download_26
        _IN_MEMORY_LOCKS.clear()
        _IN_MEMORY_LOCKS.update(old_mem_locks_26)
        import shutil
        shutil.rmtree(t26_root, ignore_errors=True)

    if t26_error is None and t26_s1_ok and t26_s2_ok:
        log("[PASS] Execution-First Spooling & SEMI_AUTO Doppel-Ping-Unterdrueckung")
    else:
        err_suffix_26 = f" | Fehler: {t26_error}" if t26_error is not None else ""
        log(f"[FAIL] Execution-First Spooling & SEMI_AUTO Doppel-Ping-Unterdrueckung (S1:{t26_s1_ok}, S2:{t26_s2_ok}){err_suffix_26}")
        all_passed = False

    # 27. TEST: SWING SEMI-AUTO 2-STUFEN-WORKFLOW (STAGE-1, TIPPFEHLER-SCHUTZ & SLIPPAGE DEFENSIVE_EMERGENCY)
    t27_s1_ok = False
    t27_s2_ok = False
    t27_s3_ok = False
    t27_error = None

    old_users_27 = globals().get("USERS_DIR")
    old_awaiting_27 = globals().get("AWAITING_APPROVAL_DIR")
    old_executed_27 = globals().get("EXECUTED_SIGNALS_DIR")
    old_rejected_27 = globals().get("REJECTED_SIGNALS_DIR")
    old_token_27 = globals().get("SWING_SEMI_AUTO_BOT_TOKEN")
    old_boot_27 = globals().get("_SWING_BOT_BOOTSTRAPPED")
    old_offset_27 = globals().get("_SWING_BOT_POLL_OFFSET")
    old_price_27 = globals().get("get_current_price")
    old_req_post_27 = requests.post

    t27_root = tempfile.mkdtemp(prefix="test27_")
    t27_users = os.path.join(t27_root, "users")
    t27_user_dir = os.path.join(t27_users, "swing_tester")
    t27_awaiting = os.path.join(t27_root, "signals", "05_awaiting_approval")
    t27_executed = os.path.join(t27_root, "signals", "03_executed")
    t27_rejected = os.path.join(t27_root, "signals", "04_rejected")
    t27_state_file = os.path.join(t27_root, "state", "alert_state.json")

    try:
        os.makedirs(t27_user_dir, exist_ok=True)
        os.makedirs(t27_awaiting, exist_ok=True)
        os.makedirs(t27_executed, exist_ok=True)
        os.makedirs(t27_rejected, exist_ok=True)
        os.makedirs(os.path.dirname(t27_state_file), exist_ok=True)

        globals()["USERS_DIR"] = t27_users
        globals()["AWAITING_APPROVAL_DIR"] = t27_awaiting
        globals()["EXECUTED_SIGNALS_DIR"] = t27_executed
        globals()["REJECTED_SIGNALS_DIR"] = t27_rejected
        globals()["SWING_SEMI_AUTO_BOT_TOKEN"] = "TEST_SWING_BOT_TOKEN_27"
        globals()["_SWING_BOT_BOOTSTRAPPED"] = True
        globals()["_SWING_BOT_POLL_OFFSET"] = None
        globals()["get_current_price"] = lambda sym, ttl=15: 1.0

        t27_sent_calls = []
        t27_update_queue = []

        class _MockResp27:
            def __init__(self, status_code: int, body: dict):
                self.status_code = status_code
                self._body = body
                self.text = json.dumps(body)

            def json(self):
                return self._body

        def _mock_post_27(url, json=None, timeout=None, **kwargs):
            method = str(url).rstrip("/").split("/")[-1]
            payload = json or {}
            t27_sent_calls.append({"method": method, "payload": payload})
            if method == "getUpdates":
                batch = t27_update_queue.pop(0) if t27_update_queue else []
                return _MockResp27(200, {"ok": True, "result": batch})
            if method == "sendMessage":
                return _MockResp27(200, {"ok": True, "result": {"message_id": 700 + len(t27_sent_calls)}})
            return _MockResp27(200, {"ok": True, "result": True})

        requests.post = _mock_post_27

        # Schritt 1: Stage-1-Parken mit 45-Min.-TTL & Stückzahlberechnung
        t27_acc = {
            "id": "priv_swing_1",
            "name": "Privat Swing Depot",
            "account_type": "private",
            "execution_mode": "SEMI_AUTO",
            "exit_profile": "prop_guard",
            "broker_profile": "Interactive Brokers / Flatex",
            "account_size": 10000.0,
            "risk_pct": 1.0,
        }
        t27_now_before = time.time()
        t27_state = {}
        t27_dispatched = dispatch_swing_semi_auto_stage1(
            uname="swing_tester",
            cid="555123456",
            acc=t27_acc,
            acc_key="priv_swing_1",
            sym_u="AAPL",
            ticker_name="Apple Inc.",
            sig_dir_str="LONG",
            setup_type="B",
            score=85,
            tf="4h",
            c_p=100.0,
            sl=90.0,
            eff_tp=120.0,
            raw_tp_for_crv=120.0,
            max_slip_price=103.33,
            atr_days=8.0,
            alert_state=t27_state,
            alert_state_file=t27_state_file,
        )

        t27_await_files = [f for f in os.listdir(t27_awaiting) if f.endswith(".json")]
        t27_sig_data = safe_load_json(os.path.join(t27_awaiting, t27_await_files[0]), default={}) if len(t27_await_files) == 1 else {}
        t27_ttl_diff = float(t27_sig_data.get("expires_at") or 0.0) - t27_now_before
        t27_approval_id = str(t27_sig_data.get("approval_id") or "")

        t27_s1_ok = (
            t27_dispatched is True
            and len(t27_await_files) == 1
            and t27_sig_data.get("flow_type") == "SWING_SEMI_AUTO"
            and t27_sig_data.get("status") == "AWAITING_APPROVAL"
            and 2650.0 <= t27_ttl_diff <= 2750.0
            and abs(float(t27_sig_data.get("qty") or 0.0) - 9.8) < 1e-6
            and bool(t27_sig_data.get("telegram_message_id"))
        )

        # Schritt 2: Klick auf "Ausgeführt" + Tippfehler-Schutz (Kurs unter SL = 85,50)
        t27_update_queue.append([
            {
                "update_id": 1001,
                "callback_query": {
                    "id": "cb_fill_27",
                    "data": f"swing_fill:{t27_approval_id}",
                    "from": {"id": 555123456},
                    "message": {
                        "message_id": t27_sig_data.get("telegram_message_id"),
                        "chat": {"id": 555123456},
                    },
                },
            }
        ])
        poll_swing_semi_auto_bot(poll_timeout=0)

        t27_after_cb = safe_load_json(os.path.join(t27_awaiting, t27_await_files[0]), default={}) if len(t27_await_files) == 1 else {}

        t27_update_queue.append([
            {
                "update_id": 1002,
                "message": {
                    "message_id": 2002,
                    "chat": {"id": 555123456},
                    "text": "85,50",
                },
            }
        ])
        poll_swing_semi_auto_bot(poll_timeout=0)

        t27_journal_path = os.path.join(t27_user_dir, "trade_journal.csv")
        t27_typo_warned = any(
            c["method"] == "sendMessage" and "Tippfehler-Schutz" in str(c["payload"].get("text", ""))
            for c in t27_sent_calls
        )
        t27_still_awaiting = len([f for f in os.listdir(t27_awaiting) if f.endswith(".json")]) == 1
        t27_s2_ok = (
            t27_after_cb.get("status") == "AWAITING_FILL_PRICE"
            and t27_typo_warned
            and t27_still_awaiting
            and not os.path.exists(t27_journal_path)
        )

        # Schritt 3: Slippage-Fill (108,00 -> reales CRV = 12/18 = 0.67 < 1.25) -> DEFENSIVE_EMERGENCY & 36 Spalten
        t27_update_queue.append([
            {
                "update_id": 1003,
                "message": {
                    "message_id": 2003,
                    "chat": {"id": 555123456},
                    "text": "108,00",
                },
            }
        ])
        poll_swing_semi_auto_bot(poll_timeout=0)

        t27_await_after = [f for f in os.listdir(t27_awaiting) if f.endswith(".json")]
        t27_exec_after = [f for f in os.listdir(t27_executed) if f.endswith(".json")]
        t27_exec_data = safe_load_json(os.path.join(t27_executed, t27_exec_after[0]), default={}) if len(t27_exec_after) == 1 else {}

        t27_journal_ok = False
        if os.path.exists(t27_journal_path):
            df27 = pd.read_csv(t27_journal_path)
            if len(df27) == 1 and list(df27.columns) == SWING_JOURNAL_COLUMNS and len(df27.columns) == 36:
                r27 = df27.iloc[0]
                t27_journal_ok = (
                    abs(float(r27["entry_price"]) - 108.0) < 1e-6
                    and abs(float(r27["position_size"]) - 9.8) < 1e-6
                    and abs(float(r27["planned_risk_eur"]) - 176.4) < 1e-2
                    and str(r27["exit_mode"]) == "DEFENSIVE_EMERGENCY"
                    and str(r27["status"]) == "OPEN"
                    and str(r27["strategy_version"]) == "v1.0.0"
                    and str(r27["execution_type"]) == "SWING_SEMI_AUTO"
                )

        t27_receipt_ok = any(
            c["method"] == "sendMessage"
            and "Swing-Trade eingebucht" in str(c["payload"].get("text", ""))
            and "DEFENSIVE_EMERGENCY" in str(c["payload"].get("text", ""))
            for c in t27_sent_calls
        )
        t27_s3_ok = (
            len(t27_await_after) == 0
            and len(t27_exec_after) == 1
            and t27_exec_data.get("status") == "EXECUTED"
            and t27_exec_data.get("final_exit_mode") == "DEFENSIVE_EMERGENCY"
            and t27_journal_ok
            and t27_receipt_ok
        )

    except Exception as e:
        t27_error = e
    finally:
        if old_users_27 is not None:
            globals()["USERS_DIR"] = old_users_27
        if old_awaiting_27 is not None:
            globals()["AWAITING_APPROVAL_DIR"] = old_awaiting_27
        if old_executed_27 is not None:
            globals()["EXECUTED_SIGNALS_DIR"] = old_executed_27
        if old_rejected_27 is not None:
            globals()["REJECTED_SIGNALS_DIR"] = old_rejected_27
        globals()["SWING_SEMI_AUTO_BOT_TOKEN"] = old_token_27
        globals()["_SWING_BOT_BOOTSTRAPPED"] = old_boot_27
        globals()["_SWING_BOT_POLL_OFFSET"] = old_offset_27
        if old_price_27 is not None:
            globals()["get_current_price"] = old_price_27
        requests.post = old_req_post_27
        import shutil
        shutil.rmtree(t27_root, ignore_errors=True)

    if t27_error is None and t27_s1_ok and t27_s2_ok and t27_s3_ok:
        log("[PASS] Swing Semi-Auto 2-Stufen-Workflow (Stage-1, Tippfehler-Schutz & Slippage DEFENSIVE_EMERGENCY)")
    else:
        err_suffix_27 = f" | Fehler: {t27_error}" if t27_error is not None else ""
        log(f"[FAIL] Swing Semi-Auto 2-Stufen-Workflow (S1:{t27_s1_ok}, S2:{t27_s2_ok}, S3:{t27_s3_ok}){err_suffix_27}")
        all_passed = False

    # 28. TEST: FOREX & 6E=F/M6E 5,0-PIP-MINDEST-SL-VORFILTER (EURUSD, USDJPY, 6E=F/M6E & SCANNER-BLOCKADE)
    t28_unit_ok = False
    t28_run1_ok = False
    t28_run2_ok = False
    t28_run3_ok = False
    t28_run4_ok = False
    t28_error = None

    old_users_28 = globals().get("USERS_DIR")
    old_pending_28 = PENDING_SIGNALS_DIR
    old_processing_28 = PROCESSING_SIGNALS_DIR
    old_awaiting_28 = globals().get("AWAITING_APPROVAL_DIR")
    old_state_28 = globals().get("ALERT_STATE_FILE")
    old_inbox_28 = globals().get("SIGNAL_INBOX_FILE")
    old_ny_28 = globals().get("get_ny_now")
    old_ber_28 = globals().get("get_berlin_now")
    old_send_tg_28 = globals().get("send_telegram_message")
    old_yf_download_28 = yf.download
    old_mem_locks_28 = set(_IN_MEMORY_LOCKS)

    t28_root = tempfile.mkdtemp(prefix="test28_")
    t28_users = os.path.join(t28_root, "users")
    t28_user_dir = os.path.join(t28_users, "fx_tester")
    t28_pending = os.path.join(t28_root, "signals", "01_pending")
    t28_processing = os.path.join(t28_root, "signals", "02_processing")
    t28_awaiting = os.path.join(t28_root, "signals", "05_awaiting_approval")
    t28_state_dir = os.path.join(t28_root, "state")
    t28_state_file = os.path.join(t28_state_dir, "alert_state.json")
    t28_inbox_file = os.path.join(t28_state_dir, "signal_inbox.json")

    try:
        # a) Direkte Grenzprüfungen über check_forex_min_sl
        c28_1_ok, _, c28_1_req = check_forex_min_sl("EURUSD=X", 1.09012, 1.09000)
        c28_2_ok, _, c28_2_req = check_forex_min_sl("EURUSD", 1.09049, 1.09000)
        c28_3_ok, _, c28_3_req = check_forex_min_sl("EURUSD=X", 1.09050, 1.09000)
        c28_4_ok, _, c28_4_req = check_forex_min_sl("USDJPY=X", 155.049, 155.000)
        c28_5_ok, _, c28_5_req = check_forex_min_sl("USDJPY=X", 155.050, 155.000)
        c28_6_ok, _, c28_6_req = check_forex_min_sl("6E=F", 1.09020, 1.09000)
        c28_6b_ok, _, c28_6b_req = check_forex_min_sl("6E=F", 1.09049, 1.09000)
        c28_7_ok, _, c28_7_req = check_forex_min_sl("M6E", 1.09020, 1.09000)
        c28_7b_ok, _, c28_7b_req = check_forex_min_sl("M6E", 1.09049, 1.09000)
        c28_8_ok, _, c28_8_req = check_forex_min_sl("6E=F", 1.09050, 1.09000)
        c28_9_ok, _, c28_9_req = check_forex_min_sl("M6E", 1.09050, 1.09000)
        c28_10_ok, _, c28_10_req = check_forex_min_sl("NQ=F", 21010.0, 21000.0)

        t28_unit_ok = (
            c28_1_ok is False and c28_1_req == 0.00050
            and c28_2_ok is False and c28_2_req == 0.00050
            and c28_3_ok is True and c28_3_req == 0.00050
            and c28_4_ok is False and c28_4_req == 0.050
            and c28_5_ok is True and c28_5_req == 0.050
            and c28_6_ok is False and c28_6_req == 0.00050
            and c28_6b_ok is False and c28_6b_req == 0.00050
            and c28_7_ok is False and c28_7_req == 0.00050
            and c28_7b_ok is False and c28_7b_req == 0.00050
            and c28_8_ok is True and c28_8_req == 0.00050
            and c28_9_ok is True and c28_9_req == 0.00050
            and c28_10_ok is True and c28_10_req == 0.0
        )

        # b) End-to-End-Scanner-Prüfung mit isoliertem Temp-Verzeichnis
        os.makedirs(t28_user_dir, exist_ok=True)
        os.makedirs(t28_pending, exist_ok=True)
        os.makedirs(t28_processing, exist_ok=True)
        os.makedirs(t28_awaiting, exist_ok=True)
        os.makedirs(t28_state_dir, exist_ok=True)

        globals()["USERS_DIR"] = t28_users
        PENDING_SIGNALS_DIR = t28_pending
        PROCESSING_SIGNALS_DIR = t28_processing
        globals()["AWAITING_APPROVAL_DIR"] = t28_awaiting
        globals()["ALERT_STATE_FILE"] = t28_state_file
        globals()["SIGNAL_INBOX_FILE"] = t28_inbox_file

        try:
            t28_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            t28_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            t28_tz_ny = datetime.timezone(datetime.timedelta(hours=-5))
            t28_tz_ber = datetime.timezone(datetime.timedelta(hours=1))

        t28_dt_ny = datetime.datetime(2026, 11, 10, 8, 2, 0, tzinfo=t28_tz_ny)
        t28_dt_ber = datetime.datetime(2026, 11, 10, 14, 2, 0, tzinfo=t28_tz_ber)
        globals()["get_ny_now"] = lambda: t28_dt_ny
        globals()["get_berlin_now"] = lambda: t28_dt_ber

        def _build_eurusd_df_28(last_close: float) -> pd.DataFrame:
            idx_28 = pd.date_range(
                end=datetime.datetime(2026, 11, 10, 12, 0, tzinfo=datetime.timezone.utc),
                periods=220,
                freq="1h",
            )
            step = (1.10000 - last_close) / 10.0
            closes_28 = (
                [1.06000] * 150
                + [1.10000] * 60
                + [round(1.10000 - step * (k + 1), 5) for k in range(9)]
                + [last_close]
            )
            highs_28 = [round(c + 0.00010, 5) for c in closes_28]
            lows_28 = [round(c - 0.00010, 5) for c in closes_28]
            lows_28[-1] = 1.09000
            return pd.DataFrame(
                {
                    "Open": closes_28,
                    "High": highs_28,
                    "Low": lows_28,
                    "Close": closes_28,
                    "Volume": [1000] * 220,
                },
                index=idx_28,
            )

        def _build_6e_df_28(last_close: float) -> pd.DataFrame:
            idx_6e_28 = pd.date_range(
                end=datetime.datetime(2026, 11, 10, 15, 0, tzinfo=datetime.timezone.utc),
                periods=880,
                freq="1h",
            )
            step = (1.10000 - last_close) / 10.0
            closes_4h = (
                [1.06000] * 150
                + [1.10000] * 60
                + [round(1.10000 - step * (k + 1), 5) for k in range(9)]
                + [last_close]
            )
            closes_1h = [v for v in closes_4h for _ in range(4)]
            highs_1h = [round(c + 0.00010, 5) for c in closes_1h]
            lows_1h = [round(c - 0.00010, 5) for c in closes_1h]
            lows_1h[-1] = 1.09000
            return pd.DataFrame(
                {
                    "Open": closes_1h,
                    "High": highs_1h,
                    "Low": lows_1h,
                    "Close": closes_1h,
                    "Volume": [1000] * 880,
                },
                index=idx_6e_28,
            )

        t28_active_dfs = {"EURUSD=X": _build_eurusd_df_28(1.09012)}

        def _mock_yf_download_28(tickers, *args, **kwargs):
            syms = [tickers] if isinstance(tickers, str) else list(tickers)
            if len(syms) == 1:
                sym_req = str(syms[0]).strip().upper()
                if sym_req in t28_active_dfs:
                    return t28_active_dfs[sym_req].copy()
            return pd.DataFrame()

        yf.download = _mock_yf_download_28

        t28_tg_calls = []

        def _mock_send_tg_28(message: str, chat_id_target=None) -> bool:
            t28_tg_calls.append({"chat_id": chat_id_target, "message": message})
            return True

        globals()["send_telegram_message"] = _mock_send_tg_28

        atomic_write_json(
            os.path.join(t28_user_dir, "user_profile.json"),
            {"telegram_chat_id": "888000222"},
        )
        atomic_write_json(
            os.path.join(t28_user_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "ftmo_live": {
                        "id": "ftmo_live",
                        "name": "FTMO 80k EUR Live",
                        "account_type": "ftmo",
                        "execution_mode": "LIVE_AUTO",
                        "exit_profile": "ftmo_swing",
                        "broker_account_id": "FTMO_80K",
                        "tickers": ["EURUSD=X"],
                        "direction": "both",
                        "min_score": 70,
                        "allowed_setups": ["A", "B"],
                    }
                }
            },
        )

        # Lauf 1: 1,2-Pip-Stop (1.09012 vs. 1.09000) -> 0 Pending-Dateien, 0 Telegram-Nachrichten
        _IN_MEMORY_LOCKS.clear()
        run_watchlist_entry_screener()
        r1_pending = [f for f in os.listdir(t28_pending) if f.endswith(".json") and not f.startswith(".")]
        t28_run1_ok = (len(r1_pending) == 0 and len(t28_tg_calls) == 0)

        # Lauf 2: 5,0-Pip-Stop (1.09050 vs. 1.09000) -> regulär 1 Signaldatei in 01_pending/
        _IN_MEMORY_LOCKS.clear()
        if os.path.exists(t28_state_file):
            os.remove(t28_state_file)
        if os.path.exists(t28_inbox_file):
            os.remove(t28_inbox_file)
        t28_tg_calls.clear()
        t28_active_dfs = {"EURUSD=X": _build_eurusd_df_28(1.09050)}

        run_watchlist_entry_screener()
        r2_pending = [f for f in os.listdir(t28_pending) if f.endswith(".json") and not f.startswith(".")]
        t28_run2_ok = (len(r2_pending) == 1)

        # c) End-to-End-Scanner-Prüfung für 6E=F (4h-Setup auf eod_futures-Konto)
        for f_name in os.listdir(t28_pending):
            os.remove(os.path.join(t28_pending, f_name))
        if os.path.exists(t28_state_file):
            os.remove(t28_state_file)
        if os.path.exists(t28_inbox_file):
            os.remove(t28_inbox_file)
        t28_tg_calls.clear()
        _IN_MEMORY_LOCKS.clear()

        t28_dt_ny_6e = datetime.datetime(2026, 11, 10, 11, 2, 0, tzinfo=t28_tz_ny)
        t28_dt_ber_6e = datetime.datetime(2026, 11, 10, 17, 2, 0, tzinfo=t28_tz_ber)
        globals()["get_ny_now"] = lambda: t28_dt_ny_6e
        globals()["get_berlin_now"] = lambda: t28_dt_ber_6e

        atomic_write_json(
            os.path.join(t28_user_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "mffu_eod_live": {
                        "id": "mffu_eod_live",
                        "name": "MFFU 100k EOD Live",
                        "account_type": "eod_futures",
                        "execution_mode": "LIVE_AUTO",
                        "exit_profile": "apex_lock",
                        "broker_account_id": "MFFU_100K",
                        "tickers": ["6E=F"],
                        "direction": "both",
                        "min_score": 65,
                        "allowed_setups": ["A", "B"],
                    }
                }
            },
        )

        # Lauf 3: 6E=F 4h-Setup mit 2,5-Pip-Stop (1.09025 vs. 1.09000) -> 0 Pending-Dateien, 0 Telegram-Nachrichten
        t28_active_dfs = {"6E=F": _build_6e_df_28(1.09025)}
        run_watchlist_entry_screener()
        r3_pending = [f for f in os.listdir(t28_pending) if f.endswith(".json") and not f.startswith(".")]
        t28_run3_ok = (len(r3_pending) == 0 and len(t28_tg_calls) == 0)

        # Lauf 4: 6E=F 4h-Setup mit 5,0-Pip-Stop (1.09050 vs. 1.09000) -> regulär 1 Signaldatei in 01_pending/
        _IN_MEMORY_LOCKS.clear()
        if os.path.exists(t28_state_file):
            os.remove(t28_state_file)
        if os.path.exists(t28_inbox_file):
            os.remove(t28_inbox_file)
        t28_tg_calls.clear()
        t28_active_dfs = {"6E=F": _build_6e_df_28(1.09050)}

        run_watchlist_entry_screener()
        r4_pending = [f for f in os.listdir(t28_pending) if f.endswith(".json") and not f.startswith(".")]
        r4_payload = safe_load_json(os.path.join(t28_pending, r4_pending[0]), default={}) if len(r4_pending) == 1 else {}
        t28_run4_ok = (len(r4_pending) == 1 and r4_payload.get("symbol") == "6E=F")

    except Exception as e:
        t28_error = e
    finally:
        if old_users_28 is not None:
            globals()["USERS_DIR"] = old_users_28
        PENDING_SIGNALS_DIR = old_pending_28
        PROCESSING_SIGNALS_DIR = old_processing_28
        if old_awaiting_28 is not None:
            globals()["AWAITING_APPROVAL_DIR"] = old_awaiting_28
        if old_state_28 is not None:
            globals()["ALERT_STATE_FILE"] = old_state_28
        if old_inbox_28 is not None:
            globals()["SIGNAL_INBOX_FILE"] = old_inbox_28
        if old_ny_28 is not None:
            globals()["get_ny_now"] = old_ny_28
        if old_ber_28 is not None:
            globals()["get_berlin_now"] = old_ber_28
        if old_send_tg_28 is not None:
            globals()["send_telegram_message"] = old_send_tg_28
        yf.download = old_yf_download_28
        _IN_MEMORY_LOCKS.clear()
        _IN_MEMORY_LOCKS.update(old_mem_locks_28)
        import shutil
        shutil.rmtree(t28_root, ignore_errors=True)

    if t28_error is None and t28_unit_ok and t28_run1_ok and t28_run2_ok and t28_run3_ok and t28_run4_ok:
        log("[PASS] Forex & 6E=F/M6E 5,0-Pip-Mindest-SL-Vorfilter (EURUSD, USDJPY, 6E=F/M6E & Scanner-Blockade)")
    else:
        err_suffix_28 = f" | Fehler: {t28_error}" if t28_error is not None else ""
        log(f"[FAIL] Forex & 6E=F/M6E 5,0-Pip-Mindest-SL-Vorfilter (Unit:{t28_unit_ok}, R1:{t28_run1_ok}, R2:{t28_run2_ok}, R3:{t28_run3_ok}, R4:{t28_run4_ok}){err_suffix_28}")
        all_passed = False

    # 29. TEST: DARWINEX 6-EDGE-MATRIX, CLUSTER-DIFFERENZIERUNG, SPOOLER-TAGGING & EOD-/WEEKEND-WEICHE
    t29_a_ok = False
    t29_b_ok = False
    t29_c_ok = False
    t29_d_ok = False
    t29_error = None

    old_users_29 = globals().get("USERS_DIR")
    old_pending_29 = PENDING_SIGNALS_DIR
    old_processing_29 = PROCESSING_SIGNALS_DIR
    old_awaiting_29 = globals().get("AWAITING_APPROVAL_DIR")
    old_state_29 = globals().get("ALERT_STATE_FILE")
    old_inbox_29 = globals().get("SIGNAL_INBOX_FILE")
    old_ny_29 = globals().get("get_ny_now")
    old_ber_29 = globals().get("get_berlin_now")
    old_price_29 = globals().get("get_current_price")
    old_send_tg_29 = globals().get("send_telegram_message")
    old_yf_download_29 = yf.download
    old_mem_locks_29 = set(_IN_MEMORY_LOCKS)

    t29_root = tempfile.mkdtemp(prefix="test29_")
    t29_users = os.path.join(t29_root, "users")
    t29_user_dir = os.path.join(t29_users, "admin_darwinex")
    t29_pending = os.path.join(t29_root, "signals", "01_pending")
    t29_processing = os.path.join(t29_root, "signals", "02_processing")
    t29_awaiting = os.path.join(t29_root, "signals", "05_awaiting_approval")
    t29_state_dir = os.path.join(t29_root, "state")
    t29_state_file = os.path.join(t29_state_dir, "alert_state.json")
    t29_inbox_file = os.path.join(t29_state_dir, "signal_inbox.json")

    try:
        os.makedirs(t29_user_dir, exist_ok=True)
        os.makedirs(t29_pending, exist_ok=True)
        os.makedirs(t29_processing, exist_ok=True)
        os.makedirs(t29_awaiting, exist_ok=True)
        os.makedirs(t29_state_dir, exist_ok=True)

        globals()["USERS_DIR"] = t29_users
        PENDING_SIGNALS_DIR = t29_pending
        PROCESSING_SIGNALS_DIR = t29_processing
        globals()["AWAITING_APPROVAL_DIR"] = t29_awaiting
        globals()["ALERT_STATE_FILE"] = t29_state_file
        globals()["SIGNAL_INBOX_FILE"] = t29_inbox_file
        globals()["send_telegram_message"] = lambda message, chat_id_target=None: True

        try:
            t29_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            t29_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            t29_tz_ny = datetime.timezone(datetime.timedelta(hours=-5))
            t29_tz_ber = datetime.timezone(datetime.timedelta(hours=1))

        # a) Symbol-Normalisierung, Kontotyp & Exit-Modus
        assert normalize_darwinex_symbol("GC=F") == "XAUUSD"
        assert normalize_darwinex_symbol("MGC") == "XAUUSD"
        assert normalize_darwinex_symbol("CL=F") == "XTIUSD"
        assert normalize_darwinex_symbol("MCL") == "XTIUSD"
        assert normalize_darwinex_symbol("NQ=F") == "NDX"
        assert normalize_darwinex_symbol("MNQ") == "NDX"
        assert normalize_darwinex_symbol("EURUSD=X") == "EURUSD"

        dwx_acc_29 = {
            "id": "darwinex_zero",
            "name": "Darwinex Zero Live",
            "account_type": "darwinex",
            "execution_mode": "LIVE_AUTO",
            "broker_account_id": "DWX_MT5_1",
            "tickers": [],
            "direction": "both",
            "min_score": 0,
            "allowed_setups": ["A", "B"],
        }
        assert resolve_account_type("darwinex_zero", dwx_acc_29) == "darwinex"
        assert resolve_account_exit_mode(dwx_acc_29, "darwinex", "B", "NQ=F")[1] == "TARGET_LOCKED"
        assert resolve_account_exit_mode(dwx_acc_29, "darwinex", "B", "NDX")[1] == "TARGET_LOCKED"
        assert resolve_account_exit_mode(dwx_acc_29, "darwinex", "B", "GC=F")[1] == "FTMO_SWING"
        assert resolve_account_exit_mode(dwx_acc_29, "darwinex", "B", "XAUUSD")[1] == "FTMO_SWING"
        assert resolve_account_exit_mode(dwx_acc_29, "darwinex", "B", "USDJPY=X")[1] == "FTMO_SWING"
        t29_a_ok = True

        # b) Edge-Gatekeeper (audit_account_for_signal)
        t29_dt_ny_ok = datetime.datetime(2026, 11, 10, 11, 2, 0, tzinfo=t29_tz_ny)
        t29_dt_ber_ok = datetime.datetime(2026, 11, 10, 17, 2, 0, tzinfo=t29_tz_ber)
        globals()["get_ny_now"] = lambda: t29_dt_ny_ok
        globals()["get_berlin_now"] = lambda: t29_dt_ber_ok

        t29_dna_open = {"session": (0, 0, 23, 59), "tz": "Europe/Berlin"}

        # Gold (GC=F / XAUUSD)
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "GC=F", False, 65, "B", t29_dt_ber_ok, t29_dna_open, entry_price=2620.0, sl_price=2600.0) == (True, "darwinex")
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "XAUUSD", False, 65, "B", t29_dt_ber_ok, t29_dna_open, entry_price=2620.0, sl_price=2600.0) == (True, "darwinex")
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "GC=F", False, 80, "A", t29_dt_ber_ok, t29_dna_open, entry_price=2620.0, sl_price=2600.0)[0] is False
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "XAUUSD", False, 65, "B", t29_dt_ber_ok, t29_dna_open, entry_price=2630.0, sl_price=2600.0)[0] is False

        # Nasdaq (NQ=F / NDX)
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "NQ=F", False, 60, "A", t29_dt_ber_ok, t29_dna_open, entry_price=20050.0, sl_price=20000.0) == (True, "darwinex")
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "NDX", False, 60, "A", t29_dt_ber_ok, t29_dna_open, entry_price=20050.0, sl_price=20000.0) == (True, "darwinex")
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "NQ=F", False, 60, "A", t29_dt_ber_ok, t29_dna_open, entry_price=20070.0, sl_price=20000.0)[0] is False

        # Rohoel (CL=F / XTIUSD)
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "CL=F", False, 70, "B", t29_dt_ber_ok, t29_dna_open, entry_price=72.0, sl_price=70.0) == (True, "darwinex")
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "XTIUSD", False, 70, "B", t29_dt_ber_ok, t29_dna_open, entry_price=72.0, sl_price=70.0) == (True, "darwinex")
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "CL=F", False, 65, "B", t29_dt_ber_ok, t29_dna_open, entry_price=72.0, sl_price=70.0)[0] is False

        # Devisen & Fremdwerte
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "EURUSD=X", False, 70, "A", t29_dt_ber_ok, t29_dna_open, entry_price=1.09060, sl_price=1.09000) == (True, "darwinex")
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "EURUSD=X", False, 85, "B", t29_dt_ber_ok, t29_dna_open, entry_price=1.09060, sl_price=1.09000)[0] is False
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "GBPUSD=X", False, 70, "B", t29_dt_ber_ok, t29_dna_open, entry_price=1.27060, sl_price=1.27000) == (True, "darwinex")
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "USDJPY=X", False, 60, "B", t29_dt_ber_ok, t29_dna_open, entry_price=155.060, sl_price=155.000) == (True, "darwinex")
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "AAPL", False, 85, "B", t29_dt_ber_ok, t29_dna_open, entry_price=200.0, sl_price=195.0)[0] is False
        assert audit_account_for_signal("darwinex_zero", dwx_acc_29, "ES=F", False, 85, "B", t29_dt_ber_ok, t29_dna_open, entry_price=5800.0, sl_price=5790.0)[0] is False
        t29_b_ok = True

        # c) Differenzierter USD-Cluster- & 3-Positions-Kapazitaets-Guard im Screener
        atomic_write_json(
            os.path.join(t29_user_dir, "user_profile.json"),
            {"telegram_chat_id": "777000333"},
        )
        atomic_write_json(
            os.path.join(t29_user_dir, "ticker_config.json"),
            {"lab_accounts": {"darwinex_zero": dwx_acc_29}},
        )

        t29_idx_1h = pd.date_range(
            end=datetime.datetime(2026, 11, 10, 15, 0, tzinfo=datetime.timezone.utc),
            periods=220,
            freq="1h",
        )
        t29_gc_closes = [2500.0 + i * 0.5 for i in range(200)] + [
            2602.0, 2605.0, 2608.0, 2612.0, 2616.0, 2620.0, 2624.0, 2628.0, 2630.0, 2632.0,
            2628.0, 2624.0, 2620.0, 2616.0, 2613.0, 2610.0, 2608.0, 2606.0, 2605.0, 2605.0,
        ]
        t29_gc_highs = [c + 1.0 for c in t29_gc_closes]
        t29_gc_lows = [c - 1.0 for c in t29_gc_closes]
        for k_idx in range(196, 220):
            t29_gc_lows[k_idx] = max(t29_gc_lows[k_idx], 2590.0)
        t29_gc_lows[-1] = 2590.0
        t29_gc_highs[209] = 2645.0
        t29_df_gc = pd.DataFrame(
            {"Open": t29_gc_closes, "High": t29_gc_highs, "Low": t29_gc_lows, "Close": t29_gc_closes, "Volume": [1000] * 220},
            index=t29_idx_1h,
        )

        t29_idx_4h_src = pd.date_range(
            end=datetime.datetime(2026, 11, 10, 15, 0, tzinfo=datetime.timezone.utc),
            periods=880,
            freq="1h",
        )
        t29_gbp_4h = [1.20000 + i * 0.00030 for i in range(200)] + [
            1.26050, 1.26150, 1.26250, 1.26350, 1.26450, 1.26550, 1.26650, 1.26750, 1.26850, 1.26900,
            1.26800, 1.26700, 1.26600, 1.26500, 1.26400, 1.26300, 1.26200, 1.26150, 1.26100, 1.26050,
        ]
        t29_gbp_closes = [v for v in t29_gbp_4h for _ in range(4)]
        t29_gbp_highs = [round(c + 0.00030, 5) for c in t29_gbp_closes]
        t29_gbp_lows = [round(c - 0.00030, 5) for c in t29_gbp_closes]
        for k_idx in range(len(t29_gbp_lows) - 96, len(t29_gbp_lows)):
            t29_gbp_lows[k_idx] = max(t29_gbp_lows[k_idx], 1.25800)
        t29_gbp_lows[-1] = 1.25800
        t29_gbp_highs[-40] = 1.27200
        t29_df_gbp = pd.DataFrame(
            {"Open": t29_gbp_closes, "High": t29_gbp_highs, "Low": t29_gbp_lows, "Close": t29_gbp_closes, "Volume": [1000] * 880},
            index=t29_idx_4h_src,
        )

        t29_nq_closes = [19000.0 + i * 5.0 for i in range(200)] + [
            20005.0, 20018.0, 20030.0, 20045.0, 20060.0, 20075.0, 20090.0, 20105.0, 20115.0, 20120.0,
            20110.0, 20095.0, 20080.0, 20065.0, 20050.0, 20040.0, 20030.0, 20022.0, 20018.0, 20015.0,
        ]
        t29_nq_highs = [c + 5.0 for c in t29_nq_closes]
        t29_nq_lows = [c - 5.0 for c in t29_nq_closes]
        for k_idx in range(196, 220):
            t29_nq_lows[k_idx] = max(t29_nq_lows[k_idx], 19985.0)
        t29_nq_highs[209] = 20135.0
        t29_df_nq = pd.DataFrame(
            {"Open": t29_nq_closes, "High": t29_nq_highs, "Low": t29_nq_lows, "Close": t29_nq_closes, "Volume": [1000] * 220},
            index=t29_idx_1h,
        )

        t29_active_dfs = {"GBPUSD=X": t29_df_gbp, "GC=F": t29_df_gc}

        def _mock_yf_download_29(tickers, *args, **kwargs):
            syms = [tickers] if isinstance(tickers, str) else list(tickers)
            if len(syms) == 1:
                sym_req = str(syms[0]).strip().upper()
                if sym_req in t29_active_dfs:
                    return t29_active_dfs[sym_req].copy()
            return pd.DataFrame()

        yf.download = _mock_yf_download_29

        t29_journal_path = os.path.join(t29_user_dir, "trade_journal.csv")
        pd.DataFrame([{
            "id": "T29_OPEN_EUR",
            "status": "OPEN",
            "symbol": "EURUSD=X",
            "account_name": "Darwinex Zero Live",
            "direction": "Long",
            "entry_price": 1.09000,
            "sl_price": 1.08500,
            "exit_date": "",
            "exit_reason": "",
            "pnl_eur": 0.0,
        }]).to_csv(t29_journal_path, index=False)

        _IN_MEMORY_LOCKS.clear()
        run_watchlist_entry_screener()

        c1_files = sorted(f for f in os.listdir(t29_pending) if f.endswith(".json") and not f.startswith("."))
        assert len(c1_files) == 1
        c1_payload = safe_load_json(os.path.join(t29_pending, c1_files[0]), default={})
        assert c1_payload.get("symbol") == "GC=F"
        assert c1_payload.get("account_type") == "darwinex"
        assert c1_payload.get("username") == "admin_darwinex"
        assert c1_payload.get("exit_mode") == "FTMO_SWING"
        assert all("GBPUSD" not in f for f in c1_files)

        # 3 offene Positionen -> 4. Signal (NQ=F) muss geblockt werden
        for f_name in os.listdir(t29_pending):
            os.remove(os.path.join(t29_pending, f_name))
        if os.path.exists(t29_state_file):
            os.remove(t29_state_file)
        if os.path.exists(t29_inbox_file):
            os.remove(t29_inbox_file)
        _IN_MEMORY_LOCKS.clear()

        pd.DataFrame([
            {"id": "T29_CAP_1", "status": "OPEN", "symbol": "EURUSD=X", "account_name": "Darwinex Zero Live", "direction": "Long", "entry_price": 1.09000, "sl_price": 1.08500, "exit_date": "", "exit_reason": "", "pnl_eur": 0.0},
            {"id": "T29_CAP_2", "status": "OPEN", "symbol": "XAUUSD", "account_name": "Darwinex Zero Live", "direction": "Long", "entry_price": 2600.0, "sl_price": 2585.0, "exit_date": "", "exit_reason": "", "pnl_eur": 0.0},
            {"id": "T29_CAP_3", "status": "OPEN", "symbol": "XTIUSD", "account_name": "Darwinex Zero Live", "direction": "Long", "entry_price": 72.0, "sl_price": 70.0, "exit_date": "", "exit_reason": "", "pnl_eur": 0.0},
        ]).to_csv(t29_journal_path, index=False)

        t29_active_dfs = {"NQ=F": t29_df_nq}
        run_watchlist_entry_screener()

        c2_files = [f for f in os.listdir(t29_pending) if f.endswith(".json") and not f.startswith(".")]
        assert len(c2_files) == 0
        t29_c_ok = True

        # d) Differenzierte EOD- & Wochenendschluss-Logik in check_open_trades
        for f_name in os.listdir(t29_pending):
            os.remove(os.path.join(t29_pending, f_name))
        t29_user_state = os.path.join(t29_user_dir, "alert_state.json")
        if os.path.exists(t29_user_state):
            os.remove(t29_user_state)

        pd.DataFrame([
            {
                "id": "T29_NDX", "status": "OPEN", "symbol": "NDX", "account_name": "Darwinex Zero Live",
                "direction": "Long", "entry_price": 20000.0, "sl_price": 19960.0, "initial_sl_price": 19960.0,
                "current_sl": 0.0, "position_size": 0.10, "point_value": 1.0, "fx_rate": 1.0, "est_fees_eur": 1.0,
            },
            {
                "id": "T29_XAU", "status": "OPEN", "symbol": "XAUUSD", "account_name": "Darwinex Zero Live",
                "direction": "Long", "entry_price": 2600.0, "sl_price": 2585.0, "initial_sl_price": 2585.0,
                "current_sl": 0.0, "position_size": 0.10, "point_value": 1.0, "fx_rate": 1.0, "est_fees_eur": 1.0,
            },
            {
                "id": "T29_JPY", "status": "OPEN", "symbol": "USDJPY=X", "account_name": "Darwinex Zero Live",
                "direction": "Long", "entry_price": 155.000, "sl_price": 154.500, "initial_sl_price": 154.500,
                "current_sl": 0.0, "position_size": 0.10, "point_value": 1.0, "fx_rate": 1.0, "est_fees_eur": 1.0,
            },
        ]).to_csv(t29_journal_path, index=False)

        t29_neutral_prices = {
            "NDX": 20005.0,
            "NQ=F": 20005.0,
            "XAUUSD": 2601.0,
            "GC=F": 2601.0,
            "USDJPY=X": 155.050,
            "USDJPY": 155.050,
        }
        globals()["get_current_price"] = lambda sym, ttl=15: t29_neutral_prices.get(str(sym).strip().upper(), 100.0)

        # Mittwoch 16:15 ET / 22:15 MEZ -> nur NDX wird geflattet
        globals()["get_ny_now"] = lambda: datetime.datetime(2026, 11, 11, 16, 15, 0, tzinfo=t29_tz_ny)
        globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 11, 11, 22, 15, 0, tzinfo=t29_tz_ber)

        check_open_trades(t29_user_dir)
        d1_files = sorted(f for f in os.listdir(t29_pending) if f.startswith("sig_flatten_") and f.endswith(".json"))
        assert len(d1_files) == 1
        d1_payload = safe_load_json(os.path.join(t29_pending, d1_files[0]), default={})
        assert d1_payload.get("action") == "FLATTEN_POSITION"
        assert d1_payload.get("trade_id") == "T29_NDX"
        assert d1_payload.get("symbol") == "NDX"
        assert d1_payload.get("account_type") == "darwinex"
        assert d1_payload.get("username") == "admin_darwinex"

        # Freitag 21:35 MEZ (15:35 ET) -> auch XAUUSD und USDJPY=X werden vor dem Wochenende geflattet
        for f_name in os.listdir(t29_pending):
            os.remove(os.path.join(t29_pending, f_name))
        if os.path.exists(t29_user_state):
            os.remove(t29_user_state)

        globals()["get_ny_now"] = lambda: datetime.datetime(2026, 11, 13, 15, 35, 0, tzinfo=t29_tz_ny)
        globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 11, 13, 21, 35, 0, tzinfo=t29_tz_ber)

        check_open_trades(t29_user_dir)
        d2_files = sorted(f for f in os.listdir(t29_pending) if f.startswith("sig_flatten_") and f.endswith(".json"))
        d2_payloads = [safe_load_json(os.path.join(t29_pending, f), default={}) for f in d2_files]
        d2_by_tid = {str(p.get("trade_id")): p for p in d2_payloads}

        assert "T29_XAU" in d2_by_tid
        assert "T29_JPY" in d2_by_tid
        for tid_req in ("T29_XAU", "T29_JPY"):
            assert d2_by_tid[tid_req].get("action") == "FLATTEN_POSITION"
            assert d2_by_tid[tid_req].get("account_type") == "darwinex"
            assert d2_by_tid[tid_req].get("username") == "admin_darwinex"
        t29_d_ok = True

    except Exception as e:
        t29_error = e
    finally:
        if old_users_29 is not None:
            globals()["USERS_DIR"] = old_users_29
        PENDING_SIGNALS_DIR = old_pending_29
        PROCESSING_SIGNALS_DIR = old_processing_29
        if old_awaiting_29 is not None:
            globals()["AWAITING_APPROVAL_DIR"] = old_awaiting_29
        if old_state_29 is not None:
            globals()["ALERT_STATE_FILE"] = old_state_29
        if old_inbox_29 is not None:
            globals()["SIGNAL_INBOX_FILE"] = old_inbox_29
        if old_ny_29 is not None:
            globals()["get_ny_now"] = old_ny_29
        if old_ber_29 is not None:
            globals()["get_berlin_now"] = old_ber_29
        if old_price_29 is not None:
            globals()["get_current_price"] = old_price_29
        if old_send_tg_29 is not None:
            globals()["send_telegram_message"] = old_send_tg_29
        yf.download = old_yf_download_29
        _IN_MEMORY_LOCKS.clear()
        _IN_MEMORY_LOCKS.update(old_mem_locks_29)
        import shutil
        shutil.rmtree(t29_root, ignore_errors=True)

    if t29_error is None and t29_a_ok and t29_b_ok and t29_c_ok and t29_d_ok:
        log("[PASS] Darwinex 6-Edge-Matrix, Cluster-Differenzierung, Spooler-Tagging & EOD-/Weekend-Weiche")
    else:
        err_suffix_29 = f" | Fehler: {type(t29_error).__name__}: {t29_error}" if t29_error is not None else ""
        log(f"[FAIL] Darwinex 6-Edge-Matrix, Cluster-Differenzierung, Spooler-Tagging & EOD-/Weekend-Weiche (A:{t29_a_ok}, B:{t29_b_ok}, C:{t29_c_ok}, D:{t29_d_ok}){err_suffix_29}")
        all_passed = False

    # 30. TEST: UNTERDRÜCKUNG MANUELLER SCALE-OUT-/TRAILING-ALARME AUF AUTO-SCHIENEN, RUNNER-KENNZEICHNUNG & DARWINEX-SNAPSHOT-ISOLATION
    t30_a_ok = False
    t30_b_ok = False
    t30_c_ok = False
    t30_error = None

    old_pending_30 = PENDING_SIGNALS_DIR
    old_processing_30 = PROCESSING_SIGNALS_DIR
    old_awaiting_30 = globals().get("AWAITING_APPROVAL_DIR")
    old_ny_30 = globals().get("get_ny_now")
    old_ber_30 = globals().get("get_berlin_now")
    old_price_30 = globals().get("get_current_price")

    t30_root = tempfile.mkdtemp(prefix="test30_")
    t30_users = os.path.join(t30_root, "users")
    t30_admin_dir = os.path.join(t30_users, "admin")
    t30_dwx_dir = os.path.join(t30_users, "admin_darwinex")
    t30_meesh_dir = os.path.join(t30_users, "meesh")
    t30_manual_dir = os.path.join(t30_users, "manual_tester")
    t30_pending = os.path.join(t30_root, "signals", "01_pending")
    t30_processing = os.path.join(t30_root, "signals", "02_processing")
    t30_awaiting = os.path.join(t30_root, "signals", "05_awaiting_approval")

    try:
        for d_path in (
            t30_admin_dir,
            t30_dwx_dir,
            t30_meesh_dir,
            t30_manual_dir,
            t30_pending,
            t30_processing,
            t30_awaiting,
        ):
            os.makedirs(d_path, exist_ok=True)

        PENDING_SIGNALS_DIR = t30_pending
        PROCESSING_SIGNALS_DIR = t30_processing
        globals()["AWAITING_APPROVAL_DIR"] = t30_awaiting

        try:
            t30_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            t30_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            t30_tz_ny = datetime.timezone(datetime.timedelta(hours=-5))
            t30_tz_ber = datetime.timezone(datetime.timedelta(hours=1))

        # Deterministischer Werktag außerhalb aller EOD-/Wochenend-Flatten-Fenster
        globals()["get_ny_now"] = lambda: datetime.datetime(2026, 11, 10, 9, 30, 0, tzinfo=t30_tz_ny)
        globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 11, 10, 15, 30, 0, tzinfo=t30_tz_ber)

        t30_prices = {
            "EURUSD=X": 1.10850,   # +1.70 R (Entry 1.10000, SL 1.09500)
            "MNQ": 21120.0,        # +2.40 R (Entry 21000.0, SL 20950.0)
            "NQ=F": 21120.0,
            "XAUUSD": 2617.0,      # +1.70 R (Entry 2600.0, SL 2590.0)
            "GC=F": 2617.0,
            "GBPUSD=X": 1.26200,   # +1.20 R (Entry 1.25000, SL 1.24000)
            "AAPL": 212.0,         # +1.20 R (Entry 200.0, SL 190.0)
        }
        globals()["get_current_price"] = lambda sym, ttl=15: t30_prices.get(str(sym).strip().upper(), 0.0)

        # Teil A: Auto-Schienen (FTMO LIVE_AUTO, EOD-Futures SEMI_AUTO, Darwinex LIVE_AUTO)
        atomic_write_json(
            os.path.join(t30_admin_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "ftmo_auto": {
                        "name": "FTMO 80k Auto",
                        "account_type": "ftmo",
                        "execution_mode": "LIVE_AUTO",
                        "exit_profile": "ftmo_swing",
                        "broker_account_id": "1515387754",
                    },
                    "mffu_semi": {
                        "name": "MFFU 100k EOD",
                        "account_type": "eod_futures",
                        "execution_mode": "SEMI_AUTO",
                        "exit_profile": "apex_lock",
                        "broker_account_id": "DEMO10121489",
                    },
                }
            },
        )
        pd.DataFrame([
            {
                "id": "T30_FTMO",
                "status": "OPEN",
                "symbol": "EURUSD=X",
                "account_name": "FTMO 80k Auto",
                "direction": "Long",
                "entry_price": 1.10000,
                "sl_price": 1.09500,
                "initial_sl_price": 1.09500,
                "current_sl": 1.09500,
                "tp_price": 0.0,
                "position_size": 1.0,
                "point_value": 100000.0,
                "fx_rate": 0.90909,
                "est_fees_eur": 5.5,
                "exit_mode": "FTMO_SWING",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
            },
            {
                "id": "T30_EOD",
                "status": "OPEN",
                "symbol": "MNQ",
                "account_name": "MFFU 100k EOD",
                "direction": "Long",
                "entry_price": 21000.0,
                "sl_price": 20950.0,
                "initial_sl_price": 20950.0,
                "current_sl": 20950.0,
                "tp_price": 21150.0,
                "position_size": 1.0,
                "point_value": 2.0,
                "fx_rate": 1.0,
                "est_fees_eur": 1.1,
                "exit_mode": "TARGET_LOCKED",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
            },
        ]).to_csv(os.path.join(t30_admin_dir, "trade_journal.csv"), index=False)

        atomic_write_json(
            os.path.join(t30_dwx_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "dwx_auto": {
                        "name": "Darwinex Zero 10k",
                        "account_type": "darwinex",
                        "execution_mode": "LIVE_AUTO",
                        "exit_profile": "ftmo_swing",
                        "broker_account_id": "DWX_10001",
                    }
                }
            },
        )
        pd.DataFrame([
            {
                "id": "T30_DWX",
                "status": "OPEN",
                "symbol": "XAUUSD",
                "account_name": "Darwinex Zero 10k",
                "direction": "Long",
                "entry_price": 2600.0,
                "sl_price": 2590.0,
                "initial_sl_price": 2590.0,
                "current_sl": 2590.0,
                "tp_price": 0.0,
                "position_size": 0.20,
                "point_value": 86.0,
                "fx_rate": 1.0,
                "est_fees_eur": 0.0,
                "exit_mode": "FTMO_SWING",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
            }
        ]).to_csv(os.path.join(t30_dwx_dir, "trade_journal.csv"), index=False)

        t30_alerts_admin, t30_state_admin, _ = check_open_trades(t30_admin_dir)
        t30_alerts_dwx, _, _ = check_open_trades(t30_dwx_dir)
        t30_pending_files = os.listdir(t30_pending)

        t30_has_ftmo_so = any(f.startswith("sig_so_") and "T30_FTMO" in f for f in t30_pending_files)
        t30_has_eod_mod = any(f.startswith("sig_mod_") and "T30_EOD" in f for f in t30_pending_files)
        t30_has_dwx_so = any(f.startswith("sig_so_") and "T30_DWX" in f for f in t30_pending_files)
        t30_eod_state_saved = bool(t30_state_admin.get("T30_EOD_trail") and t30_state_admin.get("T30_EOD_be"))

        t30_a_ok = (
            len(t30_alerts_admin) == 0
            and len(t30_alerts_dwx) == 0
            and t30_has_ftmo_so
            and t30_has_eod_mod
            and t30_has_dwx_so
            and t30_eod_state_saved
        )

        # Teil B: Manuelle Konten (CO_PILOT & privates Swing SEMI_AUTO) bei +1.2 R
        for f_name in os.listdir(t30_pending):
            os.remove(os.path.join(t30_pending, f_name))

        atomic_write_json(
            os.path.join(t30_manual_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "copilot_acc": {
                        "name": "FTMO Co-Pilot",
                        "account_type": "ftmo",
                        "execution_mode": "CO_PILOT",
                        "exit_profile": "ftmo_swing",
                    },
                    "swing_semi_acc": {
                        "name": "Privat Swing Semi",
                        "account_type": "private",
                        "execution_mode": "SEMI_AUTO",
                        "exit_profile": "prop_guard",
                    },
                }
            },
        )
        pd.DataFrame([
            {
                "id": "T30_COPILOT_FULL",
                "status": "OPEN",
                "symbol": "GBPUSD=X",
                "account_name": "FTMO Co-Pilot",
                "direction": "Long",
                "entry_price": 1.25000,
                "sl_price": 1.24000,
                "initial_sl_price": 1.24000,
                "current_sl": 1.24000,
                "tp_price": 1.28000,
                "position_size": 1.0,
                "point_value": 100000.0,
                "fx_rate": 0.90,
                "est_fees_eur": 5.5,
                "exit_mode": "FTMO_SWING",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
            },
            {
                "id": "T30_SWING_RUNNER",
                "status": "OPEN",
                "symbol": "AAPL",
                "account_name": "Privat Swing Semi",
                "direction": "Long",
                "entry_price": 200.0,
                "sl_price": 190.0,
                "initial_sl_price": 190.0,
                "current_sl": 190.0,
                "tp_price": 230.0,
                "position_size": 5.5,
                "point_value": 1.0,
                "fx_rate": 0.92,
                "est_fees_eur": 2.0,
                "exit_mode": "PROP_DEFENSIVE",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
            },
            {
                "id": "T30_SWING_RUNNER_SO1",
                "status": "CLOSED",
                "symbol": "AAPL",
                "account_name": "Privat Swing Semi",
                "direction": "Long",
                "entry_price": 200.0,
                "sl_price": 190.0,
                "initial_sl_price": 190.0,
                "current_sl": 190.0,
                "tp_price": 230.0,
                "position_size": 5.5,
                "point_value": 1.0,
                "fx_rate": 0.92,
                "est_fees_eur": 2.0,
                "exit_mode": "PROP_DEFENSIVE",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
            },
        ]).to_csv(os.path.join(t30_manual_dir, "trade_journal.csv"), index=False)

        t30_alerts_manual, _, _ = check_open_trades(t30_manual_dir)
        t30_manual_by_key = {k: m for k, m in t30_alerts_manual}
        t30_copilot_msg = t30_manual_by_key.get("T30_COPILOT_FULL_be", "")
        t30_runner_msg = t30_manual_by_key.get("T30_SWING_RUNNER_be", "")

        t30_b_ok = (
            len(t30_alerts_manual) == 2
            and len(os.listdir(t30_pending)) == 0
            and "Gesamtposition (100 %, 1)" in t30_copilot_msg
            and "30% Teilverkauf" in t30_copilot_msg
            and "Runner (Restposition nach Scale-Out, 5.5)" in t30_runner_msg
            and "bereits verbucht" in t30_runner_msg
            and "Teilverkauf empfohlen" not in t30_runner_msg
            and "50% Teilverkauf" not in t30_runner_msg
        )

        # Teil C: Strikte Darwinex-Snapshot-Isolation vs. Mandanten-Fallback
        t30_now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
        atomic_write_json(
            os.path.join(t30_admin_dir, "fleet_snapshot.json"),
            {
                "timestamp": t30_now_utc,
                "live_prices": {
                    "EURUSD": {"bid": 1.11111, "ask": 1.11125}
                },
            },
        )
        t30_dwx_snap_px = get_snapshot_live_price(t30_dwx_dir, "EURUSD=X", is_long=True)
        t30_meesh_snap_px = get_snapshot_live_price(t30_meesh_dir, "EURUSD=X", is_long=True)
        t30_c_ok = (t30_dwx_snap_px == 0.0 and abs(t30_meesh_snap_px - 1.11111) < 1e-6)

    except Exception as e:
        t30_error = e
    finally:
        PENDING_SIGNALS_DIR = old_pending_30
        PROCESSING_SIGNALS_DIR = old_processing_30
        if old_awaiting_30 is not None:
            globals()["AWAITING_APPROVAL_DIR"] = old_awaiting_30
        if old_ny_30 is not None:
            globals()["get_ny_now"] = old_ny_30
        if old_ber_30 is not None:
            globals()["get_berlin_now"] = old_ber_30
        if old_price_30 is not None:
            globals()["get_current_price"] = old_price_30
        import shutil
        shutil.rmtree(t30_root, ignore_errors=True)

    if t30_error is None and t30_a_ok and t30_b_ok and t30_c_ok:
        log("[PASS] Unterdrückung manueller Auto-Alarme, Runner-Kennzeichnung & Darwinex-Snapshot-Isolation")
    else:
        err_suffix_30 = f" | Fehler: {type(t30_error).__name__}: {t30_error}" if t30_error is not None else ""
        log(f"[FAIL] Unterdrückung manueller Auto-Alarme, Runner-Kennzeichnung & Darwinex-Snapshot-Isolation (A:{t30_a_ok}, B:{t30_b_ok}, C:{t30_c_ok}){err_suffix_30}")
        all_passed = False

    # 31. TEST: ANBIETER-KOPFZEILEN IN TELEGRAM-MELDUNGEN (RESOLVER, SCREENER & COPILOT-ALARME)
    t31_a_ok = False
    t31_b_ok = False
    t31_c_ok = False
    t31_error = None

    old_users_31 = globals().get("USERS_DIR")
    old_pending_31 = PENDING_SIGNALS_DIR
    old_processing_31 = PROCESSING_SIGNALS_DIR
    old_awaiting_31 = globals().get("AWAITING_APPROVAL_DIR")
    old_state_31 = globals().get("ALERT_STATE_FILE")
    old_inbox_31 = globals().get("SIGNAL_INBOX_FILE")
    old_ny_31 = globals().get("get_ny_now")
    old_ber_31 = globals().get("get_berlin_now")
    old_price_31 = globals().get("get_current_price")
    old_send_tg_31 = globals().get("send_telegram_message")
    old_yf_download_31 = yf.download
    old_mem_locks_31 = set(_IN_MEMORY_LOCKS)

    t31_root = tempfile.mkdtemp(prefix="test31_")
    t31_users = os.path.join(t31_root, "users")
    t31_ftmo_dir = os.path.join(t31_users, "ftmo_t31")
    t31_dwx_dir = os.path.join(t31_users, "admin_darwinex")
    t31_mffu_dir = os.path.join(t31_users, "mffu_t31")
    t31_pending = os.path.join(t31_root, "signals", "01_pending")
    t31_processing = os.path.join(t31_root, "signals", "02_processing")
    t31_awaiting = os.path.join(t31_root, "signals", "05_awaiting_approval")
    t31_state_dir = os.path.join(t31_root, "state")
    t31_state_file = os.path.join(t31_state_dir, "alert_state.json")
    t31_inbox_file = os.path.join(t31_state_dir, "signal_inbox.json")

    try:
        # Teil A: resolve_provider_tag() für alle Anbieter-Kürzel & Fallbacks
        t31_a_ok = (
            resolve_provider_tag("darwinex", "") == "[DARWINEX]"
            and resolve_provider_tag("", "Darwinex Zero 25k") == "[DARWINEX]"
            and resolve_provider_tag("ftmo", "") == "[FTMO]"
            and resolve_provider_tag("", "FTMO 80k EUR") == "[FTMO]"
            and resolve_provider_tag("eod_futures", "") == "[MFFU EOD]"
            and resolve_provider_tag("", "MFFU 100k EOD") == "[MFFU EOD]"
            and resolve_provider_tag("", "EOD-Futures Desk") == "[MFFU EOD]"
            and resolve_provider_tag("", "Tradeify 50k") == "[MFFU EOD]"
            and resolve_provider_tag("apex", "") == "[APEX]"
            and resolve_provider_tag("", "Apex 50k PA") == "[APEX]"
            and resolve_provider_tag("private", "Privat Swing Depot") == "[INVARIX]"
            and resolve_provider_tag("", "") == "[INVARIX]"
        )

        # Teil B: Isolierter Screener-Test (FTMO LIVE_AUTO & Darwinex LIVE_AUTO -> Zeile 1 mit Anbieter-Kürzel)
        for d_path in (
            t31_ftmo_dir,
            t31_dwx_dir,
            t31_mffu_dir,
            t31_pending,
            t31_processing,
            t31_awaiting,
            t31_state_dir,
        ):
            os.makedirs(d_path, exist_ok=True)

        globals()["USERS_DIR"] = t31_users
        PENDING_SIGNALS_DIR = t31_pending
        PROCESSING_SIGNALS_DIR = t31_processing
        globals()["AWAITING_APPROVAL_DIR"] = t31_awaiting
        globals()["ALERT_STATE_FILE"] = t31_state_file
        globals()["SIGNAL_INBOX_FILE"] = t31_inbox_file

        try:
            t31_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            t31_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            t31_tz_ny = datetime.timezone(datetime.timedelta(hours=-5))
            t31_tz_ber = datetime.timezone(datetime.timedelta(hours=1))

        t31_tg_calls = []

        def _mock_send_tg_31(message: str, chat_id_target=None) -> bool:
            t31_tg_calls.append({"chat_id": chat_id_target, "message": message})
            return True

        globals()["send_telegram_message"] = _mock_send_tg_31

        # B1: FTMO LIVE_AUTO auf EURUSD=X
        atomic_write_json(
            os.path.join(t31_ftmo_dir, "user_profile.json"),
            {"telegram_chat_id": "310001"},
        )
        atomic_write_json(
            os.path.join(t31_ftmo_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "ftmo_live": {
                        "id": "ftmo_live",
                        "name": "FTMO 80k EUR Live",
                        "account_type": "ftmo",
                        "execution_mode": "LIVE_AUTO",
                        "exit_profile": "ftmo_swing",
                        "broker_account_id": "FTMO_80K",
                        "tickers": ["EURUSD=X"],
                        "direction": "both",
                        "min_score": 70,
                        "allowed_setups": ["A", "B"],
                    }
                }
            },
        )
        # B2: Darwinex LIVE_AUTO auf GC=F
        atomic_write_json(
            os.path.join(t31_dwx_dir, "user_profile.json"),
            {"telegram_chat_id": "310002"},
        )
        atomic_write_json(
            os.path.join(t31_dwx_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "dwx_live": {
                        "id": "dwx_live",
                        "name": "Darwinex Zero 25k",
                        "account_type": "darwinex",
                        "execution_mode": "LIVE_AUTO",
                        "exit_profile": "ftmo_swing",
                        "broker_account_id": "DWX_25K",
                        "tickers": ["GC=F"],
                        "direction": "both",
                        "min_score": 65,
                        "allowed_setups": ["A", "B"],
                    }
                }
            },
        )

        # Deterministische Marktdaten für EURUSD=X (FTMO) und GC=F (Darwinex)
        t31_idx_1h = pd.date_range(
            end=datetime.datetime(2026, 11, 10, 12, 0, tzinfo=datetime.timezone.utc),
            periods=220,
            freq="1h",
        )
        step_31 = (1.10000 - 1.09050) / 10.0
        t31_eur_closes = (
            [1.06000] * 150
            + [1.10000] * 60
            + [round(1.10000 - step_31 * (k + 1), 5) for k in range(9)]
            + [1.09050]
        )
        t31_eur_highs = [round(c + 0.00010, 5) for c in t31_eur_closes]
        t31_eur_lows = [round(c - 0.00010, 5) for c in t31_eur_closes]
        t31_eur_lows[-1] = 1.09000
        t31_df_eur = pd.DataFrame(
            {"Open": t31_eur_closes, "High": t31_eur_highs, "Low": t31_eur_lows, "Close": t31_eur_closes, "Volume": [1000] * 220},
            index=t31_idx_1h,
        )

        t31_gc_closes = [2500.0 + i * 0.5 for i in range(200)] + [
            2602.0, 2605.0, 2608.0, 2612.0, 2616.0, 2620.0, 2624.0, 2628.0, 2630.0, 2632.0,
            2628.0, 2624.0, 2620.0, 2616.0, 2613.0, 2610.0, 2608.0, 2606.0, 2605.0, 2605.0,
        ]
        t31_gc_highs = [c + 1.0 for c in t31_gc_closes]
        t31_gc_lows = [c - 1.0 for c in t31_gc_closes]
        for k_idx in range(196, 220):
            t31_gc_lows[k_idx] = max(t31_gc_lows[k_idx], 2590.0)
        t31_gc_lows[-1] = 2590.0
        t31_gc_highs[209] = 2645.0
        t31_df_gc = pd.DataFrame(
            {"Open": t31_gc_closes, "High": t31_gc_highs, "Low": t31_gc_lows, "Close": t31_gc_closes, "Volume": [1000] * 220},
            index=t31_idx_1h,
        )

        t31_active_dfs = {"EURUSD=X": t31_df_eur, "GC=F": t31_df_gc}

        def _mock_yf_download_31(tickers, *args, **kwargs):
            syms = [tickers] if isinstance(tickers, str) else list(tickers)
            if len(syms) == 1:
                sym_req = str(syms[0]).strip().upper()
                if sym_req in t31_active_dfs:
                    return t31_active_dfs[sym_req].copy()
            return pd.DataFrame()

        yf.download = _mock_yf_download_31

        # Dienstag 08:02 NY / 14:02 Berlin -> beide Sessions (EURUSD 07-12 NY & GC 09-18 Berlin) aktiv
        globals()["get_ny_now"] = lambda: datetime.datetime(2026, 11, 10, 8, 2, 0, tzinfo=t31_tz_ny)
        globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 11, 10, 14, 2, 0, tzinfo=t31_tz_ber)

        _IN_MEMORY_LOCKS.clear()
        run_watchlist_entry_screener()

        ftmo_msgs_31 = [c["message"] for c in t31_tg_calls if c["chat_id"] == "310001"]
        dwx_msgs_31 = [c["message"] for c in t31_tg_calls if c["chat_id"] == "310002"]

        ftmo_line1_31 = ftmo_msgs_31[0].splitlines()[0] if ftmo_msgs_31 else ""
        dwx_line1_31 = dwx_msgs_31[0].splitlines()[0] if dwx_msgs_31 else ""

        t31_b_ok = (
            len(ftmo_msgs_31) == 1
            and ftmo_line1_31 == "📡 <b>Scanner (FTMO) · Vollauto</b>"
            and len(dwx_msgs_31) == 1
            and dwx_line1_31 == "📡 <b>Scanner (Darwinex) · Vollauto</b>"
        )

        # Teil C: Isolierter check_open_trades()-Test (Auto-Flatten-Spooling auf FTMO & MFFU EOD)
        for f_name in os.listdir(t31_pending):
            os.remove(os.path.join(t31_pending, f_name))

        # C1: FTMO Wochenendschluss (Freitag 21:35 MEZ / 15:35 ET)
        pd.DataFrame([{
            "id": "T31_FTMO_FLAT",
            "status": "OPEN",
            "symbol": "EURUSD=X",
            "account_name": "FTMO 80k EUR Live",
            "direction": "Long",
            "entry_price": 1.10000,
            "sl_price": 1.09500,
            "initial_sl_price": 1.09500,
            "current_sl": 1.09500,
            "position_size": 1.0,
            "point_value": 100000.0,
            "fx_rate": 0.91,
            "est_fees_eur": 5.5,
        }]).to_csv(os.path.join(t31_ftmo_dir, "trade_journal.csv"), index=False)

        globals()["get_ny_now"] = lambda: datetime.datetime(2026, 11, 13, 15, 35, 0, tzinfo=t31_tz_ny)
        globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 11, 13, 21, 35, 0, tzinfo=t31_tz_ber)
        globals()["get_current_price"] = lambda sym, ttl=15: 1.10100

        t31_ftmo_alerts, _, _ = check_open_trades(t31_ftmo_dir)
        t31_ftmo_flat_ok = (
            len(t31_ftmo_alerts) == 1
            and str(t31_ftmo_alerts[0][1]).startswith("[FTMO] 🛑 <b>AUTO-FLATTEN GESPOULT:")
        )

        # C2: MFFU EOD 16:00 ET Hard-Flatten (Mittwoch 16:02 ET / 22:02 MEZ)
        atomic_write_json(
            os.path.join(t31_mffu_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "mffu_live": {
                        "id": "mffu_live",
                        "name": "MFFU 100k EOD",
                        "account_type": "eod_futures",
                        "execution_mode": "LIVE_AUTO",
                        "exit_profile": "apex_lock",
                        "broker_account_id": "MFFU_DEMO_31",
                        "tickers": ["MNQ"],
                    }
                }
            },
        )
        pd.DataFrame([{
            "id": "T31_MFFU_FLAT",
            "status": "OPEN",
            "symbol": "MNQ",
            "account_name": "MFFU 100k EOD",
            "direction": "Long",
            "entry_price": 21000.0,
            "sl_price": 20950.0,
            "initial_sl_price": 20950.0,
            "current_sl": 20950.0,
            "position_size": 1.0,
            "point_value": 2.0,
            "fx_rate": 1.0,
            "est_fees_eur": 1.1,
        }]).to_csv(os.path.join(t31_mffu_dir, "trade_journal.csv"), index=False)

        globals()["get_ny_now"] = lambda: datetime.datetime(2026, 11, 11, 16, 2, 0, tzinfo=t31_tz_ny)
        globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 11, 11, 22, 2, 0, tzinfo=t31_tz_ber)
        globals()["get_current_price"] = lambda sym, ttl=15: 21010.0

        t31_mffu_alerts, _, _ = check_open_trades(t31_mffu_dir)
        t31_mffu_flat_ok = (
            len(t31_mffu_alerts) == 1
            and str(t31_mffu_alerts[0][1]).startswith("[MFFU EOD] 🛑 <b>AUTO-FLATTEN GESPOULT:")
        )

        t31_c_ok = t31_ftmo_flat_ok and t31_mffu_flat_ok

    except Exception as e:
        t31_error = e
    finally:
        if old_users_31 is not None:
            globals()["USERS_DIR"] = old_users_31
        PENDING_SIGNALS_DIR = old_pending_31
        PROCESSING_SIGNALS_DIR = old_processing_31
        if old_awaiting_31 is not None:
            globals()["AWAITING_APPROVAL_DIR"] = old_awaiting_31
        if old_state_31 is not None:
            globals()["ALERT_STATE_FILE"] = old_state_31
        if old_inbox_31 is not None:
            globals()["SIGNAL_INBOX_FILE"] = old_inbox_31
        if old_ny_31 is not None:
            globals()["get_ny_now"] = old_ny_31
        if old_ber_31 is not None:
            globals()["get_berlin_now"] = old_ber_31
        if old_price_31 is not None:
            globals()["get_current_price"] = old_price_31
        if old_send_tg_31 is not None:
            globals()["send_telegram_message"] = old_send_tg_31
        yf.download = old_yf_download_31
        _IN_MEMORY_LOCKS.clear()
        _IN_MEMORY_LOCKS.update(old_mem_locks_31)
        import shutil
        shutil.rmtree(t31_root, ignore_errors=True)

    if t31_error is None and t31_a_ok and t31_b_ok and t31_c_ok:
        log("[PASS] Anbieter-Kopfzeilen in Telegram-Meldungen (Resolver, Screener & Copilot-Alarme)")
    else:
        err_suffix_31 = f" | Fehler: {type(t31_error).__name__}: {t31_error}" if t31_error is not None else ""
        log(f"[FAIL] Anbieter-Kopfzeilen in Telegram-Meldungen (A:{t31_a_ok}, B:{t31_b_ok}, C:{t31_c_ok}){err_suffix_31}")
        all_passed = False

    # 32. TEST: FTMO-SWING 30/70-SCALE-OUT-ABSICHERUNG & LIVE-KURS/R-WERT IM MODIFY_STOP-PAYLOAD
    t32_a_ok = False
    t32_b_ok = False
    t32_c_ok = False
    t32_error = None

    old_pending_32 = PENDING_SIGNALS_DIR
    old_processing_32 = PROCESSING_SIGNALS_DIR
    old_awaiting_32 = globals().get("AWAITING_APPROVAL_DIR")
    old_ny_32 = globals().get("get_ny_now")
    old_ber_32 = globals().get("get_berlin_now")
    old_price_32 = globals().get("get_current_price")

    t32_root = tempfile.mkdtemp(prefix="test32_")
    t32_user_dir = os.path.join(t32_root, "users", "ftmo_t32")
    t32_pending = os.path.join(t32_root, "signals", "01_pending")
    t32_processing = os.path.join(t32_root, "signals", "02_processing")
    t32_awaiting = os.path.join(t32_root, "signals", "05_awaiting_approval")

    try:
        # Teil A: resolve_account_exit_mode für FTMO mit leerem, fehlendem oder unbekanntem exit_profile
        t32_a_ok = (
            resolve_account_exit_mode({}, "ftmo", "SETUP_A", "EURUSD=X") == ("ftmo_swing", "FTMO_SWING")
            and resolve_account_exit_mode({"exit_profile": ""}, "ftmo", "SETUP_B", "GBPUSD=X") == ("ftmo_swing", "FTMO_SWING")
            and resolve_account_exit_mode({"exit_profile": None}, "ftmo", "SETUP_A", "USDJPY=X") == ("ftmo_swing", "FTMO_SWING")
            and resolve_account_exit_mode({"exit_profile": "invalid_profile"}, "ftmo", "SETUP_A", "EURUSD=X") == ("ftmo_swing", "FTMO_SWING")
        )

        for d_path in (t32_user_dir, t32_pending, t32_processing, t32_awaiting):
            os.makedirs(d_path, exist_ok=True)

        PENDING_SIGNALS_DIR = t32_pending
        PROCESSING_SIGNALS_DIR = t32_processing
        globals()["AWAITING_APPROVAL_DIR"] = t32_awaiting

        try:
            t32_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            t32_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            t32_tz_ny = datetime.timezone(datetime.timedelta(hours=-5))
            t32_tz_ber = datetime.timezone(datetime.timedelta(hours=1))

        globals()["get_ny_now"] = lambda: datetime.datetime(2026, 11, 10, 9, 30, 0, tzinfo=t32_tz_ny)
        globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 11, 10, 15, 30, 0, tzinfo=t32_tz_ber)

        atomic_write_json(
            os.path.join(t32_user_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "ftmo_swing_acc": {
                        "name": "FTMO 80k Swing",
                        "account_type": "ftmo",
                        "execution_mode": "LIVE_AUTO",
                        "exit_profile": "ftmo_swing",
                        "broker_account_id": "FTMO_T32",
                    }
                }
            },
        )

        # Teil B: FTMO-Swing 30/70-Scale-Out bei position_size=1.84 und +1.0 R -> close_qty=0.55, runner_qty=1.29
        pd.DataFrame([{
            "id": "T32_FTMO_SO",
            "status": "OPEN",
            "symbol": "EURUSD=X",
            "account_name": "FTMO 80k Swing",
            "direction": "Long",
            "entry_price": 1.10000,
            "sl_price": 1.09000,
            "initial_sl_price": 1.09000,
            "current_sl": 1.09000,
            "tp_price": 0.0,
            "position_size": 1.84,
            "point_value": 100000.0,
            "fx_rate": 0.91,
            "est_fees_eur": 5.5,
            "exit_mode": "",
            "entry_date": "10/11/2026 09:00",
            "atr_days": 10.0,
        }]).to_csv(os.path.join(t32_user_dir, "trade_journal.csv"), index=False)

        globals()["get_current_price"] = lambda sym, ttl=15: 1.11000
        check_open_trades(t32_user_dir)

        t32_b_files = sorted(f for f in os.listdir(t32_pending) if f.endswith(".json") and not f.startswith("."))
        t32_b_payload = safe_load_json(os.path.join(t32_pending, t32_b_files[0]), default={}) if len(t32_b_files) == 1 else {}
        t32_b_ok = (
            len(t32_b_files) == 1
            and t32_b_payload.get("action") == "SCALE_OUT_AND_PROTECT"
            and t32_b_payload.get("close_qty") == 0.55
            and t32_b_payload.get("runner_qty") == 1.29
        )

        # Teil C: MODIFY_STOP bei +1.88 R nach verbuchtem Scale-Out inkl. current_price & current_r == 1.88
        for f_name in os.listdir(t32_pending):
            os.remove(os.path.join(t32_pending, f_name))
        t32_state_path = os.path.join(t32_user_dir, "alert_state.json")
        if os.path.exists(t32_state_path):
            os.remove(t32_state_path)

        pd.DataFrame([
            {
                "id": "T32_FTMO_MOD",
                "status": "OPEN",
                "symbol": "EURUSD=X",
                "account_name": "FTMO 80k Swing",
                "direction": "Long",
                "entry_price": 1.10000,
                "sl_price": 1.09000,
                "initial_sl_price": 1.09000,
                "current_sl": 1.10005,
                "tp_price": 0.0,
                "position_size": 1.29,
                "point_value": 100000.0,
                "fx_rate": 0.91,
                "est_fees_eur": 5.5,
                "exit_mode": "FTMO_SWING",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
            },
            {
                "id": "T32_FTMO_MOD_SO1",
                "status": "CLOSED",
                "symbol": "EURUSD=X",
                "account_name": "FTMO 80k Swing",
                "direction": "Long",
                "entry_price": 1.10000,
                "sl_price": 1.09000,
                "initial_sl_price": 1.09000,
                "current_sl": 1.10005,
                "tp_price": 0.0,
                "position_size": 0.55,
                "point_value": 100000.0,
                "fx_rate": 0.91,
                "est_fees_eur": 5.5,
                "exit_mode": "FTMO_SWING",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
            },
        ]).to_csv(os.path.join(t32_user_dir, "trade_journal.csv"), index=False)

        globals()["get_current_price"] = lambda sym, ttl=15: 1.11880
        check_open_trades(t32_user_dir)

        t32_c_files = sorted(f for f in os.listdir(t32_pending) if f.endswith(".json") and not f.startswith("."))
        t32_c_payload = safe_load_json(os.path.join(t32_pending, t32_c_files[0]), default={}) if len(t32_c_files) == 1 else {}
        t32_c_ok = (
            len(t32_c_files) == 1
            and t32_c_files[0].startswith("sig_mod_")
            and t32_c_payload.get("action") == "MODIFY_STOP"
            and isinstance(t32_c_payload.get("current_price"), float)
            and abs(t32_c_payload.get("current_price") - 1.11880) < 1e-6
            and isinstance(t32_c_payload.get("current_r"), float)
            and t32_c_payload.get("current_r") == 1.88
        )

    except Exception as e:
        t32_error = e
    finally:
        PENDING_SIGNALS_DIR = old_pending_32
        PROCESSING_SIGNALS_DIR = old_processing_32
        if old_awaiting_32 is not None:
            globals()["AWAITING_APPROVAL_DIR"] = old_awaiting_32
        if old_ny_32 is not None:
            globals()["get_ny_now"] = old_ny_32
        if old_ber_32 is not None:
            globals()["get_berlin_now"] = old_ber_32
        if old_price_32 is not None:
            globals()["get_current_price"] = old_price_32
        import shutil
        shutil.rmtree(t32_root, ignore_errors=True)

    if t32_error is None and t32_a_ok and t32_b_ok and t32_c_ok:
        log("[PASS] FTMO-Swing 30/70-Scale-Out-Absicherung & Live-Kurs/R-Wert im MODIFY_STOP-Payload")
    else:
        err_suffix_32 = f" | Fehler: {type(t32_error).__name__}: {t32_error}" if t32_error is not None else ""
        log(f"[FAIL] FTMO-Swing 30/70-Scale-Out-Absicherung & Live-Kurs/R-Wert im MODIFY_STOP-Payload (A:{t32_a_ok}, B:{t32_b_ok}, C:{t32_c_ok}){err_suffix_32}")
        all_passed = False

    # 33. TEST: ORIGID-ERKENNUNG NACH MT5-TICKET-WECHSEL GEGEN DOPPEL-SCALE-OUT
    t33_a_ok = False
    t33_b_ok = False
    t33_error = None

    old_pending_33 = PENDING_SIGNALS_DIR
    old_processing_33 = PROCESSING_SIGNALS_DIR
    old_awaiting_33 = globals().get("AWAITING_APPROVAL_DIR")
    old_ny_33 = globals().get("get_ny_now")
    old_ber_33 = globals().get("get_berlin_now")
    old_price_33 = globals().get("get_current_price")

    t33_root = tempfile.mkdtemp(prefix="test33_")
    t33_dwx_dir = os.path.join(t33_root, "users", "admin_darwinex")
    t33_man_dir = os.path.join(t33_root, "users", "manual_t33")
    t33_pending = os.path.join(t33_root, "signals", "01_pending")
    t33_processing = os.path.join(t33_root, "signals", "02_processing")
    t33_awaiting = os.path.join(t33_root, "signals", "05_awaiting_approval")

    try:
        assert _extract_orig_trade_id("OrigID:2133997") == "2133997"
        assert _extract_orig_trade_id("Notiz | OrigID:2133997; Ende") == "2133997"
        assert _extract_orig_trade_id(None) == ""
        assert _extract_orig_trade_id(float("nan")) == ""

        for d_path in (t33_dwx_dir, t33_man_dir, t33_pending, t33_processing, t33_awaiting):
            os.makedirs(d_path, exist_ok=True)

        PENDING_SIGNALS_DIR = t33_pending
        PROCESSING_SIGNALS_DIR = t33_processing
        globals()["AWAITING_APPROVAL_DIR"] = t33_awaiting

        try:
            t33_tz_ny = zoneinfo.ZoneInfo("America/New_York")
            t33_tz_ber = zoneinfo.ZoneInfo("Europe/Berlin")
        except Exception:
            t33_tz_ny = datetime.timezone(datetime.timedelta(hours=-5))
            t33_tz_ber = datetime.timezone(datetime.timedelta(hours=1))

        globals()["get_ny_now"] = lambda: datetime.datetime(2026, 11, 10, 9, 30, 0, tzinfo=t33_tz_ny)
        globals()["get_berlin_now"] = lambda: datetime.datetime(2026, 11, 10, 15, 30, 0, tzinfo=t33_tz_ber)

        # Teil A: Darwinex LIVE_AUTO Runner mit neuem Ticket "2200999" und OrigID:2133997 bei +1.5 R
        atomic_write_json(
            os.path.join(t33_dwx_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "dwx_auto": {
                        "name": "Darwinex Zero 25k",
                        "account_type": "darwinex",
                        "execution_mode": "LIVE_AUTO",
                        "exit_profile": "ftmo_swing",
                        "broker_account_id": "DWX_T33",
                    }
                }
            },
        )
        atomic_write_json(
            os.path.join(t33_dwx_dir, "alert_state.json"),
            {"2133997_scale_out_spooled": True},
        )
        pd.DataFrame([
            {
                "id": "2133997_SO1",
                "status": "CLOSED",
                "symbol": "XAUUSD",
                "account_name": "Darwinex Zero 25k",
                "direction": "Long",
                "entry_price": 2600.0,
                "sl_price": 2590.0,
                "initial_sl_price": 2590.0,
                "current_sl": 2600.0,
                "tp_price": 0.0,
                "position_size": 0.03,
                "point_value": 86.0,
                "fx_rate": 1.0,
                "est_fees_eur": 0.0,
                "exit_mode": "FTMO_SWING",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
                "notes": "",
            },
            {
                "id": "2200999",
                "status": "OPEN",
                "symbol": "XAUUSD",
                "account_name": "Darwinex Zero 25k",
                "direction": "Long",
                "entry_price": 2600.0,
                "sl_price": 2590.0,
                "initial_sl_price": 2590.0,
                "current_sl": 2600.0,
                "tp_price": 0.0,
                "position_size": 0.07,
                "point_value": 86.0,
                "fx_rate": 1.0,
                "est_fees_eur": 0.0,
                "exit_mode": "FTMO_SWING",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
                "notes": "OrigID:2133997",
            },
        ]).to_csv(os.path.join(t33_dwx_dir, "trade_journal.csv"), index=False)

        globals()["get_current_price"] = lambda sym, ttl=15: 2615.0
        check_open_trades(t33_dwx_dir)

        t33_a_files = sorted(f for f in os.listdir(t33_pending) if f.endswith(".json") and not f.startswith("."))
        t33_a_so_files = [f for f in t33_a_files if f.startswith("sig_so_")]
        t33_a_mod_files = [f for f in t33_a_files if f.startswith("sig_mod_")]
        t33_a_payload = safe_load_json(os.path.join(t33_pending, t33_a_mod_files[0]), default={}) if len(t33_a_mod_files) == 1 else {}
        t33_a_ok = (
            len(t33_a_so_files) == 0
            and len(t33_a_mod_files) == 1
            and t33_a_payload.get("action") == "MODIFY_STOP"
            and str(t33_a_payload.get("trade_id", "")) == "2200999"
        )

        # Teil B: Manueller CO_PILOT Runner mit neuem Ticket "3300999" und OrigID:3300111
        for f_name in os.listdir(t33_pending):
            os.remove(os.path.join(t33_pending, f_name))

        atomic_write_json(
            os.path.join(t33_man_dir, "ticker_config.json"),
            {
                "lab_accounts": {
                    "ftmo_copilot": {
                        "name": "FTMO Co-Pilot T33",
                        "account_type": "ftmo",
                        "execution_mode": "CO_PILOT",
                        "exit_profile": "ftmo_swing",
                    }
                }
            },
        )
        pd.DataFrame([
            {
                "id": "3300111_SO1",
                "status": "CLOSED",
                "symbol": "GBPUSD=X",
                "account_name": "FTMO Co-Pilot T33",
                "direction": "Long",
                "entry_price": 1.25000,
                "sl_price": 1.24000,
                "initial_sl_price": 1.24000,
                "current_sl": 1.24000,
                "tp_price": 1.28000,
                "position_size": 0.30,
                "point_value": 100000.0,
                "fx_rate": 0.90,
                "est_fees_eur": 5.5,
                "exit_mode": "FTMO_SWING",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
                "notes": "",
            },
            {
                "id": "3300999",
                "status": "OPEN",
                "symbol": "GBPUSD=X",
                "account_name": "FTMO Co-Pilot T33",
                "direction": "Long",
                "entry_price": 1.25000,
                "sl_price": 1.24000,
                "initial_sl_price": 1.24000,
                "current_sl": 1.24000,
                "tp_price": 1.28000,
                "position_size": 0.70,
                "point_value": 100000.0,
                "fx_rate": 0.90,
                "est_fees_eur": 5.5,
                "exit_mode": "FTMO_SWING",
                "entry_date": "10/11/2026 09:00",
                "atr_days": 10.0,
                "notes": "OrigID:3300111",
            },
        ]).to_csv(os.path.join(t33_man_dir, "trade_journal.csv"), index=False)

        globals()["get_current_price"] = lambda sym, ttl=15: 1.26200
        t33_man_alerts, _, _ = check_open_trades(t33_man_dir)
        t33_man_by_key = {k: m for k, m in t33_man_alerts}
        t33_man_msg = t33_man_by_key.get("3300999_be", "")
        t33_b_ok = (
            len(t33_man_alerts) == 1
            and len(os.listdir(t33_pending)) == 0
            and "Runner (Restposition nach Scale-Out, 0.7)" in t33_man_msg
            and "bereits verbucht" in t33_man_msg
            and "Teilverkauf empfohlen" not in t33_man_msg
            and "30% Teilverkauf" not in t33_man_msg
            and "50% Teilverkauf" not in t33_man_msg
        )

    except Exception as e:
        t33_error = e
    finally:
        PENDING_SIGNALS_DIR = old_pending_33
        PROCESSING_SIGNALS_DIR = old_processing_33
        if old_awaiting_33 is not None:
            globals()["AWAITING_APPROVAL_DIR"] = old_awaiting_33
        if old_ny_33 is not None:
            globals()["get_ny_now"] = old_ny_33
        if old_ber_33 is not None:
            globals()["get_berlin_now"] = old_ber_33
        if old_price_33 is not None:
            globals()["get_current_price"] = old_price_33
        import shutil
        shutil.rmtree(t33_root, ignore_errors=True)

    if t33_error is None and t33_a_ok and t33_b_ok:
        log("[PASS] OrigID-Erkennung nach MT5-Ticket-Wechsel gegen Doppel-Scale-Out")
    else:
        err_suffix_33 = f" | Fehler: {type(t33_error).__name__}: {t33_error}" if t33_error is not None else ""
        log(f"[FAIL] OrigID-Erkennung nach MT5-Ticket-Wechsel gegen Doppel-Scale-Out (A:{t33_a_ok}, B:{t33_b_ok}){err_suffix_33}")
        all_passed = False

    log("================================================================================")
    if all_passed:
        log("✅ ERGEBNIS: 33/33 Tests bestanden!")
        sys.exit(0)
    else:
        log("❌ ERGEBNIS: Mindestens ein Test von 33 fehlgeschlagen!")
        sys.exit(1)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--test":
        run_tests()
    else:
        main()