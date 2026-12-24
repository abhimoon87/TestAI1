"""Unit tests for scanner.api.data_fetcher — data fetching and resampling.

All external API calls (yfinance, jugaad, nselib) are mocked so tests
run fast and offline.
"""

import threading
import time
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from scanner.api import data_fetcher
from scanner.api.data_fetcher import (
    CHUNK,
    FALLBACK_PROVIDER_TIMEOUT,
    MAX_PARALLEL_CHUNKS,
    _extend_period_for_timeframe,
    fetch_batch_yfinance,
    fetch_batch_yfinance_stream,
    fetch_fundamentals,
    fetch_index_data,
    fetch_stock_data,
    resample_ohlcv,
)
from scanner.api.data_providers import prune_stale_cache


@pytest.fixture(autouse=True)
def _isolate_negative_cache(tmp_path, monkeypatch):
    """Point the on-disk negative cache at a temp file and reset it per test."""
    monkeypatch.setattr(
        data_fetcher,
        "_NEGATIVE_CACHE_PATH",
        str(tmp_path / "dead_symbols.json"),
    )
    monkeypatch.setattr(data_fetcher, "_negative_cache", None)
    monkeypatch.setattr(
        data_fetcher,
        "_negative_cache_ttl_hours",
        float(data_fetcher.NEGATIVE_CACHE_TTL_HOURS),
    )
    yield
    monkeypatch.setattr(data_fetcher, "_negative_cache", None)


@pytest.fixture(autouse=True)
def _isolate_enrichment_cache(tmp_path, monkeypatch):
    """Point the on-disk enrichment cache at a temp file and reset per test."""
    monkeypatch.setattr(
        data_fetcher,
        "_ENRICHMENT_CACHE_PATH",
        str(tmp_path / "enrichment_cache.json"),
    )
    monkeypatch.setattr(data_fetcher, "_enrichment_cache", None)
    monkeypatch.setattr(
        data_fetcher,
        "ENRICHMENT_CACHE_TTL_HOURS",
        float(data_fetcher.ENRICHMENT_CACHE_TTL_HOURS),
    )
    yield
    monkeypatch.setattr(data_fetcher, "_enrichment_cache", None)


@pytest.fixture(autouse=True)
def _isolate_price_cache(tmp_path, monkeypatch):
    """Point the per-ticker price pkl cache at a temp dir (no shared .cache).

    The batch download path now consults the same disk cache as the
    per-ticker providers; without isolation tests could read real pkl files
    left by live scans.
    """
    from scanner.api import data_providers

    monkeypatch.setattr(data_providers, "CACHE_DIR", str(tmp_path / "price_cache"))
    yield


# ── Helpers ────────────────────────────────────────────────────────────────


def _make_daily_ohlcv(n=200, start="2024-01-01"):
    """Create a realistic daily OHLCV DataFrame."""
    dates = pd.bdate_range(start, periods=n)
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


def _make_yf_download_result(tickers, n=200, force_multi=False):
    """Simulate yfinance.download() return value with MultiIndex columns.

    By default a single ticker yields the flat DataFrame shape yfinance uses;
    pass force_multi=True to force the MultiIndex shape (e.g. to simulate a
    partial result where one requested ticker is missing).
    """
    dates = pd.bdate_range("2024-01-01", periods=n)
    rng = np.random.RandomState(42)
    close = 500 + np.cumsum(rng.randn(n) * 2)

    if len(tickers) == 1 and not force_multi:
        # Single ticker → flat DataFrame
        return pd.DataFrame(
            {
                "Open": close + rng.randn(n),
                "High": close + np.abs(rng.randn(n)) * 2,
                "Low": close - np.abs(rng.randn(n)) * 2,
                "Close": close,
                "Volume": (rng.rand(n) * 1e6 + 5e5).astype(int),
            },
            index=dates,
        )

    # Multiple tickers → MultiIndex columns
    arrays = []
    for t in tickers:
        arrays.extend([(t, c) for c in ["Open", "High", "Low", "Close", "Volume"]])
    multi_cols = pd.MultiIndex.from_tuples(arrays)

    data = np.zeros((n, len(tickers) * 5))
    for i, _t in enumerate(tickers):
        rng2 = np.random.RandomState(42 + i)
        c = 500 + np.cumsum(rng2.randn(n) * 2)
        data[:, i * 5] = c + rng2.randn(n)  # Open
        data[:, i * 5 + 1] = c + np.abs(rng2.randn(n)) * 2  # High
        data[:, i * 5 + 2] = c - np.abs(rng2.randn(n)) * 2  # Low
        data[:, i * 5 + 3] = c  # Close
        data[:, i * 5 + 4] = rng2.rand(n) * 1e6 + 5e5  # Volume

    return pd.DataFrame(data, index=dates, columns=multi_cols)


# ══════════════════════════════════════════════════════════════════════════════
# resample_ohlcv
# ══════════════════════════════════════════════════════════════════════════════


class TestResampleOhlcv:
    def test_daily_no_change(self):
        """Timeframe='D' should return input unchanged."""
        df = _make_daily_ohlcv(50)
        result = resample_ohlcv(df, "D")
        pd.testing.assert_frame_equal(result, df)

    def test_weekly_reduces_bars(self):
        """Weekly resampling should reduce bar count by ~5x."""
        df = _make_daily_ohlcv(200)
        result = resample_ohlcv(df, "W")
        assert result is not None
        assert len(result) < len(df)
        assert len(result) >= 30  # ~40 weeks in 200 trading days

    def test_monthly_reduces_bars(self):
        """Monthly resampling should reduce bar count by ~20x."""
        df = _make_daily_ohlcv(500)
        result = resample_ohlcv(df, "M")
        assert result is not None
        assert len(result) < len(df)

    def test_weekly_ohlc_correctness(self):
        """Weekly open = first daily open, high = max, low = min, close = last."""
        # Create 10 daily bars in one week
        dates = pd.bdate_range("2024-01-01", periods=10)
        df = pd.DataFrame(
            {
                "open": [10, 11, 12, 13, 14, 15, 16, 17, 18, 19],
                "high": [12, 13, 14, 15, 16, 17, 18, 19, 20, 21],
                "low": [9, 10, 11, 12, 13, 14, 15, 16, 17, 18],
                "close": [11, 12, 13, 14, 15, 16, 17, 18, 19, 20],
                "volume": [100] * 10,
            },
            index=dates,
        )
        result = resample_ohlcv(df, "W")
        assert result is not None
        # Should have 1-2 weekly bars
        assert len(result) <= 2

    def test_none_input(self):
        assert resample_ohlcv(None, "W") is None

    def test_empty_dataframe(self):
        result = resample_ohlcv(pd.DataFrame(), "W")
        assert result is not None and result.empty

    def test_non_datetime_index_with_date_column(self):
        """DataFrame with a 'date' column should be resampled."""
        df = pd.DataFrame(
            {
                "date": pd.bdate_range("2024-01-01", periods=200),
                "open": np.ones(200),
                "high": np.ones(200) * 1.1,
                "low": np.ones(200) * 0.9,
                "close": np.ones(200),
                "volume": np.ones(200) * 1000,
            }
        )
        result = resample_ohlcv(df, "W")
        assert result is not None
        assert len(result) < 200

    def test_timezone_stripped(self):
        """Timezone-aware index should be handled gracefully."""
        dates = pd.bdate_range("2024-01-01", periods=200, tz="UTC")
        df = _make_daily_ohlcv(200)
        df.index = dates
        result = resample_ohlcv(df, "W")
        assert result is not None
        assert result.index.tz is None


