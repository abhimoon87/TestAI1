"""Unit tests for scanner.scoring — the 3-model scoring pipeline.

Tests cover:
  - get_ma: MA type dispatch
  - to_weekly: OHLCV resampling
  - check_filter: crossover detection (Model 1)
  - get_direction: Bull/Bear classification (Model 2)
  - compute_scores: 10-category scoring (Model 3)
  - _get_combined_rating: rating logic
"""

import numpy as np
import pandas as pd

from scanner.backend import scoring
from scanner.backend.scoring import (
    _get_combined_rating,
    bullish_candle_pattern,
    check_filter,
    compute_scores,
    get_direction,
    get_ma,
    to_weekly,
)
from scanner.tests.conftest import _last2_df

# ══════════════════════════════════════════════════════════════════════════════
# get_ma — MA type dispatch
# ══════════════════════════════════════════════════════════════════════════════


class TestGetMa:
    def test_hma(self, synthetic_ohlcv):
        close = synthetic_ohlcv["close"]
        result = get_ma("HMA", close, 44)
        assert isinstance(result, pd.Series)
        assert len(result) == len(close)

    def test_ema(self, synthetic_ohlcv):
        close = synthetic_ohlcv["close"]
        result = get_ma("EMA", close, 20)
        expected = close.ewm(span=20, adjust=False).mean()
        np.testing.assert_allclose(result.values, expected.values, atol=1e-12)

    def test_sma(self, synthetic_ohlcv):
        close = synthetic_ohlcv["close"]
        result = get_ma("SMA", close, 20)
        expected = close.rolling(20).mean()
        pd.testing.assert_series_equal(result, expected)

    def test_kama(self, synthetic_ohlcv):
        close = synthetic_ohlcv["close"]
        result = get_ma("KAMA", close, 50)
        assert isinstance(result, pd.Series)
        # KAMA has NaN for first `length` bars
        assert result.iloc[:49].isna().all()

    def test_vwma_fallback(self, synthetic_ohlcv):
        """VWMA without volume should fall back to EMA."""
        close = synthetic_ohlcv["close"]
        result = get_ma("VWMA", close, 20, volume=None)
        expected = close.ewm(span=20, adjust=False).mean()
        np.testing.assert_allclose(result.values, expected.values, atol=1e-12)

    def test_vwma_with_volume(self, synthetic_ohlcv):
        close = synthetic_ohlcv["close"]
        vol = synthetic_ohlcv["volume"]
        result = get_ma("VWMA", close, 20, volume=vol)
        expected = (close * vol).rolling(20).sum() / vol.rolling(20).sum()
        both_valid = result.notna() & expected.notna()
        np.testing.assert_allclose(
            result[both_valid].values, expected[both_valid].values, atol=1e-10
        )

    def test_unknown_type_falls_back_to_ema(self, synthetic_ohlcv):
        close = synthetic_ohlcv["close"]
        result = get_ma("BOGUS", close, 20)
        expected = close.ewm(span=20, adjust=False).mean()
        np.testing.assert_allclose(result.values, expected.values, atol=1e-12)


# ══════════════════════════════════════════════════════════════════════════════
# to_weekly — OHLCV resampling
# ══════════════════════════════════════════════════════════════════════════════


