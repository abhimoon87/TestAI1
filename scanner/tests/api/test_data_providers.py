"""Unit tests for scanner.api.data_providers — DataProvider class and fallback logic.

All external API calls (yfinance, jugaad, nselib, finnhub, alpha_vantage)
are mocked so tests run fast and offline.
"""

import json
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

import scanner.api.data_providers as dp_mod
from scanner.api.data_providers import (
    DataProvider,
    _cache_key,
    _fetch_fundamentals_screener,
    _fetch_fundamentals_yfinance,
    _fetch_yfinance,
    _fetch_yfinance_index,
    _get_cached,
    _set_cached,
    cache_health,
    prune_stale_cache,
)

# ── Helpers ────────────────────────────────────────────────────────────────


def _make_ohlcv(n=200):
    """Create a realistic OHLCV DataFrame."""
    dates = pd.bdate_range("2024-01-01", periods=n)
    rng = np.random.RandomState(42)
    close = 500 + np.cumsum(rng.randn(n) * 2)
    return pd.DataFrame(
        {
            "open": close + rng.randn(n),
            "high": close + np.abs(rng.randn(n)) * 2,
            "low": close - np.abs(rng.randn(n)) * 2,
            "close": close,
            "volume": (rng.rand(n) * 1e6 + 5e5).astype(int),
        },
        index=dates,
    )


def _make_yf_history(n=200):
    """Simulate yfinance.Ticker.history() return value."""
    df = _make_ohlcv(n)
    df.columns = ["Open", "High", "Low", "Close", "Volume"]
    return df


# ══════════════════════════════════════════════════════════════════════════════
# Cache functions
# ══════════════════════════════════════════════════════════════════════════════


class TestCacheKey:
    def test_deterministic(self):
        """Same inputs should produce same key."""
        k1 = _cache_key("RELIANCE", "1y", "cache")
        k2 = _cache_key("RELIANCE", "1y", "cache")
        assert k1 == k2

    def test_different_tickers(self):
        """Different tickers should produce different keys."""
        k1 = _cache_key("RELIANCE", "1y", "cache")
        k2 = _cache_key("TCS", "1y", "cache")
        assert k1 != k2

    def test_different_periods(self):
        k1 = _cache_key("RELIANCE", "1y", "cache")
        k2 = _cache_key("RELIANCE", "2y", "cache")
        assert k1 != k2


class TestCacheRoundTrip:
    def test_set_then_get(self, tmp_path):
        """Writing to cache and reading back should return the same data."""
        with patch("scanner.api.data_providers.CACHE_DIR", str(tmp_path)):
            df = _make_ohlcv(50)
            _set_cached("TEST", "1y", "test_cache", df)
            result = _get_cached("TEST", "1y", "test_cache")

        assert result is not None
        # _set_cached stores a normalized frame; freq metadata is dropped.
        pd.testing.assert_frame_equal(
            result, dp_mod._normalize_daily_index(df), check_freq=False
        )

    def test_expired_cache_returns_none(self, tmp_path):
        """Cache older than TTL should return None."""
        with patch("scanner.api.data_providers.CACHE_DIR", str(tmp_path)):
            df = _make_ohlcv(50)
            _set_cached("TEST", "1y", "test_cache", df)

            # Backdate the db row's expiry to 5 hours ago
            from scanner.shared import db

            key = _cache_key("TEST", "1y", "test_cache")
            db.get_conn().execute(
                "UPDATE price_cache SET expires = ? WHERE cache_key = ?",
                (time.time() - 5 * 3600, key),
            )

            result = _get_cached("TEST", "1y", "test_cache")

        assert result is None

    def test_missing_cache_returns_none(self, tmp_path):
        """Non-existent cache should return None."""
        with patch("scanner.api.data_providers.CACHE_DIR", str(tmp_path)):
            result = _get_cached("NONEXISTENT", "1y", "cache")
        assert result is None


# ══════════════════════════════════════════════════════════════════════════════
# yfinance fetch functions (mocked)
# ══════════════════════════════════════════════════════════════════════════════


class TestFetchYfinance:
    def test_returns_normalized_dataframe(self):
        """_fetch_yfinance should return lowercase-named OHLCV DataFrame."""
        mock_yf = MagicMock()
        mock_ticker = MagicMock()
        mock_ticker.history.return_value = _make_yf_history(200)
        mock_yf.Ticker.return_value = mock_ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = _fetch_yfinance("RELIANCE", "1y")

        assert result is not None
        assert list(result.columns) == ["open", "high", "low", "close", "volume"]
        assert len(result) >= 50

    def test_returns_none_on_empty(self):
        mock_yf = MagicMock()
        mock_ticker = MagicMock()
        mock_ticker.history.return_value = pd.DataFrame()
        mock_yf.Ticker.return_value = mock_ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = _fetch_yfinance("INVALID", "1y")

        assert result is None

    def test_adds_ns_suffix(self):
        """Ticker should have .NS suffix added."""
        mock_yf = MagicMock()
        mock_ticker = MagicMock()
        mock_ticker.history.return_value = _make_yf_history(200)
        mock_yf.Ticker.return_value = mock_ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            _fetch_yfinance("RELIANCE", "1y")

        mock_yf.Ticker.assert_called_once_with("RELIANCE.NS")

    def test_import_error_returns_none(self):
        with patch.dict("sys.modules", {"yfinance": None}):
            result = _fetch_yfinance("RELIANCE", "1y")
        assert result is None


class TestFetchYfinanceIndex:
    def test_returns_dataframe(self):
        mock_yf = MagicMock()
        mock_ticker = MagicMock()
        mock_ticker.history.return_value = _make_yf_history(200)
        mock_yf.Ticker.return_value = mock_ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = _fetch_yfinance_index("^NSEI", "1y")

        assert result is not None
        assert len(result) >= 50

    def test_no_ns_suffix_for_index(self):
        """Index tickers should NOT get .NS suffix."""
        mock_yf = MagicMock()
        mock_ticker = MagicMock()
        mock_ticker.history.return_value = _make_yf_history(200)
        mock_yf.Ticker.return_value = mock_ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            _fetch_yfinance_index("^NSEI", "1y")

        mock_yf.Ticker.assert_called_once_with("^NSEI")


