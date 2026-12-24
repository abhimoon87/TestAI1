"""Yahoo Finance symbol variants, shared .info cache, and ticker cleanup."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from ..shared import db
from ..shared.market import is_us

logger = logging.getLogger(__name__)

_INFO_CACHE_TTL = 1800  # 30 min: shared across yfinance info consumers per scan
_INFO_CACHE_MAX = 2048
_info_cache_lock = threading.Lock()
_info_cache: dict[tuple[str, str, bool], tuple[float, dict]] = {}


def clean_symbol(ticker: str) -> str:
    """Bare symbol for US APIs; Indian .NS/.BO suffixes are stripped."""
    return ticker if is_us() else ticker.replace(".NS", "").replace(".BO", "")


def to_yahoo_symbol(ticker: str) -> str:
    """Format a ticker for Yahoo Finance (US share classes use dashes)."""
    t = str(ticker or "").strip().upper()
    if not t or t.startswith("^"):
        return t
    if is_us() and ("." in t or "/" in t):
        t = t.replace(".", "-").replace("/", "-")
    return t


def yf_quote_variants(ticker: str, bse_code: str | None = None) -> list[str]:
    """Yahoo symbol variants: .NS first, then <id>.BO, then optional <code>.BO.

    BSE-only listings never resolve on .NS (HTTP 404); bare tickers get
    .BO retries after .NS fails (including 6-digit BSE scrip code when known).
    Already-suffixed symbols pass through unchanged.
    """
    if is_us():
        symbol = to_yahoo_symbol(ticker)
        return [symbol] if symbol else []
    if ticker.endswith((".NS", ".BO")):
        return [ticker]
    variants = [f"{ticker}.NS", f"{ticker}.BO"]
    code = str(bse_code or "").strip()
    if code and code != ticker and f"{code}.BO" not in variants:
        variants.append(f"{code}.BO")
    return variants


def fetch_yf_info(
    ticker: str,
    *,
    require_price: bool = False,
    rate_limit_retries: int = 0,
    is_rate_limited: Callable[[Exception], bool] | None = None,
) -> dict | None:
    """Fetch Yahoo Finance ``.info`` once per ticker and share across callers.

    Keyed by ``(db.db_path(), ticker, is_us())`` so isolated test DBs never
    bleed mocked payloads into sibling tests while live scans reuse one call
    across fundamental/market helpers.
    """
    norm = str(ticker or "").strip().upper()
    if not norm:
        return None
    cache_k = (db.db_path(), norm, is_us())
    now = time.monotonic()
    with _info_cache_lock:
        hit = _info_cache.get(cache_k)
        if hit and now - hit[0] < _INFO_CACHE_TTL:
            info = hit[1]
            if not require_price or info.get("regularMarketPrice") is not None:
                return info

    import yfinance as yf

    variants = yf_quote_variants(ticker)
    info: dict = {}
    attempts = max(0, int(rate_limit_retries)) + 1
    for attempt in range(attempts):
        rate_limited = False
        try:
            for yf_ticker in variants:
                cand = yf.Ticker(yf_ticker).info or {}
                if require_price:
                    if cand and cand.get("regularMarketPrice") is not None:
                        info = cand
                        break
                elif cand:
                    info = cand
                    break
        except Exception as e:
            if not (is_rate_limited and is_rate_limited(e)):
                logger.info("yfinance .info fetch failed for %s: %s", ticker, e)
                return None
            rate_limited = True
            info = {}
        if info:
            break
        if not (rate_limited and attempt < attempts - 1):
            break
        time.sleep(2 * (attempt + 1))

    if not info:
        return None
    if require_price and info.get("regularMarketPrice") is None:
        return None

    with _info_cache_lock:
        if len(_info_cache) >= _INFO_CACHE_MAX:
            expired = [k for k, (ts, _) in _info_cache.items() if now - ts >= _INFO_CACHE_TTL]
            for k in expired:
                _info_cache.pop(k, None)
            while len(_info_cache) >= _INFO_CACHE_MAX:
                _info_cache.pop(next(iter(_info_cache)), None)
        _info_cache[cache_k] = (time.monotonic(), info)
    return info
