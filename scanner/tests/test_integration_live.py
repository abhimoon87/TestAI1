"""Live-network smoke tests for the free data providers.

Run with ``python -m pytest -m integration`` (deselected by default via
pytest.ini). These are the CI weekly early-warning signal: when yfinance /
jugaad-data / nselib / Market Lens break or change shape, the offline suite
still passes because every provider is mocked there.
"""

import pytest

from scanner.api.data_fetcher import fetch_batch_yfinance

pytestmark = pytest.mark.integration


def test_batch_fetch_returns_ohlcv_for_reliance():
    data = fetch_batch_yfinance(["RELIANCE"], period="1mo")
    df = data.get("RELIANCE")
    assert df is not None, "no provider returned RELIANCE — provider drift?"
    assert not df.empty
    assert {"open", "high", "low", "close", "volume"} <= set(df.columns)
