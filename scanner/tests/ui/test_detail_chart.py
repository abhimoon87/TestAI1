"""Detail panel — built-in full OHLCV chart & opt-in OpenBar launcher button."""

from __future__ import annotations

from unittest.mock import patch

import flet as ft
import pandas as pd

from scanner.tests.ui.conftest import make_app as _make_app
from scanner.tests.ui.conftest import wait_until


def _sample_df(n=150):
    dates = pd.date_range("2025-07-01", periods=n, freq="D")
    closes = [100.0 + i * 0.5 for i in range(n)]
    opens = [cl - 0.3 for cl in closes]
    return pd.DataFrame(
        {
            "open": opens,
            "high": [cl + 1.0 for cl in closes],
            "low": [o - 1.0 for o in opens],
            "close": closes,
            "volume": [10_000.0 + i * 100 for i in range(n)],
        },
        index=dates,
    )


def _row(ticker="RELIANCE"):
    return {
        "ticker": ticker,
        "total": 68.0,
        "close": 175.0,
        "combined_rating": "GOOD",
        "entry_signal": True,
        "trend_dir": "Bull",
        "px_tail": [150.0 + i for i in range(20)],
        "vp_poc": 140.0,
    }


def _collect_controls(ctrl, out=None):
    if out is None:
        out = []
    out.append(ctrl)
    for attr in ("controls", "content"):
        child = getattr(ctrl, attr, None)
        if isinstance(child, list):
            for item in child:
                _collect_controls(item, out)
        elif child is not None and not isinstance(child, (str, int, float, bool)):
            try:
                _collect_controls(child, out)
            except (AttributeError, TypeError):
                pass
    return out


def _open(app, row):
    app.all_results = [row]
    app._start_institutional_load = lambda t: None
    app._show_stock_detail(row["ticker"])