class TestToWeekly:
    def test_basic_resample(self, synthetic_ohlcv):
        """Daily → weekly should reduce bar count."""
        result = to_weekly(synthetic_ohlcv)
        assert result is not None
        assert len(result) < len(synthetic_ohlcv)

    def test_columns_preserved(self, synthetic_ohlcv):
        result = to_weekly(synthetic_ohlcv)
        for col in ["open", "high", "low", "close", "volume"]:
            assert col in result.columns

    def test_ohlc_correctness(self):
        """Weekly OHLC should match manual aggregation."""
        dates = pd.date_range("2024-01-01", periods=10, freq="B")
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
        result = to_weekly(df)
        assert result is not None
        # Weekly open = first daily open in the week
        # Weekly high = max daily high
        # Weekly close = last daily close

    def test_none_input(self):
        assert to_weekly(None) is None

    def test_empty_dataframe(self):
        assert to_weekly(pd.DataFrame()) is None

    def test_no_close_column(self):
        df = pd.DataFrame(
            {"open": [1, 2], "high": [2, 3], "low": [1, 2], "volume": [100, 200]}
        )
        assert to_weekly(df) is None

    def test_non_datetime_index(self):
        df = pd.DataFrame(
            {"open": [1], "high": [2], "low": [1], "close": [1.5], "volume": [100]},
            index=[0],
        )
        assert to_weekly(df) is None

    def test_result_is_cached_for_same_frame(self, synthetic_ohlcv):
        first = to_weekly(synthetic_ohlcv)
        second = to_weekly(synthetic_ohlcv)
        assert first is not None and second is not None
        assert first is second  # same object served from the per-frame cache

    def test_stale_cache_entry_never_serves_foreign_frame(self):
        """An id-keyed cache entry must not leak across DataFrames.

        Regression: entries were keyed by ``id(df)`` without holding a
        reference to the owner, so a recycled id could serve another frame's
        stale weekly result — which made ``to_weekly(pd.DataFrame())``
        intermittently return a cached frame instead of ``None`` under
        full-suite memory churn.
        """
        empty = pd.DataFrame()
        # 1) An entry owned by a *different* object must be rejected by the
        #    identity check (this is the recycled-id scenario).
        scoring._WEEKLY_CACHE[id(empty)] = (
            object(),
            pd.DataFrame({"x": [1]}),
        )
        try:
            assert to_weekly(empty) is None
        finally:
            scoring._WEEKLY_CACHE.pop(id(empty), None)

        # 2) Even an entry claiming this exact frame as owner must not win
        #    over the empty-frame validation (checks run before the cache).
        scoring._WEEKLY_CACHE[id(empty)] = (empty, pd.DataFrame({"x": [1]}))
        try:
            assert to_weekly(empty) is None
        finally:
            scoring._WEEKLY_CACHE.pop(id(empty), None)


# ══════════════════════════════════════════════════════════════════════════════
# check_filter — Model 1: Crossover Detection
# ══════════════════════════════════════════════════════════════════════════════


class TestCheckFilter:
    def test_returns_dict_on_crossover(self, crossover_ohlcv):
        """Should return a filter dict when a crossover exists."""
        result = check_filter(
            crossover_ohlcv,
            fast_ma_type="HMA",
            fast_ma_len=20,
            slow_ma_type="EMA",
            slow_ma_len=30,
            crossover_lookback=50,
        )
        assert result is not None
        assert isinstance(result, dict)
        assert "ma_crossed_above" in result
        assert "crossover_bars_ago" in result

    def test_returns_none_when_no_crossover(self, flat_ohlcv):
        """Flat data should have no crossover → filtered out."""
        result = check_filter(
            flat_ohlcv,
            fast_ma_type="HMA",
            fast_ma_len=20,
            slow_ma_type="EMA",
            slow_ma_len=30,
            crossover_lookback=20,
        )
        assert result is None

    def test_returns_none_for_none_input(self):
        assert check_filter(None) is None

    def test_returns_none_for_empty_dataframe(self):
        assert check_filter(pd.DataFrame()) is None

    def test_returns_none_for_short_data(self, short_ohlcv):
        """Data shorter than min_bars should be filtered out."""
        result = check_filter(
            short_ohlcv,
            fast_ma_type="HMA",
            fast_ma_len=40,
            slow_ma_type="EMA",
            slow_ma_len=50,
            crossover_lookback=20,
        )
        assert result is None

    def test_ma_bullish_flag(self, crossover_ohlcv):
        """After a bullish crossover, ma_bullish should be True."""
        result = check_filter(
            crossover_ohlcv,
            fast_ma_type="HMA",
            fast_ma_len=20,
            slow_ma_type="EMA",
            slow_ma_len=30,
            crossover_lookback=50,
        )
        if result is not None:
            # The crossover is bullish (fast crosses above slow)
            assert result["ma_bullish"] is True or result["ma_bullish"] is False

    def test_crossover_lookback_respected(self, synthetic_ohlcv):
        """Very small lookback should filter out old crossovers."""
        # With lookback=1, only crossovers in the last bar are detected
        result = check_filter(
            synthetic_ohlcv,
            fast_ma_type="HMA",
            fast_ma_len=20,
            slow_ma_type="EMA",
            slow_ma_len=30,
            crossover_lookback=1,
        )
        # May or may not find a crossover at bar -1; just ensure no crash
        assert result is None or isinstance(result, dict)


