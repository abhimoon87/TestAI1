"""Offline regression tests for BacktestEngine calendar alignment.

The FNO 2x day-count anomaly: two cached tickers (GSPL, TATAMOTORS) carried
UTC-close stamps at 18:30 on the previous day while the other 108 tickers
shared local-midnight trade dates.  Same NSE trade days, different hashes --
so the engine's cross-ticker date union in ``run()`` (~backtest.py:889)
treated them as separate calendars and the simulation ran on ~2x the real
number of days.  The fetch layer now normalizes every daily frame onto one
tz-naive midnight IST calendar; these tests prove that invariant holds when
legacy mixed-flavor frames flow out of the disk cache through ``load_data()``
into ``run()``.
"""

import hashlib
import json
import logging
import os
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from scanner.api import data_providers
from scanner.backend.backtest import WARMUP_BARS, BacktestEngine


@pytest.fixture(autouse=True)
def _isolate_price_cache(tmp_path, monkeypatch):
    """Point the on-disk price cache at a temp dir (no shared .cache)."""
    monkeypatch.setattr(data_providers, "CACHE_DIR", str(tmp_path / "price_cache"))
    yield


# ── Helpers ────────────────────────────────────────────────────────────────


def _frame(days, seed):
    """OHLCV frame indexed by the given timestamps (random walk values)."""
    n = len(days)
    rng = np.random.RandomState(seed)
    close = 500 + np.cumsum(rng.randn(n) * 2)
    return pd.DataFrame(
        {
            "open": close + rng.randn(n),
            "high": close + np.abs(rng.randn(n)) * 2,
            "low": close - np.abs(rng.randn(n)) * 2,
            "close": close,
            "volume": (rng.rand(n) * 1e6 + 5e5).astype(int),
        },
        index=pd.DatetimeIndex(days),
    )


def _write_legacy_cache_entry(ticker, period, provider, df):
    """Write a pkl entry the way pre-fix code did: raw stamps, no normalization."""
    from scanner.tests.conftest import safe_to_parquet

    os.makedirs(data_providers.CACHE_DIR, exist_ok=True)
    raw = f"{ticker}_{period}_{provider}_{date.today().isoformat()}"
    key = hashlib.md5(raw.encode(), usedforsecurity=False).hexdigest()
    cache_file = os.path.join(data_providers.CACHE_DIR, f"{key}.parquet")
    meta_file = os.path.join(data_providers.CACHE_DIR, f"{key}.meta")
    safe_to_parquet(df, cache_file, index=True)
    with open(meta_file, "w") as f:
        json.dump({"timestamp": datetime.now().isoformat(), "rows": len(df)}, f)


def _seed_flavored_cache(n=500, start="2023-01-01"):
    """Plant two LEGACY cache entries covering the SAME trade days in two flavors.

    ``MIDNIGHT`` holds local-midnight naive stamps (the yfinance .NS path);
    ``UTCCLOSE`` holds tz-aware 18:30-UTC stamps on the previous day (the
    legacy jugaad/nselib path).  Written raw (as the pre-fix cache layer did),
    these union to ~2x n until a reader normalizes them.
    """
    trade_days = pd.bdate_range(start, periods=n)
    _write_legacy_cache_entry("MIDNIGHT", "2y", "cache", _frame(trade_days, seed=1))
    prev = trade_days - pd.Timedelta(days=1) + pd.Timedelta(hours=18, minutes=30)
    _write_legacy_cache_entry(
        "UTCCLOSE", "2y", "cache", _frame(prev.tz_localize("UTC"), seed=2)
    )
    return trade_days


def _load_engine(tmp_path, monkeypatch):
    """Seed the flavored cache, patch index data, load the engine offline."""
    trade_days = _seed_flavored_cache()
    nifty = _frame(trade_days, seed=3)
    monkeypatch.setattr(
        "scanner.backend.backtest.fetch_index_data", lambda *a, **k: nifty
    )
    mock_yf = MagicMock()
    mock_yf.download.side_effect = AssertionError("yfinance must not be called")
    with patch.dict("sys.modules", {"yfinance": mock_yf}):
        engine = BacktestEngine()
        engine.load_data(["MIDNIGHT", "UTCCLOSE"], period="2y")
    return engine, trade_days


