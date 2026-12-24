"""Unit tests for scanner settings persistence (negative-cache TTL)."""

import json

import pytest

import scanner.backend.settings_store as store_mod


def test_ttl_default_present():
    """DEFAULT_SETTINGS ships with a sane dead-symbol cache TTL."""
    assert store_mod.DEFAULT_SETTINGS["negative_cache_ttl_hours"] == 24


def test_ttl_persists_through_load_save_round_trip(tmp_path, monkeypatch):
    """A custom TTL survives save_settings -> load_settings."""
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))

    s = store_mod.load_settings()
    assert s["negative_cache_ttl_hours"] == 24  # default when nothing saved

    s["negative_cache_ttl_hours"] = 6
    store_mod.save_settings(s)

    reloaded = store_mod.load_settings()
    assert reloaded["negative_cache_ttl_hours"] == 6
    # Unrelated defaults survive the round trip too
    assert reloaded["timeframe"] == "D"
    assert reloaded["min_score"] == 50.0


def test_stale_age_default_and_round_trip(tmp_path, monkeypatch):
    """stale_member_max_age_days defaults to 45 and persists through save/load."""
    assert store_mod.DEFAULT_SETTINGS["stale_member_max_age_days"] == 45.0
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))

    s = store_mod.load_settings()
    assert s["stale_member_max_age_days"] == 45.0  # default when nothing saved

    s["stale_member_max_age_days"] = 60.0
    store_mod.save_settings(s)

    reloaded = store_mod.load_settings()
    assert reloaded["stale_member_max_age_days"] == 60.0


def test_ttl_loaded_from_corrupt_file_falls_back_to_default(tmp_path, monkeypatch):
    """A corrupt settings file must not break the TTL default."""
    settings_file = tmp_path / "settings.json"
    settings_file.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))

    s = store_mod.load_settings()
    assert s["negative_cache_ttl_hours"] == 24


def test_ttl_persists_verbatim_in_db(tmp_path, monkeypatch):
    """The TTL is persisted verbatim in the settings row."""
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))

    s = store_mod.load_settings()
    s["negative_cache_ttl_hours"] = 3
    store_mod.save_settings(s)

    from scanner.shared import db

    row = db.get_conn().execute("SELECT value FROM settings WHERE id = 1").fetchone()
    raw = json.loads(row["value"])
    assert raw["negative_cache_ttl_hours"] == 3


def test_reduce_motion_defaults_off_and_round_trips(tmp_path, monkeypatch):
    """reduce_motion is a bool setting: default False, persists verbatim."""
    assert store_mod.DEFAULT_SETTINGS["reduce_motion"] is False
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))
    s = store_mod.load_settings()
    assert s["reduce_motion"] is False
    s["reduce_motion"] = True
    store_mod.save_settings(s)
    assert store_mod.load_settings()["reduce_motion"] is True


def test_reduce_motion_rejects_non_bool(tmp_path, monkeypatch):
    """A garbage value for reduce_motion falls back to the default."""
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({"reduce_motion": "yes"}), encoding="utf-8")
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))
    assert store_mod.load_settings()["reduce_motion"] is False


# ── Strategy selector (daily screener vs Weekly V4 swing) ────────────────────


def test_strategy_default_and_labels():
    """Default strategy is the daily screener; labels cover both enum keys."""
    assert store_mod.DEFAULT_SETTINGS["strategy"] == "daily_screener"
    assert set(store_mod.STRATEGY_LABELS) == set(store_mod.STRATEGY_KEYS)
    assert "daily_screener" in store_mod.STRATEGY_LABELS
    assert "weekly_v4_swing" in store_mod.STRATEGY_LABELS


def test_strategy_persists_through_round_trip(tmp_path, monkeypatch):
    """weekly_v4_swing survives save_settings -> load_settings."""
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))
    s = store_mod.load_settings()
    assert s["strategy"] == "daily_screener"
    s["strategy"] = "weekly_v4_swing"
    store_mod.save_settings(s)
    assert store_mod.load_settings()["strategy"] == "weekly_v4_swing"