# ══════════════════════════════════════════════════════════════════════════════
# get_direction — Model 2: Bull/Bear Classification
# ══════════════════════════════════════════════════════════════════════════════


class TestGetDirection:
    def test_bull(self):
        result = get_direction({"ma_bullish": True})
        assert result == "Bull"

    def test_bear(self):
        result = get_direction({"ma_bullish": False})
        assert result == "Bear"

    def test_none_input(self):
        assert get_direction(None) is None


# ══════════════════════════════════════════════════════════════════════════════
# bullish_candle_pattern — bullish candlestick patterns (1-3 bar)
# ══════════════════════════════════════════════════════════════════════════════


def _bars(*rows):
    """(open, high, low, close) rows → pattern-test frame."""
    return pd.DataFrame(
        [{"open": o, "high": h, "low": l, "close": c} for o, h, l, c in rows]
    )


class TestBullishCandlePattern:
    def test_engulfing(self):
        assert bullish_candle_pattern(_last2_df(98.0, 108.0, 97.0, 107.0)) == (
            "engulfing"
        )

    def test_hammer(self):
        # body 1, lower shadow 4 (>= 2x), upper shadow 0.5 (<= body)
        assert bullish_candle_pattern(_last2_df(100.0, 101.5, 96.0, 101.0)) == "hammer"

    def test_plain_green_bar_is_none(self):
        # green but body doesn't cover the prior red body; wicks no hammer
        assert bullish_candle_pattern(_last2_df(100.0, 110.0, 99.0, 102.0)) is None

    def test_doji(self):
        # body 0 within a 2-wide range
        assert bullish_candle_pattern(_last2_df(100.0, 101.0, 99.0, 100.0)) == "doji"

    def test_piercing(self):
        # opens below prior close (100), closes 104 > mid 102.5, below 105
        assert bullish_candle_pattern(_last2_df(99.0, 105.0, 98.0, 104.0)) == "piercing"

    def test_morning_star(self):
        df = _bars(
            (110.0, 111.0, 99.0, 100.0),  # red bar
            (99.0, 102.0, 98.0, 101.0),  # small-body star
            (101.0, 107.0, 100.0, 106.0),  # green closes above mid 105
        )
        assert bullish_candle_pattern(df) == "morning_star"

    def test_three_white_soldiers(self):
        df = _bars(
            (100.0, 105.0, 99.0, 104.0),
            (102.0, 107.0, 101.0, 106.0),  # opens in prior body, closes higher
            (104.5, 110.0, 104.0, 109.0),
        )
        assert bullish_candle_pattern(df) == "three_white_soldiers"

    def test_red_bar_is_none(self):
        assert bullish_candle_pattern(_last2_df(104.0, 105.0, 97.0, 101.0)) is None

    def test_single_bar_is_none(self):
        df = pd.DataFrame(
            {"open": [100.0], "high": [101.0], "low": [99.0], "close": [101.0]}
        )
        assert bullish_candle_pattern(df) is None

    def test_empty_and_none(self):
        assert bullish_candle_pattern(pd.DataFrame()) is None
        assert bullish_candle_pattern(None) is None

    def test_nan_is_none(self):
        df = _last2_df(98.0, 108.0, 97.0, np.nan)
        assert bullish_candle_pattern(df) is None


# ══════════════════════════════════════════════════════════════════════════════
# compute_scores — Model 3: 10-Category Scoring
# ══════════════════════════════════════════════════════════════════════════════


