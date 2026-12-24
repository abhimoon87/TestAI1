"""Unit tests for scanner.scanner_engine — trend-filter / rating interplay."""

import threading
import time
from typing import ClassVar
from unittest.mock import patch

import pandas as pd
import pytest

from scanner.api import data_fetcher
from scanner.backend import scanner_engine
from scanner.backend.scanner_engine import (
    ScannerEngine,
    ScanResult,
    _build_scan_warnings,
    _enrich_rows_in_place,
    _find_stale_members,
    _scan_timeframe,
    _score_ticker,
    _stale_members_message,
    rating_ok_for_trend_filter,
)
from scanner.backend.settings_store import DEFAULT_SETTINGS
from scanner.tests.conftest import _frame_ending, _last2_df


@pytest.fixture(autouse=True)
def _isolate_enrichment_cache(tmp_path, monkeypatch):
    """Point the enrichment cache at a temp file and reset it per test."""
    monkeypatch.setattr(
        data_fetcher,
        "_ENRICHMENT_CACHE_PATH",
        str(tmp_path / "enrichment_cache.json"),
    )
    monkeypatch.setattr(data_fetcher, "_enrichment_cache", None)
    yield
    monkeypatch.setattr(data_fetcher, "_enrichment_cache", None)


def _tiny_df():
    """Minimal non-empty frame — compute_scores is patched in these tests."""
    return pd.DataFrame({"close": [1.0, 2.0], "volume": [1, 1]})


class TestScanTimeframe:
    """Weekly V4 always fetches daily bars; other strategies honour the UI."""

    def test_v4_forces_daily(self):
        assert _scan_timeframe({"strategy": "weekly_v4_swing"}, "W") == "D"
        assert _scan_timeframe({"strategy": "weekly_v4_swing"}, "M") == "D"

    def test_daily_screener_honours_timeframe(self):
        assert _scan_timeframe({"strategy": "daily_screener"}, "W") == "W"
        assert _scan_timeframe({}, "D") == "D"


class TestTrendFilterRating:
    def test_all_shows_every_rating(self):
        """The 'All' filter keeps even POOR-rated stocks."""
        assert rating_ok_for_trend_filter("All", "POOR")
        assert rating_ok_for_trend_filter("All", "WEAK")
        assert rating_ok_for_trend_filter("All", "EXCELLENT")

    def test_bullish_only_hides_poor(self):
        """Bullish Only drops POOR/WEAK but keeps the rest."""
        assert not rating_ok_for_trend_filter("Bullish Only", "POOR")
        assert not rating_ok_for_trend_filter("Bullish Only", "WEAK")
        assert rating_ok_for_trend_filter("Bullish Only", "EXCELLENT")
        assert rating_ok_for_trend_filter("Bullish Only", "GOOD")
        assert rating_ok_for_trend_filter("Bullish Only", "MODERATE")

    def test_bearish_only_keeps_poor(self):
        """Bearish Only keeps POOR/WEAK rows (downtrends score low on bull metrics)."""
        assert rating_ok_for_trend_filter("Bearish Only", "POOR")
        assert rating_ok_for_trend_filter("Bearish Only", "WEAK")
        assert rating_ok_for_trend_filter("Bearish Only", "MODERATE")

    def test_bullish_candle_hides_poor(self):
        """Bullish + Candle is directional: POOR/WEAK drop, rest stay."""
        assert not rating_ok_for_trend_filter("Bullish + Candle", "POOR")
        assert not rating_ok_for_trend_filter("Bullish + Candle", "WEAK")
        assert rating_ok_for_trend_filter("Bullish + Candle", "GOOD")
        assert rating_ok_for_trend_filter("Bullish + Candle", "MODERATE")

    def test_unknown_rating_is_kept(self):
        """A missing rating must never cause a row to be hidden defensively."""
        assert rating_ok_for_trend_filter("Bullish Only", None)
        assert rating_ok_for_trend_filter("Bearish Only", "")

    def test_non_directional_values_keep_poor(self):
        """Any unrecognised filter value behaves like 'All' (no rating drop)."""
        assert rating_ok_for_trend_filter("Bull", "POOR")
        assert rating_ok_for_trend_filter("", "POOR")