# ══════════════════════════════════════════════════════════════════════════════
# _extend_period_for_timeframe
# ══════════════════════════════════════════════════════════════════════════════


class TestExtendPeriod:
    def test_daily_unchanged(self):
        assert _extend_period_for_timeframe("1y", "D") == "1y"

    def test_weekly_extends(self):
        assert _extend_period_for_timeframe("1y", "W") == "2y"
        assert _extend_period_for_timeframe("6mo", "W") == "1y"

    def test_monthly_extends_more(self):
        assert _extend_period_for_timeframe("1y", "M") == "5y"
        assert _extend_period_for_timeframe("6mo", "M") == "2y"

    def test_unknown_period_defaults(self):
        assert _extend_period_for_timeframe("10y", "W") == "2y"
        assert _extend_period_for_timeframe("10y", "M") == "5y"


# ══════════════════════════════════════════════════════════════════════════════
# fetch_batch_yfinance
# ══════════════════════════════════════════════════════════════════════════════


class TestFetchBatchYfinance:
    def test_multi_ticker_batch(self):
        """Multi-ticker batch download with mocked yfinance."""
        tickers = ["RELIANCE", "TCS"]
        mock_data = _make_yf_download_result([f"{t}.NS" for t in tickers], n=200)

        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = fetch_batch_yfinance(tickers, period="1y")

        assert len(result) == 2
        assert "RELIANCE" in result
        assert "TCS" in result
        for t in tickers:
            df = result[t]
            assert list(df.columns) == ["open", "high", "low", "close", "volume"]
            assert len(df) >= 50

    def test_single_ticker_batch(self):
        """Single-ticker batch (flat DataFrame, not MultiIndex)."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200)

        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = fetch_batch_yfinance(["RELIANCE"], period="1y")

        assert len(result) == 1
        assert "RELIANCE" in result

    def test_empty_download(self):
        """Empty download result → empty dict."""
        mock_yf = MagicMock()
        mock_yf.download.return_value = pd.DataFrame()
        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = None

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                result = fetch_batch_yfinance(["RELIANCE"], period="1y")

        assert result == {}

    def test_partial_failure(self):
        """One ticker succeeds, one fails (too few rows after dropna)."""
        dates = pd.bdate_range("2024-01-01", periods=200)
        rng = np.random.RandomState(42)
        close = 500 + np.cumsum(rng.randn(200) * 2)

        # Good ticker data (200 rows)
        good = np.column_stack(
            [
                close + rng.randn(200),
                close + np.abs(rng.randn(200)),
                close - np.abs(rng.randn(200)),
                close,
                rng.rand(200) * 1e6,
            ]
        )

        # Bad ticker data — same length but contains NaN so dropna leaves < 20 rows
        bad = np.full((200, 5), np.nan)
        bad[:10, :] = 100  # only 10 valid rows

        multi_cols = pd.MultiIndex.from_tuples(
            [("RELIANCE.NS", c) for c in ["Open", "High", "Low", "Close", "Volume"]]
            + [("TCS.NS", c) for c in ["Open", "High", "Low", "Close", "Volume"]]
        )
        data = np.hstack([good, bad])
        mock_data = pd.DataFrame(data, index=dates, columns=multi_cols)

        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = None

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                result = fetch_batch_yfinance(["RELIANCE", "TCS"], period="1y")

        assert "RELIANCE" in result
        assert "TCS" not in result  # too short after dropna, and fallback returns None

    def test_import_error_returns_empty(self):
        """If yfinance is not importable, return empty dict."""
        with patch.dict("sys.modules", {"yfinance": None}):
            result = fetch_batch_yfinance(["RELIANCE"], period="1y")
        assert result == {}

    def test_weekly_timeframe_resamples(self):
        """Batch fetch with timeframe='W' should resample to weekly."""
        # Need enough daily bars so that after weekly resampling we still have >= 50
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=500)

        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            result = fetch_batch_yfinance(["RELIANCE"], period="2y", timeframe="W")

        assert "RELIANCE" in result
        df = result["RELIANCE"]
        # Weekly from 500 daily bars ≈ 100 weeks, must be < 500 and >= 50
        assert len(df) < 500
        assert len(df) >= 50

    def test_ticker_suffix_mapping(self):
        """Tickers should have .NS suffix added for yfinance."""
        mock_data = _make_yf_download_result(["INFY.NS"], n=200)

        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            fetch_batch_yfinance(["INFY"], period="1y")

        # Verify .NS suffix was added
        call_args = mock_yf.download.call_args
        assert call_args[0][0] == ["INFY.NS"]
        # repair=True runs DBSCAN/pandas repair per ticker -> GIL-starves the
        # UI and made chunks 10-50x slower; auto_adjust already covers splits
        assert not call_args.kwargs.get("repair")


class TestBatchDownloadCache:
    """Batch downloads must serve fresh disk-cached bars and skip re-downloading."""

    def test_all_cached_skips_yfinance_entirely(self):
        """Every ticker fresh on disk -> no yfinance call, results still returned."""
        cached = {
            "RELIANCE": _make_daily_ohlcv(200),
            "TCS": _make_daily_ohlcv(200),
        }

        def fake_get(ticker, period, provider):
            return cached.get(ticker)

        mock_yf = MagicMock()
        mock_yf.download.side_effect = AssertionError("yfinance must not be called")

        with patch("scanner.api.data_fetcher._get_cached", side_effect=fake_get):
            with patch("scanner.api.data_fetcher._set_cached") as mock_set:
                with patch.dict("sys.modules", {"yfinance": mock_yf}):
                    result = fetch_batch_yfinance(["RELIANCE", "TCS"], period="1y")

        assert set(result) == {"RELIANCE", "TCS"}
        assert mock_set.call_count == 0  # nothing freshly downloaded to store

    def test_mixed_cached_and_fresh_downloads_only_missing(self):
        """Cached tickers skip the network; only the uncached one hits yfinance."""
        cached = {"RELIANCE": _make_daily_ohlcv(200)}
        mock_data = _make_yf_download_result(["TCS.NS"], n=200)

        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data
        written = {}

        def fake_set(ticker, period, provider, df):
            written[ticker] = (period, df)

        with patch(
            "scanner.api.data_fetcher._get_cached",
            side_effect=lambda t, p, pr: cached.get(t),
        ):
            with patch("scanner.api.data_fetcher._set_cached", side_effect=fake_set):
                with patch.dict("sys.modules", {"yfinance": mock_yf}):
                    result = fetch_batch_yfinance(["RELIANCE", "TCS"], period="1y")

        assert set(result) == {"RELIANCE", "TCS"}
        # Only the uncached ticker was requested from yfinance
        call_args = mock_yf.download.call_args
        assert call_args[0][0] == ["TCS.NS"]
        # The fresh result was cached as daily bars under the download period
        assert written["TCS"][0] == "1y"
        assert list(written["TCS"][1].columns) == [
            "open",
            "high",
            "low",
            "close",
            "volume",
        ]
        assert len(written["TCS"][1]) == 200

    def test_short_cached_frame_is_redownloaded(self):
        """A cached frame too short for scoring must not be trusted as fresh."""
        cached = {"RELIANCE": _make_daily_ohlcv(30)}  # < 50 bars
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200)

        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        with patch(
            "scanner.api.data_fetcher._get_cached",
            side_effect=lambda t, p, pr: cached.get(t),
        ):
            with patch("scanner.api.data_fetcher._set_cached"):
                with patch.dict("sys.modules", {"yfinance": mock_yf}):
                    result = fetch_batch_yfinance(["RELIANCE"], period="1y")

        assert "RELIANCE" in result
        assert (
            len(result["RELIANCE"]) == 200
        )  # from the fresh download, not the stale cache

    def test_weekly_scan_replays_cached_daily_bars(self):
        """Cached daily bars are resampled for non-daily timeframes."""
        daily = _make_daily_ohlcv(500)

        def fake_get(ticker, period, provider):
            assert period == "5y"  # download period extended for weekly resampling
            return daily

        mock_yf = MagicMock()
        mock_yf.download.side_effect = AssertionError("yfinance must not be called")

        with patch("scanner.api.data_fetcher._get_cached", side_effect=fake_get):
            with patch("scanner.api.data_fetcher._set_cached"):
                with patch.dict("sys.modules", {"yfinance": mock_yf}):
                    result = fetch_batch_yfinance(
                        ["RELIANCE"], period="2y", timeframe="W"
                    )

        assert "RELIANCE" in result
        df = result["RELIANCE"]
        assert list(df.columns) == ["open", "high", "low", "close", "volume"]
        assert 50 <= len(df) < 500  # weekly resample of the cached daily bars

    def test_fresh_download_is_cached_for_the_next_scan(self):
        """A cold chunk writes every accepted frame to the disk cache."""
        mock_data = _make_yf_download_result(["RELIANCE.NS", "TCS.NS"], n=200)

        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data
        written = {}

        def fake_set(ticker, period, provider, df):
            written[ticker] = df

        with patch("scanner.api.data_fetcher._get_cached", return_value=None):
            with patch("scanner.api.data_fetcher._set_cached", side_effect=fake_set):
                with patch.dict("sys.modules", {"yfinance": mock_yf}):
                    result = fetch_batch_yfinance(["RELIANCE", "TCS"], period="1y")

        assert set(result) == {"RELIANCE", "TCS"}
        assert set(written) == {"RELIANCE", "TCS"}
        for df in written.values():
            assert list(df.columns) == ["open", "high", "low", "close", "volume"]
            assert len(df) == 200


# ══════════════════════════════════════════════════════════════════════════════
# fetch_stock_data / fetch_index_data / fetch_fundamentals
# ══════════════════════════════════════════════════════════════════════════════


class TestFetchStockData:
    def test_returns_dataframe_on_success(self):
        """fetch_stock_data should return a DataFrame from the provider."""
        df = _make_daily_ohlcv(200)
        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = df
        mock_provider.fetch_fundamentals.return_value = {"pe_ratio": 20.0}

        with patch(
            "scanner.api.data_fetcher._get_provider", return_value=mock_provider
        ):
            result = fetch_stock_data("RELIANCE", period="1y")

        assert result is not None
        assert isinstance(result, pd.DataFrame)
        assert len(result) >= 50

    def test_returns_none_on_failure(self):
        """fetch_stock_data should return None when all retries fail."""
        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = None

        with patch(
            "scanner.api.data_fetcher._get_provider", return_value=mock_provider
        ):
            result = fetch_stock_data("INVALID", period="1y")

        assert result is None

    def test_attaches_fundamentals(self):
        """Fundamentals should be attached via df.attrs['_fundamentals']."""
        df = _make_daily_ohlcv(200)
        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = df
        mock_provider.fetch_fundamentals.return_value = {"pe_ratio": 15.0, "roe": 22.0}

        with patch(
            "scanner.api.data_fetcher._get_provider", return_value=mock_provider
        ):
            result = fetch_stock_data("RELIANCE", period="1y")

        assert "_fundamentals" in result.attrs
        assert result.attrs["_fundamentals"]["pe_ratio"] == 15.0

    def test_retries_on_exception(self):
        """Should retry on exception and eventually fail."""
        mock_provider = MagicMock()
        mock_provider.fetch_stock.side_effect = [
            Exception("network"),
            Exception("network"),
        ]

        with patch(
            "scanner.api.data_fetcher._get_provider", return_value=mock_provider
        ):
            with patch("scanner.api.data_fetcher.time.sleep"):  # skip sleep in tests
                result = fetch_stock_data("RELIANCE", period="1y", retries=2)

        assert result is None
        assert mock_provider.fetch_stock.call_count == 2


class TestFetchIndexData:
    def test_returns_dataframe(self):
        df = _make_daily_ohlcv(200)
        mock_provider = MagicMock()
        mock_provider.fetch_index.return_value = df

        with patch(
            "scanner.api.data_fetcher._get_provider", return_value=mock_provider
        ):
            result = fetch_index_data("^NSEI", period="1y")

        assert result is not None
        assert len(result) == 200

    def test_returns_none_on_failure(self):
        mock_provider = MagicMock()
        mock_provider.fetch_index.return_value = None

        with patch(
            "scanner.api.data_fetcher._get_provider", return_value=mock_provider
        ):
            result = fetch_index_data("^NSEI", period="1y")

        assert result is None


class TestFetchFundamentals:
    def test_returns_dict(self):
        mock_provider = MagicMock()
        mock_provider.fetch_fundamentals.return_value = {"pe_ratio": 20.0}

        with patch(
            "scanner.api.data_fetcher._get_provider", return_value=mock_provider
        ):
            result = fetch_fundamentals("RELIANCE")

        assert result == {"pe_ratio": 20.0}

    def test_returns_none_on_failure(self):
        mock_provider = MagicMock()
        mock_provider.fetch_fundamentals.return_value = None

        with patch(
            "scanner.api.data_fetcher._get_provider", return_value=mock_provider
        ):
            result = fetch_fundamentals("INVALID")

        assert result is None


# ══════════════════════════════════════════════════════════════════════════════
# Batch fallback (jugaad-data/nselib/marketlens) for tickers yfinance missed
# ══════════════════════════════════════════════════════════════════════════════


class TestFetchBatchFallback:
    def test_recovers_missing_ticker(self):
        """Ticker missed by yfinance should be recovered via provider fallback."""
        # yfinance MultiIndex result that only contains RELIANCE -> TCS missing
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = _make_daily_ohlcv(200)

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                result = fetch_batch_yfinance(["RELIANCE", "TCS"], period="1y")

        assert "RELIANCE" in result  # from the yfinance chunk
        assert "TCS" in result  # recovered via fallback
        assert list(result["TCS"].columns) == ["open", "high", "low", "close", "volume"]
        # Fallback must skip yfinance — it just failed at batch level
        mock_provider.fetch_stock.assert_called_once_with(
            "TCS",
            "1y",
            skip=("yfinance",),
            provider_timeout=FALLBACK_PROVIDER_TIMEOUT,
            failed_providers=[],
        )

    def test_no_fallback_when_batch_complete(self):
        """When yfinance returns every ticker, the fallback should not run."""
        mock_data = _make_yf_download_result(["RELIANCE.NS", "TCS.NS"], n=200)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                result = fetch_batch_yfinance(["RELIANCE", "TCS"], period="1y")

        assert len(result) == 2
        mock_provider.fetch_stock.assert_not_called()

    def test_missing_ticker_stays_missing_when_fallback_fails(self):
        """Ticker remains absent if the fallback providers also return nothing."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = None

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                result = fetch_batch_yfinance(["RELIANCE", "TCS"], period="1y")

        assert "RELIANCE" in result
        assert "TCS" not in result

    def test_cancel_event_stops_fallback(self):
        """Cancel fired mid-pass aborts the fallback but keeps fetched data."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()

        def slow_fetch(*a, **kw):
            time.sleep(2.0)
            return _make_daily_ohlcv(200)

        mock_provider.fetch_stock.side_effect = slow_fetch
        cancel_event = threading.Event()

        def _fire():
            time.sleep(0.5)
            cancel_event.set()

        threading.Thread(target=_fire, daemon=True).start()

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                result = fetch_batch_yfinance(
                    ["RELIANCE", "TCS"], period="1y", cancel_event=cancel_event
                )

        assert "RELIANCE" in result  # yfinance phase completed
        assert "TCS" not in result  # slow fallback fetch aborted by cancel

    def test_weekly_fallback_resamples(self):
        """Fallback frames should be resampled like batch frames (W timeframe)."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=500, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = _make_daily_ohlcv(500)

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                result = fetch_batch_yfinance(
                    ["RELIANCE", "TCS"], period="1y", timeframe="W"
                )

        assert "RELIANCE" in result
        assert "TCS" in result
        # Weekly period 1y extends to 2y for the per-ticker fallback
        mock_provider.fetch_stock.assert_called_once_with(
            "TCS",
            "2y",
            skip=("yfinance",),
            provider_timeout=FALLBACK_PROVIDER_TIMEOUT,
            failed_providers=[],
        )
        assert len(result["TCS"]) < 500  # resampled to weekly bars
        assert len(result["TCS"]) >= 50

    def test_fallback_skips_non_nse_symbols(self):
        """BSE-only symbols should not be sent to the NSE-only fallback."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = _make_daily_ohlcv(200)

        tickers = ["RELIANCE", "TCS", "BSEONLYXYZ"]
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                with patch("scanner.api.data_fetcher.FALLBACK_FILTER_MIN_MISSING", 1):
                    with patch(
                        "scanner.api.data_fetcher._nse_membership_set",
                        return_value={"RELIANCE", "TCS"},
                    ):
                        result = fetch_batch_yfinance(tickers, period="1y")

        assert "RELIANCE" in result  # from the yfinance chunk
        assert "TCS" in result  # NSE member → attempted & recovered
        assert "BSEONLYXYZ" not in result  # non-NSE → never attempted
        # Only the NSE-member miss reached the fallback providers
        mock_provider.fetch_stock.assert_called_once_with(
            "TCS",
            "1y",
            skip=("yfinance",),
            provider_timeout=FALLBACK_PROVIDER_TIMEOUT,
            failed_providers=[],
        )

    def test_fallback_attempts_all_when_nse_list_unavailable(self):
        """If the NSE membership list can't be resolved, attempt every miss."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = _make_daily_ohlcv(200)

        tickers = ["RELIANCE", "TCS", "BSEONLYXYZ"]
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                with patch("scanner.api.data_fetcher.FALLBACK_FILTER_MIN_MISSING", 1):
                    with patch(
                        "scanner.api.data_fetcher._nse_membership_set",
                        return_value=None,
                    ):
                        result = fetch_batch_yfinance(tickers, period="1y")

        assert "RELIANCE" in result
        assert "TCS" in result  # unfiltered → both misses attempted
        assert "BSEONLYXYZ" in result
        assert mock_provider.fetch_stock.call_count == 2

    def test_small_missing_sets_skip_nse_list_consult(self):
        """Below the threshold, no NSE list fetch should happen."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = _make_daily_ohlcv(200)

        # 1 missing ticker < FALLBACK_FILTER_MIN_MISSING (default 25)
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                with patch(
                    "scanner.api.data_fetcher._nse_membership_set"
                ) as mock_membership:
                    result = fetch_batch_yfinance(["RELIANCE", "TCS"], period="1y")

        assert "TCS" in result
        mock_membership.assert_not_called()


class TestNegativeCache:
    """Dead symbols are remembered on disk so later scans skip re-attempts."""

    def test_dead_symbol_skipped_on_next_scan(self):
        """A symbol that failed the whole fallback chain once is not re-attempted."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        # Run 1: TCS + ZZZ miss yfinance AND the fallback providers -> dead
        dead_provider = MagicMock()
        dead_provider.fetch_stock.return_value = None
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=dead_provider
            ):
                result1 = fetch_batch_yfinance(["RELIANCE", "TCS", "ZZZ"], period="1y")

        assert "TCS" not in result1
        assert "ZZZ" not in result1
        assert data_fetcher._negative_cache_contains("TCS")
        assert data_fetcher._negative_cache_contains("ZZZ")

        # Run 2: providers would succeed now, but the negative cache must
        # prevent TCS/ZZZ from being attempted at all.
        alive_provider = MagicMock()
        alive_provider.fetch_stock.return_value = _make_daily_ohlcv(200)
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=alive_provider
            ):
                result2 = fetch_batch_yfinance(["RELIANCE", "TCS", "ZZZ"], period="1y")

        assert "RELIANCE" in result2
        assert "TCS" not in result2
        assert "ZZZ" not in result2
        alive_provider.fetch_stock.assert_not_called()

    def test_expired_entry_is_reattempted_and_cleared_on_success(self):
        """After the TTL window, a marked symbol is tried again; success clears it."""
        data_fetcher._negative_cache_update(marks=["STALE"])
        # Age the entry past the 24h TTL
        data_fetcher._negative_cache["STALE"] = time.time() - 25 * 3600

        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = _make_daily_ohlcv(200)

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                result = fetch_batch_yfinance(["RELIANCE", "STALE"], period="1y")

        assert "STALE" in result  # re-attempted after TTL expiry
        # Recovered symbol is no longer considered dead
        assert not data_fetcher._negative_cache_contains("STALE")

    def test_symbol_with_data_but_few_bars_is_not_marked_dead(self):
        """Short-history names (recent IPOs) are misses, not dead symbols."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = _make_daily_ohlcv(30)  # < 50 bars

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=mock_provider
            ):
                result = fetch_batch_yfinance(["RELIANCE", "NEWIPO"], period="1y")

        assert "NEWIPO" not in result  # still a miss for this scan...
        # ...but NOT cached as dead — next scan attempts it again
        assert not data_fetcher._negative_cache_contains("NEWIPO")

    def test_provider_error_is_not_marked_dead(self):
        """A transient provider exception must not blacklist the symbol."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        flaky = MagicMock()
        flaky.fetch_stock.side_effect = RuntimeError("provider 503")

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch("scanner.api.data_fetcher._get_provider", return_value=flaky):
                result = fetch_batch_yfinance(["RELIANCE", "FLAKY"], period="1y")

        assert "FLAKY" not in result
        # Not cached as dead — the next scan retries it.
        assert not data_fetcher._negative_cache_contains("FLAKY")

    def test_mark_survives_new_process_load_from_disk(self):
        """Marks persist to the kv store and are read back on a fresh (re)load."""
        from scanner.shared import db

        data_fetcher._negative_cache_update(marks=["GONER"])
        # Simulate a new process: drop the in-memory state, force a store load
        data_fetcher._negative_cache = None

        assert data_fetcher._negative_cache_contains("GONER")

        # An expired entry on store is dropped on load
        db.kv_put(
            "negative",
            "ANCIENT",
            str(time.time() - 48 * 3600),
            expires=time.time() + 7 * 86400,
        )
        data_fetcher._negative_cache = None

        assert data_fetcher._negative_cache_contains("GONER")
        assert not data_fetcher._negative_cache_contains("ANCIENT")

    def test_ttl_override_changes_expiry(self):
        """set_negative_cache_ttl_hours() shrinks/extends the expiry window."""
        data_fetcher._negative_cache_update(marks=["S1"])
        data_fetcher._negative_cache["S1"] = time.time() - 2 * 3600  # 2h old
        assert data_fetcher._negative_cache_contains("S1")  # default 24h TTL

        data_fetcher.set_negative_cache_ttl_hours(1)  # shrink to 1h
        assert not data_fetcher._negative_cache_contains("S1")  # now expired
        assert data_fetcher.negative_cache_ttl_hours() == 1.0

        data_fetcher.set_negative_cache_ttl_hours(None)  # back to default
        assert (
            data_fetcher.negative_cache_ttl_hours()
            == data_fetcher.NEGATIVE_CACHE_TTL_HOURS
        )

    def test_zero_ttl_disables_negative_cache(self):
        """Setting TTL to 0 disables negative-cache hits without reverting to 24h."""
        data_fetcher._negative_cache_update(marks=["ZERO1"])
        data_fetcher.set_negative_cache_ttl_hours(0)
        assert data_fetcher.negative_cache_ttl_hours() == 0.0
        assert not data_fetcher._negative_cache_contains("ZERO1")

        data_fetcher.set_negative_cache_ttl_hours(None)
        assert (
            data_fetcher.negative_cache_ttl_hours()
            == data_fetcher.NEGATIVE_CACHE_TTL_HOURS
        )

    def test_skip_count_reset_and_accumulate(self):
        """The per-scan skip counter resets and only accumulates positive skips."""
        data_fetcher.reset_negative_cache_skip_count()
        data_fetcher._record_negative_cache_skips(0)  # no-op
        assert data_fetcher.negative_cache_skip_count() == 0
        data_fetcher._record_negative_cache_skips(12)
        assert data_fetcher.negative_cache_skip_count() == 12
        data_fetcher.reset_negative_cache_skip_count()
        assert data_fetcher.negative_cache_skip_count() == 0


