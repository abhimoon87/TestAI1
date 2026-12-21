"""Static universe fallback — last-resort symbol lists must resolve.

Guards the import path (scanner.shared.universes): a wrong relative import
here only surfaces when live NSE fetches fail, which is exactly when the
fallback matters.
"""

from unittest.mock import MagicMock, patch

import pytest

from scanner.api.symbol_fetcher import (
    _get_static_fallback,
    _parse_bse_master_csv,
    _parse_bse_master_rows,
    fetch_bse_all_live,
    get_bse_scrip_code,
    get_bse_scrip_codes,
)

_KEYS = (
    "mainboard",
    "fno",
    "nifty50",
    "niftynext50",
    "midcap150",
    "smallcap250",
    "unique",
    "bse_all",
    "all_market",
)


def test_static_fallback_lists_resolve():
    for key in _KEYS:
        assert _get_static_fallback(key), f"{key} fallback empty (import broken?)"


def test_bse_master_csv_parser_filters_status_and_instrument():
    """Official equity-master CSV -> Active Equity rows only."""
    body = (
        "Security Code,Issuer Name,Security Id,Security Name,Status,"
        "Group,Face Value,ISIN No,Instrument\n"
        "500325,RELIANCE INDUSTRIES LTD,RELIANCE,RELIANCE INDUSTRIES LTD,"
        "Active,A,10,INE002A01018,Equity\n"
        "599999,OLD CO,OLDCO,OLD CO LTD,Delisted,X,10,INE001A01001,Equity\n"
        "588888,SUSP CO,SUSPCO,SUSP CO LTD,Suspended,X,10,INE002A01002,Equity\n"
        "577777,PREF CO,PREFCO,PREF CO LTD,Active,A,10,INE003A01003,PreferenceShares\n"
        "566667,JUNK CO,JUNK,JUNK CO,Active,A,10,INE004A01004,-\n"
        "566668,STAR CO,STAR*,STAR CO,Active,A,10,INE005A01005,Equity\n"
        "555555,ETF ISSUER,NIFTYETF,NIFTY 50 ETF,Active,A,10,INF204KA01J5,Equity\n"
    )
    assert _parse_bse_master_csv(body) == ["RELIANCE", "STAR"]


def test_bse_master_rows_extracts_scrip_codes():
    """Parser captures 5xxxxx Security Code mapping alongside active symbols."""
    body = (
        "Security Code,Issuer Name,Security Id,Security Name,Status,"
        "Group,Face Value,ISIN No,Instrument\n"
        "500325,RELIANCE INDUSTRIES LTD,RELIANCE,RELIANCE INDUSTRIES LTD,"
        "Active,A,10,INE002A01018,Equity\n"
        "500002,ABB INDIA,ABB*,ABB INDIA LTD,"
        "Active,A,2,INE117A01022,Equity\n"
        "901002,STRUCTURED,960TML22,Note,Active,X,10,INE000A01001,Equity\n"
    )
    symbols, codes = _parse_bse_master_rows(body)
    assert symbols == ["ABB", "RELIANCE"]
    assert codes == {"RELIANCE": "500325", "ABB": "500002"}


def test_bse_scrip_code_cache_roundtrip(monkeypatch):
    """_save_bse_scrip_codes persists to memory/kv and serves get_bse_scrip_code."""
    from scanner.api import symbol_fetcher as sf

    monkeypatch.setattr(sf, "_bse_scrip_codes", {})
    monkeypatch.setattr(sf, "_bse_scrip_loaded", False)
    sf._save_bse_scrip_codes({"RELIANCE": "500325"})

    assert get_bse_scrip_code("reliance") == "500325"
    assert get_bse_scrip_codes() == {"RELIANCE": "500325"}
    # Reset in-memory state to verify db.kv fallback path works
    monkeypatch.setattr(sf, "_bse_scrip_codes", {})
    monkeypatch.setattr(sf, "_bse_scrip_loaded", False)
    assert get_bse_scrip_code("RELIANCE") == "500325"


def test_fetch_bse_all_live_degrades_to_nse_proxy_without_bhavcopy(monkeypatch):
    """When official BSE API fails, fetch_bse_all_live falls back to NSE CSV (no GitHub mirror)."""
    from scanner.api import symbol_fetcher as sf

    monkeypatch.setattr(sf, "_cache", {})
    monkeypatch.setattr(sf, "_cache_timestamps", {})
    monkeypatch.setattr(sf, "_disk_loaded", True)

    with (
        patch.object(sf, "_fetch_bse_via_api", side_effect=RuntimeError("403")),
        patch.object(sf, "_fetch_nse_via_csv", return_value=["RELIANCE", "TCS"]),
    ):
        assert fetch_bse_all_live() == ["RELIANCE", "TCS"]
    assert not hasattr(sf, "BSE_CSV_MIRRORS")
    assert not hasattr(sf, "_fetch_bse_via_csv_mirror")


def test_bse_master_parser_rejects_non_csv_body():
    """Akamai denial / homepage HTML must raise, not silently yield []."""
    with pytest.raises(ValueError, match="unexpected BSE master body"):
        _parse_bse_master_csv("<HTML><HEAD><TITLE>Access Denied</TITLE>")


def test_bse_api_partial_master_does_not_save_scrip_codes(monkeypatch):
    """A truncated official master must not overwrite the cached scrip map."""
    from scanner.api import symbol_fetcher as sf

    body = (
        "Security Code,Issuer Name,Security Id,Security Name,Status,"
        "Group,Face Value,ISIN No,Instrument\n"
        "500325,RELIANCE INDUSTRIES LTD,RELIANCE,RELIANCE INDUSTRIES LTD,"
        "Active,A,10,INE002A01018,Equity\n"
    )
    resp = MagicMock()
    resp.text = body
    session = MagicMock()
    session.get.return_value = resp
    fake_requests = MagicMock()
    fake_requests.Session.return_value = session
    fake_pkg = MagicMock()
    fake_pkg.requests = fake_requests
    saved = []
    monkeypatch.setattr(sf, "_save_bse_scrip_codes", saved.append)
    with patch.dict(
        "sys.modules",
        {"curl_cffi": fake_pkg, "curl_cffi.requests": fake_requests},
    ):
        with pytest.raises(ValueError, match="partial BSE master"):
            sf._fetch_bse_via_api()
    assert saved == []


def test_bse_scrip_cache_retries_after_kv_exception(monkeypatch):
    """A transient kv read error must not latch the map as loaded-empty."""
    from scanner.api import symbol_fetcher as sf

    monkeypatch.setattr(sf, "_bse_scrip_codes", {})
    monkeypatch.setattr(sf, "_bse_scrip_loaded", False)
    calls = []

    def fake_kv(namespace, key):
        calls.append((namespace, key))
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return {"RELIANCE": "500325"}

    monkeypatch.setattr(sf.db, "kv_get_json", fake_kv)
    assert sf.get_bse_scrip_codes() == {}
    assert sf._bse_scrip_loaded is False
    assert sf.get_bse_scrip_codes() == {"RELIANCE": "500325"}
    assert sf._bse_scrip_loaded is True
    assert len(calls) == 2
