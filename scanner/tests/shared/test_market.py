"""Tests for the shared India/US market profile and per-market branches."""

import json
from unittest.mock import patch

import numpy as np
import pandas as pd

import scanner.api.data_providers as dp
from scanner.backend import scoring
from scanner.backend import settings_store as store
from scanner.shared.market import (
    compact_number,
    format_price,
    get_market,
    is_us,
    normalize_market,
    profile,
    reset_market,
    set_market,
)


def test_default_market_is_india(monkeypatch):
    monkeypatch.delenv("SCANNER_MARKET", raising=False)
    reset_market()
    assert get_market() == "IN"
    assert is_us() is False
    p = profile()
    assert p.currency == "₹"
    assert p.timezone == "Asia/Kolkata"
    assert p.default_index_symbol == "NSEI"
    assert p.default_universe == "NIFTY 50"
    assert format_price(2500) == "₹2,500"


def test_us_profile_and_env_fallback(monkeypatch):
    monkeypatch.setenv("SCANNER_MARKET", "us")
    reset_market()
    assert get_market() == "US"
    assert is_us() is True
    p = profile()
    assert p.currency == "$"
    assert p.timezone == "America/New_York"
    assert p.default_index_symbol == "GSPC"
    assert p.hero_symbol == "^GSPC"
    assert p.default_universe == "S&P 500"
    assert p.default_backtest_universe == "sp500"
    assert "US Market" in p.title
    assert format_price(240.5) == "$240.50"
    assert compact_number(2.5e9) == "2.50B"
    assert compact_number(3.5e6) == "3.50M"


def test_normalize_market_unknown_values_default_to_india():
    assert normalize_market("US") == "US"
    assert normalize_market(" usa ") == "US"
    assert normalize_market("IN") == "IN"
    assert normalize_market(None) == "IN"
    assert normalize_market("eu") == "IN"


def test_set_market_returns_normalized_code():
    assert set_market("us") == "US"
    assert get_market() == "US"
    assert set_market("bogus") == "IN"


class TestYahooSymbolsUS:
    def test_share_class_and_index_symbols(self, monkeypatch):
        from scanner.api.yahoo_symbol import to_yahoo_symbol, yf_quote_variants

        set_market("US")
        assert to_yahoo_symbol("BRK.B") == "BRK-B"
        assert to_yahoo_symbol("BRK/B") == "BRK-B"
        assert to_yahoo_symbol("bf.b") == "BF-B"
        assert to_yahoo_symbol("aapl") == "AAPL"
        assert to_yahoo_symbol("^GSPC") == "^GSPC"
        assert yf_quote_variants("AAPL") == ["AAPL"]
        assert yf_quote_variants("AAPL", "500325") == ["AAPL"]
        assert yf_quote_variants("^GSPC") == ["^GSPC"]
        assert yf_quote_variants("") == []

    def test_india_variants_still_add_suffixes(self):
        from scanner.api.yahoo_symbol import yf_quote_variants

        set_market("IN")
        assert yf_quote_variants("RELIANCE") == ["RELIANCE.NS", "RELIANCE.BO"]