def test_strategy_rejects_bad_value(tmp_path, monkeypatch):
    """An unknown strategy key falls back to the default."""
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({"strategy": "crypto"}), encoding="utf-8")
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))
    assert store_mod.load_settings()["strategy"] == "daily_screener"


# ── Index regime gate ────────────────────────────────────────────────────────


def test_regime_gate_defaults():
    """Regime gate ships on with a 50-bar index EMA (V4 spec-A parity)."""
    assert store_mod.DEFAULT_SETTINGS["index_regime_filter"] is True
    assert store_mod.DEFAULT_SETTINGS["index_regime_ema_len"] == 50


def test_regime_gate_round_trip(tmp_path, monkeypatch):
    """Both regime keys persist through save -> load."""
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))
    s = store_mod.load_settings()
    s["index_regime_filter"] = False
    s["index_regime_ema_len"] = 100
    store_mod.save_settings(s)
    reloaded = store_mod.load_settings()
    assert reloaded["index_regime_filter"] is False
    assert reloaded["index_regime_ema_len"] == 100


def test_regime_gate_rejects_non_bool(tmp_path, monkeypatch):
    """A garbage value for index_regime_filter falls back to the default."""
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps({"index_regime_filter": "banana"}), encoding="utf-8"
    )
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))
    assert store_mod.load_settings()["index_regime_filter"] is True


def test_vp_weekly_lookback_default_and_round_trip(tmp_path, monkeypatch):
    """Daily-screener POC window defaults to 12 weeks and persists."""
    assert store_mod.DEFAULT_SETTINGS["vp_weekly_lookback"] == 12
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))
    s = store_mod.load_settings()
    s["vp_weekly_lookback"] = 8
    store_mod.save_settings(s)
    assert store_mod.load_settings()["vp_weekly_lookback"] == 8


# ── Results persistence ──────────────────────────────────────────────────────


def test_results_round_trip(tmp_path, monkeypatch):
    """save_results -> load_results returns the same dict rows."""
    results_file = tmp_path / "last_results.json"
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(results_file))

    rows = [
        {"ticker": "TCS", "total": 72.5, "ma_bullish": True, "px_tail": [1.0, 2.0]},
        {"ticker": "INFY", "total": 61.0, "ma_bullish": False},
    ]
    store_mod.save_results(rows)
    assert store_mod.load_results() == rows


def test_results_missing_file_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(tmp_path / "nope.json"))
    assert store_mod.load_results() == []


def test_results_corrupt_file_returns_empty(tmp_path, monkeypatch):
    results_file = tmp_path / "last_results.json"
    results_file.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(results_file))
    assert store_mod.load_results() == []


def test_results_non_list_returns_empty(tmp_path, monkeypatch):
    results_file = tmp_path / "last_results.json"
    results_file.write_text(json.dumps({"ticker": "TCS"}), encoding="utf-8")
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(results_file))
    assert store_mod.load_results() == []


def test_results_filters_non_dict_entries(tmp_path, monkeypatch):
    results_file = tmp_path / "last_results.json"
    results_file.write_text(
        json.dumps([{"ticker": "TCS"}, "garbage", 42]), encoding="utf-8"
    )
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(results_file))
    assert store_mod.load_results() == [{"ticker": "TCS"}]


def test_results_numpy_scalars_serialized(tmp_path, monkeypatch):
    """numpy bool/float must not crash json.dump (coerced via default=)."""
    np = pytest.importorskip("numpy")
    results_file = tmp_path / "last_results.json"
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(results_file))

    rows = [
        {
            "ticker": "TCS",
            "ma_bullish": np.bool_(True),
            "close": np.float64(123.45),
            "total": np.float64(70.0),
        }
    ]
    store_mod.save_results(rows)
    loaded = store_mod.load_results()
    assert loaded[0]["ma_bullish"] is True
    assert loaded[0]["close"] == 123.45
    assert loaded[0]["total"] == 70.0


# ── Scan history (every save_results run is kept) ─────────────────────────────