class TestDetailChartAndOpenBar:
    def test_loading_state_shows_fallback_and_triggers_once(self):
        app = _make_app()
        started = []
        app._start_chart_load = lambda t: started.append(t)
        _open(app, _row())
        texts = [
            x.value
            for x in _collect_controls(app.table_column)
            if isinstance(x, ft.Text)
        ]
        assert "Loading full chart…" in texts
        assert started == ["RELIANCE"]

    def test_cached_df_renders_toolbar_legend_and_range_chips(self):
        app = _make_app()
        row = _row()
        key = app._chart_cache_key("RELIANCE")
        app._chart_dfs[key] = _sample_df(150)
        _open(app, row)
        texts = [
            x.value
            for x in _collect_controls(app.table_column)
            if isinstance(x, ft.Text)
        ]
        assert "RELIANCE · Daily" in texts
        assert "POC" in texts
        for label in ("3M", "6M", "1Y", "All"):
            assert label in texts
        assert "Loading full chart…" not in texts

    def test_range_chip_switches_without_refetching(self):
        app = _make_app()
        started = []
        app._start_chart_load = lambda t: started.append(t)
        key = app._chart_cache_key("RELIANCE")
        app._chart_dfs[key] = _sample_df(150)
        _open(app, _row())
        app._set_chart_range("RELIANCE", "3M")
        assert app._chart_range == "3M"
        assert started == []

    def test_stale_background_chart_load_ignored_after_switch(self):
        app = _make_app()
        app._toast = lambda msg, kind="info": None
        app._detail_ticker = "TCS"
        app.all_results = [_row("RELIANCE"), _row("TCS")]
        renders = []
        app._show_stock_detail = lambda t: renders.append(t)

        with patch(
            "scanner.api.data_providers.DataProvider.fetch_stock",
            return_value=_sample_df(30),
        ):
            app._start_chart_load("RELIANCE")
            assert wait_until(
                lambda: app._chart_cache_key("RELIANCE") in app._chart_dfs
            )
        assert renders == []

    def test_openbar_button_hidden_by_default_and_shown_when_enabled(self):
        app = _make_app()
        app._start_chart_load = lambda t: None
        _open(app, _row())
        tips_off = [
            x.tooltip
            for x in _collect_controls(app.table_column)
            if isinstance(x, ft.IconButton)
        ]
        assert "Open in OpenBar" not in tips_off

        app.settings["openbar_enabled"] = True
        _open(app, _row())
        tips_on = [
            x.tooltip
            for x in _collect_controls(app.table_column)
            if isinstance(x, ft.IconButton)
        ]
        assert "Open in OpenBar" in tips_on

    def test_open_in_openbar_reports_toast(self):
        app = _make_app()
        app.settings["openbar_enabled"] = True
        app.settings["openbar_url"] = "http://127.0.0.1:19836"
        app.settings["fast_ma_type"] = "HMA"
        app.settings["fast_ma_len"] = 18
        app.settings["slow_ma_type"] = "EMA"
        app.settings["slow_ma_len"] = 44
        toasts = []
        app._toast = lambda msg, kind="info": toasts.append((msg, kind))

        with patch(
            "scanner.api.openbar_client.open_or_launch_chart",
            return_value=(True, "Launched OpenBar: NSE:RELIANCE (1d) · HMA18/EMA44"),
        ) as mock_launch:
            app._open_in_openbar("RELIANCE")
            assert wait_until(lambda: len(toasts) == 1)
        assert toasts[0] == (
            "Launched OpenBar: NSE:RELIANCE (1d) · HMA18/EMA44",
            "success",
        )
        assert mock_launch.call_args.kwargs["fast_ma"] == ("HMA", 18)
        assert mock_launch.call_args.kwargs["slow_ma"] == ("EMA", 44)

    def test_grid_row_openbar_button_tracks_setting_and_calls_handler(self):
        app = _make_app()
        c = app.theme_colors
        row = _row("HII")
        cell, txt = app._build_cell("HII", c["text"], 12, True)
        app._sentiment_badge = lambda r, colors: None
        app._copy_ticker_button = lambda t, colors: ft.IconButton(
            icon=ft.Icons.CONTENT_COPY, tooltip=f"Copy {t}"
        )

        # Disabled → only copy button
        app.settings["openbar_enabled"] = False
        app._sync_ticker_cell(cell, txt, row, "HII", c)
        btns_off = [k for k in cell.content.controls if isinstance(k, ft.IconButton)]
        assert [b.tooltip for b in btns_off] == ["Copy HII"]

        # Enabled → candle button added alongside copy button
        app.settings["openbar_enabled"] = True
        app._sync_ticker_cell(cell, txt, row, "HII", c)
        btns_on = [k for k in cell.content.controls if isinstance(k, ft.IconButton)]
        assert [b.tooltip for b in btns_on] == ["Open HII in OpenBar", "Copy HII"]

        # Re-sync reuses both buttons without duplicating or confusing them
        app._sync_ticker_cell(cell, txt, row, "HII", c)
        btns_resync = [k for k in cell.content.controls if isinstance(k, ft.IconButton)]
        assert btns_resync == btns_on

        called = []
        app._open_in_openbar = lambda t: called.append(t)
        btns_resync[0].on_click(None)
        assert called == ["HII"]

    def test_watchlist_checkbox_and_open_watchlist_action(self):
        app = _make_app()
        c = app.theme_colors
        app.open_watchlist_btn = ft.TextButton(
            content=ft.Row([ft.Text("Open WatchList", size=11)])
        )
        app.results = [_row("TKO"), _row("HII")]
        app._sentiment_badge = lambda r, colors: None
        app._copy_ticker_button = lambda t, colors: ft.IconButton(
            icon=ft.Icons.CONTENT_COPY, tooltip=f"Copy {t}"
        )
        grid_row = app._create_row_controls(_row("HII"), 1, c, c["card"], 50)
        rank_inner = grid_row.content.controls[0].content
        cb = next(
            k
            for k in rank_inner.controls
            if isinstance(k, ft.Checkbox) and k.data == "watchlist"
        )
        assert cb.tooltip == "Add HII to WatchList"
        assert cb.value is False

        # Check HII and TKO → button count updates
        cb.value = True
        cb.on_change(None)
        app._toggle_watchlist_ticker("TKO", True)
        assert app._watchlist_selected == {"HII", "TKO"}
        assert app.open_watchlist_btn.content.controls[0].value == "Open WatchList (2)"

        # Empty selection warns without launching
        toasts = []
        app._toast = lambda msg, kind="info": toasts.append((msg, kind))
        app._watchlist_selected.clear()
        app._open_watchlist_in_openbar()
        assert toasts[-1][1] == "warning"

        # Populated selection preserves displayed order (TKO before HII)
        app._watchlist_selected = {"HII", "TKO"}
        with patch(
            "scanner.api.openbar_client.open_watchlist_in_openbar",
            return_value=(True, "Opened OpenBar WatchList (2 stock(s) added)"),
        ) as mock_wl:
            app._open_watchlist_in_openbar()
            assert wait_until(lambda: len(toasts) == 2)
        assert mock_wl.call_args.args[1] == ["NSE:TKO", "NSE:HII"]
        assert toasts[-1] == ("Opened OpenBar WatchList (2 stock(s) added)", "success")

    def test_clear_selection_and_charts_resets_state(self):
        app = _make_app()
        app.open_watchlist_btn = ft.TextButton(
            content=ft.Row([ft.Text("Open WatchList (2)", size=11)])
        )
        app._watchlist_selected = {"HII", "TKO"}
        app._chart_dfs[("HII", "1y", "D")] = _sample_df(20)
        app._chart_attempted.add("HII")
        app._clear_selection_and_charts()
        assert app._watchlist_selected == set()
        assert app._chart_dfs == {}
        assert app._chart_attempted == set()
        assert app.open_watchlist_btn.content.controls[0].value == "Open WatchList"

    def test_bulk_bar_and_palette_ticker_jump(self):
        app = _make_app()
        app.results = [_row("TKO"), _row("HII")]
        app.bulk_bar = ft.Container(visible=False)
        app.bulk_bar_label = ft.Text("0 selected")
        app._toggle_watchlist_ticker("HII", True)
        assert app.bulk_bar.visible is True
        assert app.bulk_bar_label.value == "1 selected"
        app._clear_watchlist_selection()
        assert app.bulk_bar.visible is False
        assert app._watchlist_selected == set()

        ids = [a.action_id for a in app._palette_actions()]
        assert "ticker-HII" in ids
        assert "ticker-TKO" in ids

    def test_toast_is_floating_compact(self):
        app = _make_app()
        app._toast("Hello", "warning")
        bar = app.page.shown[-1]
        assert isinstance(bar, ft.SnackBar)
        assert bar.behavior == ft.SnackBarBehavior.FLOATING
        assert bar.width == 380
        assert bar.show_close_icon is True

    def test_detail_chart_size_scales_with_viewport_and_drawer(self):
        app = _make_app()
        app.results = [_row("A"), _row("B")]
        app.page.width = 1920
        app.page.height = 1040
        app.right_panel = ft.Container(visible=False)
        w_closed, h_closed = app._detail_chart_size()
        app.right_panel.visible = True
        w_open, h_open = app._detail_chart_size()
        assert w_closed > w_open >= 520
        assert h_closed == h_open >= 500

    def test_detail_watchlist_checkbox_syncs_selection(self):
        app = _make_app()
        app.results = [_row("HII")]
        app._start_chart_load = lambda t: None
        app._start_institutional_load = lambda t: None
        app._show_stock_detail("HII")
        cb = app._detail_watchlist_cb
        assert isinstance(cb, ft.Checkbox)
        assert cb.label == "Add to WatchList"
        assert cb.value is False
        cb.value = True
        cb.on_change(None)
        assert "HII" in app._watchlist_selected
        app._kb_toggle_watchlist()
        assert "HII" not in app._watchlist_selected
        assert cb.value is False
        cb.value = True
        cb.on_change(None)
        app._clear_watchlist_selection()
        assert app._watchlist_selected == set()
        assert cb.value is False

    def test_kb_guards_and_detail_navigation_and_rail_width(self):
        app = _make_app()
        app.all_results = [_row("AAA"), _row("BBB")]
        app.results = list(app.all_results)
        app._start_chart_load = lambda t: None
        app._start_institutional_load = lambda t: None
        app._sorted_visible = lambda: list(app.all_results)
        app._show_stock_detail("AAA")
        assert app._kb_ticker == "AAA"

        # Space ignored while an input has focus
        app._input_focused = True
        app._kb_toggle_watchlist()
        assert "AAA" not in app._watchlist_selected
        app._input_focused = False

        # j/k steps cleanly inside Stock Details
        app._kb_move(1)
        assert app._detail_ticker == "BBB"

        # Chart widens by 168px when filter hides the RESULTS rail
        app.page.width = 1600
        app.right_panel = ft.Container(visible=False)
        w_multi, _ = app._detail_chart_size()
        app._sorted_visible = lambda: [app.all_results[0]]
        w_single, _ = app._detail_chart_size()
        assert w_single - w_multi == 168