class TestUniversesUS:
    def test_us_universe_map_and_static_seeds(self):
        from scanner.shared.universes import (
            ALL_STATIC,
            DOW_30,
            NASDAQ_100,
            SECTOR_MAP,
            SP_500,
            UNIVERSES,
        )

        set_market("US")
        assert UNIVERSES["S&P 500"] is SP_500
        assert UNIVERSES["NASDAQ 100"] is NASDAQ_100
        assert UNIVERSES["DOW 30"] is DOW_30
        assert "BRK-B" in SP_500 and "BF-B" in SP_500
        assert ALL_STATIC == sorted(set(SP_500) | set(NASDAQ_100) | set(DOW_30))
        assert set(SP_500) <= set(SECTOR_MAP)
        assert "AAPL" in ALL_STATIC

    def test_us_get_universe_case_insensitive_and_live_fallback(self, monkeypatch):
        from scanner.shared.universes import ALL_STATIC, SP_500, UNIVERSES, get_universe

        set_market("US")
        assert get_universe("S&P 500") == SP_500
        assert get_universe("s&p 500") == SP_500
        assert get_universe("NASDAQ 100")
        assert get_universe("unknown universe") == []

        # Live list is used when it has enough symbols.
        # Import through sys.modules: earlier tests using patch.dict on
        # sys.modules can leave a package attribute pointing at an evicted module.
        import importlib

        sf = importlib.import_module("scanner.api.symbol_fetcher")
        live = ["AAPL", "MSFT", "NVDA"] * 200
        monkeypatch.setitem(UNIVERSES, "ALL US (LIVE)", list(ALL_STATIC))
        monkeypatch.setattr(sf, "fetch_us_all", lambda: live)
        assert get_universe("ALL US (LIVE)") == live

        # Tiny live result and failures fall back to statics.
        monkeypatch.setitem(UNIVERSES, "ALL US (LIVE)", list(ALL_STATIC))
        monkeypatch.setattr(sf, "fetch_us_all", lambda: ["AAPL"])
        assert get_universe("all") == ALL_STATIC

        def boom():
            raise RuntimeError("network down")

        monkeypatch.setitem(UNIVERSES, "ALL US (LIVE)", list(ALL_STATIC))
        monkeypatch.setattr(sf, "fetch_us_all", boom)
        assert get_universe("ALL US (LIVE)") == ALL_STATIC

    def test_india_universe_map_unchanged(self):
        from scanner.shared.universes import NIFTY_50, UNIVERSES

        set_market("IN")
        assert UNIVERSES["NIFTY 50"] is NIFTY_50
        assert "RELIANCE" in UNIVERSES["NIFTY 50"]
        assert "S&P 500" not in UNIVERSES


def test_watchlist_parser_us_share_classes():
    from scanner.ui.ui_kit import parse_watchlist_text

    set_market("US")
    text = "Ticker,Price\nAAPL,250\nmsft\nBRK.B\nBRK/B\n"
    assert parse_watchlist_text(text) == ["AAPL", "MSFT", "BRK-B"]


def test_apply_market_switch_resets_defaults_and_persists():
    settings = store.load_settings()
    assert settings["market"] == "IN"
    assert get_market() == "IN"

    store.apply_market_switch(settings, "US")
    store.save_settings(settings)

    # Clear explicit override to prove load_settings restores US from storage.
    set_market("IN")
    loaded = store.load_settings()
    assert loaded["market"] == "US"
    assert loaded["index_symbol"] == "GSPC"
    assert loaded["universe"] == "S&P 500"
    assert get_market() == "US"

    store.apply_market_switch(loaded, "IN")
    store.save_settings(loaded)
    assert store.load_settings()["universe"] == "NIFTY 50"


def test_scan_history_is_tagged_and_filtered_by_market(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "RESULTS_FILE", str(tmp_path / "last_results.json"))

    set_market("IN")
    store.save_results([{"ticker": "RELIANCE"}])
    set_market("US")
    store.save_results([{"ticker": "AAPL"}])

    assert [s["market"] for s in store.list_scans()] == ["US"]
    assert [s["market"] for s in store.list_scans(market="IN")] == ["IN"]
    assert store.load_results() == [{"ticker": "AAPL"}]

    set_market("IN")
    assert store.load_results() == [{"ticker": "RELIANCE"}]


def test_legacy_last_results_only_imported_for_india(tmp_path, monkeypatch):
    results_file = tmp_path / "last_results.json"
    results_file.write_text(json.dumps([{"ticker": "LEGACY"}]), encoding="utf-8")
    monkeypatch.setattr(store, "RESULTS_FILE", str(results_file))

    set_market("US")
    assert store.load_results() == []
    set_market("IN")
    assert store.load_results() == [{"ticker": "LEGACY"}]


def test_api_key_registry_and_setup_include_sec_edgar():
    from scanner import setup_api_keys

    assert "SEC_EDGAR_EMAIL" in store.API_KEY_NAMES
    assert "SEC_EDGAR_USER_AGENT" in store.API_KEY_NAMES
    assert "FINNHUB_API_KEY" in store.API_KEY_NAMES
    assert "EODHD_API_KEY" in store.API_KEY_NAMES
    status = setup_api_keys.get_current_status()
    assert "SEC_EDGAR_EMAIL" in status


def _make_ohlcv(n=60):
    dates = pd.bdate_range("2024-01-01", periods=n)
    close = 100 + np.arange(n, dtype=float)
    return pd.DataFrame(
        {
            "open": close,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": np.full(n, 1000),
        },
        index=dates,
    )