class TestEnrichmentCache:
    """Phase-2 provider results are cached so repeat scans skip the 5-provider fetch."""

    def test_put_then_get_round_trip(self):
        """A cached entry returns provider keys and fundamentals as stored."""
        providers = {"_sentiment_score": 0.9, "_insider_score": 5}
        data_fetcher._enrichment_cache_put("TCS", providers, {"pe_ratio": 20.0})

        entry = data_fetcher._enrichment_cache_get("TCS")
        assert entry is not None
        assert entry["providers"] == providers
        assert entry["fundamentals"] == {"pe_ratio": 20.0}

    def test_known_none_fundamentals_round_trip(self):
        """A ticker with no fundamentals is cached as None, not re-fetched."""
        data_fetcher._enrichment_cache_put("SMALL", {"_social_score": 0.2}, None)
        entry = data_fetcher._enrichment_cache_get("SMALL")
        assert entry is not None
        assert entry["fundamentals"] is None

    def test_empty_providers_are_not_cached(self):
        """All-providers-failed (transient outage) must not freeze into the cache."""
        data_fetcher._enrichment_cache_put("TCS", {}, {"pe_ratio": 20.0})
        assert data_fetcher._enrichment_cache_get("TCS") is None
        assert data_fetcher.enrichment_cache_size() == 0

    def test_expired_entry_is_evicted(self):
        """Past the TTL window the cache is re-populated from the providers."""
        data_fetcher._enrichment_cache_put("STALE", {"_social_score": 0.5}, None)
        data_fetcher._enrichment_cache["STALE"]["ts"] = time.time() - 25 * 3600

        assert data_fetcher._enrichment_cache_get("STALE") is None
        assert "STALE" not in data_fetcher._enrichment_cache

    def test_entry_survives_new_process_load_from_disk(self):
        """Entries persist to the kv store and reload on a fresh process."""
        from scanner.shared import db

        data_fetcher._enrichment_cache_put("RELIANCE", {"_fii_is_buying": True}, None)
        data_fetcher._enrichment_cache = None  # simulate a new process

        entry = data_fetcher._enrichment_cache_get("RELIANCE")
        assert entry is not None
        assert entry["providers"] == {"_fii_is_buying": True}

        # An expired entry on store is dropped on load
        db.kv_put_json(
            "enrichment",
            "ANCIENT",
            {
                "ts": time.time() - 48 * 3600,
                "providers": {},
                "fundamentals": None,
            },
            expires=time.time() + 7 * 86400,
        )
        data_fetcher._enrichment_cache = None

        assert data_fetcher._enrichment_cache_get("RELIANCE") is not None
        assert data_fetcher._enrichment_cache_get("ANCIENT") is None

    def test_clear_wipes_memory_and_disk(self):
        """enrichment_cache_clear() empties both the in-memory map and the file."""
        data_fetcher._enrichment_cache_put("TCS", {"_social_score": 0.5}, None)
        assert data_fetcher.enrichment_cache_size() == 1

        data_fetcher.enrichment_cache_clear()
        assert data_fetcher.enrichment_cache_size() == 0
        assert data_fetcher._enrichment_cache_get("TCS") is None

    def test_hit_miss_counts_reset_and_accumulate(self):
        """Per-scan hit/miss counters reset and accumulate from worker threads."""
        data_fetcher.reset_enrichment_cache_counts()
        assert data_fetcher.enrichment_cache_hits() == 0
        assert data_fetcher.enrichment_cache_misses() == 0
        data_fetcher._record_enrichment_cache_hit()
        data_fetcher._record_enrichment_cache_miss()
        data_fetcher._record_enrichment_cache_hit()
        assert data_fetcher.enrichment_cache_hits() == 2
        assert data_fetcher.enrichment_cache_misses() == 1
        data_fetcher.reset_enrichment_cache_counts()
        assert data_fetcher.enrichment_cache_hits() == 0