class TestFetchFundamentalsYfinance:
    def test_returns_fundamentals_dict(self):
        mock_yf = MagicMock()
        mock_ticker = MagicMock()
        mock_ticker.info = {
            "trailingPE": 20.5,
            "earningsGrowth": 0.15,
            "revenueGrowth": 0.12,
            "returnOnEquity": 0.22,
        }
        mock_yf.Ticker.return_value = mock_ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = _fetch_fundamentals_yfinance("RELIANCE")

        assert result is not None
        assert result["pe_ratio"] == 20.5
        assert result["eps_growth"] == 15.0  # 0.15 * 100
        assert result["rev_growth"] == 12.0  # 0.12 * 100
        assert result["roe"] == 22.0  # 0.22 * 100

    def test_returns_none_on_empty_info(self):
        mock_yf = MagicMock()
        mock_ticker = MagicMock()
        mock_ticker.info = {}
        mock_yf.Ticker.return_value = mock_ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = _fetch_fundamentals_yfinance("INVALID")

        assert result is None

    def test_handles_none_values(self):
        """Fields that are None should remain None."""
        mock_yf = MagicMock()
        mock_ticker = MagicMock()
        mock_ticker.info = {"trailingPE": 15.0}
        mock_yf.Ticker.return_value = mock_ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = _fetch_fundamentals_yfinance("RELIANCE")

        assert result["pe_ratio"] == 15.0
        assert result["eps_growth"] is None
        assert result["rev_growth"] is None
        assert result["roe"] is None

    def test_retries_bo_after_ns_miss(self):
        calls = []
        mock_yf = MagicMock()

        def _ticker(sym):
            calls.append(sym)
            t = MagicMock()
            t.info = {} if sym.endswith(".NS") else {"trailingPE": 18.0}
            return t

        mock_yf.Ticker.side_effect = _ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = _fetch_fundamentals_yfinance("ZQDP")

        assert calls == ["ZQDP.NS", "ZQDP.BO"]
        assert result["pe_ratio"] == 18.0

    def test_suffixed_ticker_not_double_suffixed(self):
        mock_yf = MagicMock()
        mock_ticker = MagicMock()
        mock_ticker.info = {"trailingPE": 20.5}
        mock_yf.Ticker.return_value = mock_ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            _fetch_fundamentals_yfinance("RELIANCE.NS")

        mock_yf.Ticker.assert_called_once_with("RELIANCE.NS")

    def test_rate_limit_waits_and_retries(self):
        """A 429 during .info waits 2s then 4s and retries instead of failing."""
        outcomes = [
            Exception("429 Too Many Requests"),
            Exception("Too Many Requests"),
            {"trailingPE": 20.0, "returnOnEquity": 0.25},
        ]

        class _Ticker:
            def __init__(self, *_a):
                pass

            @property
            def info(self):
                outcome = outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        mock_yf = MagicMock()
        mock_yf.Ticker.side_effect = _Ticker

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch("time.sleep") as sleep:
                result = _fetch_fundamentals_yfinance("RELIANCE")

        assert result is not None
        assert result["pe_ratio"] == 20.0
        assert [c.args[0] for c in sleep.call_args_list] == [2, 4]
        assert len(outcomes) == 0  # exactly three attempts

    def test_non_rate_error_fails_fast(self):
        """Non-429 errors don't burn the scan budget on retries."""
        mock_yf = MagicMock()
        mock_yf.Ticker.side_effect = ValueError("delisted")

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch("time.sleep") as sleep:
                result = _fetch_fundamentals_yfinance("DEAD")

        assert result is None
        sleep.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# DataProvider class
# ══════════════════════════════════════════════════════════════════════════════


