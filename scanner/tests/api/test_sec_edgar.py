"""Tests for the keyless SEC EDGAR fundamentals adapter (mocked HTTP)."""

from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import requests

from scanner.api import sec_edgar


@pytest.fixture(autouse=True)
def _reset_sec_caches(monkeypatch):
    monkeypatch.setattr(sec_edgar, "_tickers_cache", None)
    monkeypatch.setattr(sec_edgar, "_facts_cache", {})


def _facts():
    return {
        "facts": {
            "us-gaap": {
                "EarningsPerShareDiluted": {
                    "units": {
                        "USD/shares": [
                            {
                                "form": "10-K",
                                "fp": "FY",
                                "end": "2023-09-30",
                                "val": 5.0,
                            },
                            {
                                "form": "10-K",
                                "fp": "FY",
                                "end": "2024-09-28",
                                "val": 6.0,
                            },
                            {
                                "form": "10-Q",
                                "fp": "Q1",
                                "end": "2025-01-01",
                                "val": 99.0,
                            },
                        ]
                    }
                },
                "Revenues": {
                    "units": {
                        "USD": [
                            {"form": "10-K", "fp": "FY", "end": "2023-09-30", "val": 350e9},
                            {"form": "10-K", "fp": "FY", "end": "2024-09-28", "val": 400e9},
                        ]
                    }
                },
                "NetIncomeLoss": {
                    "units": {
                        "USD": [
                            {"form": "10-K", "fp": "FY", "end": "2023-09-30", "val": 90e9},
                            {"form": "10-K", "fp": "FY", "end": "2024-09-28", "val": 100e9},
                        ]
                    }
                },
                "StockholdersEquity": {
                    "units": {
                        "USD": [
                            {"form": "10-K", "fp": "FY", "end": "2023-09-30", "val": 60e9},
                            {"form": "10-K", "fp": "FY", "end": "2024-09-28", "val": 70e9},
                        ]
                    }
                },
            }
        }
    }


def _resp(payload):
    resp = MagicMock()
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


class TestHeaders:
    def test_missing_contact_returns_empty_headers(self):
        assert sec_edgar._headers("", "") == {}

    def test_default_user_agent_contains_contact_email(self):
        headers = sec_edgar._headers("", "ops@example.com")
        assert "ops@example.com" in headers["User-Agent"]
        assert "User-Agent" in headers

    def test_custom_user_agent_gets_contact_appended(self):
        ua = sec_edgar._headers("us-scanner/1.0", "ops@example.com")["User-Agent"]
        assert ua.startswith("us-scanner/1.0")
        assert "ops@example.com" in ua

    def test_user_agent_with_email_not_duplicated(self):
        ua = sec_edgar._headers("my-agent (ops@example.com)", "x@y.com")[
            "User-Agent"
        ]
        assert ua == "my-agent (ops@example.com)"


class TestCikResolution:
    def test_share_class_dot_maps_to_dash_key(self):
        assert sec_edgar._resolve_cik("BRK.B", {"BRK-B": 1067983}) == 1067983

    def test_share_class_dash_maps_to_dash_key(self):
        assert sec_edgar._resolve_cik("BRK-B", {"BRK-B": 1067983}) == 1067983

    def test_unknown_or_empty_returns_none(self):
        assert sec_edgar._resolve_cik("NOPE", {"AAPL": 1}) is None
        assert sec_edgar._resolve_cik("", {"AAPL": 1}) is None


class TestFetchSecFundamentals:
    def test_missing_contact_skips_http(self):
        with patch.object(requests, "get") as get:
            assert sec_edgar.fetch_sec_fundamentals("AAPL") is None
        get.assert_not_called()

    def test_extracts_metrics_and_computes_pe(self):
        tickers = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple"}}
        calls = []

        def fake_get(url, headers=None, timeout=None):
            calls.append((url, headers))
            return _resp(tickers if "company_tickers" in url else _facts())

        with (
            patch.object(requests, "get", side_effect=fake_get),
            patch.object(sec_edgar, "_latest_price", return_value=240.0),
        ):
            fund = sec_edgar.fetch_sec_fundamentals(
                "AAPL", user_agent="us-scanner/1.0", email="ops@example.com"
            )

        assert fund == {
            "pe_ratio": 40.0,
            "eps_growth": 20.0,
            "rev_growth": 14.29,
            "roe": 142.86,
        }
        assert len(calls) == 2
        assert calls[0][0] == "https://www.sec.gov/files/company_tickers.json"
        assert calls[1][0] == "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"
        assert "ops@example.com" in calls[0][1]["User-Agent"]

    def test_unknown_ticker_returns_none(self):
        tickers = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple"}}
        with patch.object(requests, "get", return_value=_resp(tickers)):
            assert (
                sec_edgar.fetch_sec_fundamentals("NOPE", email="ops@example.com")
                is None
            )

    def test_http_error_returns_none(self):
        with patch.object(
            requests, "get", side_effect=ConnectionError("offline")
        ):
            assert (
                sec_edgar.fetch_sec_fundamentals("AAPL", email="ops@example.com")
                is None
            )

    def test_empty_facts_returns_none(self):
        tickers = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple"}}
        with patch.object(
            requests,
            "get",
            side_effect=[_resp(tickers), _resp({"facts": {"us-gaap": {}}})],
        ):
            assert (
                sec_edgar.fetch_sec_fundamentals("AAPL", email="ops@example.com")
                is None
            )

    def test_tickers_and_facts_are_cached(self):
        tickers = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple"}}
        with (
            patch.object(
                requests,
                "get",
                side_effect=[_resp(tickers), _resp(_facts())],
            ) as get,
            patch.object(sec_edgar, "_latest_price", return_value=240.0),
        ):
            first = sec_edgar.fetch_sec_fundamentals("AAPL", email="ops@example.com")
            second = sec_edgar.fetch_sec_fundamentals("AAPL", email="ops@example.com")

        assert first == second
        assert get.call_count == 2