class TestBullishCandleFilterGate:
    """Trend Filter buy/sell & candle gating in _score_ticker."""

    @staticmethod
    def _score(
        df,
        trend_filter,
        monkeypatch,
        *,
        entry_signal=True,
        sell_signal=False,
        rating="EXCELLENT",
        filter_dict=None,
    ):
        monkeypatch.setattr(
            scanner_engine,
            "check_filter",
            lambda *a, **k: filter_dict
            or {"ma_bullish": True, "crossover_bars_ago": 1, "crossover_dir": "bull"},
        )
        monkeypatch.setattr(
            scanner_engine,
            "compute_scores",
            lambda *a, **k: {
                "total": 88.0,
                "combined_rating": rating,
                "entry_signal": entry_signal,
                "sell_signal": sell_signal,
            },
        )
        return _score_ticker(
            "TC1",
            df,
            settings={"min_score": 50.0},
            timeframe="D",
            index_df=df,
            trend_filter=trend_filter,
            is_large=False,
            global_data=None,
            enrich=lambda *a: {},
            use_enrichment_cache=False,
        )

    def test_passes_with_buy_signal_and_green_engulfing(self, monkeypatch):
        """Bullish + Candle passes with Bull cross + Buy signal + green pattern."""
        df = _last2_df(98.0, 108.0, 97.0, 107.0)
        out, reason = self._score(df, "Bullish + Candle", monkeypatch)
        assert out is not None
        assert reason == "Bull"

    def test_passes_with_buy_signal_and_green_hammer(self, monkeypatch):
        """Green hammer + Buy signal passes Bullish + Candle."""
        df = _last2_df(100.0, 101.5, 95.0, 101.0)
        out, reason = self._score(df, "Bullish + Candle", monkeypatch)
        assert out is not None
        assert reason == "Bull"

    def test_passes_with_buy_signal_and_plain_green_candle(self, monkeypatch):
        """Bullish + Candle passes with Bull cross + Buy signal + latest green bar."""
        df = _last2_df(100.0, 110.0, 99.0, 102.0)
        out, reason = self._score(df, "Bullish + Candle", monkeypatch)
        assert out is not None
        assert reason == "Bull"

    def test_filters_bullish_only_and_candle_without_buy_signal(self, monkeypatch):
        """Both Bullish Only and Bullish + Candle require entry_signal (Buy signal)."""
        df = _last2_df(98.0, 108.0, 97.0, 107.0)
        for tf in ("Bullish Only", "Bullish + Candle"):
            out, reason = self._score(df, tf, monkeypatch, entry_signal=False)
            assert (out, reason) == (None, "filtered")

    def test_bullish_only_passes_plain_green_when_buy_signal_true(self, monkeypatch):
        """Bullish Only accepts Buy signals without needing a candle pattern."""
        df = _last2_df(100.0, 110.0, 99.0, 102.0)
        out, reason = self._score(df, "Bullish Only", monkeypatch, entry_signal=True)
        assert out is not None
        assert reason == "Bull"

    def test_filters_red_bar_and_red_hammer(self, monkeypatch):
        """Red bar and red-bodied hammer are filtered by Bullish + Candle."""
        for df in (
            _last2_df(105.0, 106.0, 100.0, 101.0),
            _last2_df(101.0, 102.0, 90.0, 98.0),
        ):
            out, reason = self._score(df, "Bullish + Candle", monkeypatch)
            assert (out, reason) == (None, "filtered")

    def test_filters_neutral_doji_without_green_close(self, monkeypatch):
        """Neutral doji (close == open) does not satisfy green bullish candle."""
        df = _last2_df(100.0, 101.0, 99.0, 100.0)
        out, reason = self._score(df, "Bullish + Candle", monkeypatch)
        assert (out, reason) == (None, "filtered")

    def test_filters_non_bullish_direction(self, monkeypatch):
        """Bear direction never reaches Compute under Bullish + Candle."""
        monkeypatch.setattr(
            scanner_engine,
            "check_filter",
            lambda *a, **k: {"ma_bullish": False, "crossover_bars_ago": 0},
        )
        monkeypatch.setattr(
            scanner_engine,
            "compute_scores",
            lambda *a, **k: pytest.fail("must not score past the direction gate"),
        )
        df = _last2_df(98.0, 108.0, 97.0, 107.0)
        out, reason = _score_ticker(
            "TC2",
            df,
            settings={"min_score": 50.0},
            timeframe="D",
            index_df=df,
            trend_filter="Bullish + Candle",
            is_large=True,
            global_data=None,
            enrich=lambda *a: {},
            use_enrichment_cache=False,
        )
        assert (out, reason) == (None, "filtered")

    def test_all_filter_keeps_bull_and_bear_crossovers(self, monkeypatch):
        """trend_filter='All' surfaces both bullish and bearish crossovers."""
        df = _last2_df(100.0, 110.0, 99.0, 102.0)
        out_bull, r_bull = self._score(
            df, "All", monkeypatch, entry_signal=False, sell_signal=False
        )
        assert out_bull is not None and r_bull == "Bull"

        out_bear, r_bear = self._score(
            df,
            "All",
            monkeypatch,
            entry_signal=False,
            sell_signal=False,
            rating="POOR",
            filter_dict={
                "ma_bullish": False,
                "ma_crossed_below": True,
                "bear_crossover_bars_ago": 1,
                "crossover_dir": "bear",
            },
        )
        assert out_bear is not None and r_bear == "Bear"

    def test_bearish_only_requires_sell_signal_and_keeps_poor(self, monkeypatch):
        """Bearish Only requires Bear cross + sell_signal and allows POOR rating."""
        df = _last2_df(105.0, 106.0, 99.0, 100.0)
        bear_flt = {
            "ma_bullish": False,
            "ma_crossed_below": True,
            "bear_crossover_bars_ago": 2,
            "crossover_dir": "bear",
        }
        out, reason = self._score(
            df,
            "Bearish Only",
            monkeypatch,
            entry_signal=False,
            sell_signal=True,
            rating="POOR",
            filter_dict=bear_flt,
        )
        assert out is not None and reason == "Bear"

        out_no, reason_no = self._score(
            df,
            "Bearish Only",
            monkeypatch,
            entry_signal=False,
            sell_signal=False,
            rating="POOR",
            filter_dict=bear_flt,
        )
        assert (out_no, reason_no) == (None, "filtered")