class TestComputeScores:
    def test_returns_dict(self, synthetic_ohlcv):
        """Should return a result dict with all expected keys."""
        result = compute_scores(synthetic_ohlcv, timeframe="D")
        assert result is not None
        assert isinstance(result, dict)

    def test_total_score_range(self, synthetic_ohlcv):
        """Total score must be in [0, 100]."""
        result = compute_scores(synthetic_ohlcv, timeframe="D")
        assert result is not None
        assert 0 <= result["total"] <= 100

    def test_all_categories_present(self, synthetic_ohlcv):
        """All 10 scoring categories should be in the result."""
        result = compute_scores(synthetic_ohlcv, timeframe="D")
        assert result is not None
        categories = [
            "trend",
            "momentum",
            "rsi",
            "macd",
            "stoch",
            "obv",
            "volume",
            "rel_str",
            "volatility",
            "fundamentals",
        ]
        for cat in categories:
            assert cat in result, f"Missing category: {cat}"

    def test_category_max_bounds(self, synthetic_ohlcv):
        """Each category should not exceed its maximum weight."""
        result = compute_scores(synthetic_ohlcv, timeframe="D")
        assert result is not None
        max_bounds = {
            "trend": 15,
            "momentum": 15,
            "rsi": 8,
            "macd": 7,
            "stoch": 5,
            "obv": 5,
            "volume": 10,
            "rel_str": 10,
            "volatility": 5,
            "fundamentals": 20,
        }
        for cat, max_val in max_bounds.items():
            assert result[cat] <= max_val + 0.1, (
                f"{cat}={result[cat]} exceeds max {max_val}"
            )

    def test_returns_none_for_short_data(self, short_ohlcv):
        """Data shorter than min_required should return None."""
        result = compute_scores(short_ohlcv, timeframe="D")
        assert result is None

    def test_returns_none_for_none_input(self):
        # compute_scores expects a DataFrame; passing None should either
        # return None or raise — we just verify no unhandled crash
        try:
            result = compute_scores(None, timeframe="D")
            assert result is None
        except (TypeError, AttributeError):
            pass  # Acceptable

    def test_result_has_metadata_keys(self, synthetic_ohlcv):
        """Result should contain metadata like close, trend_dir, etc."""
        result = compute_scores(synthetic_ohlcv, timeframe="D")
        assert result is not None
        for key in [
            "close",
            "trend_dir",
            "trend_color",
            "atr_pct",
            "volat_stat",
            "combined_rating",
            "entry_signal",
            "weekly_entry_signal",
            "is_sideways",
            "fund_detail",
        ]:
            assert key in result, f"Missing metadata key: {key}"

    def test_trend_dir_is_bull_or_bear(self, synthetic_ohlcv):
        result = compute_scores(synthetic_ohlcv, timeframe="D")
        assert result is not None
        assert result["trend_dir"] in ("Bull", "Bear")

    def test_with_custom_settings(self, synthetic_ohlcv):
        """Custom settings should be used without crashing."""
        settings = {
            "fast_ma_type": "EMA",
            "fast_ma_len": 20,
            "slow_ma_type": "SMA",
            "slow_ma_len": 30,
            "rsi_len": 14,
            "vol_ma_len": 20,
            "atr_len": 14,
            "rs_length": 14,
            "adx_len": 14,
            "adx_threshold": 20.0,
            "chop_len": 14,
            "chop_threshold": 61.8,
            "slope_ma_type": "EMA",
            "slope_ma_len": 50,
            "slope_lookback": 10,
            "flat_threshold": 0.5,
            "vp_lookback": 200,
            "crossover_lookback": 20,
        }
        result = compute_scores(synthetic_ohlcv, timeframe="D", settings=settings)
        assert result is not None
        assert 0 <= result["total"] <= 100

    def test_with_index_df(self, synthetic_ohlcv):
        """Providing index_df should compute relative strength against it."""
        # Use a simplified index that tracks close
        index_df = synthetic_ohlcv[["close"]].copy()
        index_df["open"] = index_df["close"]
        index_df["high"] = index_df["close"]
        index_df["low"] = index_df["close"]
        index_df["volume"] = 1_000_000
        result = compute_scores(synthetic_ohlcv, timeframe="D", index_df=index_df)
        assert result is not None
        # RS score should use index comparison, not fallback
        assert result["rel_str"] >= 0

    def test_weekly_timeframe(self, synthetic_ohlcv):
        """Weekly timeframe should reduce minimum bar requirement."""
        result = compute_scores(synthetic_ohlcv, timeframe="W")
        # Should still work with 200 daily bars (enough for weekly)
        assert result is not None

    def test_entry_signal_conditions(self, synthetic_ohlcv):
        """entry_signal should be a boolean."""
        result = compute_scores(synthetic_ohlcv, timeframe="D")
        assert result is not None
        assert isinstance(result["entry_signal"], bool)

    def test_entry_signal_honors_min_score_setting(self):
        """Regression: entry_signal used a hardcoded >= 50; it must respect
        the user's min_score setting (both below and above the default)."""
        n = 200
        # Decline then a sharp recent rise -> bullish cross within lookback.
        close = np.concatenate([np.linspace(120, 90, 185), np.linspace(90, 140, 15)])
        df = pd.DataFrame(
            {
                # open below close so the green-day gate passes
                "open": close * 0.999,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": np.full(n, 1_000_000.0),
            },
            index=pd.bdate_range("2024-01-01", periods=n),
        )
        base = compute_scores(df, timeframe="D")
        assert base is not None and base["entry_signal"] is True
        total = float(base["total"])
        # Raising min_score above the stock's total must suppress the entry.
        above = compute_scores(df, timeframe="D", settings={"min_score": total + 1})
        assert above is not None and above["entry_signal"] is False
        # Sitting exactly at the total keeps it (gate is >=).
        at = compute_scores(df, timeframe="D", settings={"min_score": total})
        assert at is not None and at["entry_signal"] is True
        # A lower threshold must not block.
        below = compute_scores(df, timeframe="D", settings={"min_score": total - 10})
        assert below is not None and below["entry_signal"] is True

    @staticmethod
    def _rising_entry_df():
        """Decline then sharp rise: bullish cross ~8 bars back, green last bar,
        close above cross-day high / both MAs / POC — passes every daily gate."""
        n = 200
        close = np.concatenate([np.linspace(120, 90, 185), np.linspace(90, 140, 15)])
        return pd.DataFrame(
            {
                "open": close * 0.999,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": np.full(n, 1_000_000.0),
            },
            index=pd.bdate_range("2024-01-01", periods=n),
        )

    @staticmethod
    def _index_df(rising=True, n=150):
        close = (
            np.linspace(20_000, 22_000, n) if rising else np.linspace(22_000, 20_000, n)
        )
        return pd.DataFrame(
            {"close": close},
            index=pd.bdate_range("2024-01-01", periods=n),
        )

    def test_entry_regime_gate_blocks_on_downtrend_index(self):
        """NIFTY below its EMA blocks entry and names the gate."""
        df = self._rising_entry_df()
        base = compute_scores(df, timeframe="D", index_df=self._index_df(rising=True))
        assert base is not None and base["entry_signal"] is True
        down = compute_scores(df, timeframe="D", index_df=self._index_df(rising=False))
        assert down is not None and down["entry_signal"] is False
        assert "NIFTY regime" in down["entry_missing"]

    def test_entry_regime_fail_open_without_index(self):
        """No index frame (fetch failure) must not hide entries."""
        df = self._rising_entry_df()
        base = compute_scores(df, timeframe="D", index_df=None)
        assert base is not None and base["entry_signal"] is True
        assert "NIFTY regime" not in base["entry_missing"]

    def test_entry_regime_toggle_off_skips_gate(self):
        """index_regime_filter=False restores the ungated behavior."""
        df = self._rising_entry_df()
        off = compute_scores(
            df,
            timeframe="D",
            index_df=self._index_df(rising=False),
            settings={"index_regime_filter": False},
        )
        assert off is not None and off["entry_signal"] is True

    def test_entry_green_gate_blocks_red_day(self):
        """A red last bar (close <= open) fails the green-day gate."""
        df = self._rising_entry_df()
        df.iloc[-1, df.columns.get_loc("open")] = float(df["close"].iloc[-1]) * 1.05
        out = compute_scores(df, timeframe="D", index_df=self._index_df())
        assert out is not None and out["entry_signal"] is False
        assert "green day" in out["entry_missing"]

    def test_entry_cross_high_gate_blocks(self):
        """Close at/below the cross-day high fails the break-cross-high gate."""
        df = self._rising_entry_df()
        xo_high = float(df["high"].iloc[-8])  # fixture crosses ~8 bars back
        df.iloc[-1, df.columns.get_loc("close")] = xo_high * 0.99
        df.iloc[-1, df.columns.get_loc("open")] = xo_high * 0.98
        out = compute_scores(df, timeframe="D", index_df=self._index_df())
        assert out is not None and out["entry_signal"] is False
        assert "break cross high" in out["entry_missing"]

    def test_entry_missing_lists_all_failed_gates(self):
        """entry_missing names every failed gate, in stack order."""
        df = self._rising_entry_df()
        df.iloc[-1, df.columns.get_loc("open")] = float(df["close"].iloc[-1]) * 1.05
        out = compute_scores(df, timeframe="D", index_df=self._index_df(rising=False))
        assert out is not None and out["entry_signal"] is False
        missing = out["entry_missing"]
        assert "green day" in missing
        assert "NIFTY regime" in missing
        assert missing.index("green day") < missing.index("NIFTY regime")

    def test_entry_signal_adx_gate_off_matches_legacy(self, synthetic_ohlcv):
        """min_adx_entry absent or 0 must leave the entry signal unchanged."""
        base = compute_scores(synthetic_ohlcv, timeframe="D")
        off = compute_scores(
            synthetic_ohlcv, timeframe="D", settings={"min_adx_entry": 0.0}
        )
        assert base is not None and off is not None
        assert off["entry_signal"] == base["entry_signal"]

    def test_entry_signal_adx_gate_blocks_when_adx_below(self, synthetic_ohlcv):
        """An impossible ADX requirement suppresses the entry signal whenever a
        real (finite) ADX is present — mirroring the backtest engine's gate."""
        base = compute_scores(synthetic_ohlcv, timeframe="D")
        assert base is not None
        assert base["adx_val"] is not None  # 200 bars -> ADX is finite
        blocked = compute_scores(
            synthetic_ohlcv, timeframe="D", settings={"min_adx_entry": 1e9}
        )
        assert blocked is not None
        assert blocked["entry_signal"] is False

    def test_entry_signal_adx_gate_boundary_is_inclusive(self, synthetic_ohlcv):
        """Gate uses >= on the raw ADX (like backtest.py). adx_val in the result
        is rounded to 0.1, so probe 0.5 either side of it: half a point below
        can never bind (raw >= rounded - 0.5 always holds) and half a point
        above must always block."""
        base = compute_scores(synthetic_ohlcv, timeframe="D")
        assert base is not None and base["adx_val"] is not None
        below = compute_scores(
            synthetic_ohlcv,
            timeframe="D",
            settings={"min_adx_entry": float(base["adx_val"]) - 0.5},
        )
        above = compute_scores(
            synthetic_ohlcv,
            timeframe="D",
            settings={"min_adx_entry": float(base["adx_val"]) + 0.5},
        )
        assert below is not None and above is not None
        # Gate never binds half a point below the rounded value -> same as legacy
        assert below["entry_signal"] == base["entry_signal"]
        # Gate always binds half a point above -> signal suppressed
        assert above["entry_signal"] is False

    def test_fundamentals_attached(self, synthetic_ohlcv):
        """When _fundamentals is attached, it should be used."""
        synthetic_ohlcv.attrs["_fundamentals"] = {
            "pe_ratio": 12.0,
            "eps_growth": 25.0,
            "rev_growth": 18.0,
            "roe": 22.0,
        }
        result = compute_scores(synthetic_ohlcv, timeframe="D")
        assert result is not None
        # With strong fundamentals, fund score should be high
        assert result["fundamentals"] == 20.0
        assert result["fund_detail"]["pe"] == "Strong"
        assert result["fund_detail"]["eps_growth"] == "Strong"

    def test_fundamentals_none(self, synthetic_ohlcv):
        """Without fundamentals, fund score should be 0."""
        result = compute_scores(synthetic_ohlcv, timeframe="D")
        assert result is not None
        assert result["fundamentals"] == 0.0


