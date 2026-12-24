"""Keyless US fundamentals from SEC EDGAR XBRL company facts.

SEC requires a descriptive User-Agent containing a contact email
(https://www.sec.gov/os/accessing-edgar-data).  Configure SEC_EDGAR_EMAIL
(or SEC_EDGAR_USER_AGENT) in api_config.json or the environment; without a
contact address the adapter returns None and the provider chain falls back
to the optional keyed sources and yfinance.
"""

import logging
import threading
import time

logger = logging.getLogger(__name__)

_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
_TICKERS_TTL = 24 * 3600
_FACTS_TTL = 6 * 3600
_FACTS_CACHE_MAX = 64

_cache_lock = threading.Lock()
_tickers_cache: tuple[float, dict[str, int]] | None = None
_facts_cache: dict[int, tuple[float, dict]] = {}


def _headers(user_agent: str, email: str) -> dict:
    contact = str(email or "").strip()
    ua = str(user_agent or "").strip()
    if not ua:
        if not contact:
            return {}
        ua = f"us-scanner/1.0 (contact: {contact})"
    elif contact and "@" not in ua:
        ua = f"{ua} (contact: {contact})"
    return {"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}


def _load_tickers(headers: dict) -> dict[str, int]:
    global _tickers_cache
    now = time.time()
    with _cache_lock:
        if _tickers_cache and now - _tickers_cache[0] < _TICKERS_TTL:
            return _tickers_cache[1]
    import requests

    resp = requests.get(_TICKERS_URL, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    mapping: dict[str, int] = {}
    for row in data.values() if isinstance(data, dict) else []:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("ticker") or "").strip().upper()
        cik = row.get("cik_str")
        if sym and cik is not None:
            try:
                mapping[sym.replace(".", "-")] = int(cik)
            except (TypeError, ValueError):
                continue
    if not mapping:
        raise ValueError("empty SEC ticker map")
    with _cache_lock:
        _tickers_cache = (now, mapping)
    return mapping


def _resolve_cik(ticker: str, tickers: dict[str, int]) -> int | None:
    key = str(ticker or "").strip().upper()
    if not key:
        return None
    for cand in (
        key.replace(".", "-"),
        key.replace("-", "."),
        key.replace("-", ""),
    ):
        if cand in tickers:
            return tickers[cand]
    return None


def _extract_series_bundle(facts: dict) -> dict[str, list[tuple[str, float]]]:
    """Extract only the four small series needed, so raw XBRL JSON isn't retained."""
    return {
        "eps": _annual_series(
            facts, ("EarningsPerShareDiluted", "EarningsPerShareBasic"), "USD/shares"
        ),
        "rev": _annual_series(
            facts,
            (
                "Revenues",
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                "SalesRevenueNet",
            ),
            "USD",
        ),
        "ni": _annual_series(facts, ("NetIncomeLoss",), "USD"),
        "equity": _annual_series(
            facts,
            (
                "StockholdersEquity",
                "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            ),
            "USD",
        ),
    }


def _fetch_facts(cik: int, headers: dict) -> dict:
    now = time.time()
    with _cache_lock:
        cached = _facts_cache.get(cik)
        if cached and now - cached[0] < _FACTS_TTL:
            return cached[1]
    import requests

    resp = requests.get(_FACTS_URL.format(cik=cik), headers=headers, timeout=20)
    resp.raise_for_status()
    facts = resp.json()
    if not isinstance(facts, dict):
        raise ValueError("unexpected SEC companyfacts payload")
    bundle = _extract_series_bundle(facts)
    with _cache_lock:
        expired = [k for k, (ts, _) in _facts_cache.items() if now - ts >= _FACTS_TTL]
        for k in expired:
            _facts_cache.pop(k, None)
        while len(_facts_cache) >= _FACTS_CACHE_MAX:
            _facts_cache.pop(next(iter(_facts_cache)), None)
        _facts_cache[cik] = (now, bundle)
    return bundle


def _annual_series(
    facts: dict, concepts: tuple[str, ...], unit: str
) -> list[tuple[str, float]]:
    """Latest two distinct fiscal-year values (ascending by end date)."""
    us_gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    for concept in concepts:
        node = us_gaap.get(concept)
        if not isinstance(node, dict):
            continue
        rows = (node.get("units") or {}).get(unit)
        if not isinstance(rows, list):
            continue
        by_end: dict[str, float] = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            if str(r.get("form") or "") not in ("10-K", "10-K/A"):
                continue
            if str(r.get("fp") or "").upper() != "FY":
                continue
            end = r.get("end")
            val = r.get("val")
            if not end or val is None:
                continue
            try:
                by_end[str(end)] = float(val)
            except (TypeError, ValueError):
                continue
        if len(by_end) >= 2:
            return sorted(by_end.items())[-2:]
    return []


def _growth(series: list[tuple[str, float]]) -> float | None:
    if len(series) < 2:
        return None
    prev, latest = series[0][1], series[1][1]
    if prev == 0:
        return None
    return round((latest - prev) / abs(prev) * 100.0, 2)


def _latest_price(ticker: str, close_price: float | None = None) -> float | None:
    """Latest close for P/E (uses cached/caller close when available)."""
    if close_price is not None:
        try:
            px = float(close_price)
            if px > 0:
                return px
        except (TypeError, ValueError):
            pass
    try:
        import yfinance as yf
    except ImportError:
        return None
    try:
        from .yahoo_symbol import to_yahoo_symbol

        df = yf.Ticker(to_yahoo_symbol(ticker)).history(period="5d", auto_adjust=True)
        if df is None or df.empty:
            return None
        price = float(df["Close"].dropna().iloc[-1])
        return price if price > 0 else None
    except Exception as e:
        logger.debug("SEC P/E price lookup failed for %s: %s", ticker, e)
        return None


def _extract_fundamentals(
    ticker: str, facts: dict, close_price: float | None = None
) -> dict | None:
    bundle = facts if "eps" in facts else _extract_series_bundle(facts)
    eps_series = bundle["eps"]
    rev_series = bundle["rev"]
    ni_series = bundle["ni"]
    equity_series = bundle["equity"]

    pe_ratio = None
    if eps_series and eps_series[-1][1] > 0:
        price = _latest_price(ticker, close_price=close_price)
        if price:
            pe_ratio = round(price / eps_series[-1][1], 2)

    roe = None
    if ni_series and equity_series and equity_series[-1][1] != 0:
        roe = round(ni_series[-1][1] / equity_series[-1][1] * 100.0, 2)

    fund = {
        "pe_ratio": pe_ratio,
        "eps_growth": _growth(eps_series),
        "rev_growth": _growth(rev_series),
        "roe": roe,
    }
    if not any(v is not None for v in fund.values()):
        return None
    return fund


def fetch_sec_fundamentals(
    ticker: str,
    user_agent: str = "",
    email: str = "",
    close_price: float | None = None,
) -> dict | None:
    """Fetch the four score fields from SEC EDGAR company facts."""
    headers = _headers(user_agent, email)
    if not headers:
        return None
    try:
        tickers = _load_tickers(headers)
        cik = _resolve_cik(ticker, tickers)
        if cik is None:
            return None
        facts = _fetch_facts(cik, headers)
        return _extract_fundamentals(ticker, facts, close_price=close_price)
    except Exception as e:
        logger.info("SEC EDGAR fundamentals failed for %s: %s", ticker, e)
        return None