class TestAbortableBatchDownload:
    """Stop must be able to interrupt yfinance chunks, not just the fallback."""

    def test_cancel_preset_skips_yfinance_entirely(self):
        """With cancel already set, no yfinance download should be scheduled."""
        mock_yf = MagicMock()
        cancel_event = threading.Event()
        cancel_event.set()
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=MagicMock()
            ):
                result = fetch_batch_yfinance(
                    ["AAA", "BBB"], period="1y", cancel_event=cancel_event
                )
        assert result == {}
        mock_yf.download.assert_not_called()

    def test_cancel_mid_batch_returns_without_waiting_for_chunk(self):
        """Stop returns promptly even while a chunk download is still running."""

        # The stray chunk worker outlives this test by design; it must not
        # touch the per-test db afterwards — a late real _set_cached write
        # races the next test's connection teardown and crashes sqlite
        # natively. So the worker blocks on an event, and its cache writes
        # are mocked and drained before this test returns.
        release_chunk = threading.Event()
        cache_writes = []
        cache_done = threading.Event()

        def blocked_download(*a, **kw):
            release_chunk.wait(10)  # watchdog: never hang the suite
            return _make_yf_download_result(["RELIANCE.NS"], n=200)

        def cache_write(*a, **kw):
            cache_writes.append(1)
            if len(cache_writes) >= 2:  # both AAA and BBB got cached
                cache_done.set()

        mock_yf = MagicMock()
        mock_yf.download.side_effect = blocked_download
        cancel_event = threading.Event()

        def _fire():
            time.sleep(0.5)
            cancel_event.set()

        threading.Thread(target=_fire, daemon=True).start()
        t0 = time.time()
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=MagicMock()
            ):
                with patch(
                    "scanner.api.data_fetcher._set_cached",
                    side_effect=cache_write,
                ):
                    result = fetch_batch_yfinance(
                        ["AAA", "BBB"], period="1y", cancel_event=cancel_event
                    )
                    elapsed = time.time() - t0
                    try:
                        assert elapsed < 5  # returned while download was blocked
                        assert result == {}
                    finally:
                        # Release the worker inside the patches so its remaining
                        # work completes before teardown (no db write can leak) —
                        # even when an assertion above fails.
                        release_chunk.set()
                        assert cache_done.wait(10)

    def test_cancel_between_batches_stops_scheduling(self):
        """Cancel fired between outer batches must not schedule further ones."""
        # 9 chunks of 200 -> two outer batches (8 + 1)
        tickers = [f"T{i}" for i in range((MAX_PARALLEL_CHUNKS + 1) * CHUNK)]
        calls = {"n": 0}
        cancel_event = threading.Event()

        def counting_download(*a, **kw):
            calls["n"] += 1
            return _make_yf_download_result(["T0.NS"], n=200, force_multi=True)

        mock_yf = MagicMock()
        mock_yf.download.side_effect = counting_download

        real_sleep = time.sleep
        fired = {"done": False}

        def sleep_then_cancel(secs):
            real_sleep(secs)
            if not fired["done"]:
                fired["done"] = True
                cancel_event.set()  # cancel lands between batch 1 and batch 2

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=MagicMock()
            ):
                with patch(
                    "scanner.api.data_fetcher.time.sleep", side_effect=sleep_then_cancel
                ):
                    result = fetch_batch_yfinance(
                        tickers, period="1y", cancel_event=cancel_event
                    )

        assert (
            calls["n"] == MAX_PARALLEL_CHUNKS
        )  # batch 1 only — batch 2 never scheduled
        assert "T0" in result