class TestEnrichRowsInPlaceCache:
    """_enrich_one replays the provider cache instead of re-fetching."""

    def _run(self, rows, batch_data, enrich):
        with patch(
            "scanner.backend.scanner_engine.compute_scores",
            return_value={"total": 88.0, "combined_rating": "EXCELLENT"},
        ):
            return _enrich_rows_in_place(
                rows,
                batch_data,
                settings={},
                global_data=None,
                timeframe="D",
                index_df=None,
                enrich=enrich,
            )

    def test_cache_hit_skips_provider_fetch_and_uses_cached_fundamentals(self):
        """A cached ticker reuses providers + fundamentals — no network calls."""
        data_fetcher._enrichment_cache_put(
            "TCS",
            {"_sentiment_score": 0.9, "_insider_score": 5},
            {"pe_ratio": 20.0},
        )
        df = _tiny_df()
        rows = [{"ticker": "TCS", "total": 50.0}]

        def enrich(ticker, settings, gd):
            raise AssertionError("provider enrich must not run on a cache hit")

        with patch("scanner.backend.scanner_engine.fetch_fundamentals") as mock_fund:
            out = self._run(rows, {"TCS": df}, enrich)

        mock_fund.assert_not_called()
        row = out[0]
        assert row["_sentiment_score"] == 0.9  # provider keys replayed
        assert row["_insider_score"] == 5
        assert df.attrs.get("_fundamentals") == {
            "pe_ratio": 20.0
        }  # cached fundamentals attached
        assert row["total"] == 88.0  # re-scored on top of cached data
        assert row["combined_rating"] == "EXCELLENT"

    def test_provider_keys_reach_re_score_settings(self):
        """Phase-2 re-score must see provider "_"-keys (institutional bonus)."""
        data_fetcher._enrichment_cache_put(
            "TCS", {"_fii_is_buying": True, "_dii_is_buying": False}, None
        )
        df = _tiny_df()
        rows = [{"ticker": "TCS", "total": 50.0}]
        seen: dict = {}

        def fake_compute(df_arg, timeframe=None, index_df=None, settings=None):
            seen.update(settings or {})
            return {"total": 88.0, "combined_rating": "EXCELLENT"}

        with patch(
            "scanner.backend.scanner_engine.fetch_fundamentals", return_value=None
        ):
            with patch(
                "scanner.backend.scanner_engine.compute_scores",
                side_effect=fake_compute,
            ):
                _enrich_rows_in_place(
                    rows,
                    {"TCS": df},
                    settings={},
                    global_data=None,
                    timeframe="D",
                    index_df=None,
                    enrich=lambda *a, **k: AssertionError("cache hit, no enrich"),
                )
        assert seen["_fii_is_buying"] is True
        assert seen["_dii_is_buying"] is False

    def test_cache_hit_drops_disabled_provider_keys(self):
        """Disabled provider flags must not leak cached keys into the phase-2
        re-score (same contract as the small-universe path)."""
        data_fetcher._enrichment_cache_put(
            "TCS",
            {"_sentiment_score": 0.9, "_insider_score": 5},
            {"pe_ratio": 20.0},
        )
        df = _tiny_df()
        rows = [{"ticker": "TCS", "total": 50.0}]
        seen: dict = {}

        def fake_compute(df_arg, timeframe=None, index_df=None, settings=None):
            seen.update(settings or {})
            return {"total": 88.0, "combined_rating": "EXCELLENT"}

        def enrich(*a, **k):
            raise AssertionError("cache hit, no enrich")

        with (
            patch(
                "scanner.backend.scanner_engine.fetch_fundamentals",
                return_value=None,
            ),
            patch(
                "scanner.backend.scanner_engine.compute_scores",
                side_effect=fake_compute,
            ),
        ):
            out = _enrich_rows_in_place(
                rows,
                {"TCS": df},
                settings={"use_market_sentiment": False},
                global_data=None,
                timeframe="D",
                index_df=None,
                enrich=enrich,
            )
        row = out[0]
        assert "_sentiment_score" not in row
        assert row["_insider_score"] == 5
        assert "_sentiment_score" not in seen
        assert seen["_insider_score"] == 5

    def test_cache_miss_runs_providers_and_populates_cache(self):
        """A fresh ticker fetches from providers, then caches the result."""
        df = _tiny_df()
        rows = [{"ticker": "TCS", "total": 50.0}]
        calls = []

        def enrich(ticker, settings, gd):
            calls.append(ticker)
            return {"_sentiment_score": 0.7, "_article_count": 3}

        with patch(
            "scanner.backend.scanner_engine.fetch_fundamentals",
            return_value={"pe_ratio": 15.0},
        ):
            out = self._run(rows, {"TCS": df}, enrich)

        assert calls == ["TCS"]
        row = out[0]
        assert row["_sentiment_score"] == 0.7
        assert row["_article_count"] == 3
        assert df.attrs.get("_fundamentals") == {"pe_ratio": 15.0}
        # The fetched result is now cached for the next scan
        entry = data_fetcher._enrichment_cache_get("TCS")
        assert entry is not None
        assert entry["providers"] == {"_sentiment_score": 0.7, "_article_count": 3}
        assert entry["fundamentals"] == {"pe_ratio": 15.0}

    def test_cached_known_none_fundamentals_refetched(self):
        """A cached-None fundamentals entry retries live (a 429-era failure
        must not freeze the ticker's F-score for the whole TTL)."""
        data_fetcher._enrichment_cache_put("SMALL", {"_social_score": 0.2}, None)
        df = _tiny_df()
        rows = [{"ticker": "SMALL", "total": 50.0}]

        def enrich(ticker, settings, gd):
            raise AssertionError("provider enrich must not run on a cache hit")

        with patch(
            "scanner.backend.scanner_engine.fetch_fundamentals",
            return_value={"pe_ratio": 18.0},
        ) as mock_fund:
            out = self._run(rows, {"SMALL": df}, enrich)

        mock_fund.assert_called_once_with("SMALL")
        assert df.attrs.get("_fundamentals") == {"pe_ratio": 18.0}
        # The recovered fundamentals replace the None in the cache
        entry = data_fetcher._enrichment_cache_get("SMALL")
        assert entry is not None
        assert entry["fundamentals"] == {"pe_ratio": 18.0}
        assert out[0]["total"] == 88.0

    def test_weekly_v4_armed_row_re_evaluates_after_enrichment(self):
        """Phase-2 upgrades ARMED -> TRIGGERED once fundamentals arrive."""
        import scanner.backend.backtest_v2 as btv2

        df = _tiny_df()
        rows = [
            {
                "ticker": "V4UP",
                "state": "ARMED",
                "entry_signal": False,
                "v4_missing": ["score"],
                "v4_note": "missing: score",
                "total": 45.0,
            }
        ]
        seen = {}

        def fake_v4(ticker, df_arg, index_df, settings):
            seen["fund"] = df_arg.attrs.get("_fundamentals")
            seen["fii"] = settings.get("_fii_is_buying")
            return {
                "state": "TRIGGERED",
                "note": "all gates OK",
                "n": 2,
                "level": 120.0,
                "missing": [],
                "cross_date": pd.Timestamp("2026-09-01"),
            }

        with (
            patch(
                "scanner.backend.scanner_engine.fetch_fundamentals",
                return_value={"pe_ratio": 15.0},
            ),
            patch(
                "scanner.backend.scanner_engine.compute_scores",
                return_value={"total": 72.0, "combined_rating": "GOOD"},
            ),
            patch.object(btv2, "scan_ticker_v4", side_effect=fake_v4),
        ):
            out = _enrich_rows_in_place(
                rows,
                {"V4UP": df},
                settings={"strategy": "weekly_v4_swing"},
                global_data=None,
                timeframe="D",
                index_df=None,
                enrich=lambda *a, **k: {"_fii_is_buying": True},
            )

        assert seen == {"fund": {"pe_ratio": 15.0}, "fii": True}
        assert out[0]["state"] == "TRIGGERED"
        assert out[0]["entry_signal"] is True
        assert out[0]["v4_missing"] == []
        assert out[0]["v4_cross_date"] == "2026-09-01"

    def test_cached_none_fundamentals_failure_stays_none(self):
        """When the live retry also fails, the entry keeps fundamentals=None
        so the next scan retries again (failures are never re-cached)."""
        data_fetcher._enrichment_cache_put("DOWN", {"_social_score": 0.1}, None)
        df = _tiny_df()
        rows = [{"ticker": "DOWN", "total": 50.0}]

        with patch(
            "scanner.backend.scanner_engine.fetch_fundamentals", return_value=None
        ) as mock_fund:
            self._run(rows, {"DOWN": df}, lambda *a: {})

        mock_fund.assert_called_once()
        assert "_fundamentals" not in df.attrs
        entry = data_fetcher._enrichment_cache_get("DOWN")
        assert entry is not None
        assert entry["fundamentals"] is None

    def test_cache_miss_with_all_providers_empty_is_not_cached(self):
        """Providers returning nothing must not freeze an empty entry."""
        df = _tiny_df()
        rows = [{"ticker": "NEW", "total": 50.0}]

        def enrich(ticker, settings, gd):
            return {}

        with patch(
            "scanner.backend.scanner_engine.fetch_fundamentals", return_value=None
        ):
            self._run(rows, {"NEW": df}, enrich)

        assert data_fetcher._enrichment_cache_get("NEW") is None

    def test_cache_miss_keeps_providers_when_fundamentals_fail(self):
        """Providers are cached even when fundamentals failed (the 0/114-hit
        bug): the next scan must skip all six provider calls."""
        df = _tiny_df()
        rows = [{"ticker": "TCS", "total": 50.0}]

        def enrich(ticker, settings, gd):
            return {"_sentiment_score": 0.6}

        with patch(
            "scanner.backend.scanner_engine.fetch_fundamentals", return_value=None
        ):
            self._run(rows, {"TCS": df}, enrich)

        entry = data_fetcher._enrichment_cache_get("TCS")
        assert entry is not None
        assert entry["providers"] == {"_sentiment_score": 0.6}
        assert entry["fundamentals"] is None


