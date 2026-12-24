"""
Data fetcher for Indian stocks using multi-source provider with fallback.

Provider chain:
  1. jugaad-data — NSE official API
  2. yfinance — Yahoo Finance
  3. nselib — NSE library

All data is cached to disk to avoid repeated API calls.
"""

import copy
import json
import logging
import os
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures.thread import _threads_queues, _worker

import pandas as pd

from ..shared import db
from ..shared._index_utils import _normalize_daily_index
from ..shared.market import is_us, profile
from ..shared.trace import trace

logger = logging.getLogger(__name__)


class _DaemonThreadPoolExecutor(ThreadPoolExecutor):
    """ThreadPoolExecutor that creates daemon threads.

    On cancel/timeout, running futures continue in background threads but
    because they are daemon threads, they won't prevent process exit.
    """

    def _adjust_thread_count(self):
        # Mirror of the base class, but sets daemon=True *before* start().
        # Branches on CPython 3.14's ThreadPoolExecutor refactor: the worker
        # signature went (..., initializer, initargs) -> (..., ctx, work_queue).
        if self._idle_semaphore.acquire(timeout=0):
            return

        def weakref_cb(_, q=self._work_queue):
            q.put(None)

        num_threads = len(self._threads)
        if num_threads < self._max_workers:
            thread_name = f"{self._thread_name_prefix or self}_{num_threads}"
            worker_ref = weakref.ref(self, weakref_cb)
            if hasattr(self, "_create_worker_context"):  # Python >= 3.14
                worker_args = (
                    worker_ref,
                    self._create_worker_context(),
                    self._work_queue,
                )
            else:  # Python <= 3.13
                worker_args = (
                    worker_ref,
                    self._work_queue,
                    self._initializer,
                    self._initargs,
                )
            t = threading.Thread(
                name=thread_name,
                target=_worker,
                args=worker_args,
                daemon=True,
            )
            t.start()
            self._threads.add(t)
            _threads_queues[t] = self._work_queue


from .data_providers import (
    DataProvider,
    _get_cached,
    _set_cached,
)


def resample_ohlcv(df: pd.DataFrame, timeframe: str) -> pd.DataFrame | None:
    """
    Resample daily OHLCV data to weekly or monthly bars.

    Args:
        df: Daily OHLCV DataFrame with columns [open, high, low, close, volume]
        timeframe: 'D' (daily, no change), 'W' (weekly), 'M' (monthly)

    Returns:
        Resampled DataFrame with same columns
    """
    if timeframe == "D" or df is None or df.empty:
        return df

    # Ensure index is DatetimeIndex
    if not isinstance(df.index, pd.DatetimeIndex):
        df = df.copy()
        try:
            df.index = pd.to_datetime(df.index)
        except (ValueError, TypeError):
            # If index can't be converted, try to find a date column
            for col in ["date", "Date", "DATE"]:
                if col in df.columns:
                    df.index = pd.to_datetime(df[col])
                    df = df.drop(columns=[col])
                    break
            else:
                return df  # Can't resample without datetime index

    # Normalize stamps onto tz-naive IST trade dates before bucketing, so a
    # UTC-close frame does not land in the wrong weekly/monthly bucket.
    df = _normalize_daily_index(df)
    if len(df) < 2:
        return df

    if timeframe == "W":
        rule = "W"
    elif timeframe == "M":
        rule = "ME"  # Month End
    else:
        return df

    # Build aggregation rules based on available columns
    agg_rules = {}
    for col in ["open", "high", "low", "close"]:
        if col in df.columns:
            agg_rules[col] = {
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
            }[col]
    if "volume" in df.columns:
        agg_rules["volume"] = "sum"

    resampled = df.resample(rule).agg(agg_rules)
    subset = ["close"] if "close" in resampled.columns else None
    return resampled.dropna(subset=subset)


# ── Global provider instance ───────────────────────────────────────────────
_provider = None
_provider_lock = threading.Lock()


def _get_provider() -> DataProvider:
    """Get or create the global data provider (thread-safe)."""
    global _provider
    if _provider is None:
        with _provider_lock:
            if _provider is None:
                _provider = DataProvider()
    return _provider


def _extend_period_for_timeframe(period: str, timeframe: str) -> str:
    """Extend data period for higher timeframes.

    yfinance only provides daily data. When resampling to weekly/monthly,
    we need more daily bars so the result has enough bars for analysis.
    Monthly needs 60+ bars, so 1y daily (~252 bars) -> 5y daily (~1260 bars) -> 60 months.
    """
    if timeframe == "D":
        return period
    if timeframe == "W":
        return {"6mo": "1y", "1y": "2y", "2y": "5y", "5y": "5y"}.get(period, "2y")
    if timeframe == "M":
        return {"6mo": "2y", "1y": "5y", "2y": "5y", "5y": "5y"}.get(period, "5y")
    return period