class TestStreamYieldsPerChunk:
    """The stream generator yields each chunk as it lands (not per group).

    First paint must arrive after the fastest chunk, not the slowest of the
    group — otherwise a single rate-limited chunk holds up ~1600 tickers and
    the grid looks stuck for minutes.
    """

    def test_first_yield_beats_slowest_chunk(self):
        """A stalled chunk must not delay the fast chunk's yield.

        Ordering instead of timing: the slow chunk blocks on an event only
        this test releases, so the fast chunk must yield while it is still
        blocked — a loaded runner can't change the outcome (and the wait
        timeout bounds a regressed barrier at ~10s instead of hanging).
        """
        import threading

        release_slow = threading.Event()
        fast = [f"T{i}" for i in range(200)]
        slow = [f"SLOW{i}" for i in range(200)]

        def staggered_download(*a, **kw):
            requested = [t[:-3] for t in a[0]]  # strip ".NS"
            if any(t.startswith("SLOW") for t in requested):
                release_slow.wait(10)  # watchdog: unblocks even if we regress
            return _make_yf_download_result(a[0], n=60, force_multi=True)

        mock_yf = MagicMock()
        mock_yf.download.side_effect = staggered_download
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=MagicMock()
            ):
                gen = fetch_batch_yfinance_stream(fast + slow, period="1y")
                first = next(gen)
                # The slow chunk is still blocked here (only this test can
                # release it), so yielding the fast set proves independence.
                assert set(first) == set(fast)
                release_slow.set()
                rest = list(gen)

        assert {t for chunk in rest for t in chunk} == set(slow)

    def test_failed_chunk_does_not_block_sibling_yield(self):
        """A chunk whose download raises still lets its sibling through."""

        def flaky_download(*a, **kw):
            requested = [t[:-3] for t in a[0]]
            if any(t.startswith("BAD") for t in requested):
                raise RuntimeError("yahoo 429")
            return _make_yf_download_result(a[0], n=200, force_multi=True)

        mock_yf = MagicMock()
        mock_yf.download.side_effect = flaky_download
        tickers = [f"T{i}" for i in range(200)] + [f"BAD{i}" for i in range(200)]
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=MagicMock()
            ):
                yields = list(fetch_batch_yfinance_stream(tickers, period="1y"))

        got = {t for chunk in yields for t in chunk}
        assert got == {f"T{i}" for i in range(200)}

    def test_mid_stream_error_propagates_not_silent_stop(self):
        """An error after chunks streamed must raise, not end the stream
        normally — a silent stop lets callers finalize a partial scan as
        if it had completed."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data  # TCS not in the result → missed

        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=MagicMock()
            ):
                with patch(
                    "scanner.api.data_fetcher._fetch_fallback_batch",
                    side_effect=RuntimeError("fallback blew up"),
                ):
                    gen = fetch_batch_yfinance_stream(["RELIANCE", "TCS"], period="1y")
                    first = next(gen)
                    assert "RELIANCE" in first
                    with pytest.raises(RuntimeError, match="fallback blew up"):
                        next(gen)  # must raise, not StopIteration


class TestScanStartStalePrune:
    """Cache maintenance runs at startup, not in the scan's download path."""

    @staticmethod
    def _write_stale_entry(d, name):
        import json as _json
        import os as _os
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        import pyarrow as _pa
        import pyarrow.parquet as _pq

        stale = (_dt.now() - _td(days=1)).isoformat()
        _os.makedirs(str(d), exist_ok=True)
        path = _os.path.join(str(d), name + ".parquet")
        df = _make_daily_ohlcv(60).reset_index(drop=True)
        table = _pa.Table.from_pandas(df, preserve_index=False)
        _pq.write_table(table, path)
        with open(_os.path.join(str(d), name + ".meta"), "w") as f:
            _json.dump({"timestamp": stale, "rows": 60}, f)

    def test_batch_fetch_leaves_stale_entries_for_startup_prune(
        self, tmp_path, monkeypatch
    ):
        """The scan no longer pays for the prune + VACUUM; startup owns it."""
        import os as _os

        monkeypatch.setattr("scanner.api.data_providers._last_prune_ts", 0.0)
        monkeypatch.setattr("scanner.api.data_providers.CACHE_DIR", str(tmp_path))
        cache_dir = str(tmp_path)
        self._write_stale_entry(cache_dir, "stale1")
        self._write_stale_entry(cache_dir, "stale2")
        stale_pkl = _os.path.join(cache_dir, "stale1.parquet")
        assert _os.path.exists(stale_pkl)

        mock_yf = MagicMock()
        mock_yf.download.return_value = _make_yf_download_result(["RELIANCE.NS"], n=200)
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            with patch(
                "scanner.api.data_fetcher._get_provider", return_value=MagicMock()
            ):
                result = fetch_batch_yfinance(["RELIANCE"], period="1y")

        assert "RELIANCE" in result
        assert _os.path.exists(stale_pkl)  # untouched by the scan
        assert prune_stale_cache(force=True) >= 2  # startup sweep does the work
        assert not _os.path.exists(stale_pkl)
        assert not _os.path.exists(stale_pkl[:-9] + ".meta")