class TestEnrichRowsInPlaceCancel:
    def test_cancel_returns_promptly_without_waiting_for_workers(self):
        """Cancel mid-enrichment returns while slow provider calls still run."""
        rows = [{"ticker": f"T{i}", "total": 50.0} for i in range(20)]
        cancel = threading.Event()

        def slow_enrich(ticker, settings, gd):
            time.sleep(5)
            return {}

        def fire():
            time.sleep(0.5)
            cancel.set()

        threading.Thread(target=fire, daemon=True).start()
        t0 = time.time()
        out = _enrich_rows_in_place(
            rows,
            {},
            settings={},
            global_data=None,
            timeframe="D",
            index_df=None,
            enrich=slow_enrich,
            cancel_event=cancel,
        )
        elapsed = time.time() - t0
        assert elapsed < 4  # returned while the 5s enrich calls still ran
        assert out is rows  # same list, mutated in place

    def test_without_cancel_waits_for_all_rows(self):
        """No cancel event -> behaves like before: every row is enriched."""
        rows = [{"ticker": f"T{i}", "total": 50.0} for i in range(4)]
        seen = []

        def fast_enrich(ticker, settings, gd):
            seen.append(ticker)
            return {}

        out = _enrich_rows_in_place(
            rows,
            {},
            settings={},
            global_data=None,
            timeframe="D",
            index_df=None,
            enrich=fast_enrich,
        )
        assert sorted(seen) == [f"T{i}" for i in range(4)]
        assert out is rows