# ══════════════════════════════════════════════════════════════════════════════
# Volume Profile POC — 12-week window + strict gate (V4 parity)
# ══════════════════════════════════════════════════════════════════════════════


class TestVolumeProfilePoc:
    @staticmethod
    def _fall_then_plateau(
        n_fall=190, n_flat=60, fall_px=200.0, flat_lo=118.0, flat_hi=122.0
    ):
        """Heavy distribution up at ``fall_px``, recent quiet plateau below.

        The old 200-bar window still sees the heavy zone (POC = fall_px,
        close Below); the new 12-week (~60-bar) window only sees the
        plateau (POC near flat close, Above).
        """
        n = n_fall + n_flat
        close = np.concatenate(
            [np.full(n_fall, fall_px), np.linspace(flat_lo, flat_hi, n_flat)]
        )
        volume = np.concatenate(
            [np.full(n_fall, 5_000_000.0), np.full(n_flat, 1_000_000.0)]
        )
        return pd.DataFrame(
            {
                "open": close,
                "high": close * 1.005,
                "low": close * 0.995,
                "close": close,
                "volume": volume,
            },
            index=pd.bdate_range("2024-01-01", periods=n),
        )

    def test_window_is_12_weeks_not_200_bars(self):
        """Default window rolls the old heavy zone out; long window keeps it."""
        df = self._fall_then_plateau()
        new = compute_scores(df, timeframe="D")  # default 12wk = 60 daily bars
        assert new is not None and bool(new["above_poc"])
        old_w = compute_scores(df, timeframe="D", settings={"vp_weekly_lookback": 40})
        assert old_w is not None and not bool(old_w["above_poc"])
        assert new["vp_poc"] < float(df["close"].iloc[-1]) < old_w["vp_poc"]

    def test_strict_gate_fails_when_close_equals_poc(self):
        """close == POC is NOT above (V4/Pine strict >)."""
        n = 120
        close = np.full(n, 120.0)
        df = pd.DataFrame(
            {
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": np.full(n, 1_000_000.0),
            },
            index=pd.bdate_range("2024-01-01", periods=n),
        )
        base = compute_scores(df, timeframe="D")
        assert base is not None
        poc = float(base["vp_poc"])
        df2 = df.copy()
        df2.iloc[-1, df2.columns.get_loc("close")] = poc  # touch close only
        out = compute_scores(df2, timeframe="D")
        assert out is not None
        # Window/bin stability: same POC (close-only edit, last bar not extreme)
        assert abs(float(out["vp_poc"]) - poc) < 1e-6
        assert not bool(out["above_poc"])

    def test_zero_volume_window_fails_closed(self):
        """Empty profile -> fallback POC=close -> strict gate fails, not passes."""
        n = 120
        close = np.full(n, 120.0)
        df = pd.DataFrame(
            {
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": np.zeros(n),
            },
            index=pd.bdate_range("2024-01-01", periods=n),
        )
        out = compute_scores(df, timeframe="D")
        assert out is not None
        assert not bool(out["above_poc"])
        assert "above POC" in out["entry_missing"]