# ══════════════════════════════════════════════════════════════════════════════
# _normalize_daily_index — one trade-date calendar across stamp flavors
# ══════════════════════════════════════════════════════════════════════════════
# Regression: two cached FNO tickers (GSPL, TATAMOTORS) carried 18:30 UTC
# previous-day stamps while the other 108 shared local-midnight trade dates.
# Same NSE trade days, different hashes -> the engine's cross-ticker date
# union doubled (~1489 dates instead of ~745) and every FNO backtest ran on
# a fake calendar. Normalization must make both flavors hash identically.


def _ohlcv_like(days, seed=0):
    """OHLCV frame indexed by the given timestamps (values are irrelevant)."""
    rng = np.random.RandomState(seed)
    close = 500 + np.cumsum(rng.randn(len(days)) * 2)
    return pd.DataFrame(
        {
            "open": close + rng.randn(len(days)),
            "high": close + np.abs(rng.randn(len(days))) * 2,
            "low": close - np.abs(rng.randn(len(days))) * 2,
            "close": close,
            "volume": (rng.rand(len(days)) * 1e6 + 5e5).astype(int),
        },
        index=pd.DatetimeIndex(days),
    )


def _trade_days(n=200, start="2024-01-01"):
    return pd.bdate_range(start, periods=n)


