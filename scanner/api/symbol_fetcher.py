"""
Dynamic symbol fetcher for Indian (NSE/BSE) and US universes.
Indian lists come from NSE via nselib; US lists from Nasdaq Trader files.
"""

import csv
import io
import json
import logging
import re
import threading
import time
from datetime import date, timedelta
from pathlib import Path

import nselib.capital_market as cm

from ..shared import db

logger = logging.getLogger(__name__)

# Cache TTL in seconds (4 hours)
CACHE_TTL_SECONDS = 4 * 3600

# In-memory cache with timestamps (guarded: readers/writers run on UI + scan threads)
_cache: dict[str, list] = {}
_cache_timestamps: dict[str, float] = {}
_cache_lock = threading.Lock()
_disk_loaded = False

# Legacy disk cache (pre-sqlite) — imported into the kv store once
_DISK_CACHE_FILE = Path(__file__).parent / ".cache" / "symbols.json"


def _import_disk_legacy() -> None:
    """Fold the pre-sqlite symbols.json into the kv store (once)."""
    data = db.kv_import_src("symbols", _DISK_CACHE_FILE)
    if not data:
        return
    for k, v in data.items():
        if isinstance(v, dict) and isinstance(v.get("_ts"), (int, float)):
            db.kv_put_json("symbols", k, v, expires=v["_ts"] + CACHE_TTL_SECONDS)


def _load_disk_cache():
    """Hydrate the in-memory cache from the kv store (once per process)."""
    global _disk_loaded
    with _cache_lock:
        if _disk_loaded:
            return
        try:
            _import_disk_legacy()
            now = time.time()
            loaded = 0
            for k, raw in db.kv_items("symbols").items():
                try:
                    v = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(v, dict):
                    continue
                ts = v.get("_ts", 0)
                items = v.get("data")
                if (
                    isinstance(ts, (int, float))
                    and now - ts < CACHE_TTL_SECONDS
                    and isinstance(items, list)
                    and all(isinstance(s, str) for s in items)
                ):
                    _cache[k] = items
                    _cache_timestamps[k] = ts
                    loaded += 1
            if loaded:
                logger.debug("Disk symbol cache loaded: %d keys", loaded)
        except Exception as e:
            logger.info("Disk cache load failed: %s", e)
        finally:
            _disk_loaded = True


def _save_disk_cache():
    try:
        with _cache_lock:
            payload = {
                k: {"data": v, "_ts": _cache_timestamps.get(k, 0)}
                for k, v in _cache.items()
            }
        for k, entry in payload.items():
            db.kv_put_json(
                "symbols", k, entry, expires=entry["_ts"] + CACHE_TTL_SECONDS
            )
    except Exception as e:
        logger.info("Disk cache save failed: %s", e)


def _is_cache_valid(key: str) -> bool:
    """Check if cached data is still valid."""
    _load_disk_cache()
    with _cache_lock:
        ts = _cache_timestamps.get(key)
    if ts is None:
        return False
    return (time.time() - ts) < CACHE_TTL_SECONDS


def _cache_get(key: str) -> list | None:
    """Get cached value if valid (returns a copy)."""
    if _is_cache_valid(key):
        with _cache_lock:
            return list(_cache.get(key, []))
    return None


def _cache_set(key: str, value: list):
    """Set cache value with timestamp (persists to disk)."""
    with _cache_lock:
        _cache[key] = list(value)
        _cache_timestamps[key] = time.time()
    try:
        _save_disk_cache()
    except Exception:
        logger.info("Symbol disk cache save failed", exc_info=True)


def _fetch_with_cache(key: str, fetch_func, fallback: list | None = None) -> list:
    """Fetch data with caching and static fallback."""
    # Try cache first
    cached = _cache_get(key)
    if cached is not None:
        return cached

    # Try live fetch
    try:
        result = fetch_func()
        if result:
            _cache_set(key, result)
            return result
    except Exception as e:
        logger.warning("Live fetch failed for %s: %s", key, e)

    # Return fallback if available
    if fallback is not None:
        logger.info("Using static fallback for %s", key)
        return fallback

    return []


def fetch_nse_mainboard() -> list[str]:
    """Fetch all NSE mainboard equity symbols (with caching)."""
    return _fetch_with_cache(
        "mainboard",
        lambda: cm.equity_list()["SYMBOL"].str.strip().tolist(),
        fallback=_get_static_fallback("mainboard"),
    )