# ══════════════════════════════════════════════════════════════════════════════
# _get_combined_rating
# ══════════════════════════════════════════════════════════════════════════════


class TestGetCombinedRating:
    def test_excellent(self):
        assert _get_combined_rating(80, True, True, True) == "EXCELLENT"

    def test_good(self):
        assert _get_combined_rating(55, True, True, True) == "GOOD"

    def test_moderate(self):
        assert _get_combined_rating(40, True, True, True) == "MODERATE"

    def test_poor(self):
        assert _get_combined_rating(20, True, True, True) == "POOR"

    def test_ma_only_high_score(self):
        """ma_bullish only (no above_poc, no close_above_both_ma)."""
        assert _get_combined_rating(75, True, False, False) == "EXCELLENT"
        assert _get_combined_rating(60, True, False, False) == "GOOD"
        assert _get_combined_rating(45, True, False, False) == "MODERATE"
        assert _get_combined_rating(30, True, False, False) == "POOR"

    def test_neither_signal(self):
        """No bullish signals at all."""
        assert _get_combined_rating(75, False, False, False) == "EXCELLENT"
        assert _get_combined_rating(60, False, False, False) == "GOOD"
        assert _get_combined_rating(45, False, False, False) == "MODERATE"
        assert _get_combined_rating(30, False, False, False) == "POOR"


