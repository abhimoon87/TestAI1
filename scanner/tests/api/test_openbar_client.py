"""Unit tests for scanner.api.openbar_client."""

from __future__ import annotations

import json
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from scanner.api.openbar_client import (
    DEFAULT_OPENBAR_URL,
    MA_INDICATOR_KIND,
    MA_SCRIPT_NAME,
    build_ma_pine_script,
    configure_openbar_settings,
    format_openbar_symbol,
    is_loopback_url,
    map_timeframe,
    open_chart,
    open_or_launch_chart,
    open_watchlist_in_openbar,
    sync_ma_indicator,
)


@pytest.mark.parametrize(
    "url,expected",
    [
        (DEFAULT_OPENBAR_URL, True),
        ("http://localhost:19836", True),
        ("http://[::1]:19836", True),
        ("http://127.0.0.1:8080/", True),
        ("https://127.0.0.1:19836", False),
        ("http://192.168.1.10:19836", False),
        ("https://example.com", False),
        ("http://user:pass@127.0.0.1:19836", False),
        ("", False),
    ],
)
def test_is_loopback_url(url, expected):
    assert is_loopback_url(url) is expected


@pytest.mark.parametrize(
    "ticker,us,expected",
    [
        ("AAPL", True, "US:AAPL"),
        ("brk.b", True, "US:BRK-B"),
        ("US:HII", True, "US:HII"),
        ("^GSPC", True, "^GSPC"),
        ("RELIANCE", False, "NSE:RELIANCE"),
        ("TCS.NS", False, "NSE:TCS"),
        ("500325.BO", False, "BSE:500325"),
        ("^NSEI", False, "^NSEI"),
    ],
)
def test_format_openbar_symbol(ticker, us, expected):
    assert format_openbar_symbol(ticker, us=us) == expected


@pytest.mark.parametrize(
    "tf,expected",
    [("D", "1d"), ("d", "1d"), ("W", "1w"), ("M", "1M"), ("", "1d"), ("X", "1d")],
)
def test_map_timeframe(tf, expected):
    assert map_timeframe(tf) == expected


def test_open_chart_rejects_non_loopback_without_network():
    with patch("urllib.request.urlopen") as mock_open:
        ok, msg = open_chart("https://example.com", "AAPL", "D")
    assert ok is False
    assert "loopback" in msg.lower()
    mock_open.assert_not_called()


def test_open_chart_posts_json_and_succeeds():
    resp = MagicMock()
    resp.status = 200
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    with patch("urllib.request.urlopen", return_value=resp) as mock_open:
        ok, msg = open_chart("http://127.0.0.1:19836/", "NSE:RELIANCE", "W")
    assert ok is True
    assert "NSE:RELIANCE" in msg
    req = mock_open.call_args.args[0]
    assert req.full_url == "http://127.0.0.1:19836/api/chart"
    assert req.get_method() == "POST"
    assert json.loads(req.data.decode("utf-8")) == {
        "symbol": "NSE:RELIANCE",
        "interval": "1w",
    }


def test_open_chart_handles_http_error():
    err = urllib.error.HTTPError(
        "http://127.0.0.1:19836/api/chart", 404, "Not Found", hdrs=None, fp=None
    )
    with patch("urllib.request.urlopen", side_effect=err):
        ok, msg = open_chart(DEFAULT_OPENBAR_URL, "AAPL", "D")
    assert ok is False
    assert "404" in msg


def test_open_chart_handles_connection_refused():
    with patch(
        "urllib.request.urlopen",
        side_effect=urllib.error.URLError("Connection refused"),
    ):
        ok, msg = open_chart(DEFAULT_OPENBAR_URL, "AAPL", "D")
    assert ok is False
    assert "not running" in msg.lower()


def test_build_ma_pine_script_supported_types():
    src = build_ma_pine_script("HMA", 18, "EMA", 44)
    assert "ta.hma(close, 18)" in src
    assert "ta.ema(close, 44)" in src
    assert 'plot(fast_ma, "HMA18"' in src
    assert 'plot(slow_ma, "EMA44"' in src
    assert "kama(" not in src

    kama_src = build_ma_pine_script("KAMA", 10, "VWMA", 20)
    assert "kama(src, length) =>" in kama_src
    assert "kama(close, 10)" in kama_src
    assert "ta.vwma(close, 20)" in kama_src