def fetch_stock_data(
    ticker: str, period: str = "1y", timeframe: str = "D", retries: int = 1
) -> pd.DataFrame | None:
    """
    Fetch OHLCV data for an Indian NSE stock.

    Uses multi-source provider with automatic fallback:
      yfinance -> jugaad-data -> nselib -> marketlens

    Args:
        ticker: NSE symbol (e.g., "RELIANCE", "TCS")
        period: Data period ("6mo", "1y", "2y", "5y")
        timeframe: Bar interval - 'D' (daily), 'W' (weekly), 'M' (monthly)
        retries: Number of retry attempts

    Returns:
        DataFrame with columns [open, high, low, close, volume] or None
    """
    ticker = str(ticker or "").strip().upper()
    if not ticker:
        return None
    if period not in ("6mo", "1y", "2y", "3y", "5y"):
        logger.debug("Unknown period %r for %s", period, ticker)
        return None
    if timeframe not in ("D", "W", "M"):
        logger.debug("Unknown timeframe %r for %s", timeframe, ticker)
        return None
    try:
        retries = max(1, int(retries))
    except (TypeError, ValueError):
        retries = 2
    provider = _get_provider()
    download_period = _extend_period_for_timeframe(period, timeframe)

    for attempt in range(retries):
        try:
            df = provider.fetch_stock(ticker, download_period)
            if df is not None and not df.empty and len(df) >= 50:
                # Resample to requested timeframe
                df = resample_ohlcv(df, timeframe)
                if df is None or df.empty:
                    continue
                # Attach fundamentals
                fund = provider.fetch_fundamentals(ticker)
                if fund is not None:
                    df.attrs["_fundamentals"] = fund
                return df
        except Exception as e:
            if attempt < retries - 1:
                logger.info(
                    "Fetch %s attempt %d/%d failed: %s", ticker, attempt + 1, retries, e
                )
                time.sleep(min(2**attempt, 4))
            else:
                logger.warning(
                    "Failed to fetch %s after %d attempts: %s", ticker, retries, e
                )

    return None


def fetch_index_data(
    ticker: str | None = None, period: str = "1y"
) -> pd.DataFrame | None:
    """
    Fetch the market benchmark index data for relative strength comparison.

    Uses multi-source provider with automatic fallback.

    Args:
        ticker: Index ticker (default: market hero index, e.g. ^NSEI / ^GSPC)
        period: Data period

    Returns:
        DataFrame with OHLCV data or None
    """
    if ticker is None:
        ticker = profile().hero_symbol
    provider = _get_provider()
    return provider.fetch_index(ticker, period)


def fetch_fundamentals(
    ticker: str, provider_timeout: float | None = 10.0
) -> dict | None:
    """
    Fetch fundamental data for a stock.

    Uses multi-source provider:
      yfinance -> nselib

    provider_timeout caps each provider in the merge chain so one hung
    source can't eat the whole call (callers on the small path have no
    outer timeout).

    Returns dict with pe_ratio, eps_growth, rev_growth, roe.
    """
    provider = _get_provider()
    return provider.fetch_fundamentals(ticker, provider_timeout=provider_timeout)


CHUNK = 200  # ~200 * 8 chars avg + commas ≈ 1.6k URL < 8k limit; safe for Yahoo
MAX_PARALLEL_CHUNKS = 8  # parallel chunk downloads — 8×200 = 1600 tickers in flight
SLEEP_BETWEEN_BATCH = 0.3  # throttle between parallel batches to avoid 429
FALLBACK_WORKERS = (
    8  # per-ticker fallback threads — doubled from 4 to cut the ~105s cold
    # fallback pass; drop back to 4 if NSE rate-limits the chain
)
FALLBACK_PROVIDER_TIMEOUT = (
    10.0  # per-provider cap (s) in the fallback pass — dead symbols fail fast
)
FALLBACK_OVERALL_TIMEOUT = 180  # hard ceiling (s) for the entire fallback batch — prevents indefinite scan hangs
FALLBACK_FILTER_MIN_MISSING = (
    25  # only consult the NSE list above this many misses (filter pays off at scale)
)

# ── Negative cache: symbols with no data on any provider ────────────────────
# A symbol that fails the whole NSE fallback chain once is very likely dead
# (delisted / suspended / permanently renamed) — re-attempting it on every
# scan costs up to the full provider timeout per attempt. Remember failures
# in the kv store (.cache/dead_symbols.json is imported once) and skip
# re-attempts for a day.
NEGATIVE_CACHE_TTL_HOURS = 24
_NEGATIVE_CACHE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".cache", "dead_symbols.json"
)
# ponytail: marks live in the db for 7 days regardless of the read-side TTL
# override; kv_prune() sweeps them. Read-side filter below stays authoritative.
_NEGATIVE_DB_RETENTION_SECONDS = 7 * 86400
_negative_cache: dict[str, float] | None = None  # ticker -> epoch (lazy-loaded)
_negative_lock = threading.Lock()


def _import_negative_legacy() -> None:
    """Fold the pre-sqlite dead_symbols.json into the kv store (once)."""
    raw = db.kv_import_src("negative", _NEGATIVE_CACHE_PATH)
    if not raw:
        return
    for k, ts in raw.items():
        if isinstance(ts, (int, float)):
            db.kv_put(
                "negative",
                k,
                str(ts),
                expires=ts + _NEGATIVE_DB_RETENTION_SECONDS,
            )


def _negative_cache_load() -> dict[str, float]:
    """Load unexpired marks from the kv store once per process."""
    global _negative_cache
    with _negative_lock:
        if _negative_cache is None:
            cache: dict[str, float] = {}
            try:
                _import_negative_legacy()
                now = time.time()
                for k, raw in db.kv_items("negative").items():
                    try:
                        ts = float(raw)
                    except ValueError:
                        continue
                    # Direct read: negative_cache_ttl_hours() takes the same
                    # (non-reentrant) lock and would deadlock here.
                    if now - ts < _negative_cache_ttl_hours * 3600:
                        cache[k] = ts
            except Exception as e:
                logger.debug("Negative cache load failed: %s", e)
            _negative_cache = cache
        return _negative_cache