class TestAnnualSeriesAndPrice:
    def test_growth_handles_missing_or_zero_previous(self):
        assert sec_edgar._growth([]) is None
        assert sec_edgar._growth([("2023", 1.0)]) is None
        assert sec_edgar._growth([("2023", 0.0), ("2024", 1.0)]) is None
        assert sec_edgar._growth([("2023", 2.0), ("2024", 1.0)]) == -50.0

    def test_annual_series_falls_back_to_basic_eps(self):
        facts = {
            "facts": {
                "us-gaap": {
                    "EarningsPerShareBasic": {
                        "units": {
                            "USD/shares": [
                                {"form": "10-K", "fp": "FY", "end": "2023-12-31", "val": 1.0},
                                {"form": "10-K", "fp": "FY", "end": "2024-12-31", "val": 2.0},
                            ]
                        }
                    }
                }
            }
        }
        series = sec_edgar._annual_series(
            facts, ("EarningsPerShareDiluted", "EarningsPerShareBasic"), "USD/shares"
        )
        assert series == [("2023-12-31", 1.0), ("2024-12-31", 2.0)]

    def test_latest_price_uses_yahoo_symbol_variant(self):
        from scanner.shared.market import set_market

        set_market("US")
        df = pd.DataFrame({"Close": [100.0, 240.0]})
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value.history.return_value = df
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            assert sec_edgar._latest_price("BRK.B") == 240.0
        mock_yf.Ticker.assert_called_once_with("BRK-B")

    def test_latest_price_returns_none_on_empty_or_error(self):
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value.history.return_value = pd.DataFrame()
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            assert sec_edgar._latest_price("AAPL") is None
        mock_yf.Ticker.side_effect = RuntimeError("rate limited")
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            assert sec_edgar._latest_price("AAPL") is None

    def test_close_price_arg_skips_yfinance(self):
        mock_yf = MagicMock()
        mock_yf.Ticker.side_effect = AssertionError("yfinance must not be called")
        with patch.dict("sys.modules", {"yfinance": mock_yf}):
            assert sec_edgar._latest_price("AAPL", close_price=240.0) == 240.0

    def test_facts_cache_bounds_entries_and_stores_compact_series(self, monkeypatch):
        tickers = {str(i): {"cik_str": i + 1, "ticker": f"T{i}"} for i in range(5)}
        monkeypatch.setattr(sec_edgar, "_FACTS_CACHE_MAX", 2)

        def fake_get(url, headers=None, timeout=None):
            return _resp(tickers if "company_tickers" in url else _facts())

        with patch.object(requests, "get", side_effect=fake_get):
            for sym in ("T0", "T1", "T2"):
                sec_edgar.fetch_sec_fundamentals(
                    sym, email="ops@example.com", close_price=100.0
                )

        assert len(sec_edgar._facts_cache) == 2
        for _ts, cached_val in sec_edgar._facts_cache.values():
            assert set(cached_val) == {"eps", "rev", "ni", "equity"}

    def test_data_providers_passes_cached_ohlcv_close_to_sec_edgar(self, monkeypatch):
        from scanner.api import data_providers as dp

        cached_df = pd.DataFrame(
            {"close": [190.0, 210.0]},
            index=pd.bdate_range("2026-01-01", periods=2),
        )
        dp._set_cached("AAPL", "1y", "cache", cached_df)
        seen = {}

        def fake_fetch(ticker, user_agent="", email="", close_price=None):
            seen["close_price"] = close_price
            return {"pe_ratio": 35.0}

        monkeypatch.setattr(sec_edgar, "fetch_sec_fundamentals", fake_fetch)
        assert dp._fetch_fundamentals_sec_edgar("AAPL") == {"pe_ratio": 35.0}
        assert seen["close_price"] == 210.0