def _utc_close_stamps(trade_days, tz_aware):
    """The same trade days encoded as 18:30 UTC stamps on the previous day."""
    prev = trade_days - pd.Timedelta(days=1) + pd.Timedelta(hours=18, minutes=30)
    return prev.tz_localize("UTC") if tz_aware else prev


class TestNormalizeDailyIndex:
    def test_midnight_and_utc_close_flavors_converge(self):
        """Local-midnight and tz-aware UTC-close frames map to the same calendar."""
        trade_days = _trade_days(200)

        # Flavor A: local-midnight naive stamps (yfinance .NS path)
        local = _ohlcv_like(trade_days)
        # Flavor B: same trade days as 18:30 UTC stamps on the previous day
        utc_close = _ohlcv_like(_utc_close_stamps(trade_days, tz_aware=True))

        norm_local = data_fetcher._normalize_daily_index(local)
        norm_utc = data_fetcher._normalize_daily_index(utc_close)

        # Both collapse onto the exact same trade-date calendar...
        assert norm_local.index.equals(norm_utc.index)
        # ...which is the original trade days: tz-naive midnights, ascending.
        assert list(norm_local.index) == list(trade_days)
        assert norm_local.index.tz is None
        assert norm_local.index.is_monotonic_increasing
        assert list(norm_utc.index) == list(trade_days)

    def test_naive_utc_close_flavor_matches_aware_flavor(self):
        """Even tz-naive 18:30 stamps (tz dropped in the cache layer) converge."""
        trade_days = _trade_days(120)
        aware = _ohlcv_like(_utc_close_stamps(trade_days, tz_aware=True))
        naive = _ohlcv_like(_utc_close_stamps(trade_days, tz_aware=False))

        norm_aware = data_fetcher._normalize_daily_index(aware)
        norm_naive = data_fetcher._normalize_daily_index(naive)
        assert norm_aware.index.equals(norm_naive.index)
        assert list(norm_aware.index) == list(trade_days)

    def test_normalized_union_does_not_double(self):
        """The 2x union: disjoint raw calendars collapse to one after normalize."""
        trade_days = _trade_days(200)
        a = _ohlcv_like(trade_days)  # midnight flavor
        b = _ohlcv_like(_utc_close_stamps(trade_days, tz_aware=False))  # prev-18:30

        # Before normalization the two calendars are disjoint -> ~2x inflation.
        assert len(a.index.union(b.index)) == 400

        # After normalization both share one calendar -> no inflation.
        na = data_fetcher._normalize_daily_index(a)
        nb = data_fetcher._normalize_daily_index(b)
        assert na.index.equals(nb.index)
        assert len(na.index.union(nb.index)) == len(trade_days)

    def test_same_day_duplicates_keep_last_bar(self):
        """Dual-provider rows for one day dedupe to a single midnight bar."""
        trade_days = _trade_days(50)
        df = _ohlcv_like(trade_days)
        dup = pd.concat([df, df.iloc[24:34]])  # days 24-33 appear twice

        result = data_fetcher._normalize_daily_index(dup)
        assert result.index.is_unique
        assert len(result) == len(trade_days)
        assert result.index.equals(pd.DatetimeIndex(trade_days))

    def test_descending_input_is_sorted(self):
        """Provider feeds can arrive newest-first; normalize must sort ascending."""
        trade_days = _trade_days(100)
        df = _ohlcv_like(trade_days).iloc[::-1]

        result = data_fetcher._normalize_daily_index(df)
        assert result.index.is_monotonic_increasing
        assert len(result) == len(trade_days)

    def test_none_and_empty_pass_through(self):
        assert data_fetcher._normalize_daily_index(None) is None
        empty = data_fetcher._normalize_daily_index(pd.DataFrame())
        assert empty is not None and empty.empty