def _negative_cache_contains(ticker: str) -> bool:
    """True when the ticker was marked dead within the TTL window."""
    cache = _negative_cache_load()
    with _negative_lock:
        ts = cache.get(ticker)
        if ts is None:
            return False
        # Direct read: negative_cache_ttl_hours() re-locks -> deadlock.
        if time.time() - ts < _negative_cache_ttl_hours * 3600:
            return True
        cache.pop(ticker, None)
        return False


def _negative_cache_update(
    marks: list | None = None, clears: list | None = None
) -> None:
    """Mark symbols as dead (no data on any provider) and/or clear others."""
    if not marks and not clears:
        return
    cache = _negative_cache_load()
    now = time.time()
    with _negative_lock:
        for t in marks or []:
            cache[t] = now
        for t in clears or []:
            cache.pop(t, None)
        try:
            # kv upserts/deletes are idempotent — no change detection needed
            for t in marks or []:
                db.kv_put(
                    "negative",
                    t,
                    str(now),
                    expires=now + _NEGATIVE_DB_RETENTION_SECONDS,
                )
            for t in clears or []:
                db.kv_delete("negative", t)
        except Exception:
            logger.debug("Negative-cache kv write failed", exc_info=True)


# ── Runtime TTL override + per-scan skip counter ────────────────────────────
# The TTL is configurable from the GUI settings; the skip counter lets the
# engine report how many dead symbols were skipped in the scan summary.
_negative_cache_ttl_hours: float = NEGATIVE_CACHE_TTL_HOURS
_neg_cache_skips = 0
_neg_cache_skips_lock = threading.Lock()


def set_negative_cache_ttl_hours(hours: float | None) -> None:
    """Override the expiry window (hours); <= 0 disables, None restores default."""
    global _negative_cache_ttl_hours
    with _negative_lock:
        if hours is None:
            _negative_cache_ttl_hours = NEGATIVE_CACHE_TTL_HOURS
        else:
            val = float(hours)
            _negative_cache_ttl_hours = 0.0 if val <= 0 else max(0.5, val)


def negative_cache_ttl_hours() -> float:
    """Current expiry window in hours (default or runtime override)."""
    with _negative_lock:
        return _negative_cache_ttl_hours


def reset_negative_cache_skip_count() -> None:
    """Zero the per-scan skip counter (call before a scan's fetch pass)."""
    global _neg_cache_skips
    with _neg_cache_skips_lock:
        _neg_cache_skips = 0


def negative_cache_skip_count() -> int:
    """How many symbols the current scan skipped via the negative cache."""
    with _neg_cache_skips_lock:
        return _neg_cache_skips


def _record_negative_cache_skips(n: int) -> None:
    """Accumulate skipped symbols for the scan summary."""
    global _neg_cache_skips
    if n <= 0:
        return
    with _neg_cache_skips_lock:
        _neg_cache_skips += n


# ── Enrichment cache: phase-2 provider results ──────────────────────────────
# The top-200 phase-2 pass runs 5 parallel provider fetches (sentiment,
# social, delivery/FII-DII, screener, insider) plus fundamentals per ticker
# — the dominant cost on full-market scans (~6 min of the ~9 min total).
# Those values barely change intraday, so remember them on disk
# (.cache/enrichment_cache.json) and replay them on repeat scans within the
# TTL window (default 24h) instead of re-hitting the providers.
ENRICHMENT_CACHE_TTL_HOURS = 24
_ENRICHMENT_TTL_OVERRIDE: float | None = None
_ENRICHMENT_CACHE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".cache", "enrichment_cache.json"
)
# ponytail: entries live in the db for 7 days regardless of the read-side TTL
# override; kv_prune() sweeps them. The ts filter below stays authoritative.
_ENRICHMENT_DB_RETENTION_SECONDS = 7 * 86400
_enrichment_cache: dict | None = None  # ticker -> {ts, providers, fundamentals}
_enrichment_lock = threading.Lock()
_enrichment_hits = 0
_enrichment_misses = 0
_enrichment_counts_lock = threading.Lock()


def set_enrichment_cache_ttl_hours(hours: float | None) -> None:
    """Override the enrichment expiry window (hours); None restores default."""
    global _ENRICHMENT_TTL_OVERRIDE
    with _enrichment_lock:
        _ENRICHMENT_TTL_OVERRIDE = max(0.5, float(hours)) if hours else None


def enrichment_cache_ttl_hours() -> float:
    """Current enrichment expiry window in hours."""
    with _enrichment_lock:
        return _ENRICHMENT_TTL_OVERRIDE or ENRICHMENT_CACHE_TTL_HOURS


def _import_enrichment_legacy() -> None:
    """Fold the pre-sqlite enrichment_cache.json into the kv store (once)."""
    raw = db.kv_import_src("enrichment", _ENRICHMENT_CACHE_PATH)
    if not raw:
        return
    for k, entry in raw.items():
        if isinstance(entry, dict) and isinstance(entry.get("ts"), (int, float)):
            db.kv_put_json(
                "enrichment",
                k,
                entry,
                expires=entry["ts"] + _ENRICHMENT_DB_RETENTION_SECONDS,
            )


def _enrichment_cache_load() -> dict:
    """Load unexpired entries from the kv store once per process."""
    global _enrichment_cache
    ttl_h = enrichment_cache_ttl_hours()
    with _enrichment_lock:
        if _enrichment_cache is None:
            cache: dict = {}
            try:
                _import_enrichment_legacy()
                now = time.time()
                for k, raw in db.kv_items("enrichment").items():
                    try:
                        entry = json.loads(raw)
                    except ValueError:
                        continue
                    if (
                        isinstance(entry, dict)
                        and isinstance(entry.get("ts"), (int, float))
                        and now - entry["ts"] < ttl_h * 3600
                    ):
                        cache[k] = entry
            except Exception:
                logger.info(
                    "Enrichment cache load failed (kv unavailable)", exc_info=True
                )
            _enrichment_cache = cache
        return _enrichment_cache