def test_scan_history_keeps_previous_scans(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(tmp_path / "out.json"))
    rows1 = [{"ticker": "OLD", "total": 55.0}]
    rows2 = [{"ticker": "NEW", "total": 61.0}, {"ticker": "NEW2", "total": 60.0}]
    store_mod.save_results(rows1)
    store_mod.save_results(rows2)

    assert store_mod.load_results() == rows2  # latest scan wins

    from scanner.shared import db

    scans = db.get_conn().execute("SELECT id FROM scans ORDER BY id").fetchall()
    assert len(scans) == 2
    old = [
        json.loads(r["row"])["ticker"]
        for r in db.get_conn().execute(
            "SELECT row FROM scan_rows WHERE scan_id = ? ORDER BY rank",
            (scans[0]["id"],),
        )
    ]
    assert old == ["OLD"]  # older scan still queryable


def test_save_results_empty_clears_history_view(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(tmp_path / "out.json"))
    store_mod.save_results([{"ticker": "X"}])
    store_mod.save_results([])
    assert store_mod.load_results() == []  # cleared, not resurrected


def test_history_capped_at_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(tmp_path / "out.json"))
    for i in range(store_mod.SCAN_HISTORY_LIMIT + 5):
        store_mod.save_results([{"ticker": f"T{i}"}])

    from scanner.shared import db

    n = db.get_conn().execute("SELECT COUNT(*) FROM scans").fetchone()[0]
    assert n == store_mod.SCAN_HISTORY_LIMIT
    assert (
        store_mod.load_results()[0]["ticker"] == f"T{store_mod.SCAN_HISTORY_LIMIT + 4}"
    )


def test_list_scans_newest_first_with_row_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(tmp_path / "out.json"))
    rows1 = [{"ticker": "OLD", "total": 55.0}]
    rows2 = [{"ticker": "NEW", "total": 61.0}, {"ticker": "NEW2", "total": 60.0}]
    store_mod.save_results(rows1)
    store_mod.save_results(rows2)

    scans = store_mod.list_scans()
    assert [s["rows"] for s in scans] == [2, 1]  # newest first, row counts
    assert all("created_at" in s for s in scans)
    assert store_mod.load_results(scan_id=scans[0]["id"]) == rows2
    assert store_mod.load_results(scan_id=scans[1]["id"]) == rows1
    assert store_mod.load_results() == rows2  # default path unchanged


def test_list_scans_empty_history_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(tmp_path / "out.json"))
    assert store_mod.list_scans() == []


def test_list_scans_skips_empty_scans(tmp_path, monkeypatch):
    """'Clear results' persists an empty scan — it must not appear in history."""
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(tmp_path / "out.json"))
    store_mod.save_results([{"ticker": "KEEP"}])
    store_mod.save_results([])  # what the Clear results button writes

    scans = store_mod.list_scans()
    assert [s["rows"] for s in scans] == [1]
    assert store_mod.load_results(scan_id=scans[0]["id"]) == [{"ticker": "KEEP"}]


def test_load_results_unknown_id_is_empty_not_legacy(tmp_path, monkeypatch):
    """An explicit id returns [] and never falls into the legacy JSON import."""
    results_file = tmp_path / "last_results.json"
    results_file.write_text(json.dumps([{"ticker": "LEGACY"}]), encoding="utf-8")
    monkeypatch.setattr(store_mod, "RESULTS_FILE", str(results_file))

    assert store_mod.load_results(scan_id=99999) == []
    # history is still empty, so the default path imports the legacy file
    assert store_mod.load_results() == [{"ticker": "LEGACY"}]


def test_api_key_registry_excludes_fyers_and_includes_ohlcv_keys():
    assert not any("fyers" in k.lower() for k in store_mod.API_KEY_NAMES)
    assert "TWELVE_DATA_API_KEY" in store_mod.API_KEY_NAMES
    assert "EODHD_API_KEY" in store_mod.API_KEY_NAMES
    assert "ALPHA_VANTAGE_API_KEY" in store_mod.API_KEY_NAMES


def test_setup_api_keys_status_prefers_env(tmp_path, monkeypatch):
    from scanner import setup_api_keys

    cfg = tmp_path / "api_config.json"
    cfg.write_text(json.dumps({"TWELVE_DATA_API_KEY": "from-file"}), encoding="utf-8")
    monkeypatch.setattr(setup_api_keys, "CONFIG_FILE", cfg)
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "from-env")
    monkeypatch.delenv("EODHD_API_KEY", raising=False)

    status = setup_api_keys.get_current_status()
    assert status["TWELVE_DATA_API_KEY"] == "from-env"
    assert status["EODHD_API_KEY"] == ""