def fetch_nse_fno() -> list[str]:
    """Fetch NSE F&O eligible equity symbols (with caching)."""
    return _fetch_with_cache(
        "fno",
        lambda: cm.fno_equity_list()["symbol"].str.strip().tolist(),
        fallback=_get_static_fallback("fno"),
    )


def fetch_nse_sme(trade_date: date | None = None) -> list[str]:
    """
    Fetch NSE SME platform equity symbols.

    Args:
        trade_date: Trading date. Defaults to most recent weekday.
    """
    # Use local variable to avoid mutating caller's date object
    check_date = trade_date if trade_date is not None else date.today()
    while check_date.weekday() >= 5:
        check_date -= timedelta(days=1)

    for days_back in range(10):
        d = check_date - timedelta(days=days_back)
        try:
            df = cm.sme_band_complete(trade_date=d.strftime("%d-%m-%Y"))
            if "Symbol" in df.columns:
                return df["Symbol"].str.strip().tolist()
            if "symbol" in df.columns:
                return df["symbol"].str.strip().tolist()
            if "SYMBOL" in df.columns:
                return df["SYMBOL"].str.strip().tolist()
        except (KeyError, ValueError, ConnectionError, TimeoutError, OSError) as e:
            logger.debug("SME fetch failed for %s: %s", d, e)
            continue
        except Exception as e:
            # requests/SSL/JSON errors from nselib surface as assorted
            # subclasses; treat like any other transient fetch failure.
            logger.debug("SME fetch failed for %s: %s", d, e)
            continue
    logger.warning("SME symbol fetch failed for all recent dates")
    return _get_static_fallback("sme")


def fetch_nse_index_list(index_name: str) -> list[str]:
    """
    Fetch NSE index constituent symbols.

    Args:
        index_name: One of 'nifty50', 'niftynext50', 'midcap150', 'smallcap250'
    """
    func_map = {
        "nifty50": cm.nifty50_equity_list,
        "niftynext50": cm.niftynext50_equity_list,
        "midcap150": cm.niftymidcap150_equity_list,
        "smallcap250": cm.niftysmallcap250_equity_list,
    }
    if index_name not in func_map:
        raise ValueError(f"Unknown index: {index_name}. Valid: {list(func_map.keys())}")

    key = index_name
    fallback = _get_static_fallback(key)
    return _fetch_with_cache(
        key, lambda: _fetch_index_list_raw(func_map[index_name]), fallback=fallback
    )


def _fetch_index_list_raw(func) -> list[str]:
    """Internal function to fetch index list without caching."""
    df = func()
    if "Symbol" in df.columns:
        return df["Symbol"].str.strip().tolist()
    if "symbol" in df.columns:
        return df["symbol"].str.strip().tolist()
    if "SYMBOL" in df.columns:
        return df["SYMBOL"].str.strip().tolist()
    return []


def fetch_all_nse_symbols() -> dict:
    """
    Fetch all NSE symbol lists at once.

    Returns:
        Dict with keys: mainboard, fno, sme, nifty50, niftynext50, midcap150, smallcap250
    """
    return {
        "mainboard": fetch_nse_mainboard(),
        "fno": fetch_nse_fno(),
        "sme": fetch_nse_sme(),
        "nifty50": fetch_nse_index_list("nifty50"),
        "niftynext50": fetch_nse_index_list("niftynext50"),
        "midcap150": fetch_nse_index_list("midcap150"),
        "smallcap250": fetch_nse_index_list("smallcap250"),
    }


def get_unique_nse_symbols() -> list[str]:
    """
    Get all unique NSE symbols across all segments (with caching).
    """
    return _fetch_with_cache(
        "unique_nse",
        lambda: _compute_unique_nse(),
        fallback=_get_static_fallback("unique"),
    )


def _compute_unique_nse() -> list[str]:
    """Internal function to compute unique symbols without caching."""
    all_data = fetch_all_nse_symbols()
    unique = set()
    for symbols in all_data.values():
        unique.update(s.upper().strip() for s in symbols if isinstance(s, str))
    return sorted(unique)


# key → universes attribute names; multi-name keys are merged, deduped, sorted
_FALLBACK_UNIVERSES = {
    "mainboard": ("CASH_MARKET",),
    "fno": ("FNO_STOCKS",),
    "nifty50": ("NIFTY_50",),
    "niftynext50": ("NIFTY_NEXT_50",),
    "midcap150": ("NIFTY_MIDCAP_100",),
    "smallcap250": ("NIFTY_SMALLCAP_100",),
    "unique": ("CASH_MARKET",),
    "bse_all": ("BSE_SENSEX", "BSE_MIDCAP", "BSE_SMALLCAP", "CASH_MARKET"),
    "all_market": ("NIFTY_BROAD",),
    "unique_nse": ("NIFTY_BROAD",),
    "all_nse": ("NIFTY_BROAD",),
    "us_all": ("ALL_STATIC",),
}