def _enrichment_cache_get(ticker: str) -> dict | None:
    """Fresh cached entry for a ticker (providers + fundamentals), else None.

    Returns a deep copy so callers cannot corrupt the shared cache.
    """
    ttl_h = enrichment_cache_ttl_hours()
    cache = _enrichment_cache_load()
    with _enrichment_lock:
        entry = cache.get(ticker)
        if entry is None:
            return None
        if time.time() - entry.get("ts", 0) < ttl_h * 3600:
            return copy.deepcopy(entry)
        cache.pop(ticker, None)  # expired — evict
        return None


def _enrichment_cache_put(
    ticker: str, providers: dict, fundamentals: dict | None
) -> None:
    """Store provider keys + fundamentals for a ticker.

    Entries without any provider data are not cached — a transient provider
    outage must not freeze scores into the cache.
    """
    if not providers:
        return
    entry = {
        "ts": time.time(),
        "providers": providers,
        "fundamentals": fundamentals,
    }
    cache = _enrichment_cache_load()
    with _enrichment_lock:
        cache[ticker] = entry
        try:
            db.kv_put_json(
                "enrichment",
                ticker,
                entry,
                expires=entry["ts"] + _ENRICHMENT_DB_RETENTION_SECONDS,
            )
        except Exception:
            logger.debug("Enrichment-cache kv write failed", exc_info=True)


def enrichment_cache_clear() -> None:
    """Wipe the enrichment cache (memory + db)."""
    global _enrichment_cache
    with _enrichment_lock:
        _enrichment_cache = {}
        try:
            db.kv_clear("enrichment")
        except Exception:
            logger.debug("Enrichment-cache kv clear failed", exc_info=True)


def enrichment_cache_size() -> int:
    """Number of tickers currently held in the enrichment cache."""
    # Load first: _enrichment_cache_load() takes the same (non-reentrant)
    # lock, so calling it while holding it would deadlock.
    cache = _enrichment_cache_load()
    with _enrichment_lock:
        return len(cache)


def reset_enrichment_cache_counts() -> None:
    """Zero the per-scan hit/miss counters (call before an enrichment pass)."""
    global _enrichment_hits, _enrichment_misses
    with _enrichment_counts_lock:
        _enrichment_hits = 0
        _enrichment_misses = 0


def enrichment_cache_hits() -> int:
    """Rows this scan served from the enrichment cache."""
    with _enrichment_counts_lock:
        return _enrichment_hits


def enrichment_cache_misses() -> int:
    """Rows this scan fetched from the providers (and cached)."""
    with _enrichment_counts_lock:
        return _enrichment_misses


def _record_enrichment_cache_hit() -> None:
    """Increment the per-scan cache-hit counter (worker threads)."""
    global _enrichment_hits
    with _enrichment_counts_lock:
        _enrichment_hits += 1


def _record_enrichment_cache_miss() -> None:
    """Increment the per-scan cache-miss counter (worker threads)."""
    global _enrichment_misses
    with _enrichment_counts_lock:
        _enrichment_misses += 1


def _nse_membership_set() -> set | None:
    """Current NSE mainboard symbols (upper-cased), or None when unknown.

    Uses symbol_fetcher's 4h-cached nselib list — the same NSE list that
    builds the FULL MARKET universe. Returns None when the list cannot be
    resolved confidently; callers then attempt every missed ticker (the
    unfiltered behavior) instead of dropping symbols wrongly.
    """
    try:
        from .symbol_fetcher import fetch_nse_mainboard

        symbols = fetch_nse_mainboard()
        if symbols and len(symbols) > 500:
            return {str(s).strip().upper() for s in symbols}
    except Exception as e:
        logger.info("NSE mainboard list unavailable: %s", e)
    return None


def _has_bse_keyed_fallback() -> bool:
    """Whether an optional free-tier API key supporting BSE/NSE OHLCV is configured."""
    from .data_providers import _get_api_key

    return any(
        bool(_get_api_key(k))
        for k in ("TWELVE_DATA_API_KEY", "EODHD_API_KEY", "ALPHA_VANTAGE_API_KEY")
    )


_KEYED_PROVIDER_NAMES = ("twelvedata", "eodhd", "alphavantage")


def _keyed_provider_limited() -> bool:
    """True when any optional OHLCV provider is currently rate-limited."""
    from .data_providers import _provider_rate_limited

    return any(_provider_rate_limited(name) for name in _KEYED_PROVIDER_NAMES)


def _keyed_provider_configured() -> bool:
    """True when an optional free-tier OHLCV API key is configured."""
    from .data_providers import _get_api_key

    keys = ["TWELVE_DATA_API_KEY", "ALPHA_VANTAGE_API_KEY"]
    if not is_us():
        keys.append("EODHD_API_KEY")
    return any(bool(_get_api_key(k)) for k in keys)