class TestCancelPropagation:
    """A user cancel must be reported even when no data was ever produced.

    Regression: when the batch download was cancelled mid-flight it could
    stop cleanly before the engine loop body's own cancel check ever ran,
    so scan()/scan_stream() returned ``cancelled=False`` with zero results.
    """

    @staticmethod
    def _wait_until(evt, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline and not evt.is_set():
            time.sleep(0.01)
        assert evt.is_set(), "worker never reached the download stage"

    def test_scan_stream_cancel_during_download_is_reported(self):
        """Cancel lands while the stream generator is mid-download (no chunk
        ever yielded) — result must still say cancelled=True."""
        entered = threading.Event()

        def fake_stream(
            tickers,
            period="1y",
            timeframe="D",
            cancel_event=None,
            on_fallback_progress=None,
            on_keyed_fallback_progress=None,
        ):
            # Real fetch_batch_yfinance_stream detects the cancel while the
            # in-flight batch is downloading and ends without yielding.
            entered.set()
            while cancel_event is not None and not cancel_event.is_set():
                time.sleep(0.01)
            return
            yield  # pragma: no cover - makes this a generator

        engine = ScannerEngine()
        holder = {}

        def worker():
            holder["result"] = engine.scan_stream(
                "NIFTY 50",
                settings=dict(DEFAULT_SETTINGS),
                period="1y",
                timeframe="D",
                index_symbol="NSEI",
            )

        with (
            patch("scanner.backend.scanner_engine.fetch_index_data", return_value=None),
            patch(
                "scanner.backend.scanner_engine.fetch_batch_yfinance_stream",
                fake_stream,
            ),
            patch.object(ScannerEngine, "_fetch_global_enrichment", return_value={}),
        ):
            th = threading.Thread(target=worker, daemon=True)
            th.start()
            self._wait_until(entered)
            engine.cancel()
            th.join(timeout=15)

        assert not th.is_alive(), "scan_stream did not return after cancel"
        result = holder["result"]
        assert result.error is None
        assert result.cancelled is True  # regression: used to be False
        assert result.results == []

    def test_scan_cancel_during_download_is_reported(self):
        """scan() has the same edge: cancel during the (non-stream) batch
        download leaves an empty batch dict and an empty scoring loop."""
        entered = threading.Event()

        def fake_batch(
            tickers,
            period="1y",
            timeframe="D",
            cancel_event=None,
            on_fallback_progress=None,
            on_keyed_fallback_progress=None,
        ):
            entered.set()
            while cancel_event is not None and not cancel_event.is_set():
                time.sleep(0.01)
            return {}

        engine = ScannerEngine()
        logs: list[str] = []
        engine._log = logs.append  # capture wording without touching scan.log
        holder = {}

        def worker():
            holder["result"] = engine.scan(
                "NIFTY 50",
                settings=dict(DEFAULT_SETTINGS),
                period="1y",
                timeframe="D",
                index_symbol="NSEI",
            )

        with (
            patch("scanner.backend.scanner_engine.fetch_index_data", return_value=None),
            patch("scanner.backend.scanner_engine.fetch_batch_yfinance", fake_batch),
            patch.object(ScannerEngine, "_fetch_global_enrichment", return_value={}),
        ):
            th = threading.Thread(target=worker, daemon=True)
            th.start()
            self._wait_until(entered)
            engine.cancel()
            th.join(timeout=15)

        assert not th.is_alive(), "scan did not return after cancel"
        result = holder["result"]
        assert result.error is None
        assert result.cancelled is True  # regression: used to be False
        assert result.results == []
        # Cancelled tickers were never tried — the summary must not claim
        # the providers failed for them (either message).
        assert any("stopped early" in m for m in logs)
        assert any("not fetched" in m for m in logs)
        assert not any("unavailable on all providers" in m for m in logs)

    def test_finalize_without_cancel_keeps_unavailable_wording(self):
        """Guard the other branch: with no stop requested, missing tickers
        really are provider failures and must still be reported as such."""
        engine = ScannerEngine()
        logs: list[str] = []
        engine._log = logs.append

        engine._finalize_scan(
            ScanResult(),
            dict(DEFAULT_SETTINGS),
            ["AAA", "BBB"],
            [],
            0,
            0,
            {"Bull": 0, "Bear": 0},
            "All",
            batch_data={},
            scan_label="Stream Scan Complete",
        )
        assert any("2 tickers unavailable on all providers" in m for m in logs)
        assert not any("not fetched" in m for m in logs)

    def test_scan_stream_cancel_between_chunks_keeps_partial_results(self):
        """Cancel landing after a chunk was already streamed keeps those
        results and is still reported as cancelled (wind-down path)."""
        entered = threading.Event()
        df = pd.DataFrame({"close": [1.0, 2.0], "volume": [1, 1]})

        def fake_stream(
            tickers,
            period="1y",
            timeframe="D",
            cancel_event=None,
            on_fallback_progress=None,
            on_keyed_fallback_progress=None,
        ):
            yield {"TCS": df}  # first chunk streams normally
            entered.set()
            while cancel_event is not None and not cancel_event.is_set():
                time.sleep(0.01)

        engine = ScannerEngine()
        holder = {}

        def worker():
            holder["result"] = engine.scan_stream(
                "NIFTY 50",
                settings=dict(DEFAULT_SETTINGS),
                period="1y",
                timeframe="D",
                index_symbol="NSEI",
            )

        fake_score = {
            "ticker": "TCS",
            "total": 55.0,
            "trend_dir": "Bull",
            "combined_rating": "GOOD",
        }

        def fake_score_ticker(ticker, df, **kw):
            return fake_score, "Bull"

        with (
            patch("scanner.backend.scanner_engine.fetch_index_data", return_value=None),
            patch(
                "scanner.backend.scanner_engine.fetch_batch_yfinance_stream",
                fake_stream,
            ),
            patch.object(ScannerEngine, "_fetch_global_enrichment", return_value={}),
            patch("scanner.backend.scanner_engine._score_ticker", fake_score_ticker),
        ):
            th = threading.Thread(target=worker, daemon=True)
            th.start()
            self._wait_until(entered)
            engine.cancel()
            th.join(timeout=15)

        assert not th.is_alive(), "scan_stream did not return after cancel"
        result = holder["result"]
        assert result.error is None
        assert result.cancelled is True
        assert [r["ticker"] for r in result.results] == ["TCS"]  # kept

    def test_cancel_idempotent_and_per_scan(self):
        """cancel() is idempotent; a fresh engine starts un-cancelled."""
        engine = ScannerEngine()
        assert not engine._cancel_event.is_set()
        engine.cancel()
        engine.cancel()
        assert engine._cancel_event.is_set()

    def test_cancel_before_scan_starts_is_honored(self):
        """Stop clicked during the start-up window must not be wiped when the
        scan reaches its download phase; engine clears only after the run."""
        engine = ScannerEngine()
        engine.cancel()
        seen = {"cancel_set": None}

        def fake_stream(tickers, period="1y", timeframe="D", cancel_event=None, **_kw):
            seen["cancel_set"] = cancel_event.is_set()
            for _ in ():
                yield {}

        with (
            patch("scanner.backend.scanner_engine.fetch_index_data", return_value=None),
            patch(
                "scanner.backend.scanner_engine.fetch_batch_yfinance_stream",
                fake_stream,
            ),
            patch.object(ScannerEngine, "_fetch_global_enrichment", return_value={}),
        ):
            result = engine.scan_stream(
                "NIFTY 50",
                settings=dict(DEFAULT_SETTINGS),
                period="1y",
                timeframe="D",
                index_symbol="NSEI",
            )

        assert seen["cancel_set"] is True
        assert result.cancelled is True
        assert result.error is None
        assert not engine._cancel_event.is_set()  # reusable after the run


class TestScanWarnings:
    """_build_scan_warnings flags broad-but-weak filters and stays quiet on
    healthy scans (regression guard for the loose-filter warning banner)."""

    def test_broad_filter_few_entries_warns(self):
        settings = {"fast_ma_len": 20, "slow_ma_len": 40, "min_score": 50.0}
        results = [{"total": 52.0, "entry_signal": True}] + [
            {"total": 52.0, "entry_signal": False} for _ in range(44)
        ]
        warnings = _build_scan_warnings(settings, total=51, results=results, passed=10)
        assert len(warnings) == 1
        assert "45/51" in warnings[0]
        assert "only 1 have entry signals" in warnings[0]

    def test_broad_filter_zero_entries_warns_explicitly(self):
        settings = {"fast_ma_len": 20, "slow_ma_len": 40, "min_score": 50.0}
        results = [{"total": 45.0, "entry_signal": False} for _ in range(30)]
        warnings = _build_scan_warnings(settings, total=50, results=results, passed=0)
        assert len(warnings) == 1
        assert "NONE" in warnings[0]

    def test_healthy_scan_no_warning(self):
        settings = {"fast_ma_len": 40, "slow_ma_len": 50, "min_score": 50.0}
        results = [{"total": 62.0, "entry_signal": True} for _ in range(4)] + [
            {"total": 40.0, "entry_signal": False} for _ in range(6)
        ]
        assert _build_scan_warnings(settings, total=51, results=results, passed=4) == []

    def test_small_scan_never_warns(self):
        settings = {"fast_ma_len": 20, "slow_ma_len": 40, "min_score": 50.0}
        results = [{"total": 52.0, "entry_signal": False} for _ in range(20)]
        assert _build_scan_warnings(settings, total=51, results=results, passed=5) == []


class TestV4ScanWarnings:
    """Weekly V4 warns when the data period is too short for the weekly trigger."""

    def test_v4_short_period_warns(self):
        settings = {"strategy": "weekly_v4_swing", "data_period": "6mo"}
        warnings = _build_scan_warnings(settings, total=10, results=[], passed=0)
        assert len(warnings) == 1
        assert "2 Years" in warnings[0]

    def test_v4_two_years_no_warning(self):
        settings = {"strategy": "weekly_v4_swing", "data_period": "2y"}
        assert _build_scan_warnings(settings, total=10, results=[], passed=0) == []

    def test_v4_skips_daily_breadth_warnings(self):
        settings = {"strategy": "weekly_v4_swing", "data_period": "2y"}
        results = [{"total": 40.0, "entry_signal": False} for _ in range(40)]
        assert _build_scan_warnings(settings, total=50, results=results, passed=0) == []


class TestScoreTickerV4:
    """The strategy=weekly_v4_swing branch of _score_ticker: the backtest_v2
    arm/confirm state replaces the daily crossover filter, and the V4 state
    maps onto entry_signal / state / v4_* grid keys."""

    @staticmethod
    def _score(monkeypatch, v4_row, settings_extra=None, trend_filter="All"):
        settings = {
            "min_score": 50.0,
            "strategy": "weekly_v4_swing",
            **(settings_extra or {}),
        }
        monkeypatch.setattr(
            scanner_engine,
            "compute_scores",
            lambda *a, **k: {
                "total": 70.0,
                "combined_rating": "GOOD",
                "ma_bullish": True,
            },
        )
        import scanner.backend.backtest_v2 as btv2

        monkeypatch.setattr(btv2, "scan_ticker_v4", lambda *a, **k: v4_row)
        return _score_ticker(
            "TCS",
            _tiny_df(),
            settings=settings,
            timeframe="D",
            index_df=None,
            trend_filter=trend_filter,
            is_large=True,  # skip enrichment providers in this unit test
            global_data=None,
            enrich=lambda *a: {},
            use_enrichment_cache=False,
        )

    @staticmethod
    def _row(state):
        return {
            "ticker": "TCS",
            "sector": "IT",
            "state": state,
            "cross_date": pd.Timestamp("2026-09-01"),
            "n": 10,
            "score": 62.0,
            "close": 4000.0,
            "level": 3950.0,
            "missing": [] if state == "TRIGGERED" else ["green week"],
            "note": "all gates OK" if state == "TRIGGERED" else "missing: green week",
        }

    def test_triggered_maps_to_entry(self, monkeypatch):
        out, reason = self._score(monkeypatch, self._row("TRIGGERED"))
        assert out is not None
        assert reason == "Bull"
        assert out["state"] == "TRIGGERED"
        assert out["entry_signal"] is True
        assert out["v4_n"] == 10
        assert out["v4_level"] == 3950.0
        assert out["v4_cross_date"] == "2026-09-01"

    def test_armed_row_shows_without_entry(self, monkeypatch):
        out, _ = self._score(monkeypatch, self._row("ARMED"))
        assert out is not None
        assert out["state"] == "ARMED"
        assert out["entry_signal"] is False
        assert out["v4_missing"] == ["green week"]

    def test_none_row_is_filtered(self, monkeypatch):
        out, reason = self._score(monkeypatch, None)
        assert out is None
        assert reason == "filtered"

    def test_poor_rating_gate_still_applies(self, monkeypatch):
        import scanner.backend.backtest_v2 as btv2

        monkeypatch.setattr(
            btv2, "scan_ticker_v4", lambda *a, **k: self._row("TRIGGERED")
        )
        monkeypatch.setattr(
            scanner_engine,
            "compute_scores",
            lambda *a, **k: {
                "total": 70.0,
                "combined_rating": "POOR",
                "ma_bullish": True,
            },
        )
        out, reason = _score_ticker(
            "TCS",
            _tiny_df(),
            settings={"min_score": 50.0, "strategy": "weekly_v4_swing"},
            timeframe="D",
            index_df=None,
            trend_filter="Bullish Only",
            is_large=True,
            global_data=None,
            enrich=lambda *a: {},
            use_enrichment_cache=False,
        )
        assert out is None
        assert reason == "poor_rating"

    def test_daily_strategy_untouched(self, monkeypatch):
        """No strategy key (or daily_screener) keeps the crossover path."""
        monkeypatch.setattr(
            scanner_engine,
            "check_filter",
            lambda *a, **k: {"ma_bullish": True, "crossover_bars_ago": 0},
        )
        monkeypatch.setattr(
            scanner_engine,
            "compute_scores",
            lambda *a, **k: {
                "total": 88.0,
                "combined_rating": "EXCELLENT",
                "ma_bullish": True,
            },
        )
        out, reason = _score_ticker(
            "TCS",
            _tiny_df(),
            settings={"min_score": 50.0, "strategy": "daily_screener"},
            timeframe="D",
            index_df=None,
            trend_filter="All",
            is_large=True,
            global_data=None,
            enrich=lambda *a: {},
            use_enrichment_cache=False,
        )
        assert out is not None
        assert "state" not in out  # daily rows carry no V4 state


# ══════════════════════════════════════════════════════════════════════════════
# Stale universe members — suspended/delisted names still fetched each scan
# ══════════════════════════════════════════════════════════════════════════════


class TestStaleMembers:
    """_find_stale_members flags only names whose data ended long ago."""

    def test_current_frames_not_stale(self):
        batch = {"RELIANCE": _frame_ending(0), "TCS": _frame_ending(2)}
        assert _find_stale_members(batch) == []

    def test_old_frames_flagged_oldest_first(self):
        batch = {
            "FRESH": _frame_ending(5),
            "GSPL": _frame_ending(120),  # halted months ago
            "TATAMETALI": _frame_ending(700),  # merged/delisted 2024
        }
        stale = _find_stale_members(batch)
        assert [t for t, _ in stale] == ["TATAMETALI", "GSPL"]  # oldest first
        assert stale[0][1] < stale[1][1]

    def test_threshold_is_configurable(self):
        batch = {"OLD": _frame_ending(60)}
        assert _find_stale_members(batch, max_age_days=30) == [
            ("OLD", _frame_ending(60).index[-1].date().isoformat())
        ]
        assert _find_stale_members(batch, max_age_days=90) == []

    def test_empty_and_malformed_are_safe(self):
        assert _find_stale_members({}) == []
        assert _find_stale_members({"BROKEN": object()}) == []

    def test_message_lists_names_and_count(self):
        msg = _stale_members_message(
            [("GSPL", "2026-05-11"), ("TATAMETALI", "2024-02-05")]
        )
        assert "2 universe member(s)" in msg
        assert "GSPL (2026-05-11)" in msg
        assert "TATAMETALI (2024-02-05)" in msg

    def test_message_truncates_long_lists(self):
        many = [(f"T{i}", "2026-01-01") for i in range(7)]
        msg = _stale_members_message(many)
        assert "+2 more" in msg

    def test_message_reflects_custom_threshold(self):
        msg = _stale_members_message([("GSPL", "2026-05-11")], max_age_days=90)
        assert "last bar > 90d old" in msg


class TestPromoterProviderExtraction:
    """india_fund branch surfaces trendlyne promoter holding as a provider key."""

    _SETTINGS: ClassVar[dict] = {
        "use_market_sentiment": False,
        "use_social_sentiment": False,
        "use_indian_market": False,
        "use_indian_fundamentals": True,
        "use_insider_data": False,
        "use_market_lens": False,
    }

    @staticmethod
    def _fund_result(promoter):
        from scanner.api.indian_fundamentals import TrendlyneFundamentals

        fund = (
            TrendlyneFundamentals(ticker="X", promoter_holding=promoter)
            if promoter is not None
            else None
        )
        return {
            "trendlyne": fund,
            "screener": None,
            "yahoo_valuation": None,
            "source": "trendlyne" if fund else "none",
        }

    def test_promoter_holding_extracted_and_rounded(self):
        with (
            patch(
                "scanner.api.indian_fundamentals.fetch_indian_fundamentals",
                return_value=self._fund_result(51.798),
            ),
            patch("scanner.api.premium_finance.fetch_shariah_data", return_value=None),
        ):
            out = ScannerEngine()._enrich_with_providers("X", dict(self._SETTINGS), {})
        assert out["_promoter_holding"] == 51.8

    def test_no_promoter_key_without_data(self):
        with (
            patch(
                "scanner.api.indian_fundamentals.fetch_indian_fundamentals",
                return_value=self._fund_result(None),
            ),
            patch("scanner.api.premium_finance.fetch_shariah_data", return_value=None),
        ):
            out = ScannerEngine()._enrich_with_providers("X", dict(self._SETTINGS), {})
        assert "_promoter_holding" not in out

    def test_flag_prefix_gates_promoter_key(self):
        from scanner.backend.scanner_engine import _PROVIDER_FLAG_PREFIXES

        match = next(
            (
                flag
                for prefixes, flag in _PROVIDER_FLAG_PREFIXES
                if any(p.startswith("_promoter") for p in prefixes)
            ),
            None,
        )
        assert match == "use_indian_fundamentals"

    def test_flag_prefix_gates_market_lens_keys(self):
        from scanner.backend.scanner_engine import _PROVIDER_FLAG_PREFIXES

        match = next(
            (
                flag
                for prefixes, flag in _PROVIDER_FLAG_PREFIXES
                if any(p.startswith("_ml_") for p in prefixes)
            ),
            None,
        )
        assert match == "use_market_lens"


class TestMarketLensProviderExtraction:
    """mlens branch: sector is new, promoter yields to trendlyne."""

    _SETTINGS: ClassVar[dict] = {
        "use_market_sentiment": False,
        "use_social_sentiment": False,
        "use_indian_market": False,
        "use_indian_fundamentals": False,
        "use_insider_data": False,
        "use_market_lens": True,
    }

    @staticmethod
    def _profile(promoter="55.0", sector="Banks"):
        prof = {}
        if sector:
            prof["sector"] = sector
        if promoter is not None:
            prof["promoterHolding"] = promoter
        return prof

    def _run(self, monkeypatch, profile):
        from scanner.api import market_lens

        monkeypatch.setattr(market_lens, "get_stock", lambda t: profile)
        with patch("scanner.api.premium_finance.fetch_shariah_data", return_value=None):
            return ScannerEngine()._enrich_with_providers("X", dict(self._SETTINGS), {})

    def test_sector_and_promoter_surface(self, monkeypatch):
        out = self._run(monkeypatch, self._profile())
        assert out["_ml_sector"] == "Banks"
        assert out["_promoter_holding"] == 55.0

    def test_promoter_yields_to_trendlyne(self, monkeypatch):
        from scanner.api import market_lens
        from scanner.api.indian_fundamentals import TrendlyneFundamentals

        monkeypatch.setattr(market_lens, "get_stock", lambda t: self._profile())
        settings = {**self._SETTINGS, "use_indian_fundamentals": True}
        with (
            patch(
                "scanner.api.indian_fundamentals.fetch_indian_fundamentals",
                return_value={
                    "trendlyne": TrendlyneFundamentals(
                        ticker="X", promoter_holding=51.798
                    ),
                    "screener": None,
                    "yahoo_valuation": None,
                    "source": "trendlyne",
                },
            ),
            patch("scanner.api.premium_finance.fetch_shariah_data", return_value=None),
        ):
            out = ScannerEngine()._enrich_with_providers("X", dict(settings), {})
        assert out["_promoter_holding"] == 51.8
        assert out["_ml_sector"] == "Banks"

    def test_flag_off_skips_fetch(self, monkeypatch):
        from scanner.api import market_lens

        def boom(t):
            raise AssertionError("fetch must not run when flag is off")

        monkeypatch.setattr(market_lens, "get_stock", boom)
        settings = {**self._SETTINGS, "use_market_lens": False}
        with patch("scanner.api.premium_finance.fetch_shariah_data", return_value=None):
            out = ScannerEngine()._enrich_with_providers("X", dict(settings), {})
        assert "_ml_sector" not in out

    def test_missing_profile_is_quiet(self, monkeypatch):
        out = self._run(monkeypatch, {})
        assert "_ml_sector" not in out
        assert "_promoter_holding" not in out


class TestPrepareScanMarketLensFilter:
    def test_settings_filter_narrows_universe(self, monkeypatch):
        from scanner.api import market_lens
        from scanner.backend import scanner_engine as eng_mod

        monkeypatch.setattr(eng_mod, "get_universe", lambda u: ["AAA", "BBB", "CCC"])
        monkeypatch.setattr(eng_mod, "fetch_index_data", lambda *a, **k: None)
        monkeypatch.setattr(eng_mod, "strip_dead_members", lambda t: (t, []))
        profiles = {"AAA": {"peRatio": 20}, "BBB": {"peRatio": 80}, "CCC": None}
        monkeypatch.setattr(market_lens, "get_stock", lambda t: profiles[t])

        engine = ScannerEngine()
        logs = []
        monkeypatch.setattr(engine, "_log", lambda m, *a, **k: logs.append(str(m)))
        monkeypatch.setattr(engine, "_progress", lambda *a, **k: None)
        monkeypatch.setattr(engine, "_fetch_global_enrichment", lambda s: {})

        tickers, _index_df, _gd, _large = engine._prepare_scan(
            "NIFTY 50",
            {"use_market_lens": True, "ml_filter_pe_max": 40.0},
            "1y",
            "D",
            "All",
            "NSEI",
        )
        assert tickers == ["AAA"]
        assert any("3 -> 1" in line for line in logs)

    def test_bad_settings_value_skips_filter(self, monkeypatch):
        from scanner.api import market_lens
        from scanner.backend import scanner_engine as eng_mod

        monkeypatch.setattr(eng_mod, "get_universe", lambda u: ["AAA", "BBB"])
        monkeypatch.setattr(eng_mod, "fetch_index_data", lambda *a, **k: None)
        monkeypatch.setattr(eng_mod, "strip_dead_members", lambda t: (t, []))

        def boom(t):
            raise AssertionError("filter must not run — float() fails first")

        monkeypatch.setattr(market_lens, "get_stock", boom)

        engine = ScannerEngine()
        logs = []
        monkeypatch.setattr(engine, "_log", lambda m, *a, **k: logs.append(str(m)))
        monkeypatch.setattr(engine, "_progress", lambda *a, **k: None)
        monkeypatch.setattr(engine, "_fetch_global_enrichment", lambda s: {})

        tickers, *_ = engine._prepare_scan(
            "NIFTY 50",
            {"use_market_lens": True, "ml_filter_pe_max": "garbage"},
            "1y",
            "D",
            "All",
            "NSEI",
        )
        assert tickers == ["AAA", "BBB"]
        assert any("filter skipped" in line for line in logs)

    def test_flag_off_leaves_universe_untouched(self, monkeypatch):
        from scanner.api import market_lens
        from scanner.backend import scanner_engine as eng_mod

        monkeypatch.setattr(eng_mod, "get_universe", lambda u: ["AAA", "BBB"])
        monkeypatch.setattr(eng_mod, "fetch_index_data", lambda *a, **k: None)
        monkeypatch.setattr(eng_mod, "strip_dead_members", lambda t: (t, []))

        def boom(t):
            raise AssertionError("filter must not run when flag is off")

        monkeypatch.setattr(market_lens, "get_stock", boom)

        engine = ScannerEngine()
        monkeypatch.setattr(engine, "_log", lambda m, *a, **k: None)
        monkeypatch.setattr(engine, "_progress", lambda *a, **k: None)
        monkeypatch.setattr(engine, "_fetch_global_enrichment", lambda s: {})

        tickers, *_ = engine._prepare_scan(
            "NIFTY 50",
            {
                "use_market_lens": False,
                "ml_filter_pe_max": 40.0,
                "ml_filter_sectors": "Banks",
            },
            "1y",
            "D",
            "All",
            "NSEI",
        )
        assert tickers == ["AAA", "BBB"]


def test_scan_stream_keyed_fallback_progress_is_monotonic(monkeypatch):
    """Generic and keyed fallback progress use separate monotonic ranges/labels."""
    engine = ScannerEngine()
    events = []
    engine.set_progress_callback(lambda p, text: events.append((p, text)))
    engine._log = lambda msg: None

    def fake_stream(
        tickers,
        period="1y",
        timeframe="D",
        cancel_event=None,
        on_fallback_progress=None,
        on_keyed_fallback_progress=None,
    ):
        on_fallback_progress(0, 2)
        on_fallback_progress(2, 2)
        on_keyed_fallback_progress(0, 2)
        on_keyed_fallback_progress(2, 2)
        if False:
            yield {}

    monkeypatch.setattr(
        engine, "_prepare_scan", lambda *a, **k: (["AAA"], None, {}, False)
    )
    monkeypatch.setattr(
        scanner_engine, "fetch_batch_yfinance_stream", fake_stream
    )
    result = engine.scan_stream(
        "TEST", dict(DEFAULT_SETTINGS), index_symbol="NSEI"
    )

    assert result.error is None
    fallback_events = [e for e in events if "fallback fetch" in e[1].lower()]
    assert [p for p, _ in fallback_events] == pytest.approx(
        [0.08, 0.09, 0.09, 0.10]
    )
    assert "Twelve Data" in fallback_events[2][1]
    assert "jugaad/nselib/marketlens" in fallback_events[0][1]


def test_scan_stream_clears_cancel_event_on_unhandled_error(monkeypatch):
    """scan_stream always clears _cancel_event in finally, even if an error escapes."""
    engine = ScannerEngine()
    engine.cancel()
    monkeypatch.setattr(
        engine,
        "_scan_stream_impl",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("unexpected")),
    )
    with pytest.raises(RuntimeError, match="unexpected"):
        engine.scan_stream("TEST", dict(DEFAULT_SETTINGS), index_symbol="NSEI")
    assert not engine._cancel_event.is_set()