def _get_static_fallback(key: str) -> list:
    """Get static fallback from universes module ("sme" and unknown → [])."""
    names = _FALLBACK_UNIVERSES.get(key)
    if not names:
        return []
    try:
        from ..shared import universes

        out = [s for name in names for s in getattr(universes, name)]
        # bse_all merges BSE + NSE lists — dedupe and sort like the old branch
        return sorted(set(out)) if len(names) > 1 else out
    except Exception:
        logger.info("Static fallback import failed for key=%s", key, exc_info=True)
        return []


# ── BSE Support — Full Market (~5,900 unique) ───────────────────────────────
# BSE sits behind an Akamai WAF, so we fetch via:
#   1. Official equity-master CSV (api.bseindia.com) — needs a browser TLS
#      fingerprint (curl_cffi); plain requests gets 403 / soft-200 homepage
#   2. NSE CSV as proxy for dual-listed names (degraded)
#   3. Static universes (last resort)

# Gate above the NSE-proxy degraded count (~2,600) but below real BSE stock
# lists (~4,800) so partial sources can't masquerade.
_BSE_FULL_LIST_MIN = 3500

# (sic) LitsOfScripCSVDownload is BSE's actual spelling.
_BSE_MASTER_URL = "https://api.bseindia.com/BseIndiaAPI/api/LitsOfScripCSVDownload/w"
_BSE_MASTER_HEADERS = {
    "Referer": "https://www.bseindia.com/",
    "Origin": "https://www.bseindia.com",
    "Accept": "text/csv,application/json,text/plain,*/*",
    "sec-fetch-site": "same-site",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
}

NSE_CSV_URL = "https://archives.nseindia.com/content/equities/EQUITY_L.csv"
_BSE_SCRIP_TTL_SECONDS = 24 * 3600
_bse_scrip_codes: dict[str, str] = {}
_bse_scrip_loaded = False


def _save_bse_scrip_codes(codes: dict[str, str]) -> None:
    """Persist Security Id -> BSE Security Code mapping in memory + sqlite kv."""
    global _bse_scrip_codes, _bse_scrip_loaded
    if not codes:
        return
    with _cache_lock:
        _bse_scrip_codes = dict(codes)
        _bse_scrip_loaded = True
    try:
        db.kv_put_json(
            "bse_scrip_codes",
            "map",
            codes,
            expires=time.time() + _BSE_SCRIP_TTL_SECONDS,
        )
    except Exception as e:
        logger.debug("BSE scrip code cache save failed: %s", e)


def _ensure_bse_scrip_codes_loaded() -> None:
    global _bse_scrip_codes, _bse_scrip_loaded
    with _cache_lock:
        if _bse_scrip_loaded:
            return
    try:
        loaded = db.kv_get_json("bse_scrip_codes", "map")
    except Exception as e:
        # Leave unloaded so a transient db error doesn't disable lookups for
        # the rest of the process — the next call retries.
        logger.debug("BSE scrip code cache load failed: %s", e)
        return
    if isinstance(loaded, dict):
        cleaned = {
            str(k).strip().upper(): str(v).strip()
            for k, v in loaded.items()
            if k and v
        }
        with _cache_lock:
            _bse_scrip_codes = cleaned
            _bse_scrip_loaded = True
        return
    with _cache_lock:
        _bse_scrip_loaded = True


def get_bse_scrip_codes() -> dict[str, str]:
    """Return cached Security Id -> BSE 6-digit Security Code mapping (no network)."""
    _ensure_bse_scrip_codes_loaded()
    with _cache_lock:
        return dict(_bse_scrip_codes)


def get_bse_scrip_code(ticker: str) -> str | None:
    """Look up a ticker's cached 6-digit BSE Security Code (returns None if unknown)."""
    norm = str(ticker or "").strip().upper()
    if not norm:
        return None
    _ensure_bse_scrip_codes_loaded()
    with _cache_lock:
        return _bse_scrip_codes.get(norm)


def _is_equity_row(status: str, isin: str) -> bool:
    """Active + INE-ISIN: drops delisted/suspended rows plus ETFs/fund
    segments (INF), sovereigns (IN9) and placeholders — the same stock-only
    scope NSE's EQUITY_L CSV has."""
    return status.strip().lower() == "active" and isin.strip().startswith("INE")