def _fetch_fallback_batch(
    tickers: list,
    period: str = "1y",
    timeframe: str = "D",
    cancel_event: threading.Event | None = None,
    on_progress=None,
    skip: tuple[str, ...] = ("yfinance",),
    mark_dead: bool = True,
) -> dict:
    """
    Fetch OHLCV for tickers the yfinance batch pass missed, using the
    DataProvider fallback chain restricted to NSE-native sources plus the
    Market Lens safety net: jugaad-data -> nselib -> marketlens. yfinance
    is deliberately skipped — it just failed at batch level (rate limit /
    outage), so retrying it per ticker would only slow recovery down.

    Results are normalized and validated exactly like the batch path
    (>= 50 bars after optional resample), so callers can treat recovered
    frames identically to regular chunk results.

    Args:
        tickers: Tickers to recover.
        period: Data period (e.g. "1y").
        timeframe: Bar interval 'D' (daily), 'W' (weekly), 'M' (monthly).
        cancel_event: When set, stops the pass early and returns partial results.
        on_progress: Optional callback on_progress(done, total).
        mark_dead: Write unresolved tickers to the negative cache. Off for the
            keyed-provider path, where a quota error looks the same as no data.

    Returns:
        Dict mapping recovered ticker -> normalized OHLCV DataFrame.
    """
    if not tickers:
        return {}

    from concurrent.futures import FIRST_COMPLETED, wait

    provider = _get_provider()
    download_period = _extend_period_for_timeframe(period, timeframe)
    total = len(tickers)
    workers = min(FALLBACK_WORKERS, total)
    recovered: dict = {}
    no_data: list = []  # tickers with NO data on any fallback provider -> dead
    done = 0
    deadline = time.monotonic() + FALLBACK_OVERALL_TIMEOUT
    t0 = time.monotonic()

    def _fetch_one(t: str):
        failed: list[str] = []
        try:
            df = provider.fetch_stock(
                t,
                download_period,
                skip=skip,
                provider_timeout=FALLBACK_PROVIDER_TIMEOUT,
                failed_providers=failed,
            )
            if df is None or df.empty:
                # A configured keyed provider that errored, timed out or was
                # rate-limited is not proof the symbol is dead; for US, with
                # no keyed provider configured even a yfinance miss is not
                # proof the symbol is dead.
                if (
                    (is_us() and not _keyed_provider_configured())
                    or any(n in _KEYED_PROVIDER_NAMES for n in failed)
                    or _keyed_provider_limited()
                ):
                    return "error", t, None
                return "dead", t, None
            df = resample_ohlcv(df, timeframe)
            if timeframe == "D":
                df = _normalize_daily_index(df)
            if df is not None and not df.empty and len(df) >= 50:
                return "ok", t, df
            # Data exists but too few bars — a miss, but NOT a dead symbol
            # (e.g. recent IPO), so don't negative-cache it.
            return "short", t, None
        except Exception as e:
            # A provider error is NOT proof the symbol is dead — don't
            # negative-cache it (it gets retried on the next scan).
            logger.info("Fallback fetch failed for %s: %s", t, e)
            return "error", t, None

    executor = _DaemonThreadPoolExecutor(max_workers=workers)
    future_to_ticker = {executor.submit(_fetch_one, t): t for t in tickers}
    cancelled_fb = False
    pending = set(future_to_ticker)
    while pending:
        if cancel_event is not None and cancel_event.is_set():
            executor.shutdown(wait=False, cancel_futures=True)
            cancelled_fb = True
            logger.info(
                "Fallback fetch cancelled — %d/%d recovered",
                len(recovered),
                total,
            )
            break
        if time.monotonic() >= deadline:
            executor.shutdown(wait=False, cancel_futures=True)
            logger.warning(
                "Fallback fetch timed out after %ds — %d/%d recovered, "
                "%d still pending",
                FALLBACK_OVERALL_TIMEOUT,
                len(recovered),
                total,
                len(pending),
            )
            break
        # Poll every 0.5s instead of blocking on as_completed — lets Stop
        # return promptly even while slow provider calls are still running.
        completed, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
        if not completed:
            continue
        for future in completed:
            done += 1
            status, t, df = future.result()
            if status == "ok":
                recovered[t] = df
            elif status == "dead":
                no_data.append(t)
            if on_progress is not None:
                try:
                    on_progress(done, total)
                except Exception:
                    logger.info("Fallback progress callback failed", exc_info=True)
    if not cancelled_fb:
        executor.shutdown(wait=True)

    # Remember what really has no data (skip future scans) and forget any
    # symbol that just came back (e.g. suspension lifted since TTL expiry).
    # Keyed-provider errors/latches were already classified as "error" per
    # ticker in _fetch_one, so no_data only holds definitive misses.
    marks = no_data if mark_dead else []
    if marks or recovered:
        _negative_cache_update(marks=marks, clears=list(recovered))
    elapsed = time.monotonic() - t0
    logger.info(
        "fallback_fetch: tickers=%d recovered=%d dead=%d elapsed=%.1fs",
        total,
        len(recovered),
        len(no_data),
        elapsed,
    )
    return recovered