def test_us_fundamentals_chain_starts_with_sec_edgar(monkeypatch):
    set_market("US")
    complete = {
        "pe_ratio": 15.0,
        "eps_growth": 8.0,
        "rev_growth": 9.0,
        "roe": 20.0,
    }
    calls = []
    monkeypatch.setattr(
        dp,
        "_fetch_fundamentals_sec_edgar",
        lambda t: calls.append("sec_edgar") or complete,
    )
    for name in (
        "_fetch_fundamentals_finnhub",
        "_fetch_fundamentals_alpha_vantage",
        "_fetch_fundamentals_yfinance",
        "_fetch_fundamentals_screener",
        "_fetch_fundamentals_marketlens",
        "_fetch_fundamentals_nselib",
    ):
        monkeypatch.setattr(dp, name, lambda t, _n=name: calls.append(_n) or None)

    provider = dp.DataProvider(use_cache=False)
    assert provider.fetch_fundamentals("AAPL") == complete
    assert calls == ["sec_edgar"]
    assert provider.last_provider == "sec_edgar"


def test_us_ohlcv_chain_skips_india_providers(monkeypatch):
    set_market("US")
    df = _make_ohlcv()
    calls = []
    monkeypatch.setattr(dp, "_fetch_yfinance", lambda t, p: calls.append("yf") or None)
    monkeypatch.setattr(
        dp, "_fetch_twelvedata", lambda t, p, **k: calls.append("tw") or df
    )
    for name in (
        "_fetch_jugaad",
        "_fetch_nselib",
        "_fetch_alphavantage_ohlcv",
        "_fetch_eodhd",
        "_fetch_marketlens_price",
    ):
        monkeypatch.setattr(dp, name, lambda *a, _n=name, **k: calls.append(_n) or None)

    provider = dp.DataProvider(use_cache=False)
    assert provider.fetch_stock("AAPL", "1y") is df
    assert calls == ["yf", "tw"]
    assert provider.last_provider == "twelvedata"


def test_us_index_chain_uses_only_yfinance(monkeypatch):
    set_market("US")
    calls = []
    monkeypatch.setattr(
        dp, "_fetch_yfinance_index", lambda t, p: calls.append("yf") or None
    )
    monkeypatch.setattr(
        dp, "_fetch_jugaad_index", lambda t, p: calls.append("jugaad") or None
    )
    monkeypatch.setattr(
        dp, "_fetch_marketlens_index", lambda t, p: calls.append("ml") or None
    )
    provider = dp.DataProvider(use_cache=False)
    assert provider.fetch_index("^GSPC") is None
    assert calls == ["yf"]


def test_us_institutional_scoring_ignores_fii_dii_and_delivery():
    flows = {
        "_fii_is_buying": True,
        "_dii_is_buying": True,
        "_delivery_pct": 60.0,
        "_sentiment_score": 0.5,
        "_insider_score": 0.4,
    }
    set_market("IN")
    assert scoring._score_institutional(flows) == 3.0
    set_market("US")
    assert scoring._score_institutional(flows) == 1.0


def test_us_report_uses_dollar_formatting_and_hides_fii_controls():
    from scanner.backend.report import generate_html_report

    set_market("US")
    result = {
        "ticker": "AAPL",
        "total": 65.0,
        "trend": 10.0,
        "momentum": 8.0,
        "rsi": 6.0,
        "macd": 5.0,
        "stoch": 4.0,
        "obv": 3.0,
        "volume": 7.0,
        "rel_str": 6.0,
        "volatility": 5.0,
        "fundamentals": 10.0,
        "ma_bullish": True,
        "close_above_both_ma": True,
        "ma_crossed_above": False,
        "crossover_bars_ago": -1,
        "above_poc": True,
        "vp_poc": 240.0,
        "close": 2500.0,
        "trend_dir": "Bull",
        "trend_color": "bull",
        "rsi_val": 55.0,
        "adx_val": 30.0,
        "pc1m": 3.5,
        "pc3m": 8.2,
        "volat_stat": "Medium",
        "is_sideways": False,
        "sideways_reasons": [],
        "combined_rating": "GOOD",
        "entry_signal": True,
        "weekly_entry_signal": False,
    }
    with patch(
        "scanner.api.indian_market.fetch_fii_dii_history", lambda *a, **k: None
    ):
        html = generate_html_report(
            [result], fetch_news=False, meta=["S&P 500", "Daily"]
        )
    assert "$2,500.00" in html
    assert "Hide stocks below $100" in html
    assert "Show stocks with FII/DII data" not in html
    assert "<span>S&amp;P 500</span>" in html
    assert "Institutional Positioning" not in html