def test_setup_api_keys_permanent_instructions_include_all_keys(monkeypatch):
    from scanner import setup_api_keys

    lines = []
    monkeypatch.setattr(setup_api_keys, "print_section", lambda *a, **k: None)
    monkeypatch.setattr(
        setup_api_keys.logger,
        "info",
        lambda msg, *args: lines.append(msg % args if args else msg),
    )
    setup_api_keys.print_permanent_instructions()
    text = "\n".join(lines)
    for key in (
        "FINNHUB_API_KEY",
        "ALPHA_VANTAGE_API_KEY",
        "TWELVE_DATA_API_KEY",
        "EODHD_API_KEY",
    ):
        assert f"$env:{key}" in text
        assert f"export {key}" in text


def test_negative_cache_ttl_zero_and_fractional_persist(tmp_path, monkeypatch):
    """0 disables negative caching and fractional TTLs are not truncated to int."""
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))

    s = store_mod.load_settings()
    s["negative_cache_ttl_hours"] = 0
    store_mod.save_settings(s)
    assert store_mod.load_settings()["negative_cache_ttl_hours"] == 0.0

    s["negative_cache_ttl_hours"] = 0.5
    store_mod.save_settings(s)
    assert store_mod.load_settings()["negative_cache_ttl_hours"] == 0.5


def test_sanitize_drops_out_of_range_setting_bounds(tmp_path, monkeypatch):
    """Out-of-range integer/float values fall back to DEFAULT_SETTINGS."""
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "fast_ma_len": 1,
                "negative_cache_ttl_hours": -5,
                "stale_member_max_age_days": 2,
                "vp_weekly_lookback": 0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))
    reloaded = store_mod.load_settings()
    assert reloaded["fast_ma_len"] == store_mod.DEFAULT_SETTINGS["fast_ma_len"]
    assert (
        reloaded["negative_cache_ttl_hours"]
        == store_mod.DEFAULT_SETTINGS["negative_cache_ttl_hours"]
    )
    assert (
        reloaded["stale_member_max_age_days"]
        == store_mod.DEFAULT_SETTINGS["stale_member_max_age_days"]
    )
    assert (
        reloaded["vp_weekly_lookback"]
        == store_mod.DEFAULT_SETTINGS["vp_weekly_lookback"]
    )


def test_settings_ui_spec_matches_active_backend_keys():
    """Settings UI fields correspond to real DEFAULT_SETTINGS keys."""
    from scanner.ui.views_settings import SettingsViewMixin

    keys = [
        key for _, fields in SettingsViewMixin._SETTINGS_SPEC for key, *_ in fields
    ]
    assert all(k in store_mod.DEFAULT_SETTINGS for k in keys)
    assert "vp_weekly_lookback" in keys
    assert "vp_lookback" not in keys
    assert {
        "hp_freshness_max_bars",
        "hp_volume_confirmation",
        "hp_counter_signal_penalty",
        "openbar_enabled",
        "openbar_url",
    }.issubset(keys)


def test_openbar_settings_round_trip_and_rejects_non_loopback(tmp_path, monkeypatch):
    """openbar_enabled/url persist; non-loopback openbar_url falls back to default."""
    assert store_mod.DEFAULT_SETTINGS["openbar_enabled"] is False
    assert store_mod.DEFAULT_SETTINGS["openbar_url"] == "http://127.0.0.1:19836"
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(store_mod, "SETTINGS_FILE", str(settings_file))

    s = store_mod.load_settings()
    s["openbar_enabled"] = True
    s["openbar_url"] = "http://localhost:19836/"
    store_mod.save_settings(s)

    reloaded = store_mod.load_settings()
    assert reloaded["openbar_enabled"] is True
    assert reloaded["openbar_url"] == "http://localhost:19836"

    bad = store_mod._sanitize_settings({"openbar_url": "https://evil.example"})
    assert "openbar_url" not in bad