def _parse_bse_master_rows(text: str) -> tuple[list[str], dict[str, str]]:
    """Parse official BSE equity-master CSV into (symbols, scrip_code_map).

    Preference shares / '-' instruments (non-Equity rows) are dropped
    too; the scanner wants names Yahoo can serve as <id>.BO or <code>.BO.
    """
    import csv
    import io

    if not text.lstrip().startswith("Security Code"):
        raise ValueError(f"unexpected BSE master body: {text[:80]!r}")
    symbols: list[str] = []
    scrip_codes: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(text)):
        if row.get("Instrument", "").strip().lower() != "equity":
            continue
        if not _is_equity_row(row.get("Status", ""), row.get("ISIN No", "")):
            continue
        code = row.get("Security Code", "").strip()
        if code and not code.startswith("5"):
            continue
        sym = row.get("Security Id", "").strip().upper().strip("*")
        if sym and not sym.isdigit() and len(sym) <= 20 and " " not in sym:
            symbols.append(sym)
            if code.isdigit():
                scrip_codes[sym] = code
    if not symbols:
        raise ValueError("BSE master parsed to zero active equities")
    return sorted(set(symbols)), scrip_codes


def _parse_bse_master_csv(text: str) -> list[str]:
    """Official BSE equity-master CSV -> Active equity symbols."""
    symbols, _ = _parse_bse_master_rows(text)
    return symbols


def _fetch_bse_via_api() -> list[str]:
    """Official BSE equity master (live, ~5,000 Active equities).

    Akamai blocks plain-requests fingerprints (403 / soft-200 homepage);
    a curl_cffi Chrome impersonation plus one warm-up hit on the www
    homepage passes. Missing curl_cffi or a blocked body degrades downstream.
    """
    try:
        from curl_cffi import requests as crequests
    except ImportError:
        logger.info("curl_cffi unavailable — skipping official BSE master")
        return []
    s = crequests.Session(impersonate="chrome")
    s.get("https://www.bseindia.com/", timeout=15)
    resp = s.get(
        _BSE_MASTER_URL,
        params={"segment": "Equity", "status": "", "Group": "", "Scripcode": ""},
        headers=_BSE_MASTER_HEADERS,
        timeout=25,
    )
    resp.raise_for_status()
    symbols, scrip_codes = _parse_bse_master_rows(resp.text)
    if len(symbols) < _BSE_FULL_LIST_MIN:
        # Never let a truncated master overwrite the full scrip-code map
        # before the caller rejects the partial symbol list.
        raise ValueError(
            f"partial BSE master returned only {len(symbols)} symbols "
            f"(<{_BSE_FULL_LIST_MIN})"
        )
    _save_bse_scrip_codes(scrip_codes)
    return symbols


def _fetch_nse_via_csv() -> list[str]:
    """Fetch NSE symbols via archives.nseindia.com CSV (fallback)."""
    import csv
    import io

    import requests

    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        resp = requests.get(NSE_CSV_URL, headers=headers, timeout=12)
        resp.raise_for_status()
        text = resp.text
        reader = csv.DictReader(io.StringIO(text))
        col = (
            "SYMBOL"
            if "SYMBOL" in (reader.fieldnames or [])
            else (reader.fieldnames[0] if reader.fieldnames else "SYMBOL")
        )
        reader = csv.DictReader(io.StringIO(text))
        symbols = [
            str(r.get(col, "")).strip().upper()
            for r in reader
            if str(r.get(col, "")).strip()
        ]
        symbols = [s for s in symbols if s and len(s) <= 20 and " " not in s]
        if len(symbols) > 1000:
            return sorted(set(symbols))
    except Exception as e:
        logger.info("NSE CSV fetch failed: %s", e)
    return []


# NIFTY 500 (CNX500) constituents — matches the Pine strategy's indexSymbol universe.
NIFTY500_CSV_URL = (
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
)


def fetch_nifty500() -> list[str]:
    """NIFTY 500 constituents from NSE archives, 4h cached (disk + kv).

    Returns [] when offline with no cache — callers fall back to NIFTY_BROAD.
    """

    def _fetch() -> list[str]:
        import csv
        import io

        import requests

        resp = requests.get(
            NIFTY500_CSV_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=12
        )
        resp.raise_for_status()
        reader = csv.DictReader(io.StringIO(resp.text))
        symbols = [
            str(r.get("Symbol", "")).strip().upper()
            for r in reader
            if str(r.get("Symbol", "")).strip()
        ]
        # Real NIFTY 500 has ~500 rows — reject truncated/parked responses.
        return sorted(set(symbols)) if len(symbols) >= 300 else []

    return _fetch_with_cache("nifty500", _fetch, fallback=[])