def test_prepare_scan_logs_v4_header_and_short_daily_history_warning(monkeypatch):
    """V4 logs weekly trigger params; Daily logs a short-history warning."""
    import pandas as pd

    logs: list[str] = []
    engine = ScannerEngine()
    engine.set_log_callback(logs.append)
    monkeypatch.setattr(scanner_engine, "get_universe", lambda u: ["RELIANCE"])
    monkeypatch.setattr(
        scanner_engine, "strip_dead_members", lambda t: (list(t), [])
    )
    monkeypatch.setattr(engine, "_fetch_global_enrichment", lambda s: {})

    short_idx = pd.DataFrame(
        {"close": [100.0] * 30},
        index=pd.bdate_range("2025-01-01", periods=30),
    )
    monkeypatch.setattr(scanner_engine, "fetch_index_data", lambda *a, **k: short_idx)

    engine._prepare_scan(
        "NIFTY 50",
        {
            **DEFAULT_SETTINGS,
            "fast_ma_len": 40,
            "slow_ma_len": 50,
            "crossover_lookback": 20,
            "use_market_lens": False,
        },
        "6mo",
        "D",
        "All",
        "NSEI",
    )
    assert any("shorter than required" in m for m in logs)

    logs.clear()
    engine._prepare_scan(
        "NIFTY 50",
        {**DEFAULT_SETTINGS, "strategy": "weekly_v4_swing", "use_market_lens": False},
        "2y",
        "D",
        "All",
        "NSEI",
    )
    assert any("WeeklyTrigger=HMA18/EMA44" in m for m in logs)