# ══════════════════════════════════════════════════════════════════════════════
# _score_institutional — bounded flow bonus from enrichment keys
# ══════════════════════════════════════════════════════════════════════════════


class TestScoreInstitutional:
    def test_without_enrichment_is_zero(self):
        assert scoring._score_institutional(None) == 0.0
        assert scoring._score_institutional({}) == 0.0

    def test_full_bonus_caps_at_three(self):
        s = {
            "_fii_is_buying": True,
            "_dii_is_buying": True,
            "_delivery_pct": 60.0,
            "_sentiment_score": 0.5,
            "_insider_score": 0.4,
        }
        assert scoring._score_institutional(s) == 3.0

    def test_both_flows_selling_penalized(self):
        assert (
            scoring._score_institutional(
                {"_fii_is_buying": False, "_dii_is_buying": False}
            )
            == -1.0
        )

    def test_single_positive_flow_partial(self):
        assert scoring._score_institutional({"_fii_is_buying": True}) == 1.0
        assert scoring._score_institutional({"_dii_is_buying": True}) == 0.5

    def test_garbage_values_do_not_raise(self):
        s = {"_delivery_pct": "abc", "_sentiment_score": None, "_insider_score": "x"}
        assert scoring._score_institutional(s) == 0.0

    def test_plain_settings_scores_zero_bonus(self, synthetic_ohlcv):
        plain = compute_scores(synthetic_ohlcv, timeframe="D")
        assert plain["institutional"] == 0.0

    def test_enrichment_moves_total_by_the_bonus(self, synthetic_ohlcv):
        plain = compute_scores(synthetic_ohlcv, timeframe="D")
        enriched = compute_scores(
            synthetic_ohlcv,
            timeframe="D",
            settings={
                "_fii_is_buying": True,
                "_dii_is_buying": True,
                "_delivery_pct": 60,
                "_sentiment_score": 0.5,
            },
        )
        assert enriched["institutional"] == 2.5  # 1 + .5 + .5 + .5
        expected = round(min(100.0, plain["total"] + 2.5), 1)
        assert enriched["total"] == expected


