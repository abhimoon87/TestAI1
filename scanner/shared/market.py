"""Active market profile shared by the scanner's UI, API and backtest layers."""
from __future__ import annotations

import os
from dataclasses import dataclass

MARKET_IN = "IN"
MARKET_US = "US"
DEFAULT_MARKET = MARKET_IN
MARKET_OPTIONS = (MARKET_IN, MARKET_US)


@dataclass(frozen=True)
class MarketProfile:
    code: str
    label: str
    title: str
    timezone: str
    currency: str
    default_index_symbol: str
    hero_symbol: str
    hero_label: str
    default_universe: str
    default_backtest_universe: str
    backtest_universes: dict
    extra_indices: tuple
    price_decimals: int
    live_universe: str


PROFILES: dict[str, MarketProfile] = {
    MARKET_IN: MarketProfile(
        code=MARKET_IN,
        label="Indian Market",
        title="HMAxEMA Stock Scanner — Indian Market",
        timezone="Asia/Kolkata",
        currency="₹",
        default_index_symbol="NSEI",
        hero_symbol="^NSEI",
        hero_label="NIFTY 50",
        default_universe="NIFTY 50",
        default_backtest_universe="nifty50",
        backtest_universes={
            "nifty50": "NIFTY 50",
            "nifty500": "NIFTY 500",
            "midcap100": "NIFTY MIDCAP 100",
            "fno": "FnO STOCKS",
            "all": "ALL (Combined)",
        },
        extra_indices=(
            ("^NSEBANK", "BANK NIFTY"),
            ("^BSESN", "SENSEX"),
            ("^CNXIT", "NIFTY IT"),
        ),
        price_decimals=0,
        live_universe="FULL MARKET (NSE+BSE ~5,900)",
    ),
    MARKET_US: MarketProfile(
        code=MARKET_US,
        label="US Market",
        title="HMAxEMA Stock Scanner — US Market",
        timezone="America/New_York",
        currency="$",
        default_index_symbol="GSPC",
        hero_symbol="^GSPC",
        hero_label="S&P 500",
        default_universe="S&P 500",
        default_backtest_universe="sp500",
        backtest_universes={
            "sp500": "S&P 500",
            "nasdaq100": "NASDAQ 100",
            "dow30": "DOW 30",
            "all": "ALL US (STATIC)",
        },
        extra_indices=(
            ("^IXIC", "NASDAQ"),
            ("^DJI", "DOW 30"),
            ("^RUT", "RUSSELL 2000"),
        ),
        price_decimals=2,
        live_universe="ALL US (LIVE)",
    ),
}

_ACTIVE_MARKET: str | None = None


def normalize_market(value: object) -> str:
    """Map a setting/env value to IN or US (anything unknown -> default)."""
    text = str(value or "").strip().upper()
    if text in ("US", "USA", "UNITED STATES"):
        return MARKET_US
    return MARKET_IN


def get_market() -> str:
    if _ACTIVE_MARKET is not None:
        return _ACTIVE_MARKET
    return normalize_market(os.environ.get("SCANNER_MARKET", DEFAULT_MARKET))


def set_market(value: object) -> str:
    global _ACTIVE_MARKET
    _ACTIVE_MARKET = normalize_market(value)
    return _ACTIVE_MARKET


def reset_market() -> None:
    """Clear the explicit override so env/default decides (used by tests)."""
    global _ACTIVE_MARKET
    _ACTIVE_MARKET = None


def is_us() -> bool:
    return get_market() == MARKET_US


def profile(market: str | None = None) -> MarketProfile:
    return PROFILES[normalize_market(market if market is not None else get_market())]


def currency_symbol() -> str:
    return profile().currency


def format_price(value, *, symbol: bool = True) -> str:
    """Format a price using the active market's currency and decimals."""
    p = profile()
    try:
        num = float(value or 0)
    except (TypeError, ValueError):
        num = 0.0
    text = f"{num:,.{p.price_decimals}f}"
    return f"{p.currency}{text}" if symbol else text


def compact_number(value: float) -> str:
    """Compact currency magnitude: Indian Cr/L/k vs US B/M/k."""
    p = profile()
    a = abs(value)
    if p.code == MARKET_US:
        if a >= 1e9:
            return f"{value / 1e9:.2f}B"
        if a >= 1e6:
            return f"{value / 1e6:.2f}M"
        if a >= 1e3:
            return f"{value / 1e3:.1f}k"
        return f"{value:.0f}"
    if a >= 1e7:
        return f"{value / 1e7:.2f}Cr"
    if a >= 1e5:
        return f"{value / 1e5:.1f}L"
    if a >= 1e3:
        return f"{value / 1e3:.0f}k"
    return f"{value:.0f}"