def test_sync_and_configure_openbar_settings_no_bom(tmp_path):
    pine_path = sync_ma_indicator(tmp_path, "HMA", 18, "EMA", 44)
    assert pine_path == tmp_path / "indicators" / f"{MA_SCRIPT_NAME}.pine"
    assert "ta.hma(close, 18)" in pine_path.read_text(encoding="utf-8")

    cfg_file = tmp_path / "settings.json"
    existing = {
        "Symbol": "BTCUSDT",
        "Interval": "1h",
        "Indicators": [{"ID": 3, "Kind": "rsi"}],
        "Charts": [{"Symbol": "BTCUSDT", "Interval": "1h", "Indicators": []}],
        "Tabs": [
            {"Charts": [{"Symbol": "BTCUSDT", "Interval": "1h", "Indicators": []}]}
        ],
    }
    cfg_file.write_text(json.dumps(existing), encoding="utf-8")
    configure_openbar_settings(tmp_path, "US:HII", "1w", port=19836)
    configure_openbar_settings(tmp_path, "US:HII", "1w", port=19836)  # idempotent

    raw = cfg_file.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")  # Go json rejects UTF-8 BOM
    saved = json.loads(raw.decode("utf-8"))
    assert saved["LocalAPI"] is True
    assert saved["LocalAPIPort"] == 19836
    assert saved["Symbol"] == "US:HII"
    assert saved["Interval"] == "1w"
    kinds = [i["Kind"] for i in saved["Indicators"]]
    assert kinds == ["rsi", MA_INDICATOR_KIND]
    assert saved["Charts"][0]["Symbol"] == "US:HII"
    assert saved["Charts"][0]["Interval"] == "1w"
    assert saved["Charts"][0]["Indicators"] == [{"ID": 1, "Kind": MA_INDICATOR_KIND}]
    assert saved["Tabs"][0]["Charts"][0]["Symbol"] == "US:HII"
    assert saved["Tabs"][0]["Charts"][0]["Indicators"] == [
        {"ID": 1, "Kind": MA_INDICATOR_KIND}
    ]


def test_open_or_launch_when_running_with_mas(tmp_path):
    with (
        patch(
            "scanner.api.openbar_client._get_state",
            return_value={"symbol": "BTCUSDT", "indicators": [MA_INDICATOR_KIND]},
        ),
        patch(
            "scanner.api.openbar_client.open_chart",
            return_value=(True, "Opened US:HII in OpenBar"),
        ) as mock_open,
        patch("scanner.api.openbar_client._launch_openbar") as mock_launch,
    ):
        ok, msg = open_or_launch_chart(
            DEFAULT_OPENBAR_URL,
            "US:HII",
            "W",
            fast_ma=("HMA", 18),
            slow_ma=("EMA", 44),
            config_dir=tmp_path,
        )
    assert ok is True
    assert "HMA18/EMA44" in msg
    mock_open.assert_called_once()
    mock_launch.assert_not_called()
    assert (tmp_path / "indicators" / f"{MA_SCRIPT_NAME}.pine").is_file()


def test_open_or_launch_starts_openbar_when_stopped(tmp_path):
    fake_exe = tmp_path / "OpenBar.exe"
    fake_exe.write_bytes(b"")
    states = [None, {"symbol": "US:HII", "interval": "1w", "indicators": []}]
    with (
        patch("scanner.api.openbar_client._get_state", side_effect=states),
        patch("scanner.api.openbar_client._launch_openbar") as mock_launch,
        patch("scanner.api.openbar_client.open_chart") as mock_open,
    ):
        ok, msg = open_or_launch_chart(
            DEFAULT_OPENBAR_URL,
            "US:HII",
            "W",
            fast_ma=("HMA", 18),
            slow_ma=("EMA", 44),
            exe_path=fake_exe,
            config_dir=tmp_path,
            launch_wait_s=2.0,
        )
    assert ok is True
    assert "Launched OpenBar: US:HII (1w)" in msg
    mock_launch.assert_called_once_with(fake_exe)
    mock_open.assert_not_called()
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["Symbol"] == "US:HII"
    assert saved["Interval"] == "1w"
    assert saved["Indicators"] == [{"ID": 1, "Kind": MA_INDICATOR_KIND}]


def test_open_or_launch_missing_exe_returns_error(tmp_path):
    with patch("scanner.api.openbar_client._get_state", return_value=None):
        ok, msg = open_or_launch_chart(
            DEFAULT_OPENBAR_URL,
            "US:HII",
            "W",
            exe_path=tmp_path / "missing.exe",
            config_dir=tmp_path,
        )
    assert ok is False
    assert "not found" in msg.lower()


