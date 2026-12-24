"""Shared test fixtures for the HMAxEMA scanner test suite."""

import threading

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as _pq
import pytest

_PARQUET_LOCK = threading.Lock()


@pytest.fixture(autouse=True)
def _isolate_db(tmp_path):
    """Run every test against a fresh sqlite db (never the real scanner.db).

    Must be declared first: other fixtures/tests read+write settings, scan
    history and every kv/price cache through this store.
    """
    from scanner.shared import db

    db.set_db_path(str(tmp_path / "scanner_test.db"))
    yield
    db.set_db_path(None)


@pytest.fixture(autouse=True)
def _reset_market():
    """Every test starts in the default Indian market, regardless of order."""
    from scanner.shared.market import reset_market, set_market

    set_market("IN")
    yield
    reset_market()


@pytest.fixture(autouse=True)
def _isolate_api_keys(tmp_path, monkeypatch):
    """Keep local api_config.json / env keys out of the offline unit suite."""
    from scanner.api import data_providers

    for key in (
        "TWELVE_DATA_API_KEY",
        "EODHD_API_KEY",
        "ALPHA_VANTAGE_API_KEY",
        "FINNHUB_API_KEY",
        "MARKETAUX_API_KEY",
        "SEC_EDGAR_EMAIL",
        "SEC_EDGAR_USER_AGENT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        data_providers, "_config_file", tmp_path / "missing_api_config.json"
    )
    monkeypatch.setattr(data_providers, "_API_KEYS", {})
    monkeypatch.setattr(data_providers, "_API_KEYS_MTIME", 0.0)


def safe_to_parquet(df, path, **kwargs):
    """Write a DataFrame to parquet, tolerating pyarrow 25 extension-type race."""
    with _PARQUET_LOCK:
        try:
            df.to_parquet(path, **kwargs)
        except pa.lib.ArrowKeyError:
            preserve = kwargs.pop("index", None)
            kwargs.pop("engine", None)
            table = pa.Table.from_pandas(
                df.reset_index(drop=not preserve), preserve_index=bool(preserve)
            )
            _pq.write_table(table, path)


@pytest.fixture(scope="session", autouse=True)
def _warm_pyarrow_extension():
    """Pre-register the pandas.period extension type once, thread-safely.

    pyarrow 25 + pandas 3 has a race condition where concurrent
    ``to_parquet`` calls register ``pandas.period`` multiple times,
    triggering ``ArrowKeyError``.  Doing it once at session start under
    a lock avoids the collision entirely.
    """
    with _PARQUET_LOCK:
        tmp = pd.DataFrame({"x": [1]}, index=pd.bdate_range("2024-01-01", periods=1))
        import os
        import tempfile

        path = os.path.join(tempfile.gettempdir(), "_pyarrow_warmup.parquet")
        try:
            tmp.to_parquet(path, index=True)
        except pa.lib.ArrowKeyError:
            pass
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


@pytest.fixture
def rng():
    """Seeded RNG for reproducible tests."""
    return np.random.RandomState(42)


def _frame_ending(days_ago, n=20):
    """OHLCV frame whose last bar is ``days_ago`` calendar days before today."""
    end = pd.Timestamp.now().normalize() - pd.Timedelta(days=days_ago)
    dates = pd.bdate_range(end - pd.Timedelta(days=n), periods=n)
    return pd.DataFrame({"close": [1.0] * n, "volume": [1] * n}, index=dates)


def _last2_df(o, h, l, c):
    """10 generic bars + a red bar (open 105, close 100) + the crafted last bar."""
    flat = pd.DataFrame(
        {
            "open": [100.0] * 10,
            "high": [102.0] * 10,
            "low": [98.0] * 10,
            "close": [101.0] * 10,
        }
    )
    prev = pd.DataFrame(
        {"open": [105.0], "high": [106.0], "low": [99.0], "close": [100.0]}
    )
    last = pd.DataFrame({"open": [o], "high": [h], "low": [l], "close": [c]})
    return pd.concat([flat, prev, last], ignore_index=True)


@pytest.fixture
def synthetic_ohlcv(rng):
    """Generate a realistic synthetic OHLCV DataFrame (200 bars, daily-like).

    The close series is a random walk with drift to ensure:
      - Enough data for all indicators (min ~100 bars)
      - Some trending periods for crossover detection
      - Positive volume values
    """
    n = 200
    # Random walk with slight upward drift
    returns = rng.randn(n) * 0.02 + 0.001
    close = 500 * np.exp(np.cumsum(returns))

    # Build OHLV from close
    noise = rng.randn(n) * 0.005
    high = close * (1 + np.abs(noise))
    low = close * (1 - np.abs(noise))
    open_ = close * (1 + rng.randn(n) * 0.003)
    volume = (rng.rand(n) * 1_000_000 + 500_000).astype(int)

    dates = pd.bdate_range("2024-01-01", periods=n)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=dates,
    )


@pytest.fixture
def trending_up_ohlcv():
    """OHLCV with a clear uptrend (close always rising).

    Useful for testing that bullish signals fire correctly.
    """
    n = 200
    close = np.linspace(100, 200, n)
    high = close * 1.02
    low = close * 0.98
    open_ = close * 1.001
    volume = np.full(n, 1_000_000.0)

    dates = pd.bdate_range("2024-01-01", periods=n)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=dates,
    )


@pytest.fixture
def trending_down_ohlcv():
    """OHLCV with a clear downtrend (close always falling)."""
    n = 200
    close = np.linspace(200, 100, n)
    high = close * 1.02
    low = close * 0.98
    open_ = close * 1.001
    volume = np.full(n, 1_000_000.0)

    dates = pd.bdate_range("2024-01-01", periods=n)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=dates,
    )


@pytest.fixture
def crossover_ohlcv():
    """OHLCV engineered to produce a bullish MA crossover at a known bar.

    The close series flatlines below the slow MA, then jumps above it
    to trigger a crossover at bar 150 (within lookback=20 from the end at 200).
    """
    n = 200
    # Slow decline then sharp rise
    close = np.concatenate(
        [
            np.linspace(120, 90, 150),  # bars 0-149: declining
            np.linspace(90, 130, 50),  # bars 150-199: rising sharply
        ]
    )
    high = close * 1.01
    low = close * 0.99
    open_ = close * 1.001
    volume = np.full(n, 1_000_000.0)

    dates = pd.bdate_range("2024-01-01", periods=n)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=dates,
    )


@pytest.fixture
def short_ohlcv():
    """Very short OHLCV (30 bars) — below minimum for most indicators."""
    n = 30
    close = np.linspace(100, 110, n)
    high = close * 1.01
    low = close * 0.99
    open_ = close * 1.001
    volume = np.full(n, 1_000_000.0)

    dates = pd.bdate_range("2024-01-01", periods=n)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=dates,
    )


@pytest.fixture
def flat_ohlcv():
    """Sideways / flat OHLCV (constant close) — tests edge cases."""
    n = 200
    close = np.full(n, 100.0)
    high = np.full(n, 101.0)
    low = np.full(n, 99.0)
    open_ = np.full(n, 100.0)
    volume = np.full(n, 1_000_000.0)

    dates = pd.bdate_range("2024-01-01", periods=n)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=dates,
    )
