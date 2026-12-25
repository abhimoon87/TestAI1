"""UI tests for the India/US market toggle and market-specific UI gating."""

from types import SimpleNamespace

import flet as ft

from scanner.backend import settings_store as store
from scanner.shared.market import get_market, set_market

from .conftest import make_app as _make_app


def _texts(control, out=None):
    if out is None:
        out = []
    if isinstance(control, ft.Text):
        out.append(str(control.value))
    for attr in ("controls", "content"):
        child = getattr(control, attr, None)
        if isinstance(child, list):
            for x in child:
                _texts(x, out)
        elif child is not None and not isinstance(child, (str, int, float, bool)):
            try:
                _texts(child, out)
            except (AttributeError, TypeError):
                pass
    return out


def _detail_row():
    return {
        "ticker": "AAPL",
        "total": 62.0,
        "close": 240.5,
        "combined_rating": "GOOD",
        "entry_signal": False,
        "trend_dir": "Bull",
        "trend": 10,
        "momentum": 10,
        "rsi": 55,
        "macd": 5,
        "volume": 8,
        "rel_str": 7,
        "fundamentals": 12,
        "pc1m": 2.5,
        "adx_val": 25,
        "is_sideways": False,
        "ma_bullish": True,
    }


def test_market_toggle_switches_defaults_labels_and_persists():
    app = _make_app()
    app._build_ui()

    assert app.market_toggle.selected == ["IN"]
    assert app.universe_dd.value == "NIFTY 50"
    assert app.inst_filter_cb.visible is True
    assert app.price_filter_cb.label == "Hide stocks below ₹100"
    assert app.market_label.value == "NIFTY 50"
    assert app.brand_market_label.value == "Indian Market Screener"
    assert app.handle_label.value == "@indian_markets"
    assert get_market() == "IN"

    spec_in = app._active_settings_spec()
    labels = {k: lbl for _, fields in spec_in for k, lbl, *_ in fields}
    assert labels["index_regime_filter"] == (
        "Index regime gate (NIFTY 50 close > EMA)"
    )
    assert any(title.startswith("Market Lens") for title, _ in spec_in)

    app.all_results = [{"ticker": "RELIANCE", "total": 70.0}]
    app.results = list(app.all_results)
    app.filtered_results = list(app.all_results)

    before_updates = app.page.update_calls
    app._on_market_change(SimpleNamespace(control=SimpleNamespace(selected=["US"])))
    if getattr(app, "_persist_thread", None) is not None:
        app._persist_thread.join(5)
    assert app.page.update_calls == before_updates + 1

    assert get_market() == "US"
    assert store.load_settings()["market"] == "US"
    assert app.market_toggle.selected == ["US"]
    assert app.universe_dd.value == "S&P 500"
    option_values = [getattr(o, "key", None) for o in app.universe_dd.options]
    assert "S&P 500" in option_values
    assert "NIFTY 50" not in option_values
    assert app.inst_filter_cb.visible is False
    assert app.inst_filter_cb.value is False
    assert app.price_filter_cb.label == "Hide stocks below $100"
    assert app.market_label.value == "S&P 500"
    assert app.brand_market_label.value == "US Market Screener"
    assert app.handle_label.value == "@us_markets"
    assert app.page.title == "HMAxEMA Stock Scanner — US Market"
    assert app.all_results == [] and app.results == []

    spec_us = app._active_settings_spec()
    labels_us = {k: lbl for _, fields in spec_us for k, lbl, *_ in fields}
    assert labels_us["index_regime_filter"] == (
        "Index regime gate (S&P 500 close > EMA)"
    )
    assert not any(title.startswith("Market Lens") for title, _ in spec_us)

    app._on_market_change(SimpleNamespace(control=SimpleNamespace(selected=["IN"])))
    if getattr(app, "_persist_thread", None) is not None:
        app._persist_thread.join(5)
    assert get_market() == "IN"
    assert app.universe_dd.value == "NIFTY 50"
    assert app.inst_filter_cb.visible is True
    assert app.price_filter_cb.label == "Hide stocks below ₹100"
    assert store.load_settings()["market"] == "IN"


def test_market_switch_restores_each_markets_saved_scan_without_wiping():
    set_market("IN")
    store.save_results([{"ticker": "RELIANCE", "total": 75.0}])
    set_market("US")
    store.save_results([{"ticker": "AAPL", "total": 68.0}])

    set_market("IN")
    app = _make_app()
    app._build_ui()
    app._restore_saved_results(store.load_results(market="IN"))
    assert [r["ticker"] for r in app.all_results] == ["RELIANCE"]

    app._on_market_change(SimpleNamespace(control=SimpleNamespace(selected=["US"])))
    assert [r["ticker"] for r in app.all_results] == ["AAPL"]
    assert app.clear_btn.disabled is False

    app._on_market_change(SimpleNamespace(control=SimpleNamespace(selected=["IN"])))
    assert [r["ticker"] for r in app.all_results] == ["RELIANCE"]
    assert len(store.list_scans(market="US")) == 1
    assert len(store.list_scans(market="IN")) == 1


def test_market_snapshot_uses_active_market_indices(monkeypatch):
    app = _make_app()
    seen = []
    monkeypatch.setattr(
        app,
        "_fetch_index_bounded",
        lambda symbol, *a, **k: seen.append(symbol) or object(),
    )
    monkeypatch.setattr(
        app,
        "_quote_from_df",
        lambda df: {"level": 100.0, "change": 1.0, "pct": 1.0},
    )

    set_market("IN")
    app._market_snapshot()
    assert seen == ["^NSEI", "^NSEBANK", "^BSESN", "^CNXIT"]

    seen.clear()
    set_market("US")
    app._market_snapshot()
    assert seen == ["^GSPC", "^IXIC", "^DJI", "^RUT"]


def test_us_detail_hides_institutional_card_and_market_lens_buttons(monkeypatch):
    set_market("US")
    app = _make_app()
    app._start_chart_load = lambda t: None
    panel = app._build_detail_panel(_detail_row(), app.theme_colors)
    texts = _texts(panel)
    assert "Institutional Positioning" not in texts
    assert "Why this trade?" in texts

    calls = []
    app._extra_loading = False
    monkeypatch.setattr(app, "_start_panel", lambda fn, cb: calls.append(fn))
    app._show_extra("AAPL", "peers")
    assert calls == []
