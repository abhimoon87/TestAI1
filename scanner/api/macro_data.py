"""
Macro Economic Data Provider
Fetches FRED + EconPulse data for market regime detection.
"""

import hashlib
import logging
import os
from dataclasses import dataclass, field

import requests

from ..shared.cache import TTLCache

logger = logging.getLogger(__name__)

# ── Cache ───────────────────────────────────────────────────────────────────

_MACRO_CACHE: TTLCache[dict] = TTLCache(ttl=6 * 3600, namespace="macro_data")


# ── FRED Provider ──────────────────────────────────────────────────────────


@dataclass
class FredData:
    """Economic data from Federal Reserve (FRED)."""

    fed_funds_rate: float | None = None
    unemployment_rate: float | None = None
    cpi: float | None = None
    gdp_growth: float | None = None
    treasury_10y: float | None = None
    treasury_2y: float | None = None
    yield_curve_spread: float | None = None  # 10Y - 2Y
    is_yield_curve_inverted: bool = False
    pmi: float | None = None
    last_updated: str = ""
    cached: bool = False


def fetch_fred_data(api_key: str | None = None) -> FredData | None:
    """
    Fetch key economic indicators from FRED.

    Args:
        api_key: FRED API key (or env FRED_API_KEY)

    Returns:
        FredData or None on failure
    """
    api_key = api_key or os.environ.get("FRED_API_KEY")
    if not api_key:
        logger.debug("FRED: no API key, skipping")
        return None

    cache_k = hashlib.md5(b"fred:indicators", usedforsecurity=False).hexdigest()
    cached = _MACRO_CACHE.get(cache_k)
    if cached:
        return FredData(**cached, cached=True)

    series_ids = {
        "fed_funds_rate": "FEDFUNDS",
        "unemployment_rate": "UNRATE",
        "cpi": "CPIAUCSL",
        "gdp_growth": "A191RL1Q225SBEA",
        "treasury_10y": "DGS10",
        "treasury_2y": "DGS2",
        "pmi": "MANEMP",
    }

    result = {}
    try:
        for field_name, series_id in series_ids.items():
            url = "https://api.stlouisfed.org/fred/series/observations"
            params = {
                "series_id": series_id,
                "api_key": api_key,
                "file_type": "json",
                "sort_order": "desc",
                "limit": 1,
            }
            resp = requests.get(url, params=params, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            observations = data.get("observations", [])
            if observations:
                val = observations[0].get("value")
                if val and val != ".":
                    result[field_name] = float(val)

        # Compute yield curve spread
        if "treasury_10y" in result and "treasury_2y" in result:
            spread = result["treasury_10y"] - result["treasury_2y"]
            result["yield_curve_spread"] = round(spread, 3)
            result["is_yield_curve_inverted"] = spread < 0

        from datetime import datetime

        result["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")

        fred = FredData(**result)
        _MACRO_CACHE.set(cache_k, result)
        return fred

    except (requests.RequestException, KeyError, ValueError) as e:
        logger.warning("FRED fetch failed: %s", e)
        return None


# ── EconPulse Provider ─────────────────────────────────────────────────────


@dataclass
class EconPulseData:
    """Live economic data from EconPulse."""

    cpi_yoy: float | None = None
    ppi_yoy: float | None = None
    treasury_10y: float | None = None
    breakeven_inflation: float | None = None
    oil_wti: float | None = None
    gold_price: float | None = None
    inr_usd: float | None = None
    last_updated: str = ""
    cached: bool = False


def fetch_econpulse_data(api_key: str | None = None) -> EconPulseData | None:
    """
    Fetch live economic data from EconPulse.

    Args:
        api_key: EconPulse API key (or env ECONPULSE_API_KEY)

    Returns:
        EconPulseData or None
    """
    api_key = api_key or os.environ.get("ECONPULSE_API_KEY")
    if not api_key:
        logger.debug("EconPulse: no API key, skipping")
        return None

    cache_k = hashlib.md5(b"econpulse:indicators", usedforsecurity=False).hexdigest()
    cached = _MACRO_CACHE.get(cache_k)
    if cached:
        return EconPulseData(**cached, cached=True)

    try:
        url = "https://api.econpulse.com/v1/latest"
        headers = {"Authorization": f"Bearer {api_key}"}
        resp = requests.get(url, headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()

        result = {}
        for key in [
            "cpi_yoy",
            "ppi_yoy",
            "treasury_10y",
            "breakeven_inflation",
            "oil_wti",
            "gold_price",
            "inr_usd",
        ]:
            val = data.get(key)
            if val is not None:
                result[key] = float(val)

        from datetime import datetime

        result["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")

        ep = EconPulseData(**result)
        _MACRO_CACHE.set(cache_k, result)
        return ep

    except (requests.RequestException, KeyError, ValueError) as e:
        logger.warning("EconPulse fetch failed: %s", e)
        return None


# ── Econdb Provider (Free, no key) ────────────────────────────────────────


@dataclass
class EcondbData:
    """Global macroeconomic data from Econdb."""

    india_gdp_growth: float | None = None
    india_inflation: float | None = None
    india_policy_rate: float | None = None
    us_10y_yield: float | None = None
    crude_oil: float | None = None
    last_updated: str = ""
    cached: bool = False


def fetch_econdb_data(api_key: str | None = None) -> EcondbData | None:
    """
    Fetch macro data from Econdb (free tier requires API key).

    Args:
        api_key: Econdb API key (or env ECONDB_API_KEY)

    Returns:
        EcondbData or None
    """
    if not api_key:
        api_key = os.environ.get("ECONDB_API_KEY")
    if not api_key:
        logger.debug("Econdb: No API key provided, skipping")
        return None

    from ..shared.market import is_us

    cache_k = hashlib.md5(
        f"econdb:{'us' if is_us() else 'in'}".encode(), usedforsecurity=False
    ).hexdigest()
    cached = _MACRO_CACHE.get(cache_k)
    if cached:
        return EcondbData(**cached, cached=True)

    try:
        # Econdb provides pre-built macro bundles
        if is_us():
            url = "https://api.econdb.com/v1/series/US10Y,CL1.1"
        else:
            url = "https://api.econdb.com/v1/series/US10Y,CL1.1,INREALGDPGR,INCPALTTM01IXNBY,INRREPRTD"
        headers = {"Authorization": f"Token {api_key}"}
        resp = requests.get(url, headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()

        result = {}
        series = data.get("series", [])
        for s in series:
            ticker = s.get("ticker", "")
            values = s.get("data", [])
            if values:
                latest = (
                    values[-1].get("value")
                    if isinstance(values[-1], dict)
                    else values[-1]
                )
                if latest is not None:
                    if "US10Y" in ticker:
                        result["us_10y_yield"] = float(latest)
                    elif "CL1" in ticker:
                        result["crude_oil"] = float(latest)
                    elif "INREALGDPGR" in ticker:
                        result["india_gdp_growth"] = float(latest)
                    elif "INCPALTTM" in ticker:
                        result["india_inflation"] = float(latest)
                    elif "INRREPRTD" in ticker:
                        result["india_policy_rate"] = float(latest)

        from datetime import datetime

        result["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")

        edb = EcondbData(**result)
        _MACRO_CACHE.set(cache_k, result)
        return edb

    except (requests.RequestException, KeyError, ValueError) as e:
        logger.warning("Econdb fetch failed: %s", e)
        return None


# ── Yahoo Finance Macro Provider (Free, No Key) ───────────────────────────


@dataclass
class YahooMacroData:
    """Free macro data from Yahoo Finance (no API key required)."""

    us_10y_yield: float | None = None
    us_2y_yield: float | None = None
    vix: float | None = None
    crude_oil_wti: float | None = None
    gold_price: float | None = None
    inr_usd: float | None = None
    nifty_50: float | None = None
    sensex: float | None = None
    sp_500: float | None = None
    nasdaq_composite: float | None = None
    dow_jones: float | None = None
    last_updated: str = ""
    cached: bool = False


def fetch_yahoo_macro_data() -> YahooMacroData | None:
    """
    Fetch free macro data from Yahoo Finance (no API key required).

    Returns:
        YahooMacroData or None
    """
    from ..shared.market import is_us

    cache_k = hashlib.md5(
        f"yahoo:macro:{'us' if is_us() else 'in'}".encode(), usedforsecurity=False
    ).hexdigest()
    cached = _MACRO_CACHE.get(cache_k)
    if cached:
        return YahooMacroData(**cached, cached=True)

    try:
        import yfinance as yf

        # Yahoo Finance ticker symbols for macro data
        tickers = {
            "us_10y_yield": "^TNX",  # US 10-Year Treasury Yield
            "us_2y_yield": "^IRX",  # US 13-Week Treasury Bill (proxy for 2Y)
            "vix": "^VIX",  # CBOE Volatility Index
            "crude_oil_wti": "CL=F",  # WTI Crude Oil Futures
            "gold_price": "GC=F",  # Gold Futures
        }
        if is_us():
            tickers.update(
                {
                    "sp_500": "^GSPC",
                    "nasdaq_composite": "^IXIC",
                    "dow_jones": "^DJI",
                }
            )
        else:
            tickers.update(
                {
                    "inr_usd": "INR=X",  # USD/INR exchange rate
                    "nifty_50": "^NSEI",  # NIFTY 50 Index
                    "sensex": "^BSESN",  # SENSEX Index
                }
            )

        result = {}
        for field_name, ticker_symbol in tickers.items():
            try:
                ticker = yf.Ticker(ticker_symbol)
                info = ticker.fast_info
                price = info.get("lastPrice") or info.get("last_price")
                if price is not None:
                    result[field_name] = float(price)
            except Exception as e:
                logger.info("Yahoo Finance %s failed: %s", ticker_symbol, e)
                continue

        from datetime import datetime

        result["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")

        ym = YahooMacroData(**result)
        _MACRO_CACHE.set(cache_k, result)
        return ym

    except Exception as e:
        logger.warning("Yahoo Finance macro fetch failed: %s", e)
        return None


# ── Market Regime Detection ────────────────────────────────────────────────


@dataclass
class MarketRegime:
    """Detected market regime from macro data."""

    regime: str  # "risk_on" | "risk_off" | "recession" | "neutral"
    confidence: float  # 0.0 to 1.0
    signals: list[str] = field(default_factory=list)
    recommended_score_threshold: int = 50  # minimum score to pass filter
    active_categories: list[str] = field(default_factory=list)  # empty = all active


def detect_market_regime(
    fred: FredData | None = None,
    econpulse: EconPulseData | None = None,
    econdb: EcondbData | None = None,
    yahoo: YahooMacroData | None = None,
) -> MarketRegime:
    """
    Detect market regime from macro economic data.

    Regimes:
    - risk_on: Bull market, loose monetary policy, positive growth
    - risk_off: Defensive, tight policy, negative signals
    - recession: Yield curve inverted, high unemployment, low growth
    - neutral: Mixed signals, default regime
    """
    signals = []
    risk_on_score = 0
    risk_off_score = 0
    recession_score = 0

    # VIX analysis (from Yahoo Finance - free)
    if yahoo and yahoo.vix is not None:
        vix = yahoo.vix
        if vix > 30:
            signals.append(f"High VIX ({vix:.1f}) — fear elevated")
            risk_off_score += 2
        elif vix > 20:
            signals.append(f"Moderate VIX ({vix:.1f}) — normal volatility")
        elif vix < 15:
            signals.append(f"Low VIX ({vix:.1f}) — complacency")
            risk_on_score += 1

    # Yield curve analysis (from FRED or Yahoo)
    spread = None
    if fred and fred.yield_curve_spread is not None:
        spread = fred.yield_curve_spread
    elif yahoo and yahoo.us_10y_yield is not None and yahoo.us_2y_yield is not None:
        spread = yahoo.us_10y_yield - yahoo.us_2y_yield

    if spread is not None:
        if spread < -0.5:
            signals.append(f"Yield curve deeply inverted ({spread:.2f}%)")
            recession_score += 3
        elif spread < 0:
            signals.append(f"Yield curve inverted ({spread:.2f}%)")
            recession_score += 2
        elif spread > 1.0:
            signals.append(f"Yield curve steep ({spread:.2f}%)")
            risk_on_score += 2
        else:
            signals.append(f"Yield curve normal ({spread:.2f}%)")

    # Fed funds rate
    if fred and fred.fed_funds_rate is not None:
        rate = fred.fed_funds_rate
        if rate < 2.0:
            signals.append(f"Low fed funds rate ({rate:.2f}%) — accommodative")
            risk_on_score += 2
        elif rate > 5.0:
            signals.append(f"High fed funds rate ({rate:.2f}%) — restrictive")
            risk_off_score += 2
        else:
            signals.append(f"Moderate fed funds rate ({rate:.2f}%)")

    # Unemployment
    if fred and fred.unemployment_rate is not None:
        unemp = fred.unemployment_rate
        if unemp > 6.0:
            signals.append(f"High unemployment ({unemp:.1f}%)")
            recession_score += 2
        elif unemp < 4.0:
            signals.append(f"Low unemployment ({unemp:.1f}%)")
            risk_on_score += 1

    # GDP growth
    if fred and fred.gdp_growth is not None:
        gdp = fred.gdp_growth
        if gdp < -1.0:
            signals.append(f"Negative GDP growth ({gdp:.1f}%)")
            recession_score += 3
        elif gdp < 0:
            signals.append(f"Slightly negative GDP ({gdp:.1f}%)")
            risk_off_score += 1
        elif gdp > 3.0:
            signals.append(f"Strong GDP growth ({gdp:.1f}%)")
            risk_on_score += 2

    # India-specific
    from ..shared.market import is_us

    if not is_us() and econdb and econdb.india_gdp_growth is not None:
        in_gdp = econdb.india_gdp_growth
        if in_gdp > 6.0:
            signals.append(f"India GDP strong ({in_gdp:.1f}%)")
            risk_on_score += 1
        elif in_gdp < 4.0:
            signals.append(f"India GDP weak ({in_gdp:.1f}%)")
            risk_off_score += 1

    # Crude oil (high oil = input-cost pressure on equities)
    oil = None
    if econdb and econdb.crude_oil:
        oil = econdb.crude_oil
    elif econpulse and econpulse.oil_wti:
        oil = econpulse.oil_wti

    if oil is not None:
        if oil > 100:
            signals.append(
                f"High crude oil (${oil:.0f}) — {'cost pressure' if is_us() else 'negative for India'}"
            )
            risk_off_score += 1
        elif oil < 60:
            signals.append(
                f"Low crude oil (${oil:.0f}) — {'tailwind' if is_us() else 'positive for India'}"
            )
            risk_on_score += 1

    # Determine regime
    total = risk_on_score + risk_off_score + recession_score + 1  # avoid /0

    if recession_score >= 4:
        regime = "recession"
        confidence = min(recession_score / total, 1.0)
        threshold = 65  # higher bar in recession
        categories = ["trend", "momentum", "rsi", "fundamentals", "sentiment"]
    elif risk_off_score > risk_on_score and risk_off_score >= 3:
        regime = "risk_off"
        confidence = min(risk_off_score / total, 1.0)
        threshold = 55
        categories = []
    elif risk_on_score > risk_off_score and risk_on_score >= 3:
        regime = "risk_on"
        confidence = min(risk_on_score / total, 1.0)
        threshold = 45
        categories = []
    else:
        regime = "neutral"
        confidence = 0.5
        threshold = 50
        categories = []

    return MarketRegime(
        regime=regime,
        confidence=round(confidence, 2),
        signals=signals,
        recommended_score_threshold=threshold,
        active_categories=categories,
    )


# ── Frankfurter / CoinGecko — delegated to free_apis ────────────────────────
from .free_apis import (
    fetch_crypto_sentiment,
    fetch_forex_data,
)

# ── Unified Macro Fetcher ──────────────────────────────────────────────────


def fetch_macro_data(
    fred_key: str | None = None,
    econpulse_key: str | None = None,
    econdb_key: str | None = None,
) -> dict:
    """
    Fetch all macro data and detect market regime.

    Sources:
      - FRED (requires API key)
      - EconPulse (requires API key)
      - Econdb (requires API key)
      - Yahoo Finance (free, no key) — VIX, yields, oil, gold, INR, indices
      - Frankfurter (free, no key) — INR/USD exchange rates
      - CoinGecko (free, no key) — Crypto sentiment, BTC correlation

    Returns:
        {
            "fred": FredData | None,
            "econpulse": EconPulseData | None,
            "econdb": EcondbData | None,
            "yahoo": YahooMacroData | None,
            "forex": ForexData | None,
            "crypto": CryptoSentiment | None,
            "regime": MarketRegime,
        }
    """
    # 6 independent HTTP sources — run them concurrently (serial sum was
    # ~10s of the prepare phase); a failing source yields None instead of
    # aborting the other five (every source is typed optional).
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {
            "fred": ex.submit(fetch_fred_data, fred_key),
            "econpulse": ex.submit(fetch_econpulse_data, econpulse_key),
            "econdb": ex.submit(fetch_econdb_data, econdb_key),
            "yahoo": ex.submit(fetch_yahoo_macro_data),
            "forex": ex.submit(fetch_forex_data),
            "crypto": ex.submit(fetch_crypto_sentiment),
        }
        out: dict = {}
        for name, fut in futs.items():
            try:
                out[name] = fut.result()
            except Exception:
                logger.debug("macro source %s failed", name, exc_info=True)
                out[name] = None
    fred = out["fred"]
    econpulse = out["econpulse"]
    econdb = out["econdb"]
    yahoo = out["yahoo"]
    forex = out["forex"]
    crypto = out["crypto"]

    regime = detect_market_regime(fred, econpulse, econdb, yahoo)

    return {
        "fred": fred,
        "econpulse": econpulse,
        "econdb": econdb,
        "yahoo": yahoo,
        "forex": forex,
        "crypto": crypto,
        "regime": regime,
    }