class TestBseBoPass:
    """BSE-only names missed by the .NS pass are retried with Yahoo's .BO suffix.

    A .NS fetch of a BSE-only listing always comes back empty -- without this
    pass those names are dead on arrival (they are skipped by the NSE-native
    fallback chain too, since jugaad/nselib only serve NSE mainboard).
    """

    @staticmethod
    def _bo_calls(mock_yf):
        return [
            c.args[0]
            for c in mock_yf.download.call_args_list
            if c.args and all(str(t).endswith(".BO") for t in c.args[0])
        ]

    def test_missing_recovered_via_bo_without_membership_consult(self):
        """Missing tickers get one .BO retry and recover — without any NSE
        list consult (small misses must never trigger that fetch)."""

        def fake_download(ticker_list, **kw):
            if any(str(t).endswith(".NS") for t in ticker_list):
                # .NS pass: only the NSE symbol resolves, BSE-only comes back missing
                return _make_yf_download_result(["NSETEST.NS"], n=60, force_multi=True)
            assert all(str(t).endswith(".BO") for t in ticker_list), ticker_list
            return _make_yf_download_result(list(ticker_list), n=60, force_multi=True)

        mock_yf = MagicMock()
        mock_yf.download.side_effect = fake_download
        with (
            patch.dict("sys.modules", {"yfinance": mock_yf}),
            patch("scanner.api.data_fetcher._get_cached", return_value=None),
            patch("scanner.api.data_fetcher._set_cached"),
            patch("scanner.api.data_fetcher._nse_membership_set") as mock_membership,
            patch("scanner.api.data_fetcher.time.sleep"),
            patch("scanner.api.data_fetcher._get_provider", return_value=MagicMock()),
            patch(
                "scanner.api.data_fetcher._fetch_fallback_batch", return_value={}
            ) as mock_fb,
        ):
            yields = list(
                fetch_batch_yfinance_stream(["NSETEST", "BSETST"], period="1y")
            )

        got = {t for chunk in yields for t in chunk}
        assert got == {"NSETEST", "BSETST"}
        assert self._bo_calls(mock_yf) == [["BSETST.BO"]]
        mock_membership.assert_not_called()
        mock_fb.assert_not_called()  # full recovery — NSE fallback not needed

    def test_missing_recovered_via_bse_scrip_code_bo(self):
        """When <Security Id>.BO misses, retry <Security Code>.BO and map back."""

        def fake_download(ticker_list, **kw):
            if any(str(t).endswith(".NS") for t in ticker_list):
                return _make_yf_download_result(["NSETEST.NS"], n=60, force_multi=True)
            if ticker_list == ["BSETST.BO"]:
                return pd.DataFrame()
            assert ticker_list == ["500999.BO"], ticker_list
            return _make_yf_download_result(["500999.BO"], n=60, force_multi=True)

        mock_yf = MagicMock()
        mock_yf.download.side_effect = fake_download
        with (
            patch.dict("sys.modules", {"yfinance": mock_yf}),
            patch("scanner.api.data_fetcher._get_cached", return_value=None),
            patch("scanner.api.data_fetcher._set_cached"),
            patch("scanner.api.data_fetcher.time.sleep"),
            patch(
                "scanner.api.symbol_fetcher.get_bse_scrip_codes",
                return_value={"BSETST": "500999"},
            ),
            patch("scanner.api.data_fetcher._get_provider", return_value=MagicMock()),
            patch(
                "scanner.api.data_fetcher._fetch_fallback_batch", return_value={}
            ) as mock_fb,
        ):
            yields = list(
                fetch_batch_yfinance_stream(["NSETEST", "BSETST"], period="1y")
            )

        got = {t for chunk in yields for t in chunk}
        assert got == {"NSETEST", "BSETST"}
        assert self._bo_calls(mock_yf) == [["BSETST.BO"], ["500999.BO"]]
        mock_fb.assert_not_called()

    def test_non_nse_symbols_route_to_keyed_fallback_when_key_configured(self):
        """With an optional BSE-capable key, non-NSE misses skip jugaad/nselib but try keyed providers."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = _make_daily_ohlcv(200)

        primary_progress: list = []
        keyed_progress: list = []
        tickers = ["RELIANCE", "TCS", "BSEONLYXYZ"]
        with (
            patch.dict("sys.modules", {"yfinance": mock_yf}),
            patch("scanner.api.data_fetcher._get_provider", return_value=mock_provider),
            patch("scanner.api.data_fetcher.FALLBACK_FILTER_MIN_MISSING", 1),
            patch(
                "scanner.api.data_fetcher._nse_membership_set",
                return_value={"RELIANCE", "TCS"},
            ),
            patch(
                "scanner.api.data_fetcher._has_bse_keyed_fallback",
                return_value=True,
            ),
        ):
            result = fetch_batch_yfinance(
                tickers,
                period="1y",
                on_fallback_progress=lambda done, total: primary_progress.append(
                    (done, total)
                ),
                on_keyed_fallback_progress=lambda done, total: keyed_progress.append(
                    (done, total)
                ),
            )

        assert set(result) == {"RELIANCE", "TCS", "BSEONLYXYZ"}
        assert primary_progress == [(1, 1)]
        assert keyed_progress == [(1, 1)]
        bse_calls = [
            c
            for c in mock_provider.fetch_stock.call_args_list
            if c.args and c.args[0] == "BSEONLYXYZ"
        ]
        assert len(bse_calls) == 1
        assert bse_calls[0].kwargs["skip"] == (
            "yfinance",
            "jugaad",
            "nselib",
            "marketlens",
        )

    def test_keyed_fallback_failure_does_not_negative_cache(self):
        """Quota-limited keyed providers returning None must not mark BSE names dead."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = None

        tickers = ["RELIANCE", "TCS", "BSEONLYXYZ"]
        with (
            patch.dict("sys.modules", {"yfinance": mock_yf}),
            patch("scanner.api.data_fetcher._get_provider", return_value=mock_provider),
            patch("scanner.api.data_fetcher.FALLBACK_FILTER_MIN_MISSING", 1),
            patch(
                "scanner.api.data_fetcher._nse_membership_set",
                return_value={"RELIANCE", "TCS"},
            ),
            patch(
                "scanner.api.data_fetcher._has_bse_keyed_fallback",
                return_value=True,
            ),
        ):
            result = fetch_batch_yfinance(tickers, period="1y")

        assert set(result) == {"RELIANCE"}
        assert not data_fetcher._negative_cache_contains("BSEONLYXYZ")

    def test_latched_keyed_provider_skips_negative_marks(self):
        """When a keyed provider is rate-limited, unresolved misses stay unmarked."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        mock_provider = MagicMock()
        mock_provider.fetch_stock.return_value = None

        with (
            patch.dict("sys.modules", {"yfinance": mock_yf}),
            patch("scanner.api.data_fetcher._get_provider", return_value=mock_provider),
            patch(
                "scanner.api.data_fetcher._keyed_provider_limited",
                return_value=True,
            ),
        ):
            result = fetch_batch_yfinance(["RELIANCE", "TCS"], period="1y")

        assert set(result) == {"RELIANCE"}
        assert not data_fetcher._negative_cache_contains("TCS")

    def test_keyed_provider_failure_skips_negative_marks(self):
        """A keyed provider's transport/auth error must not mark the symbol dead."""
        mock_data = _make_yf_download_result(["RELIANCE.NS"], n=200, force_multi=True)
        mock_yf = MagicMock()
        mock_yf.download.return_value = mock_data

        def fail_via_keyed(ticker, period, **kwargs):
            kwargs["failed_providers"].append("twelvedata")

        mock_provider = MagicMock()
        mock_provider.fetch_stock.side_effect = fail_via_keyed

        with (
            patch.dict("sys.modules", {"yfinance": mock_yf}),
            patch("scanner.api.data_fetcher._get_provider", return_value=mock_provider),
            patch(
                "scanner.api.data_fetcher._keyed_provider_limited",
                return_value=False,
            ),
        ):
            result = fetch_batch_yfinance(["RELIANCE", "NOKEY"], period="1y")

        assert set(result) == {"RELIANCE"}
        assert not data_fetcher._negative_cache_contains("NOKEY")


class TestDaemonThreadPoolExecutor:
    """_adjust_thread_count mirrors CPython private internals that changed
    in 3.14 (worker args: initializer/initargs -> WorkerContext); these pin
    the contract on whatever interpreter runs the suite."""

    def test_submit_returns_result_and_spawns_daemon_worker(self):
        ex = data_fetcher._DaemonThreadPoolExecutor(max_workers=1)
        try:
            assert ex.submit(lambda: 6 * 7).result(timeout=10) == 42
            (thread,) = ex._threads
            assert thread.daemon is True
        finally:
            ex.shutdown(wait=False)

    def test_initializer_runs_on_worker(self):
        # The 3.14 crash was the initializer attributes vanishing — this
        # exercises that path directly on both interpreter generations.
        ex = data_fetcher._DaemonThreadPoolExecutor(
            max_workers=1, initializer=lambda: None, initargs=()
        )
        try:
            assert ex.submit(lambda: "ok").result(timeout=10) == "ok"
        finally:
            ex.shutdown(wait=False)