def test_v4_trend_filter_gates_buy_and_bearish_sell(monkeypatch):
    """Weekly V4 enforces TRIGGERED on Bullish Only and SELL on Bearish Only."""
    import scanner.backend.backtest_v2 as btv2

    armed = {
        "ticker": "TCS",
        "sector": "IT",
        "state": "ARMED",
        "cross_date": pd.Timestamp("2026-09-01"),
        "n": 4,
        "score": 60.0,
        "close": 4000.0,
        "level": 3950.0,
        "missing": ["green week"],
        "note": "missing: green week",
    }
    monkeypatch.setattr(btv2, "scan_ticker_v4", lambda *a, **k: armed)
    monkeypatch.setattr(
        scanner_engine,
        "compute_scores",
        lambda *a, **k: {"total": 75.0, "combined_rating": "GOOD", "ma_bullish": True},
    )
    out, reason = _score_ticker(
        "TCS",
        _tiny_df(),
        settings={"min_score": 50.0, "strategy": "weekly_v4_swing"},
        timeframe="D",
        index_df=None,
        trend_filter="Bullish Only",
        is_large=True,
        global_data=None,
        enrich=lambda *a: {},
        use_enrichment_cache=False,
    )
    assert (out, reason) == (None, "filtered")

    bear_row = {
        "ticker": "TCS",
        "sector": "IT",
        "state": "SELL",
        "cross_date": pd.Timestamp("2026-09-01"),
        "n": 1,
        "score": None,
        "close": 3500.0,
        "level": 3600.0,
        "missing": [],
        "note": "weekly bear SELL",
    }
    monkeypatch.setattr(btv2, "scan_bear_v4", lambda *a, **k: bear_row)
    monkeypatch.setattr(
        scanner_engine,
        "compute_scores",
        lambda *a, **k: {
            "total": 25.0,
            "combined_rating": "POOR",
            "ma_bullish": False,
        },
    )
    out_b, r_b = _score_ticker(
        "TCS",
        _tiny_df(),
        settings={"min_score": 50.0, "strategy": "weekly_v4_swing"},
        timeframe="D",
        index_df=None,
        trend_filter="Bearish Only",
        is_large=True,
        global_data=None,
        enrich=lambda *a: {},
        use_enrichment_cache=False,
    )
    assert out_b is not None
    assert r_b == "Bear"
    assert out_b["sell_signal"] is True
    assert out_b["entry_signal"] is False