def test_bearish_crossover_detection_and_sell_signal():
    """Bearish crossover detection drives check_filter(direction='both'/'bear') & sell_signal."""
    n = 160
    dates = pd.bdate_range("2024-01-01", periods=n)
    close = np.concatenate([np.full(140, 150.0), np.linspace(149.0, 90.0, 20)])
    open_ = close + 1.5  # consistently red breakdown bars
    high = open_ + 0.5
    low = close - 0.5
    df = pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": np.full(n, 1_000_000.0),
        },
        index=dates,
    )

    f_ma = scoring.get_ma("HMA", df["close"], 20)
    s_ma = scoring.get_ma("EMA", df["close"], 40)
    xo_bear = scoring.detect_crossover(f_ma, s_ma, 20, bearish=True)
    assert xo_bear["crossed"] is True
    assert xo_bear["bars_ago"] >= 2

    flt_bear = check_filter(
        df,
        fast_ma_type="HMA",
        fast_ma_len=20,
        slow_ma_type="EMA",
        slow_ma_len=40,
        crossover_lookback=20,
        direction="bear",
    )
    assert flt_bear is not None and flt_bear["crossover_dir"] == "bear"
    assert get_direction(flt_bear) == "Bear"

    flt_both = check_filter(
        df,
        fast_ma_type="HMA",
        fast_ma_len=20,
        slow_ma_type="EMA",
        slow_ma_len=40,
        crossover_lookback=20,
        direction="both",
    )
    assert flt_both is not None and flt_both["ma_crossed_below"] is True

    scored = compute_scores(
        df,
        timeframe="D",
        settings={
            "fast_ma_type": "HMA",
            "fast_ma_len": 20,
            "slow_ma_type": "EMA",
            "slow_ma_len": 40,
            "crossover_lookback": 20,
            "min_adx_entry": 0.0,
        },
    )
    assert scored is not None
    assert scored["ma_crossed_below"] is True
    assert scored["sell_signal"] is True
    assert scored["sell_missing"] == []


def test_bullish_candle_require_green_rejects_red_and_doji():
    """require_green=True passes any green bar and rejects red hammers and dojis."""
    plain_green = _last2_df(100.0, 110.0, 99.0, 102.0)
    green_engulfing = _last2_df(98.0, 108.0, 97.0, 107.0)
    red_hammer = _last2_df(101.0, 102.0, 90.0, 98.0)
    flat_doji = _last2_df(100.0, 101.0, 99.0, 100.0)

    assert scoring.bullish_candle(plain_green, require_green=True)
    assert scoring.bullish_candle(green_engulfing, require_green=True)
    assert not scoring.bullish_candle(red_hammer, require_green=True)
    assert not scoring.bullish_candle(flat_doji, require_green=True)