class TestDataProvider:
    def test_fetch_stock_uses_fallback(self):
        """When yfinance fails, should fall back to jugaad."""
        provider = DataProvider(use_cache=False)

        mock_jugaad = MagicMock(return_value=_make_ohlcv(200))
        mock_yf = MagicMock(return_value=None)

        with patch("scanner.api.data_providers._fetch_yfinance", mock_yf):
            with patch("scanner.api.data_providers._fetch_jugaad", mock_jugaad):
                result = provider.fetch_stock("RELIANCE", "1y")

        assert result is not None
        assert provider.last_provider == "jugaad"
        mock_jugaad.assert_called_once()

    def test_fetch_stock_marketlens_last_resort(self):
        """Market Lens serves only after yfinance, jugaad and nselib fail."""
        provider = DataProvider(use_cache=False)

        with patch("scanner.api.data_providers._fetch_yfinance", return_value=None):
            with patch("scanner.api.data_providers._fetch_jugaad", return_value=None):
                with patch(
                    "scanner.api.data_providers._fetch_nselib", return_value=None
                ):
                    with patch(
                        "scanner.api.data_providers._fetch_marketlens_price",
                        return_value=_make_ohlcv(200),
                    ):
                        result = provider.fetch_stock("RELIANCE", "1y")

        assert result is not None
        assert provider.last_provider == "marketlens"

    def test_fetch_stock_returns_none_all_fail(self):
        """When all providers fail, should return None."""
        provider = DataProvider(use_cache=False)

        with patch("scanner.api.data_providers._fetch_jugaad", return_value=None):
            with patch("scanner.api.data_providers._fetch_yfinance", return_value=None):
                with patch(
                    "scanner.api.data_providers._fetch_nselib", return_value=None
                ):
                    with patch(
                        "scanner.api.data_providers._fetch_marketlens_price",
                        return_value=None,
                    ):
                        result = provider.fetch_stock("INVALID", "1y")

        assert result is None
        assert provider.last_provider is None
        assert provider.last_error == "All providers failed"

    def test_fetch_stock_uses_cache(self):
        """Cache hit should bypass provider chain."""
        provider = DataProvider(use_cache=True)
        df = _make_ohlcv(200)

        with patch("scanner.api.data_providers._get_cached", return_value=df):
            result = provider.fetch_stock("RELIANCE", "1y")

        pd.testing.assert_frame_equal(result, df)
        assert provider.last_provider == "cache"

    def test_fetch_stock_caches_result(self):
        """Successful fetch should write to cache."""
        provider = DataProvider(use_cache=True)
        _make_ohlcv(200)

        mock_yf_history = _make_yf_history(200)
        mock_yf_ticker = MagicMock()
        mock_yf_ticker.history.return_value = mock_yf_history
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value = mock_yf_ticker

        with patch("scanner.api.data_providers._get_cached", return_value=None):
            with patch("scanner.api.data_providers._set_cached") as mock_set:
                with patch(
                    "scanner.api.data_providers._fetch_jugaad", return_value=None
                ):
                    with patch.dict("sys.modules", {"yfinance": mock_yf}):
                        provider.fetch_stock("RELIANCE", "1y")

        mock_set.assert_called_once()

    def test_fetch_index_fallback(self):
        """Index fetch falls to jugaad when yfinance fails, marketlens last."""
        provider = DataProvider(use_cache=False)

        mock_jugaad = MagicMock(return_value=_make_ohlcv(200))

        with patch(
            "scanner.api.data_providers._fetch_yfinance_index", return_value=None
        ):
            with patch("scanner.api.data_providers._fetch_jugaad_index", mock_jugaad):
                result = provider.fetch_index("^NSEI", "1y")

        assert result is not None
        assert provider.last_provider == "jugaad"
        mock_jugaad.assert_called_once()

    def test_fetch_index_marketlens_last(self):
        """Market Lens index quote serves only when yfinance and jugaad fail."""
        provider = DataProvider(use_cache=False)

        with patch(
            "scanner.api.data_providers._fetch_yfinance_index", return_value=None
        ):
            with patch(
                "scanner.api.data_providers._fetch_jugaad_index", return_value=None
            ):
                with patch(
                    "scanner.api.data_providers._fetch_marketlens_index",
                    return_value=_make_ohlcv(2),
                ):
                    result = provider.fetch_index("^NSEI", "1y")

        assert result is not None
        assert provider.last_provider == "marketlens"

    def test_fetch_fundamentals_fallback(self):
        """Fundamentals fetch should fall back through providers."""
        provider = DataProvider(use_cache=False)

        mock_yf_ticker = MagicMock()
        mock_yf_ticker.info = {"trailingPE": 20.0, "returnOnEquity": 0.22}
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value = mock_yf_ticker

        with patch(
            "scanner.api.data_providers._fetch_fundamentals_finnhub", return_value=None
        ):
            with patch(
                "scanner.api.data_providers._fetch_fundamentals_alpha_vantage",
                return_value=None,
            ):
                with patch(
                    "scanner.api.data_providers._fetch_fundamentals_screener",
                    return_value=None,
                ):
                    with patch(
                        "scanner.api.data_providers._fetch_fundamentals_marketlens",
                        return_value=None,
                    ):
                        with patch.dict("sys.modules", {"yfinance": mock_yf}):
                            result = provider.fetch_fundamentals("RELIANCE")

        assert result is not None
        assert result["pe_ratio"] == 20.0
        assert provider.last_provider == "yfinance"

    def test_fetch_fundamentals_all_fail(self):
        """When all fundamental providers fail, return None."""
        provider = DataProvider(use_cache=False)

        with patch(
            "scanner.api.data_providers._fetch_fundamentals_finnhub", return_value=None
        ):
            with patch(
                "scanner.api.data_providers._fetch_fundamentals_alpha_vantage",
                return_value=None,
            ):
                with patch(
                    "scanner.api.data_providers._fetch_fundamentals_screener",
                    return_value=None,
                ):
                    with patch(
                        "scanner.api.data_providers._fetch_fundamentals_yfinance",
                        return_value=None,
                    ):
                        with patch(
                            "scanner.api.data_providers._fetch_fundamentals_nselib",
                            return_value=None,
                        ):
                            with patch(
                                "scanner.api.data_providers._fetch_fundamentals_marketlens",
                                return_value=None,
                            ):
                                result = provider.fetch_fundamentals("INVALID")

        assert result is None

    def test_fetch_fundamentals_marketlens_before_nselib(self):
        """Market Lens outranks nselib (P/E only) as the yfinance fallback."""
        provider = DataProvider(use_cache=False)

        ml_mock = MagicMock(
            return_value={"pe_ratio": 10.0, "eps_growth": 5.0, "rev_growth": 6.0}
        )
        nselib_mock = MagicMock(return_value={"pe_ratio": 99.0})

        with patch(
            "scanner.api.data_providers._fetch_fundamentals_finnhub", return_value=None
        ):
            with patch(
                "scanner.api.data_providers._fetch_fundamentals_alpha_vantage",
                return_value=None,
            ):
                with patch(
                    "scanner.api.data_providers._fetch_fundamentals_screener",
                    return_value=None,
                ):
                    with patch(
                        "scanner.api.data_providers._fetch_fundamentals_yfinance",
                        return_value=None,
                    ):
                        with patch(
                            "scanner.api.data_providers._fetch_fundamentals_marketlens",
                            ml_mock,
                        ):
                            with patch(
                                "scanner.api.data_providers._fetch_fundamentals_nselib",
                                nselib_mock,
                            ):
                                result = provider.fetch_fundamentals("RELIANCE")

        assert result == {"pe_ratio": 10.0, "eps_growth": 5.0, "rev_growth": 6.0}
        assert provider.last_provider == "marketlens"
        # nselib can only add P/E, which marketlens already supplied — skipped
        nselib_mock.assert_not_called()

    def test_fetch_fundamentals_result_cached(self):
        """use_cache=True: a complete compile is cached — second fetch replays it."""
        from scanner.api.data_providers import _FUNDAMENTALS_CACHE

        _FUNDAMENTALS_CACHE.clear()
        provider = DataProvider(use_cache=True)
        complete = {
            "pe_ratio": 12.0,
            "roe": 15.0,
            "eps_growth": 8.0,
            "rev_growth": 10.0,
        }
        finnhub_mock = MagicMock(return_value=complete)

        with patch(
            "scanner.api.data_providers._fetch_fundamentals_finnhub", finnhub_mock
        ):
            first = provider.fetch_fundamentals("CACHETEST")
            second = provider.fetch_fundamentals("CACHETEST")

        assert first == second == complete
        finnhub_mock.assert_called_once()
        assert provider.last_provider == "cache"
        _FUNDAMENTALS_CACHE.clear()

    def test_fetch_fundamentals_compiles_across_sources(self):
        """Every provider fills only what's missing; the chain stops once all
        four score fields are compiled (first provider to supply a field wins)."""
        provider = DataProvider(use_cache=False)

        with patch(
            "scanner.api.data_providers._fetch_fundamentals_finnhub", return_value=None
        ):
            with patch(
                "scanner.api.data_providers._fetch_fundamentals_alpha_vantage",
                return_value=None,
            ):
                with patch(
                    "scanner.api.data_providers._fetch_fundamentals_screener",
                    return_value={"pe_ratio": 18.0, "roe": 25.0},
                ):
                    with patch(
                        "scanner.api.data_providers._fetch_fundamentals_marketlens",
                        return_value={
                            "pe_ratio": 99.0,
                            "eps_growth": 12.0,
                            "rev_growth": 15.0,
                        },
                    ):
                        with patch(
                            "scanner.api.data_providers._fetch_fundamentals_yfinance"
                        ) as mock_yf:
                            result = provider.fetch_fundamentals("MERGED")

        assert result == {
            "pe_ratio": 18.0,
            "roe": 25.0,
            "eps_growth": 12.0,
            "rev_growth": 15.0,
        }
        mock_yf.assert_not_called()  # all four compiled before yfinance
        assert provider.last_provider == "screener+marketlens"

    def test_partial_compile_not_frozen_missing_fields_retry(self):
        """A partial compile isn't cached as final: saved raws replay while
        missing fields keep retrying live until they arrive."""
        from scanner.api.data_providers import _FUNDAMENTALS_CACHE

        _FUNDAMENTALS_CACHE.clear()
        provider = DataProvider(use_cache=True)
        finnhub_mock = MagicMock(
            return_value={
                "pe_ratio": 20.0,
                "roe": 22.0,
                "eps_growth": None,
                "rev_growth": None,
            }
        )
        # marketlens fails the first compile, recovers on the second
        ml_mock = MagicMock(
            side_effect=[None, {"eps_growth": 10.0, "rev_growth": 12.0}]
        )

        with patch(
            "scanner.api.data_providers._fetch_fundamentals_finnhub", finnhub_mock
        ):
            with patch(
                "scanner.api.data_providers._fetch_fundamentals_alpha_vantage",
                return_value=None,
            ):
                with patch(
                    "scanner.api.data_providers._fetch_fundamentals_screener",
                    return_value=None,
                ):
                    with patch(
                        "scanner.api.data_providers._fetch_fundamentals_marketlens",
                        ml_mock,
                    ):
                        with patch(
                            "scanner.api.data_providers._fetch_fundamentals_yfinance",
                            return_value=None,
                        ):
                            first = provider.fetch_fundamentals("PARTIAL")
                            second = provider.fetch_fundamentals("PARTIAL")

        assert first == {"pe_ratio": 20.0, "roe": 22.0}  # partial, not frozen
        assert second == {
            "pe_ratio": 20.0,
            "roe": 22.0,
            "eps_growth": 10.0,
            "rev_growth": 12.0,
        }
        finnhub_mock.assert_called_once()  # raw saved on the first compile
        assert ml_mock.call_count == 2  # failures aren't cached — retried
        _FUNDAMENTALS_CACHE.clear()

    def test_fetch_fundamentals_screener_maps_peer_fields(self):
        """Screener.in's stock_pe/stock_roe map into the score fields."""
        from scanner.api.indian_fundamentals import PeerComparison

        peer = PeerComparison(
            ticker="RELIANCE", industry="Oil & Gas", stock_pe=22.5, stock_roe=18.0
        )
        with patch(
            "scanner.api.indian_fundamentals.fetch_peer_comparison",
            return_value=peer,
        ):
            fund = _fetch_fundamentals_screener("RELIANCE")

        assert fund == {
            "pe_ratio": 22.5,
            "eps_growth": None,
            "rev_growth": None,
            "roe": 18.0,
        }

    def test_min_bars_filter(self):
        """Stocks with < 50 bars should be rejected."""
        provider = DataProvider(use_cache=False)

        short_df = _make_ohlcv(30)  # only 30 bars

        mock_yf_ticker = MagicMock()
        mock_yf_ticker.history.return_value = short_df
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value = mock_yf_ticker

        with patch("scanner.api.data_providers._fetch_jugaad", return_value=None):
            with patch(
                "scanner.api.data_providers._fetch_marketlens_price", return_value=None
            ):
                with patch.dict("sys.modules", {"yfinance": mock_yf}):
                    result = provider.fetch_stock("SHORT", "1y")

        assert result is None

    def test_fetch_stock_provider_timeout_falls_through(self):
        """A provider exceeding provider_timeout is skipped for the next one."""
        provider = DataProvider(use_cache=False)

        slow_yf = MagicMock(side_effect=lambda: time.sleep(0.5))
        mock_jugaad = MagicMock(return_value=_make_ohlcv(200))

        with patch("scanner.api.data_providers._fetch_yfinance", slow_yf):
            with patch("scanner.api.data_providers._fetch_jugaad", mock_jugaad):
                result = provider.fetch_stock("RELIANCE", "1y", provider_timeout=0.05)

        assert result is not None
        assert provider.last_provider == "jugaad"
        slow_yf.assert_called_once()

    def test_fetch_stock_all_providers_timeout_is_bounded(self):
        """When every provider hangs, the call returns quickly instead of stalling."""
        provider = DataProvider(use_cache=False)

        def _slow():
            time.sleep(0.5)

        with patch("scanner.api.data_providers._fetch_yfinance", side_effect=_slow):
            with patch("scanner.api.data_providers._fetch_jugaad", side_effect=_slow):
                with patch(
                    "scanner.api.data_providers._fetch_nselib", side_effect=_slow
                ):
                    with patch(
                        "scanner.api.data_providers._fetch_marketlens_price",
                        side_effect=_slow,
                    ):
                        start = time.time()
                        result = provider.fetch_stock(
                            "SLOW", "1y", provider_timeout=0.03
                        )
                        elapsed = time.time() - start

        assert result is None
        assert elapsed < 0.3  # bounded by 4 × 0.03s, not ~2.0s of sleeps

    def test_fetch_stock_skips_yfinance(self):
        """skip=('yfinance',) should exclude yfinance from the chain."""
        provider = DataProvider(use_cache=False)

        with patch("scanner.api.data_providers._fetch_jugaad", return_value=None):
            with patch("scanner.api.data_providers._fetch_nselib", return_value=None):
                with patch(
                    "scanner.api.data_providers._fetch_marketlens_price",
                    return_value=None,
                ):
                    with patch("scanner.api.data_providers._fetch_yfinance") as mock_yf:
                        result = provider.fetch_stock(
                            "RELIANCE", "1y", skip=("yfinance",)
                        )

        assert result is None
        mock_yf.assert_not_called()

    def test_fetch_stock_skips_jugaad(self):
        """skip=('jugaad',) should skip jugaad and let yfinance serve data."""
        provider = DataProvider(use_cache=False)

        mock_yf_ticker = MagicMock()
        mock_yf_ticker.history.return_value = _make_yf_history(200)
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value = mock_yf_ticker

        with patch("scanner.api.data_providers._fetch_jugaad") as mock_jugaad:
            with patch.dict("sys.modules", {"yfinance": mock_yf}):
                result = provider.fetch_stock("RELIANCE", "1y", skip=("jugaad",))

        assert result is not None
        assert provider.last_provider == "yfinance"
        mock_jugaad.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# prune_stale_cache — day-keyed entries from previous days are unreachable