def test_phase2_enrichment_drops_bullish_rows_still_missing_buy(monkeypatch):
    """Large-universe Phase-2 removes rows whose score still fails after enrichment."""
    engine = ScannerEngine()
    engine._log = lambda m: None
    engine._progress = lambda *a: None
    tally = scanner_engine._ScoreTally()
    tally.directions = {"Bull": 2, "Bear": 0}

    rows = [
        {"ticker": "PASS", "total": 45.0, "trend_dir": "Bull", "entry_signal": False},
        {"ticker": "FAIL", "total": 42.0, "trend_dir": "Bull", "entry_signal": False},
    ]

    def fake_enrich(top, batch_data, **kw):
        top[0]["entry_signal"] = True
        top[0]["combined_rating"] = "GOOD"
        top[1]["entry_signal"] = False
        top[1]["combined_rating"] = "GOOD"
        return top

    monkeypatch.setattr(scanner_engine, "_enrich_rows_in_place", fake_enrich)
    kept_top, kept_all = engine._run_phase2_enrichment(
        rows,
        {},
        settings=dict(DEFAULT_SETTINGS),
        global_data=None,
        timeframe="D",
        index_df=None,
        trend_filter="Bullish Only",
        tally=tally,
        stream=False,
    )
    assert [r["ticker"] for r in kept_top] == ["PASS"]
    assert [r["ticker"] for r in kept_all] == ["PASS"]
    assert tally.filtered == 1
    assert tally.directions["Bull"] == 1
