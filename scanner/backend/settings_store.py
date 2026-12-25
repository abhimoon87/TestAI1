"""
Settings persistence for the HMAxEMA Scanner GUI (India + US).

Settings and scan history live in the shared sqlite store (see
shared/db.py). The original settings.json / last_results.json files are
kept: settings.json is imported once as a backup snapshot, and every
save_results run still exports last_results.json for eyeballing/git.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from datetime import datetime
from typing import TypedDict

from ..shared import db
from ..shared.constants import RESULT_COLS, TREND_FILTERS

logger = logging.getLogger(__name__)


class ScannerSettings(TypedDict, total=False):
    """Canonical key list for the settings dict shared by GUI, CLI and engine.

    The runtime representation stays a plain ``dict`` (zero-cost adoption —
    every existing ``settings.get(...)`` call site keeps working), while the
    TypedDict gives static checkers and IDEs autocomplete + typo detection.
    ``DEFAULT_SETTINGS`` below is the single source of truth for values;
    ``_sanitize_settings`` is the single source of truth for validation.
    """

    # Moving Averages
    fast_ma_type: str  # HMA | EMA | SMA | KAMA | VWMA
    fast_ma_len: int
    slow_ma_type: str  # HMA | EMA | SMA | KAMA | VWMA
    slow_ma_len: int
    # Technical Analysis
    rsi_len: int
    rs_length: int
    vol_ma_len: int
    atr_len: int
    # Relative Strength
    index_symbol: str
    # Volume Profile
    vp_lookback: int  # v1 backtest POC window (daily bars)
    vp_weekly_lookback: int  # daily-screener POC window in weeks (V4 parity)
    # Sideways Filter
    adx_len: int
    adx_threshold: float
    chop_len: int
    chop_threshold: float
    slope_ma_type: str
    slope_ma_len: int
    slope_lookback: int
    flat_threshold: float
    sideways_strong_move_pct: float
    volume_participation_len: int
    # Step Channel
    crossover_lookback: int
    # Entry gate (mirrors backtest engine): require ADX >= this for entry signal
    min_adx_entry: float
    # Scanner
    min_score: float  # 0-100
    data_period: str  # 6mo | 1y | 2y
    timeframe: str  # D | W | M
    trend_filter: str  # All | Bullish Only | Bearish Only | Bullish + Candle
    # Dead-symbol cache
    negative_cache_ttl_hours: float
    # Scan hygiene: warn when a universe member's data is this old (days)
    stale_member_max_age_days: float
    # UI
    reduce_motion: bool  # suppress decorative transitions/animations
    # Provider toggles
    use_market_sentiment: bool
    use_social_sentiment: bool
    market: str
    use_indian_market: bool
    use_indian_fundamentals: bool
    use_insider_data: bool
    use_macro_data: bool
    use_market_lens: bool
    # Market Lens universe pre-filter (0/blank = off)
    ml_filter_sectors: str
    ml_filter_pe_max: float
    ml_filter_mcap_min_cr: float
    # Entry mode: "classic" (original), "high_probability" (optimized), "custom"
    entry_mode: str
    hp_counter_signal_penalty: bool
    hp_freshness_max_bars: int
    hp_volume_confirmation: bool
    # Index regime gate (entry only): require index close > its EMA
    index_regime_filter: bool
    index_regime_ema_len: int
    # Strategy: which selection logic the scan runs
    strategy: str  # daily_screener | weekly_v4_swing
    # OpenBar external chart bridge (opt-in loopback HTTP API)
    openbar_enabled: bool
    openbar_url: str


SCANNER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS_FILE = os.path.join(SCANNER_DIR, "settings.json")
API_CONFIG_FILE = os.path.join(SCANNER_DIR, "api_config.json")
RESULTS_FILE = os.path.join(SCANNER_DIR, "last_results.json")

# ── Default Settings (mirrors Pine Script indicator) ─────────────────────────
DEFAULT_SETTINGS: ScannerSettings = {
    # Moving Averages
    "fast_ma_type": "HMA",
    "fast_ma_len": 40,
    "slow_ma_type": "EMA",
    "slow_ma_len": 50,
    # Technical Analysis
    "rsi_len": 14,
    "rs_length": 14,
    "vol_ma_len": 20,
    "atr_len": 14,
    # Relative Strength
    "index_symbol": "NSEI",
    # Volume Profile
    "vp_lookback": 200,
    "vp_weekly_lookback": 12,
    # Sideways Filter
    "adx_len": 14,
    "adx_threshold": 20.0,
    "chop_len": 14,
    "chop_threshold": 61.8,
    "slope_ma_type": "EMA",
    "slope_ma_len": 50,
    "slope_lookback": 10,
    "flat_threshold": 0.5,
    "sideways_strong_move_pct": 5.0,
    "volume_participation_len": 5,
    # MA Crossover
    "crossover_lookback": 20,
    # Entry gate (mirrors backtest engine): require ADX >= this for entry signal
    "min_adx_entry": 20.0,
    # Index regime gate (V4 spec A parity): entry requires index close > EMA.
    # Fail-open when the index frame is missing/unfetchable.
    "index_regime_filter": True,
    "index_regime_ema_len": 50,
    # Scanner
    "min_score": 50.0,
    "data_period": "1y",
    "timeframe": "D",
    "trend_filter": "All",
    # Dead-symbol cache
    "negative_cache_ttl_hours": 24,
    # Scan hygiene: warn when a universe member's data is this old (days)
    "stale_member_max_age_days": 45.0,
    # UI
    "reduce_motion": False,
    # Active market: "IN" (default) or "US"
    "market": "IN",
    # Provider toggles
    "use_market_sentiment": True,
    "use_social_sentiment": False,
    "use_indian_market": True,
    "use_indian_fundamentals": True,
    "use_insider_data": True,
    "use_macro_data": False,
    "use_market_lens": True,
    "ml_filter_sectors": "",
    "ml_filter_pe_max": 0.0,
    "ml_filter_mcap_min_cr": 0.0,
    # Entry mode: "classic" (original), "high_probability" (optimized), "custom"
    "entry_mode": "classic",
    "hp_counter_signal_penalty": True,
    "hp_freshness_max_bars": 2,
    "hp_volume_confirmation": True,
    # Strategy: which selection logic the scan runs
    "strategy": "daily_screener",
    # OpenBar external chart bridge (opt-in loopback HTTP API)
    "openbar_enabled": False,
    "openbar_url": "http://127.0.0.1:19836",
}

# Human labels for the strategy enum (Settings page + sidebar dropdowns).
STRATEGY_LABELS = {
    "daily_screener": "Daily Screener",
    "weekly_v4_swing": "Weekly V4 Swing",
}
STRATEGY_KEYS = tuple(STRATEGY_LABELS)

# Numeric bounds shared by _sanitize_settings and SettingsViewMixin._SETTINGS_SPEC.
SETTING_BOUNDS: dict[str, tuple[str, int | float, int | float]] = {
    "index_regime_ema_len": ("int", 2, 500),
    "fast_ma_len": ("int", 2, 500),
    "slow_ma_len": ("int", 2, 500),
    "crossover_lookback": ("int", 1, 200),
    "rsi_len": ("int", 2, 200),
    "vol_ma_len": ("int", 2, 300),
    "volume_participation_len": ("int", 1, 50),
    "rs_length": ("int", 2, 200),
    "adx_len": ("int", 2, 200),
    "adx_threshold": ("float", 0, 100),
    "min_adx_entry": ("float", 0, 100),
    "slope_ma_len": ("int", 2, 500),
    "slope_lookback": ("int", 1, 200),
    "flat_threshold": ("float", 0, 100),
    "atr_len": ("int", 2, 200),
    "chop_len": ("int", 2, 200),
    "chop_threshold": ("float", 0, 100),
    "sideways_strong_move_pct": ("float", 0, 50),
    "vp_lookback": ("int", 2, 1000),
    "vp_weekly_lookback": ("int", 1, 104),
    "hp_freshness_max_bars": ("int", 0, 50),
    "negative_cache_ttl_hours": ("float", 0, 1440),
    "stale_member_max_age_days": ("float", 7, 730),
    "min_score": ("float", 0, 100),
    "ml_filter_pe_max": ("float", 0, 1000),
    "ml_filter_mcap_min_cr": ("float", 0, 10_000_000),
}


# ── API Key Management ───────────────────────────────────────────────────────

# Keys the scanner actually reads (via get_api_key / _get_api_key / env).
# Metadata (description, free tier, URL) lives in README — code only needs names.
API_KEY_NAMES = (
    "FINNHUB_API_KEY",
    "ALPHA_VANTAGE_API_KEY",
    "TWELVE_DATA_API_KEY",
    "EODHD_API_KEY",
    "SEC_EDGAR_EMAIL",
    "SEC_EDGAR_USER_AGENT",
    "MARKETAUX_API_KEY",
    "NEWS_API_KEY",
    "GNEWS_API_KEY",
    "TWITTER_API_KEY",
    # twitter-cli session cookies (Agent-Reach fallback)
    "TWITTER_AUTH_TOKEN",
    "TWITTER_CT0",
    "ALETHEIA_API_KEY",
    "CONGRESS_API_KEY",
    "FRED_API_KEY",
    "ECONPULSE_API_KEY",
    "ECONDB_API_KEY",
    "HALAL_API_KEY",
)


def load_api_config() -> dict:
    """Load API keys from config file and environment variables."""
    config = {}

    # Load from config file
    if os.path.exists(API_CONFIG_FILE):
        try:
            with open(API_CONFIG_FILE) as f:
                config = json.load(f)
        except Exception as e:
            logger.info("Failed to load API config: %s", e)

    # Environment variables override config file
    for key in API_KEY_NAMES:
        env_val = os.environ.get(key)
        if env_val:
            config[key] = env_val

    return config


def get_api_key(key_name: str, config: dict | None = None) -> str | None:
    """
    Get an API key by name. Checks config dict, then environment variable.

    Args:
        key_name: API key name (e.g., "FINNHUB_API_KEY")
        config: Optional pre-loaded config dict

    Returns:
        API key string or None
    """
    if config and key_name in config:
        return config[key_name]
    return os.environ.get(key_name)


def _sanitize_settings(saved: dict) -> dict:
    """Validate and coerce loaded settings against DEFAULT_SETTINGS.

    Unknown keys are dropped (except ``ui_*`` table-view prefs, which are
    validated separately); known keys are coerced to the default's type and
    checked against small enum sets. Out-of-range numerics fall back to the
    default so a corrupt file can never brick Save or the engine.
    """
    cleaned: dict = {}
    for key, val in saved.items():
        if key not in DEFAULT_SETTINGS:
            if (
                (
                    key == "ui_sort_col"
                    and isinstance(val, int)
                    and 0 <= val < len(RESULT_COLS)
                )
                or (key == "ui_sort_reverse" and isinstance(val, bool))
                or (key == "ui_page_size" and isinstance(val, int) and 0 < val <= 500)
                or (key == "ui_density" and val in ("comfort", "compact"))
                or (key == "ui_hidden_cols" and isinstance(val, str))
                or (
                    key == "ui_rating_filter"
                    and val
                    in (
                        "ALL",
                        "EXCELLENT",
                        "GOOD",
                        "MODERATE",
                        "POOR",
                    )
                )
                or (key == "universe" and isinstance(val, str) and val)
            ):
                cleaned[key] = val
            else:
                logger.debug("Dropping unknown setting %r", key)
            continue
        default = DEFAULT_SETTINGS[key]
        try:
            if isinstance(default, bool):
                if isinstance(val, bool):
                    cleaned[key] = val
                elif isinstance(val, str) and val.lower() in ("true", "false"):
                    cleaned[key] = val.lower() == "true"
                else:
                    raise ValueError(key)
            elif key in SETTING_BOUNDS:
                if isinstance(val, bool):
                    raise ValueError(key)
                kind, lo, hi = SETTING_BOUNDS[key]
                fval = float(val)
                if not math.isfinite(fval):
                    raise ValueError(key)
                num = int(fval) if kind == "int" else fval
                if not lo <= num <= hi:
                    raise ValueError(key)
                cleaned[key] = num
            elif isinstance(default, int) and not isinstance(default, bool):
                if isinstance(val, bool):
                    raise ValueError(key)
                fval = float(val)
                if not math.isfinite(fval):
                    raise ValueError(key)
                cleaned[key] = int(fval)
            elif isinstance(default, float):
                if isinstance(val, bool):
                    raise ValueError(key)
                fval = float(val)
                if not math.isfinite(fval):
                    raise ValueError(key)
                cleaned[key] = fval
            elif isinstance(default, str):
                sval = str(val)
                if key == "openbar_url":
                    from ..api.openbar_client import is_loopback_url

                    cleaned_url = sval.strip().rstrip("/")
                    if not is_loopback_url(cleaned_url):
                        raise ValueError(key)
                    cleaned[key] = cleaned_url
                    continue
                enums = {
                    "market": ("IN", "US"),
                    "entry_mode": ("classic", "high_probability", "custom"),
                    "strategy": STRATEGY_KEYS,
                    "fast_ma_type": ("HMA", "EMA", "SMA", "KAMA", "VWMA"),
                    "slow_ma_type": ("HMA", "EMA", "SMA", "KAMA", "VWMA"),
                    "slope_ma_type": ("HMA", "EMA", "SMA", "KAMA", "VWMA"),
                    "data_period": ("6mo", "1y", "2y"),
                    "timeframe": ("D", "W", "M"),
                    "trend_filter": TREND_FILTERS,
                }
                if key in enums and sval not in enums[key]:
                    raise ValueError(key)
                cleaned[key] = sval
            else:
                cleaned[key] = val
        except (ValueError, TypeError):
            logger.debug("Dropping invalid setting %r=%r", key, val)
    return cleaned


def load_settings() -> ScannerSettings:
    """Load settings from the db, importing settings.json once if db is empty."""
    settings: ScannerSettings = DEFAULT_SETTINGS.copy()
    saved = None
    try:
        row = (
            db.get_conn().execute("SELECT value FROM settings WHERE id = 1").fetchone()
        )
        if row:
            saved = json.loads(row["value"])
    except Exception as e:
        logger.warning("Failed to load settings: %s", e)
    if saved is None and os.path.exists(SETTINGS_FILE):
        # one-time legacy import; the file stays untouched as a backup snapshot
        try:
            with open(SETTINGS_FILE) as f:
                data = json.load(f)
        except Exception as e:
            logger.warning("Failed to load settings: %s", e)
            data = None
        if isinstance(data, dict):
            saved = data
            try:
                _write_settings(data)
            except Exception:
                # keep the loaded settings; the next load retries the import
                logger.debug("Settings legacy import write failed", exc_info=True)
    if isinstance(saved, dict):
        settings.update(_sanitize_settings(saved))
    elif saved is not None:
        logger.warning("Settings are not a JSON object; using defaults")
    _sync_market_defaults(settings)
    from ..shared.market import set_market

    set_market(settings.get("market", "IN"))
    return settings


def _sync_market_defaults(settings: dict) -> None:
    """Keep market-dependent index/universe consistent with the active market."""
    from ..shared.market import profile
    from ..shared.universes import UNIVERSES

    p = profile(settings.get("market", "IN"))
    if settings.get("index_symbol") in ("NSEI", "^NSEI", "GSPC", "^GSPC"):
        if settings["index_symbol"] not in (
            p.default_index_symbol,
            f"^{p.default_index_symbol}",
        ):
            settings["index_symbol"] = p.default_index_symbol
    uni = settings.get("universe")
    if not uni or uni not in UNIVERSES:
        settings["universe"] = p.default_universe


def apply_market_switch(settings: dict, market: str) -> dict:
    """Switch the active market, resetting its index/universe defaults."""
    from ..shared.market import normalize_market, profile, set_market

    code = normalize_market(market)
    p = profile(code)
    settings["market"] = code
    settings["index_symbol"] = p.default_index_symbol
    settings["universe"] = p.default_universe
    set_market(code)
    return settings


def _write_settings(settings) -> None:
    """Upsert the single settings row."""
    db.get_conn().execute(
        "INSERT INTO settings (id, value) VALUES (1, ?)"
        " ON CONFLICT (id) DO UPDATE SET value = excluded.value",
        (json.dumps(settings),),
    )


def save_settings(settings: ScannerSettings):
    """Save settings to the db (single row)."""
    from ..shared.market import set_market

    set_market(settings.get("market", "IN"))
    try:
        _write_settings(settings)
    except Exception as e:
        logger.warning("Failed to save settings: %s", e)
        raise


def _json_default(o):
    """Coerce numpy/pandas scalars to plain Python for json.dump."""
    if hasattr(o, "item"):
        return o.item()
    return str(o)


# ponytail: 100-scan history cap — older scans are pruned on save; raise if
# you ever need deeper history (the rows are tiny, so this is just tidiness).
SCAN_HISTORY_LIMIT = 100


def save_results(rows: list[dict]):
    """Append this scan to history and export last_results.json (compat)."""
    try:
        from ..shared.market import get_market

        created = datetime.now().isoformat(timespec="seconds")
        market = get_market()
        conn = db.get_conn()
        with db.transaction(conn):
            cur = conn.execute(
                "INSERT INTO scans (created_at, market) VALUES (?, ?)",
                (created, market),
            )
            scan_id = cur.lastrowid
            conn.executemany(
                "INSERT INTO scan_rows (scan_id, rank, row) VALUES (?, ?, ?)",
                [
                    (scan_id, rank, json.dumps(r, default=_json_default))
                    for rank, r in enumerate(rows, start=1)
                ],
            )
            conn.execute(
                "DELETE FROM scans WHERE id NOT IN"
                " (SELECT id FROM scans ORDER BY id DESC LIMIT ?)",
                (SCAN_HISTORY_LIMIT,),
            )
        # compat export: humans + git still read the flat JSON file
        dir_name = os.path.dirname(RESULTS_FILE) or "."
        fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(rows, f, default=_json_default)
            os.replace(tmp_path, RESULTS_FILE)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                logger.debug("Failed to clean up temp results file", exc_info=True)
            raise
        # piggyback the expired-kv sweep on scan completion
        try:
            db.kv_prune()
        except Exception:
            logger.debug("kv prune failed", exc_info=True)
    except Exception as e:
        logger.warning("Failed to save results: %s", e)
        raise


def list_scans(
    limit: int = SCAN_HISTORY_LIMIT, market: str | None = None
) -> list[dict]:
    """Newest-first scan history entries for the active market.

    Scans without rows are skipped: "Clear results" and scans that matched
    nothing store one, and they would only be dead ends in the picker.
    """
    from ..shared.market import get_market, normalize_market

    m = normalize_market(market if market is not None else get_market())
    try:
        conn = db.get_conn()
        rows = conn.execute(
            "SELECT s.id, s.created_at, s.market, COUNT(sr.rank) AS rows"
            " FROM scans s LEFT JOIN scan_rows sr ON sr.scan_id = s.id"
            " WHERE COALESCE(s.market, 'IN') = ?"
            " GROUP BY s.id HAVING COUNT(sr.rank) > 0"
            " ORDER BY s.id DESC LIMIT ?",
            (m, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.warning("Failed to list scans: %s", e)
        return []


def load_results(scan_id: int | None = None, market: str | None = None) -> list[dict]:
    """Result rows of ``scan_id``; without one, the latest scan for the market.

    An explicit id returns [] when unknown or empty — the legacy
    last_results.json import only fills a totally empty IN history.
    """
    from ..shared.market import get_market, normalize_market

    m = normalize_market(market if market is not None else get_market())
    try:
        conn = db.get_conn()
        if scan_id is None:
            last = conn.execute(
                "SELECT id FROM scans WHERE COALESCE(market, 'IN') = ?"
                " ORDER BY id DESC LIMIT 1",
                (m,),
            ).fetchone()
            if last:
                scan_id = last["id"]
        if scan_id is not None:
            rows = conn.execute(
                "SELECT row FROM scan_rows WHERE scan_id = ? ORDER BY rank",
                (scan_id,),
            ).fetchall()
            return [
                r for r in (json.loads(x["row"]) for x in rows) if isinstance(r, dict)
            ]
    except Exception as e:
        logger.warning("Failed to load results: %s", e)
        return []
    if m == "IN" and os.path.exists(RESULTS_FILE):
        try:
            with open(RESULTS_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, list) and saved:
                valid = [r for r in saved if isinstance(r, dict)]
                save_results(valid)
                return valid
        except Exception as e:
            logger.warning("Failed to load results: %s", e)
    return []