# ══════════════════════════════════════════════════════════════════════════════


class TestPruneStaleCache:
    """Previous-day cache entries (never readable again) are swept."""

    @staticmethod
    def _write_entry(d, name, when):
        import os

        from scanner.tests.conftest import safe_to_parquet

        safe_to_parquet(
            pd.DataFrame({"close": [1.0, 2.0]}),
            os.path.join(str(d), name + ".parquet"),
            index=False,
        )
        with open(os.path.join(str(d), name + ".meta"), "w") as f:
            json.dump({"timestamp": when, "rows": 2}, f)

    def _reset(self, tmp_path, monkeypatch):
        monkeypatch.setattr("scanner.api.data_providers.CACHE_DIR", str(tmp_path))
        monkeypatch.setattr("scanner.api.data_providers._last_prune_ts", 0.0)

    def test_removes_previous_day_entries_only(self, tmp_path, monkeypatch):
        self._reset(tmp_path, monkeypatch)
        fresh = datetime.now().isoformat()
        stale = (datetime.now() - timedelta(days=1)).isoformat()
        self._write_entry(tmp_path, "old1", stale)
        self._write_entry(tmp_path, "old2", stale)
        self._write_entry(tmp_path, "fresh", fresh)

        removed = prune_stale_cache()

        assert removed == 2
        assert not (tmp_path / "old1.parquet").exists()
        assert not (tmp_path / "old1.meta").exists()
        assert not (tmp_path / "old2.parquet").exists()
        assert (tmp_path / "fresh.parquet").exists()
        assert (tmp_path / "fresh.meta").exists()

    def test_rate_limit_skips_second_call_without_force(self, tmp_path, monkeypatch):
        self._reset(tmp_path, monkeypatch)
        self._write_entry(
            tmp_path, "old", (datetime.now() - timedelta(days=1)).isoformat()
        )
        assert prune_stale_cache() == 1

        # A second sweep within the interval is a no-op (rate-limited)...
        self._write_entry(
            tmp_path, "older", (datetime.now() - timedelta(days=2)).isoformat()
        )
        assert prune_stale_cache() == 0
        assert (tmp_path / "older.parquet").exists()

        # ...unless forced.
        assert prune_stale_cache(force=True) == 1
        assert not (tmp_path / "older.parquet").exists()

    def test_corrupt_meta_is_left_alone(self, tmp_path, monkeypatch):
        self._reset(tmp_path, monkeypatch)
        self._write_entry(tmp_path, "odd", "not-a-timestamp")
        with open(tmp_path / "odd.meta", "w") as f:
            f.write("{not valid json")

        assert prune_stale_cache() == 0
        assert (tmp_path / "odd.parquet").exists()  # conservative: untouched
        assert (tmp_path / "odd.meta").exists()

    def test_empty_dir_is_safe(self, tmp_path, monkeypatch):
        self._reset(tmp_path, monkeypatch)
        assert prune_stale_cache() == 0