def fetch_batch_yfinance_stream(
    tickers: list,
    period: str = "1y",
    timeframe: str = "D",
    cancel_event: threading.Event | None = None,
    on_fallback_progress=None,
    on_keyed_fallback_progress=None,
):
    """
    Streaming generator that yields one dict per downloaded chunk.

    Each yielded dict is {ticker: DataFrame} for ~200 tickers (one yfinance
    chunk). Chunks download in parallel groups of up to MAX_PARALLEL_CHUNKS
    but are yielded individually as each finishes, so the caller paints the
    first rows after the fastest chunk (~10-20s) instead of waiting for the
    slowest of eight (~60s+ under Yahoo rate limits). Caller can render
    incrementally instead of waiting for all ~5900.

    After the yfinance chunks are exhausted, tickers the .NS pass missed
    are retried with Yahoo's BSE suffix (.BO — BSE-only names never resolve
    on .NS), then any remaining ticker the batch pass missed (Yahoo rate
    limit / no data on Yahoo) is retried through the NSE-native providers
    (jugaad-data -> nselib -> marketlens) and, if anything was recovered,
    yielded once more as a final batch.

    Usage:
        for chunk_data in fetch_batch_yfinance_stream(tickers):
            # process chunk_data and update UI
    """
    if not tickers:
        return

    # Deduplicate while preserving order
    seen = set()
    uniq_tickers = []
    for t in tickers:
        u = str(t).strip().upper()
        if u and u not in seen:
            seen.add(u)
            uniq_tickers.append(u)
    tickers = uniq_tickers
    seen_tickers = set()  # union of tickers returned across yfinance chunks

    try:
        from concurrent.futures import FIRST_COMPLETED, wait

        import yfinance as yf

        download_period = _extend_period_for_timeframe(period, timeframe)
        total = len(tickers)
        chunks = [tickers[i : i + CHUNK] for i in range(0, total, CHUNK)]
        logger.info(
            "Batch streaming %d stocks via yfinance in %d chunk(s) of %d (parallel x%d)...",
            total,
            len(chunks),
            CHUNK,
            MAX_PARALLEL_CHUNKS,
        )

        def _fetch_chunk(
            chunk: list,
            ci: int,
            suffix: str = ".NS",
            yf_map: dict[str, str] | None = None,
        ) -> dict:
            # Cache-first: replay fresh daily bars from the per-ticker disk
            # cache and download only what's missing/expired — repeat scans
            # (within the price-cache TTL) skip re-downloading unchanged
            # symbols. Frames are cached as DAILY bars keyed by download_period
            # so every timeframe shares one download; resampling happens here.
            chunk_results: dict = {}
            to_download: list = []
            for t in chunk:
                try:
                    daily = _get_cached(t, download_period, "cache")
                except Exception as e:
                    logger.info("Batch cache read failed for %s: %s", t, e)
                    daily = None
                # No normalize here — _get_cached normalizes on every read
                # path (_read_price_row / legacy pair import); the second
                # pass cost ~5-10s per scan over the whole universe.
                if daily is not None and not daily.empty:
                    df = daily if timeframe == "D" else resample_ohlcv(daily, timeframe)
                    if df is not None and len(df) >= 50:
                        chunk_results[t] = df
                        continue
                to_download.append(t)
            cached_hits = len(chunk_results)
            if not to_download:
                logger.info(
                    "Chunk %d/%d done: %d tickers (all served from disk cache)",
                    ci,
                    len(chunks),
                    len(chunk_results),
                )
                return chunk_results
            if cached_hits:
                logger.info(
                    "Chunk %d/%d: %d served from disk cache, downloading %d via yfinance",
                    ci,
                    len(chunks),
                    cached_hits,
                    len(to_download),
                )

            if yf_map is not None:
                ticker_map = {yf_map[t]: t for t in to_download if t in yf_map}
                yf_tickers = list(ticker_map)
            elif is_us():
                from .yahoo_symbol import to_yahoo_symbol

                ticker_map = {to_yahoo_symbol(t): t for t in to_download}
                yf_tickers = list(ticker_map)
            else:
                yf_tickers = [f"{t}{suffix}" for t in to_download]
                ticker_map = {f"{t}{suffix}": t for t in to_download}
            if not yf_tickers:
                return chunk_results
            try:
                data = yf.download(
                    yf_tickers,
                    period=download_period,
                    group_by="ticker",
                    auto_adjust=True,
                    progress=False,
                    threads=False,
                    timeout=15,
                    # repair=True runs DBSCAN/pandas repair per ticker — CPU
                    # pegs 8 chunk threads, GIL starves the UI (chunks 10-50x
                    # slower). Cosmetic Yahoo glitches go to the fallback chain.
                )
            except Exception as e:
                logger.warning("Chunk %d/%d download failed: %s", ci, len(chunks), e)
                return chunk_results
            if data is None or data.empty:
                logger.debug("Chunk %d/%d returned empty", ci, len(chunks))
                return chunk_results
            multi_idx = isinstance(data.columns, pd.MultiIndex)
            columns_present = (
                set(data.columns.get_level_values(0)) if multi_idx else set()
            )
            single = len(to_download) == 1
            for yf_ticker, orig_ticker in ticker_map.items():
                try:
                    if single and not multi_idx:
                        df = data.copy()
                    elif multi_idx:
                        if yf_ticker not in columns_present:
                            continue
                        df = data[yf_ticker].copy()
                    else:
                        df = data.copy()
                    if df is None or df.empty or len(df) < 20:
                        continue
                    df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
                    df.columns = ["open", "high", "low", "close", "volume"]
                    df = df.dropna()
                    daily = _normalize_daily_index(df)  # on-disk cache unit
                    df = daily
                    if timeframe != "D":
                        df = resample_ohlcv(df, timeframe)
                    if df is not None and len(df) >= 50:
                        chunk_results[orig_ticker] = df
                        try:
                            _set_cached(orig_ticker, download_period, "cache", daily)
                        except Exception as e:
                            logger.info(
                                "Batch cache write failed for %s: %s", orig_ticker, e
                            )
                except Exception as e:
                    logger.info("Skipping %s in chunk %d: %s", orig_ticker, ci, e)
                    continue
            logger.info(
                "Chunk %d/%d done: %d tickers", ci, len(chunks), len(chunk_results)
            )
            return chunk_results

        cumulative = 0
        t_ns = time.monotonic()
        for batch_start in range(0, len(chunks), MAX_PARALLEL_CHUNKS):
            if cancel_event is not None and cancel_event.is_set():
                logger.info("Batch download cancelled between batches")
                break
            batch = chunks[batch_start : batch_start + MAX_PARALLEL_CHUNKS]
            batch_indices = list(range(batch_start + 1, batch_start + len(batch) + 1))
            batch_results: dict = {}
            cancelled_batch = False
            executor = _DaemonThreadPoolExecutor(max_workers=len(batch))
            future_to_ci = {
                executor.submit(_fetch_chunk, chunk, ci): ci
                for chunk, ci in zip(batch, batch_indices, strict=True)
            }
            pending = set(future_to_ci)
            while pending:
                if cancel_event is not None and cancel_event.is_set():
                    executor.shutdown(wait=False, cancel_futures=True)
                    cancelled_batch = True
                    logger.info("Batch download cancelled — dropping in-flight chunks")
                    break
                # Poll every 0.5s instead of blocking on as_completed — lets
                # Stop return promptly even while chunks are mid-download.
                completed, pending = wait(
                    pending, timeout=0.5, return_when=FIRST_COMPLETED
                )
                if not completed:
                    continue
                for future in completed:
                    ci = future_to_ci[future]
                    try:
                        chunk_res = future.result()
                    except Exception as e:
                        logger.warning("Chunk %d failed in parallel batch: %s", ci, e)
                        continue
                    if not chunk_res:
                        continue
                    # Stream each chunk the moment it lands instead of waiting
                    # for the whole group: first paint after the fastest chunk
                    # rather than the slowest one. Already-yielded chunks are
                    # unaffected by a later cancel (same data as before, earlier).
                    batch_results.update(chunk_res)
                    cumulative += len(chunk_res)
                    seen_tickers.update(chunk_res)
                    logger.info(
                        "Chunk %d/%d streamed: %d tickers (%d/%d cumulative)",
                        ci,
                        len(chunks),
                        len(chunk_res),
                        cumulative,
                        total,
                    )
                    yield dict(chunk_res)
            if not cancelled_batch:
                executor.shutdown(wait=True)
            logger.info(
                "Batch %d/%d done: %d this batch, %d/%d cumulative",
                (batch_start // MAX_PARALLEL_CHUNKS) + 1,
                (len(chunks) + MAX_PARALLEL_CHUNKS - 1) // MAX_PARALLEL_CHUNKS,
                len(batch_results),
                cumulative,
                total,
            )
            if batch_start + MAX_PARALLEL_CHUNKS < len(chunks):
                time.sleep(SLEEP_BETWEEN_BATCH)

        # Wall time includes consumer scoring while this generator is
        # suspended at a yield — compare with phase=stream score= for the
        # download-only share.
        logger.info("phase_section=ns elapsed=%.1fs", time.monotonic() - t_ns)

        def _stream_bo_wave(
            targets: list[str],
            log_label: str,
            section: str,
            yf_map: dict[str, str] | None = None,
        ):
            if not targets:
                return
            bo_chunks = [
                targets[i : i + CHUNK] for i in range(0, len(targets), CHUNK)
            ]
            t_wave = time.monotonic()
            logger.info(
                "%s: %d tickers — retrying in %d chunk(s)",
                log_label,
                len(targets),
                len(bo_chunks),
            )
            executor = _DaemonThreadPoolExecutor(
                max_workers=min(len(bo_chunks), MAX_PARALLEL_CHUNKS)
            )
            future_to_ci = {
                executor.submit(_fetch_chunk, chunk, ci, ".BO", yf_map): ci
                for ci, chunk in enumerate(bo_chunks, 1)
            }
            pending = set(future_to_ci)
            while pending:
                if cancel_event is not None and cancel_event.is_set():
                    executor.shutdown(wait=False, cancel_futures=True)
                    logger.info("%s cancelled", log_label)
                    break
                completed, pending = wait(
                    pending, timeout=0.5, return_when=FIRST_COMPLETED
                )
                if not completed:
                    continue
                for future in completed:
                    ci = future_to_ci[future]
                    try:
                        bo_res = future.result()
                    except Exception as e:
                        logger.warning("%s chunk %d failed: %s", log_label, ci, e)
                        continue
                    if bo_res:
                        seen_tickers.update(bo_res)
                        yield dict(bo_res)
            else:
                executor.shutdown(wait=True)
            logger.info("phase_section=%s elapsed=%.1fs", section, time.monotonic() - t_wave)

        if not is_us():
            # ── BSE .BO pass: names the .NS pass missed get a retry via
            # Yahoo's BSE suffix (<Security Id>.BO, then <Security Code>.BO when
            # BSE scrip codes are cached) — BSE-only listings never resolve on .NS.
            bo_targets: list = (
                []
                if (cancel_event is not None and cancel_event.is_set())
                else [t for t in tickers if t not in seen_tickers]
            )
            yield from _stream_bo_wave(bo_targets, "BSE .BO pass", "bo")

            # Second BSE pass: many BSE-only names on Yahoo are indexed by their
            # 6-digit BSE Security Code (e.g. 500325.BO) rather than Security Id.
            if not (cancel_event is not None and cancel_event.is_set()):
                code_targets = [t for t in tickers if t not in seen_tickers]
                if code_targets:
                    try:
                        from .symbol_fetcher import get_bse_scrip_codes

                        scrip_codes = get_bse_scrip_codes()
                    except Exception as e:
                        logger.debug("BSE scrip code lookup skipped: %s", e)
                        scrip_codes = {}
                    code_yf_map = {
                        t: f"{scrip_codes[t]}.BO"
                        for t in code_targets
                        if scrip_codes.get(t) and scrip_codes[t] != t
                    }
                    if code_yf_map:
                        yield from _stream_bo_wave(
                            list(code_yf_map),
                            "BSE scrip-code .BO pass",
                            "bo_code",
                            yf_map=code_yf_map,
                        )

        # ── Fallback: recover tickers the yfinance pass missed ───────────
        t_fb = time.monotonic()
        missing = [t for t in tickers if t not in seen_tickers]
        if missing and not (cancel_event is not None and cancel_event.is_set()):
            # Negative cache first: symbols that failed the whole NSE chain on
            # a recent scan are almost certainly dead — skip them cheaply.
            known_dead = [t for t in missing if _negative_cache_contains(t)]
            candidates = [t for t in missing if t not in known_dead]
            if known_dead:
                _record_negative_cache_skips(len(known_dead))
                logger.info(
                    "Skipping %d known-dead symbols via negative cache (marked within the last %dh)",
                    len(known_dead),
                    negative_cache_ttl_hours(),
                )
            skipped: list = []
            # jugaad-data and nselib only serve NSE mainboard equities, so
            # BSE-only symbols (present in FULL MARKET) would each burn two
            # failed provider chains per scan. When the missed set is large
            # enough to matter, filter against nselib's (4h-cached) mainboard
            # list; when the list can't be resolved, attempt everything.
            if not is_us() and len(missing) >= FALLBACK_FILTER_MIN_MISSING:
                nse_members = _nse_membership_set()
                if nse_members is not None:
                    skipped = [t for t in candidates if t not in nse_members]
                    candidates = [t for t in candidates if t in nse_members]
            bse_keyed = bool(skipped) and _has_bse_keyed_fallback()
            if skipped and not bse_keyed:
                logger.info(
                    "Skipping %d non-NSE (BSE-only / delisted) symbols in fallback",
                    len(skipped),
                )
            if not candidates and not (skipped and bse_keyed):
                logger.warning(
                    "yfinance missed %d/%d tickers but none are recoverable (BSE-only or known-dead) — nothing to recover",
                    len(missing),
                    total,
                )
            if candidates:
                logger.info(
                    "yfinance missed %d/%d tickers — attempting %d via jugaad-data/nselib...",
                    len(missing),
                    total,
                    len(candidates),
                )
                recovered = _fetch_fallback_batch(
                    candidates,
                    period=period,
                    timeframe=timeframe,
                    cancel_event=cancel_event,
                    on_progress=(
                        (
                            on_fallback_progress
                            if on_fallback_progress is not None
                            else on_keyed_fallback_progress
                        )
                        if is_us()
                        else on_fallback_progress
                    ),
                )
                if recovered:
                    logger.info(
                        "Fallback recovered %d/%d attempted tickers",
                        len(recovered),
                        len(candidates),
                    )
                    yield recovered
                else:
                    logger.warning(
                        "Fallback fetch returned nothing for %d missed tickers",
                        len(candidates),
                    )
            if (
                skipped
                and bse_keyed
                and not (cancel_event is not None and cancel_event.is_set())
            ):
                logger.info(
                    "Attempting %d non-NSE symbols via configured optional OHLCV API keys...",
                    len(skipped),
                )
                bse_recovered = _fetch_fallback_batch(
                    skipped,
                    period=period,
                    timeframe=timeframe,
                    cancel_event=cancel_event,
                    on_progress=(
                        on_keyed_fallback_progress
                        if on_keyed_fallback_progress is not None
                        else on_fallback_progress
                    ),
                    skip=("yfinance", "jugaad", "nselib", "marketlens"),
                    mark_dead=False,
                )
                if bse_recovered:
                    logger.info(
                        "Keyed OHLCV fallback recovered %d/%d non-NSE tickers",
                        len(bse_recovered),
                        len(skipped),
                    )
                    yield bse_recovered

        logger.info("phase_section=fallback elapsed=%.1fs", time.monotonic() - t_fb)

    except ImportError:
        logger.warning("yfinance not available for batch download")
        return
    except Exception:
        # Re-raise: swallowing here ends the stream *normally*, so callers
        # (scan_stream) finalize a partial scan as if it had completed.
        logger.exception("Batch streaming failed")
        raise


@trace(level=logging.INFO, log_args=True, log_result=False)
def fetch_batch_yfinance(
    tickers: list,
    period: str = "1y",
    timeframe: str = "D",
    cancel_event=None,
    on_fallback_progress=None,
    on_keyed_fallback_progress=None,
) -> dict:
    """
    Fast batch fetch using yfinance download — chunked for 6k symbols.

    Yahoo's URL limit (~8k chars) caps a single download to ~200-300 tickers.
    For 5,900 symbols we chunk into 200-symbol batches, with a short
    throttle between chunks to avoid 429. Much faster than individual fetches
    and scales linearly.

    Args:
        tickers: List of NSE/BSE symbols (plain, without .NS)
        period: Data period
        timeframe: 'D' daily, 'W' weekly, 'M' monthly

    Returns:
        Dict mapping ticker -> DataFrame
    """
    # Backward-compat wrapper: collect streaming batches (yfinance chunks,
    # then a final fallback batch for tickers yfinance missed).
    results: dict = {}
    total = len(tickers) if tickers else 0
    import time as _time

    t0 = _time.monotonic()
    for batch_data in fetch_batch_yfinance_stream(
        tickers,
        period,
        timeframe,
        cancel_event=cancel_event,
        on_fallback_progress=on_fallback_progress,
        on_keyed_fallback_progress=on_keyed_fallback_progress,
    ):
        results.update(batch_data)
    elapsed = _time.monotonic() - t0
    logger.info(
        "batch_download: tickers=%d fetched=%d elapsed=%.1fs rate=%.0f/s",
        total,
        len(results),
        elapsed,
        len(results) / max(elapsed, 0.01),
    )
    return results