# ══════════════════════════════════════════════════════════════════════════════
# Calendar alignment
# ══════════════════════════════════════════════════════════════════════════════


class TestEngineCalendarAlignment:
    def test_mixed_flavor_cache_heals_to_one_calendar(self, tmp_path, monkeypatch):
        """Both flavors load and land on the identical trade-date calendar."""
        engine, trade_days = _load_engine(tmp_path, monkeypatch)

        assert len(engine.stocks) == 2
        a, b = engine.stocks
        # Every stock's simulation index is the SAME calendar -- no drift.
        assert a.df.index.equals(b.df.index)
        assert a.df.index.tz is None
        assert list(a.df.index) == list(trade_days)

    def test_union_never_exceeds_shared_calendar(self, tmp_path, monkeypatch):
        """run()'s cross-ticker union equals one calendar, not ~2x it."""
        engine, trade_days = _load_engine(tmp_path, monkeypatch)

        # Mirror the union run() builds for its simulation window (~backtest.py:889).
        union = sorted(set().union(*[s.df.index for s in engine.stocks]))
        assert len(union) == len(trade_days)  # 500, not ~1000
        assert union == list(trade_days)

    def test_run_simulation_window_not_doubled(self, tmp_path, monkeypatch, caplog):
        """The engine's simulated day count matches the real single calendar."""
        engine, trade_days = _load_engine(tmp_path, monkeypatch)

        # run() reports progress via the module logger, not stdout prints.
        with caplog.at_level(logging.INFO, logger="scanner.backend.backtest"):
            metrics = engine.run()

        expected_days = len(trade_days) - WARMUP_BARS
        assert f"Simulation: {expected_days} trading days" in caplog.text
        assert isinstance(metrics, dict)

    def test_raw_flavors_would_have_doubled(self, tmp_path, monkeypatch):
        """Control: un-normalized mixed frames really do inflate the union.

        This documents why the fetch layer (not run()) must own normalization:
        without it, two frames for the same 500 trade days union to ~1000.
        """
        engine, trade_days = _load_engine(tmp_path, monkeypatch)
        a, b = engine.stocks  # already normalized by the fetch layer

        # Rebuild the un-normalized flavors and confirm the union doubles.
        midnight = _frame(trade_days, seed=1)
        prev = trade_days - pd.Timedelta(days=1) + pd.Timedelta(hours=18, minutes=30)
        utc_close = _frame(prev.tz_localize("UTC"), seed=2)
        raw_union = midnight.index.union(utc_close.index)
        assert len(raw_union) == 2 * len(trade_days)
        # The same frames, once through the fetch layer, share one calendar.
        assert list(a.df.index) == list(trade_days)
        assert list(b.df.index) == list(trade_days)

    def test_zero_losers_profit_factor_is_inf(self, tmp_path, monkeypatch):
        from scanner.backend.backtest_models import TradeResult

        engine = BacktestEngine()
        trade = TradeResult(
            ticker="WIN",
            entry_date=pd.Timestamp("2025-01-02"),
            entry_price=100.0,
            entry_score=75.0,
            stop_loss=92.0,
            target_price=120.0,
            exit_date=pd.Timestamp("2025-01-10"),
            exit_price=120.0,
            exit_reason="TARGET",
            shares=10,
            pnl=200.0,
            pnl_pct=20.0,
            days_held=8,
            sector="IT",
            investment=1000.0,
        )
        engine.trades = [trade]
        engine.equity_curve = [
            (pd.Timestamp("2025-01-02"), 1000.0),
            (pd.Timestamp("2025-01-10"), 1200.0),
        ]
        m = engine._compute_metrics(1000.0, 1, 1)
        assert m["win_rate"] == 100.0
        assert m["profit_factor"] == float("inf")