class TestPriceCacheRowCap:
    """The row cap bounds price_cache growth beyond the TTL sweep.

    TTL alone only removes *expired* rows, so a full-market scan's ~2.4k
    parquet rows (~47 KB each) kept every overlapping 4h generation alive and
    the file only ever grew. The cap keeps the newest N by expiry.
    """

    @staticmethod
    def _seed(count, base_expiry, prefix="k"):
        from scanner.shared import db

        conn = db.get_conn()
        for i in range(count):
            conn.execute(
                "INSERT INTO price_cache (cache_key, payload, expires)"
                " VALUES (?, ?, ?)",
                (f"{prefix}{i:05d}", b"x", base_expiry + i),
            )
        return count

    def test_cap_trims_to_max_rows_keeping_newest(self, monkeypatch):
        from scanner.api import data_providers
        from scanner.shared import db

        monkeypatch.setattr(data_providers, "PRICE_CACHE_MAX_ROWS", 10)
        monkeypatch.setattr(data_providers, "_last_prune_ts", 0.0)
        now = time.time()
        self._seed(25, now + 3600)  # all still live

        assert prune_stale_cache(force=True) == 15

        rows = (
            db.get_conn()
            .execute("SELECT cache_key FROM price_cache ORDER BY expires DESC")
            .fetchall()
        )
        assert len(rows) == 10
        # The survivors are the 10 newest by expiry.
        assert [r["cache_key"] for r in rows] == [
            f"k{i:05d}" for i in range(24, 14, -1)
        ]

    def test_cap_is_a_noop_below_the_limit(self, monkeypatch):
        from scanner.api import data_providers
        from scanner.shared import db

        monkeypatch.setattr(data_providers, "PRICE_CACHE_MAX_ROWS", 10)
        monkeypatch.setattr(data_providers, "_last_prune_ts", 0.0)
        self._seed(4, time.time() + 3600)

        assert prune_stale_cache(force=True) == 0
        n = db.get_conn().execute("SELECT COUNT(*) FROM price_cache").fetchone()[0]
        assert n == 4

    def test_expiry_sweep_still_runs_alongside_the_cap(self, monkeypatch):
        """Both halves of the sweep apply: expiry delete, then the cap."""
        from scanner.api import data_providers
        from scanner.shared import db

        monkeypatch.setattr(data_providers, "PRICE_CACHE_MAX_ROWS", 4)
        monkeypatch.setattr(data_providers, "_last_prune_ts", 0.0)
        now = time.time()
        # 3 already expired, 6 live -> expiry takes 3, cap trims 6 down to 4.
        self._seed(3, now - 7200, prefix="old")
        self._seed(6, now + 3600, prefix="new")

        removed = prune_stale_cache(force=True)

        assert removed == 5  # 3 expired + 2 over the cap of 4
        remaining = (
            db.get_conn().execute("SELECT COUNT(*) FROM price_cache").fetchone()[0]
        )
        assert remaining == 4
        # No expired row survived the sweep.
        stale = (
            db.get_conn()
            .execute("SELECT COUNT(*) FROM price_cache WHERE expires <= ?", (now,))
            .fetchone()[0]
        )
        assert stale == 0

    def test_default_cap_covers_a_full_market_generation(self):
        """The shipped default must not truncate a single full-market scan."""
        from scanner.api.data_providers import PRICE_CACHE_MAX_ROWS

        # A full-market scan writes ~2,400 rows; the cap needs headroom so a
        # second concurrent scan is not evicted, but must stay well under the
        # ~2.4k rows per 4h generation times several overlapping windows.
        assert PRICE_CACHE_MAX_ROWS >= 2500
        assert PRICE_CACHE_MAX_ROWS <= 20000

    @staticmethod
    def _spy_vacuum(monkeypatch, db, fail=False):
        """Record (or fail) VACUUM statements via the shared connection.

        ``sqlite3.Connection.execute`` is a read-only C attribute, so the
        connection is wrapped in a thin proxy that the module keeps using.
        """
        calls = []
        conn = db.get_conn()
        real_execute = conn.execute

        def spy(sql, *a, **kw):
            if sql.strip().upper().startswith("VACUUM"):
                calls.append(sql)
                if fail:
                    raise db.sqlite3.OperationalError("database is locked")
            return real_execute(sql, *a, **kw)

        class _Proxy:
            def execute(self, sql, *a, **kw):
                return spy(sql, *a, **kw)

            def __getattr__(self, name):
                return getattr(conn, name)

        monkeypatch.setattr(db, "get_conn", lambda *a, **kw: _Proxy())
        return calls

    def test_vacuum_is_skipped_below_the_slack_gate(self, monkeypatch):
        """A prune that frees little must not rewrite the whole db file.

        VACUUM is the only thing that returns space to the OS here, but it
        rewrites every page — so it is gated on real slack.
        """
        from scanner.api import data_providers
        from scanner.shared import db

        monkeypatch.setattr(data_providers, "PRICE_CACHE_MAX_ROWS", 10)
        monkeypatch.setattr(data_providers, "_last_prune_ts", 0.0)
        # Gate far above any slack a small test db can accumulate.
        monkeypatch.setattr(data_providers, "VACUUM_SLACK_MB", 1e9)
        self._seed(20, time.time() + 3600)
        calls = self._spy_vacuum(monkeypatch, db)

        prune_stale_cache(force=True)

        assert calls == [], "VACUUM must not run below the slack gate"

    def test_vacuum_runs_when_slack_exceeds_the_gate(self, monkeypatch):
        """Once enough pages are free, the prune reclaims them."""
        from scanner.api import data_providers
        from scanner.shared import db

        monkeypatch.setattr(data_providers, "PRICE_CACHE_MAX_ROWS", 10)
        monkeypatch.setattr(data_providers, "_last_prune_ts", 0.0)
        # Zero gate so any real slack triggers the reclaim path.
        monkeypatch.setattr(data_providers, "VACUUM_SLACK_MB", 0.0)
        self._seed(400, time.time() + 3600)
        calls = self._spy_vacuum(monkeypatch, db)

        prune_stale_cache(force=True)

        assert len(calls) == 1, "expected exactly one VACUUM after a big trim"
        n = db.get_conn().execute("SELECT COUNT(*) FROM price_cache").fetchone()[0]
        assert n == 10  # trim still applied

    def test_vacuum_failure_does_not_break_the_prune(self, monkeypatch):
        """A VACUUM error (locked db, disk full) must not lose the trim."""
        from scanner.api import data_providers
        from scanner.shared import db

        monkeypatch.setattr(data_providers, "PRICE_CACHE_MAX_ROWS", 10)
        monkeypatch.setattr(data_providers, "_last_prune_ts", 0.0)
        monkeypatch.setattr(data_providers, "VACUUM_SLACK_MB", 0.0)
        self._seed(20, time.time() + 3600)
        self._spy_vacuum(monkeypatch, db, fail=True)

        # The sweep still reports its removals rather than raising.
        assert prune_stale_cache(force=True) == 10
        n = db.get_conn().execute("SELECT COUNT(*) FROM price_cache").fetchone()[0]
        assert n == 10