def fetch_bse_all_live() -> list[str]:
    """Fetch all BSE Active Equity symbols (~4,000-5,500). Cached 4h."""

    def _do():
        # Try live API first (Akamai often 403s — degrade gracefully)
        try:
            syms = _fetch_bse_via_api()
            if len(syms) >= _BSE_FULL_LIST_MIN:
                logger.info("BSE API returned %d symbols", len(syms))
                return syms
        except Exception as e:
            logger.info("BSE API failed: %s", e)
        # NSE CSV as proxy — covers only dual-listed names, BSE-only lost
        syms = _fetch_nse_via_csv()
        if syms:
            logger.warning(
                "DEGRADED: BSE sources unavailable — falling back to NSE CSV proxy (%d dual-listed symbols only, BSE-only names missing)",
                len(syms),
            )
            return syms
        return []

    return _fetch_with_cache("bse_all", _do, fallback=_get_static_fallback("bse_all"))


def fetch_all_market_symbols() -> list[str]:
    """
    Fetch all unique listed symbols across NSE+BSE (~5,900).

    Combines:
      - NSE mainboard + SME + all indices (via nselib / CSV)
      - BSE all Active (via official BSE API)
    Deduplicates (dual-listed) and caches 4h. Falls back to static
    NIFTY_BROAD (~207) if live fetch fails, so scan never breaks.
    """

    def _do() -> list[str]:
        nse = set()
        bse = set()
        # NSE — try live mainboard + SME
        try:
            nse_main = fetch_nse_mainboard()
            if nse_main:
                nse.update(s.upper() for s in nse_main if s)
        except Exception as e:
            logger.info("NSE mainboard fetch in all-market failed: %s", e)
        try:
            # Also include SME and index constituents for coverage
            unique_nse = get_unique_nse_symbols()
            if unique_nse and len(unique_nse) > len(nse):
                nse.update(s.upper() for s in unique_nse if s)
        except Exception as e:
            logger.info("Unique NSE fetch in all-market failed: %s", e)
        # BSE — try live all
        try:
            bse_list = fetch_bse_all_live()
            if bse_list:
                bse.update(s.upper() for s in bse_list if s)
        except Exception as e:
            logger.info("BSE all fetch in all-market failed: %s", e)

        combined = nse | bse
        # If combined is still small (<500), add static BSE + NSE BROAD as floor
        if len(combined) < 500:
            try:
                from ..shared.universes import (
                    BSE_MIDCAP,
                    BSE_SENSEX,
                    BSE_SMALLCAP,
                    NIFTY_BROAD,
                )

                combined.update(
                    s.upper()
                    for s in (NIFTY_BROAD + BSE_SENSEX + BSE_MIDCAP + BSE_SMALLCAP)
                )
            except Exception:
                logger.info(
                    "Combined-market static fallback import failed", exc_info=True
                )
        logger.info(
            "All-market combined: NSE %d + BSE %d = %d unique (target ~5900)",
            len(nse),
            len(bse),
            len(combined),
        )
        return sorted(combined)

    # Use 4h cache; fallback to NIFTY_BROAD so scan still works offline
    return _fetch_with_cache(
        "all_market", _do, fallback=_get_static_fallback("all_market")
    )


# ── US Market — Nasdaq Trader Symbol Files ───────────────────────────────────

NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
_US_HEADERS = {"User-Agent": "scanner/1.0 (contact: scanner@example.com)"}
# A truncated/blocked response must never overwrite the full universe.
_MIN_FULL_US_SYMBOLS = 3500

# ── Symbol file parsing / filtering ─────────────────────────────────────────

# Non-common-stock securities by name.  "depositary shares" is matched
# instead of "depositary" so American Depositary Shares (ADRs) stay in.
_US_EXCLUDED_NAME_RE = re.compile(
    r"\b(?:warrants?|units?|rights?|preferred|preference|notes?|bonds?|"
    r"debentures?|subordinated|convertible|etn)\b"
    r"|depositary shares|closed[- ]end|royalty trust|capital trust|\bfund\b",
    re.IGNORECASE,
)
_US_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9]{0,5}(?:-[A-Z0-9]{1,2})?$")