def test_configure_openbar_settings_appends_unique_watch(tmp_path):
    cfg_file = tmp_path / "settings.json"
    cfg_file.write_text(
        json.dumps(
            {
                "Watch": ["BTCUSDT", "US:HII", " us:hii ", "BTCUSDT"],
                "ActiveDeck": "Custom",
            }
        ),
        encoding="utf-8",
    )
    added = configure_openbar_settings(
        tmp_path,
        "US:FTNT",
        "1w",
        add_watch=["us:hii", "US:FTNT", "US:LSCC", " US:FTNT "],
    )
    saved = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert added == 2
    assert saved["Watch"] == ["BTCUSDT", "US:HII", "US:FTNT", "US:LSCC"]
    assert saved["ActiveDeck"] == ""
    assert saved["Symbol"] == "US:FTNT"


def test_open_watchlist_skips_restart_when_all_already_present(tmp_path):
    fake_exe = tmp_path / "OpenBar.exe"
    fake_exe.write_bytes(b"")
    with (
        patch(
            "scanner.api.openbar_client._get_state",
            return_value={"symbol": "BTCUSDT", "watchlist": ["US:HII", "US:FTNT"]},
        ),
        patch("scanner.api.openbar_client._stop_openbar") as mock_stop,
        patch("scanner.api.openbar_client._launch_openbar") as mock_launch,
        patch("scanner.api.openbar_client.open_chart") as mock_open,
    ):
        ok, msg = open_watchlist_in_openbar(
            DEFAULT_OPENBAR_URL,
            ["us:hii", "US:FTNT"],
            "W",
            exe_path=fake_exe,
            config_dir=tmp_path,
        )
    assert ok is True
    assert "all 2 already in list" in msg
    mock_stop.assert_not_called()
    mock_launch.assert_not_called()
    mock_open.assert_called_once_with(DEFAULT_OPENBAR_URL, "us:hii", "W")


def test_open_watchlist_restarts_running_openbar_and_writes_watch(tmp_path):
    fake_exe = tmp_path / "OpenBar.exe"
    fake_exe.write_bytes(b"")
    # 1: initially running, 2: stopped after taskkill, 3: running after relaunch
    states = [{"symbol": "BTCUSDT"}, None, {"symbol": "US:HII", "interval": "1w"}]
    with (
        patch("scanner.api.openbar_client._get_state", side_effect=states),
        patch("scanner.api.openbar_client._stop_openbar") as mock_stop,
        patch("scanner.api.openbar_client._launch_openbar") as mock_launch,
        patch("scanner.api.openbar_client.time.sleep"),
    ):
        ok, msg = open_watchlist_in_openbar(
            DEFAULT_OPENBAR_URL,
            ["US:HII", "US:FTNT", "US:HII"],
            "W",
            fast_ma=("HMA", 18),
            slow_ma=("EMA", 44),
            exe_path=fake_exe,
            config_dir=tmp_path,
            launch_wait_s=2.0,
        )
    assert ok is True
    assert "2 stock(s)" in msg
    mock_stop.assert_called_once_with("OpenBar.exe")
    mock_launch.assert_called_once_with(fake_exe)
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["Watch"] == ["US:HII", "US:FTNT"]
    assert saved["Symbol"] == "US:HII"
    assert saved["Interval"] == "1w"
    assert saved["Indicators"] == [{"ID": 1, "Kind": MA_INDICATOR_KIND}]
    assert not list(tmp_path.glob("*.tmp"))


def test_open_watchlist_when_stopped_launches_without_stop(tmp_path):
    fake_exe = tmp_path / "OpenBar.exe"
    fake_exe.write_bytes(b"")
    states = [None, {"symbol": "US:HII", "interval": "1d"}]
    with (
        patch("scanner.api.openbar_client._get_state", side_effect=states),
        patch("scanner.api.openbar_client._stop_openbar") as mock_stop,
        patch("scanner.api.openbar_client._launch_openbar") as mock_launch,
    ):
        ok, msg = open_watchlist_in_openbar(
            DEFAULT_OPENBAR_URL,
            ["US:HII"],
            "D",
            exe_path=fake_exe,
            config_dir=tmp_path,
            launch_wait_s=2.0,
        )
    assert ok is True
    assert "1 stock(s) added" in msg
    mock_stop.assert_not_called()
    mock_launch.assert_called_once_with(fake_exe)


def test_configure_openbar_settings_refuses_corrupt_json(tmp_path):
    cfg_file = tmp_path / "settings.json"
    cfg_file.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(OSError, match="Cannot read OpenBar settings.json"):
        configure_openbar_settings(tmp_path, "US:HII", "1d", add_watch=["US:HII"])
    assert cfg_file.read_text(encoding="utf-8") == "{corrupt"


def test_open_watchlist_empty_selection_returns_error(tmp_path):
    ok, msg = open_watchlist_in_openbar(
        DEFAULT_OPENBAR_URL, [], "D", config_dir=tmp_path
    )
    assert ok is False
    assert "select at least one" in msg.lower()