class TestCacheHealth:
    """cache_health reports reachable-fresh vs unreachable-stale counts."""

    def _reset(self, tmp_path, monkeypatch):
        monkeypatch.setattr("scanner.api.data_providers.CACHE_DIR", str(tmp_path))
        monkeypatch.setattr("scanner.api.data_providers._last_prune_ts", 0.0)

    def test_counts_fresh_and_stale(self, tmp_path, monkeypatch):
        self._reset(tmp_path, monkeypatch)
        from scanner.shared import db

        now = time.time()
        for name, expires in [
            ("a", now + 3600),
            ("b", now + 3600),
            ("c", now - 3600),
        ]:
            db.get_conn().execute(
                "INSERT INTO price_cache (cache_key, payload, expires)"
                " VALUES (?, ?, ?)",
                (name, b"ignored", expires),
            )

        h = cache_health()
        assert h["price_entries"] == 3
        assert h["stale_entries"] == 1

    def test_empty_dir_and_last_prune_stamp(self, tmp_path, monkeypatch):
        self._reset(tmp_path, monkeypatch)
        assert cache_health() == {
            "price_entries": 0,
            "stale_entries": 0,
            "last_prune": "",
        }
        prune_stale_cache()  # records the sweep time
        h = cache_health()
        assert h["last_prune"] != ""  # ISO stamp of the in-process prune


class TestApiKeyPrecedence:
    """Env vars override api_config.json (README + load_api_config contract)."""

    def _config(self, tmp_path, monkeypatch):
        cfg = tmp_path / "api_config.json"
        cfg.write_text(json.dumps({"FINNHUB_API_KEY": "from-file"}))
        monkeypatch.setattr(dp_mod, "_config_file", cfg)
        monkeypatch.setattr(dp_mod, "_API_KEYS", {})
        monkeypatch.setattr(dp_mod, "_API_KEYS_MTIME", 0.0)

    def test_env_overrides_file(self, tmp_path, monkeypatch):
        self._config(tmp_path, monkeypatch)
        monkeypatch.setenv("FINNHUB_API_KEY", "from-env")
        assert dp_mod._get_api_key("FINNHUB_API_KEY") == "from-env"

    def test_file_used_when_env_missing(self, tmp_path, monkeypatch):
        self._config(tmp_path, monkeypatch)
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
        assert dp_mod._get_api_key("FINNHUB_API_KEY") == "from-file"