def _read_symbol_rows(text: str) -> list[dict]:
    """Parse a pipe-delimited Nasdaq Trader symbol file into row dicts."""
    lines = [
        ln
        for ln in str(text or "").splitlines()
        if ln.strip() and not ln.startswith("File Creation Time")
    ]
    if len(lines) < 2:
        raise ValueError("empty symbol file")
    return list(csv.DictReader(io.StringIO("\n".join(lines)), delimiter="|"))


def _to_yahoo_symbol(raw_symbol: str) -> str:
    """Share-class dots/slashes become Yahoo dashes: BRK.B -> BRK-B."""
    return str(raw_symbol or "").strip().upper().replace(".", "-").replace("/", "-")


def _is_common_stock(symbol: str, name: str, *, is_nasdaq: bool) -> bool:
    """Whether a Nasdaq Trader row is a plain common-stock listing."""
    sym = str(symbol or "").strip().upper()
    if not sym or any(ch in sym for ch in "$+=^ "):
        return False
    out = _to_yahoo_symbol(sym)
    if not _US_SYMBOL_RE.match(out):
        return False
    if _US_EXCLUDED_NAME_RE.search(str(name or "")):
        return False
    return True


def parse_nasdaq_listed(text: str) -> list[str]:
    """Extract common-stock symbols from nasdaqlisted.txt."""
    symbols = []
    for row in _read_symbol_rows(text):
        if (
            row.get("Test Issue", "N").strip().upper() == "Y"
            or row.get("ETF", "N").strip().upper() == "Y"
            or row.get("NextShares", "N").strip().upper() == "Y"
        ):
            continue
        sym = row.get("Symbol", "")
        if _is_common_stock(sym, row.get("Security Name", ""), is_nasdaq=True):
            symbols.append(_to_yahoo_symbol(sym))
    return sorted(set(symbols))


def parse_other_listed(text: str) -> list[str]:
    """Extract common-stock symbols from otherlisted.txt (NYSE/AMEX/Arca/etc)."""
    symbols = []
    for row in _read_symbol_rows(text):
        if (
            row.get("Test Issue", "N").strip().upper() == "Y"
            or row.get("ETF", "N").strip().upper() == "Y"
        ):
            continue
        # NASDAQ Symbol flags warrants/rights/units (+, ^, =) and preferreds;
        # ACT Symbol carries the exchange's primary notation (BRK.B).
        nasdaq_sym = row.get("NASDAQ Symbol", "")
        if any(ch in nasdaq_sym for ch in "$+=^"):
            continue
        sym = row.get("ACT Symbol", "")
        if _is_common_stock(sym, row.get("Security Name", ""), is_nasdaq=False):
            symbols.append(_to_yahoo_symbol(sym))
    return sorted(set(symbols))


def _get_static_fallback(key: str = "us_all") -> list:
    """Static S&P 500 + Nasdaq 100 + Dow 30 union used when live fetch fails."""
    try:
        from ..shared import universes

        return list(universes.ALL_STATIC)
    except Exception:
        logger.info("Static fallback import failed for key=%s", key, exc_info=True)
        return []


def _fetch_us_live() -> list[str]:
    """Download + parse both Nasdaq Trader symbol files."""
    import requests

    resp = requests.get(NASDAQ_LISTED_URL, headers=_US_HEADERS, timeout=20)
    resp.raise_for_status()
    nasdaq = parse_nasdaq_listed(resp.text)

    resp = requests.get(OTHER_LISTED_URL, headers=_US_HEADERS, timeout=20)
    resp.raise_for_status()
    other = parse_other_listed(resp.text)

    symbols = sorted(set(nasdaq) | set(other))
    if len(symbols) < _MIN_FULL_US_SYMBOLS:
        raise ValueError(
            f"partial US symbol lists returned only {len(symbols)} symbols "
            f"(<{_MIN_FULL_US_SYMBOLS})"
        )
    return symbols


def fetch_us_all() -> list[str]:
    """Fetch all US common-stock symbols (Nasdaq Trader, 4h cached).

    Falls back to the static S&P 500 + Nasdaq 100 + Dow 30 union when the
    live fetch fails, so scans still work offline.
    """
    return _fetch_with_cache(
        "us_all", _fetch_us_live, fallback=_get_static_fallback("us_all")
    )



if __name__ == "__main__":
    all_data = fetch_all_nse_symbols()
    for k, v in all_data.items():
        print(f"{k}: {len(v)} symbols")
    unique = get_unique_nse_symbols()
    print(f"Unique NSE symbols: {len(unique)}")