class TestBseScripCodeAndKeyedOhlcvFallbacks:
    """BSE scrip-code yfinance variant + optional free-tier API-key OHLCV providers."""

    def test_fetch_yfinance_falls_back_to_bse_scrip_code(self):
        hist = _make_yf_history(60)
        seen = []

        def fake_ticker(sym):
            seen.append(sym)
            m = MagicMock()
            m.history.return_value = hist if sym == "500325.BO" else pd.DataFrame()
            return m

        mock_yf = MagicMock()
        mock_yf.Ticker.side_effect = fake_ticker
        with (
            patch.dict("sys.modules", {"yfinance": mock_yf}),
            patch(
                "scanner.api.symbol_fetcher.get_bse_scrip_code", return_value="500325"
            ),
        ):
            df = _fetch_yfinance("BSETEST", "1y")

        assert df is not None and len(df) == 60
        assert seen == ["BSETEST.NS", "BSETEST.BO", "500325.BO"]

    def test_unkeyed_ohlcv_providers_skip_without_http(self, monkeypatch):
        dp_mod._reset_provider_rate_limits()
        for k in ("TWELVE_DATA_API_KEY", "EODHD_API_KEY", "ALPHA_VANTAGE_API_KEY"):
            monkeypatch.delenv(k, raising=False)
        with (
            patch.object(dp_mod, "_get_api_key", return_value=""),
            patch("requests.get") as mock_get,
        ):
            assert dp_mod._fetch_twelvedata("RELIANCE", "1y") is None
            assert dp_mod._fetch_eodhd("RELIANCE", "1y") is None
            assert dp_mod._fetch_alphavantage_ohlcv("RELIANCE", "1y") is None
        mock_get.assert_not_called()

    def test_twelvedata_normalizes_and_trips_rate_limit(self):
        dp_mod._reset_provider_rate_limits()
        values = [
            {
                "datetime": f"2025-01-{(i % 28) + 1:02d}",
                "open": "100.0",
                "high": "105.0",
                "low": "99.0",
                "close": "103.5",
                "volume": "12345",
            }
            for i in range(60)
        ]
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"values": values}
        with (
            patch.object(
                dp_mod,
                "_get_api_key",
                side_effect=lambda k: "td_key" if k == "TWELVE_DATA_API_KEY" else "",
            ),
            patch("requests.get", return_value=ok_resp),
        ):
            df = dp_mod._fetch_twelvedata("RELIANCE", "1y")

        assert df is not None
        assert list(df.columns) == ["open", "high", "low", "close", "volume"]
        assert df.index.is_monotonic_increasing

        rl_resp = MagicMock(status_code=429)
        with (
            patch.object(dp_mod, "_get_api_key", return_value="td_key"),
            patch("requests.get", return_value=rl_resp) as mock_get,
        ):
            assert dp_mod._fetch_twelvedata("TCS", "1y") is None
            # Second call skips HTTP once circuit breaker tripped
            assert dp_mod._fetch_twelvedata("INFY", "1y") is None
            assert mock_get.call_count == 1
        dp_mod._reset_provider_rate_limits()

    def test_rate_limit_cooldown_expires(self, monkeypatch):
        dp_mod._reset_provider_rate_limits()
        now = [1000.0]
        monkeypatch.setattr(dp_mod.time, "monotonic", lambda: now[0])

        dp_mod._trip_provider_rate_limit("twelvedata")
        assert dp_mod._provider_rate_limited("twelvedata")

        now[0] += dp_mod._RATE_LIMIT_COOLDOWN_SECONDS + 1
        assert not dp_mod._provider_rate_limited("twelvedata")
        dp_mod._reset_provider_rate_limits()

    def test_eodhd_and_alphavantage_normalize_and_respect_order(self):
        dp_mod._reset_provider_rate_limits()
        dates = pd.bdate_range("2025-01-01", periods=60)
        eod_rows = [
            {
                "date": d.strftime("%Y-%m-%d"),
                "open": 100,
                "high": 102,
                "low": 98,
                "close": 101,
                "volume": 5000,
            }
            for d in dates
        ]
        eod_resp = MagicMock(status_code=200)
        eod_resp.json.return_value = eod_rows
        with (
            patch.object(
                dp_mod,
                "_get_api_key",
                side_effect=lambda k: "eod_key" if k == "EODHD_API_KEY" else "",
            ),
            patch("requests.get", return_value=eod_resp),
        ):
            df_eod = dp_mod._fetch_eodhd("BSETEST", "1y")
        assert df_eod is not None and len(df_eod) == 60

        av_ts = {
            d.strftime("%Y-%m-%d"): {
                "1. open": "100",
                "2. high": "102",
                "3. low": "98",
                "4. close": "101",
                "5. volume": "5000",
            }
            for d in pd.bdate_range(end=pd.Timestamp.today(), periods=60)
        }
        av_resp = MagicMock(status_code=200)
        av_resp.json.return_value = {"Time Series (Daily)": av_ts}
        with (
            patch.object(
                dp_mod,
                "_get_api_key",
                side_effect=lambda k: "av_key" if k == "ALPHA_VANTAGE_API_KEY" else "",
            ),
            patch("requests.get", return_value=av_resp),
        ):
            df_av = dp_mod._fetch_alphavantage_ohlcv("BSETEST", "1y")
        assert df_av is not None and len(df_av) >= 50

        # Verify DataProvider prefers keyed OHLCV over close-only marketlens
        provider = DataProvider(use_cache=False)
        with (
            patch.object(dp_mod, "_fetch_yfinance", return_value=None),
            patch.object(dp_mod, "_fetch_jugaad", return_value=None),
            patch.object(dp_mod, "_fetch_nselib", return_value=None),
            patch.object(dp_mod, "_fetch_twelvedata", return_value=df_eod),
            patch.object(dp_mod, "_fetch_marketlens_price") as mock_ml,
        ):
            got = provider.fetch_stock("BSETEST", "1y")
        assert got is not None
        assert provider.last_provider == "twelvedata"
        mock_ml.assert_not_called()

    def test_keyed_error_raises_and_timeout_budget_is_capped(self):
        """Non-429 keyed errors propagate; requests stay inside provider_timeout."""
        dp_mod._reset_provider_rate_limits()
        bad = MagicMock(status_code=503)
        bad.raise_for_status.side_effect = RuntimeError("503 Service Unavailable")
        with (
            patch.object(
                dp_mod,
                "_get_api_key",
                side_effect=lambda k: "td_key" if k == "TWELVE_DATA_API_KEY" else "",
            ),
            patch("requests.get", return_value=bad) as mock_get,
        ):
            with pytest.raises(dp_mod.ProviderFetchError):
                dp_mod._fetch_twelvedata("RELIANCE", "1y", timeout_cap=10)

        assert mock_get.call_count >= 1
        assert all(c.kwargs["timeout"] <= 9.5 for c in mock_get.call_args_list)

        provider = DataProvider(use_cache=False)
        seen_caps = []

        def fail_td(ticker, period, timeout_cap=None):
            seen_caps.append(timeout_cap)
            raise dp_mod.ProviderFetchError("401 Unauthorized")

        failed: list[str] = []
        with (
            patch.object(dp_mod, "_fetch_yfinance", return_value=None),
            patch.object(dp_mod, "_fetch_jugaad", return_value=None),
            patch.object(dp_mod, "_fetch_nselib", return_value=None),
            patch.object(dp_mod, "_fetch_twelvedata", side_effect=fail_td),
            patch.object(dp_mod, "_fetch_eodhd", return_value=None),
            patch.object(dp_mod, "_fetch_alphavantage_ohlcv", return_value=None),
            patch.object(dp_mod, "_fetch_marketlens_price", return_value=None),
        ):
            got = provider.fetch_stock(
                "RELIANCE", "1y", provider_timeout=5, failed_providers=failed
            )

        assert got is None
        assert seen_caps == [5]
        assert failed == ["twelvedata"]

    def test_rate_limit_skip_is_recorded_as_provider_failure(self):
        """A latched keyed provider is reported in failed_providers for callers."""
        dp_mod._reset_provider_rate_limits()
        dp_mod._trip_provider_rate_limit("eodhd")
        provider = DataProvider(use_cache=False)
        failed: list[str] = []
        with (
            patch.object(dp_mod, "_fetch_yfinance", return_value=None),
            patch.object(dp_mod, "_fetch_jugaad", return_value=None),
            patch.object(dp_mod, "_fetch_nselib", return_value=None),
            patch.object(dp_mod, "_fetch_twelvedata", return_value=None),
            patch.object(dp_mod, "_fetch_alphavantage_ohlcv", return_value=None),
            patch.object(dp_mod, "_fetch_marketlens_price", return_value=None),
        ):
            got = provider.fetch_stock("RELIANCE", "1y", failed_providers=failed)
        dp_mod._reset_provider_rate_limits()
        assert got is None
        assert failed == ["eodhd"]

    def test_symbol_not_found_returns_none_without_raising_provider_error(self):
        """Missing symbols (404 / not-found message) return None so callers can negative-cache."""
        dp_mod._reset_provider_rate_limits()

        td_missing = MagicMock(status_code=200)
        td_missing.json.return_value = {
            "code": 400,
            "message": "**symbol** not found: NOPE:BSE",
        }
        with (
            patch.object(
                dp_mod,
                "_get_api_key",
                side_effect=lambda k: "td_key" if k == "TWELVE_DATA_API_KEY" else "",
            ),
            patch("requests.get", return_value=td_missing),
        ):
            assert dp_mod._fetch_twelvedata("NOPE", "1y") is None

        eod_404 = MagicMock(status_code=404)
        with (
            patch.object(
                dp_mod,
                "_get_api_key",
                side_effect=lambda k: "eod_key" if k == "EODHD_API_KEY" else "",
            ),
            patch("requests.get", return_value=eod_404),
        ):
            assert dp_mod._fetch_eodhd("NOPE", "1y") is None

        av_missing = MagicMock(status_code=200)
        av_missing.json.return_value = {
            "Error Message": "Invalid API call. Please retry or visit the documentation."
        }
        with (
            patch.object(
                dp_mod,
                "_get_api_key",
                side_effect=lambda k: "av_key" if k == "ALPHA_VANTAGE_API_KEY" else "",
            ),
            patch("requests.get", return_value=av_missing),
        ):
            assert dp_mod._fetch_alphavantage_ohlcv("NOPE", "1y") is None

    def test_daily_quota_uses_longer_cooldown_than_minute_burst(self, monkeypatch):
        """Daily quota errors (402 / AV Information) apply daily cooldown, not 60s."""
        dp_mod._reset_provider_rate_limits()
        now = [1000.0]
        monkeypatch.setattr(dp_mod.time, "monotonic", lambda: now[0])

        eod_402 = MagicMock(status_code=402)
        with (
            patch.object(dp_mod, "_get_api_key", return_value="eod_key"),
            patch("requests.get", return_value=eod_402),
        ):
            assert dp_mod._fetch_eodhd("RELIANCE", "1y") is None

        now[0] += dp_mod._RATE_LIMIT_COOLDOWN_SECONDS + 10
        assert dp_mod._provider_rate_limited("eodhd")

        now[0] += dp_mod._DAILY_QUOTA_COOLDOWN_SECONDS
        assert not dp_mod._provider_rate_limited("eodhd")
        dp_mod._reset_provider_rate_limits()


def test_set_cached_batch_round_trips_multiple(tmp_path):
    """Batch upsert stores all entries cleanly in one transaction."""
    df1 = dp_mod._normalize_daily_index(_make_ohlcv(20))
    df2 = dp_mod._normalize_daily_index(_make_ohlcv(25))
    with patch("scanner.api.data_providers.CACHE_DIR", str(tmp_path)):
        dp_mod._set_cached_batch(
            [("AAA", "1y", "cache", df1), ("BBB", "1y", "cache", df2)],
            normalized=True,
        )
        r1 = _get_cached("AAA", "1y", "cache")
        r2 = _get_cached("BBB", "1y", "cache")
    assert r1 is not None and len(r1) == 20
    assert r2 is not None and len(r2) == 25
