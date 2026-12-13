"""Regression tests for the post-scan UI pipeline.

Guards against the empty-grid bug: ``_row_pool`` / ``_row_cells`` were
type-annotated but never initialised in ``ScannerApp.__init__``, so
``_create_row_controls`` raised ``AttributeError`` on every row, the
per-row ``except`` swallowed it, and the grid rendered with only a header.

Covers:
- ``_render_current_page`` full-rebuild path through ``_create_row_controls``
- ``_scan_complete`` pool clearing + final render
- ``_final_sync`` result merge (result.results vs streaming fallback)
- ``_on_page_size_change`` / ``_load_all_pages``
"""

from __future__ import annotations

import flet as ft
import pytest

from scanner.tests.ui.conftest import make_app as _make_app
from scanner.tests.ui.conftest import wait_until


@pytest.fixture(autouse=True)
def _isolate_settings_write(monkeypatch):
    """_on_page_size_change / _load_all_pages call _save_ui_prefs — never
    write the real settings.json from unit tests. _scan_complete also
    persists rows — never write the real last_results.json either."""
    import scanner.backend.settings_store as store_mod

    monkeypatch.setattr(store_mod, "save_settings", lambda s: None)
    monkeypatch.setattr(store_mod, "save_results", lambda rows: None)


def _result(i: int, score: float = 60.0) -> dict:
    return {
        "ticker": f"STK{i:03d}",
        "total": score,
        "close": 100.0 + i,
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


class TestRowPoolInitialisation:
    """The root-cause regression: pool must exist before first row build."""

    def test_init_creates_pool_dicts(self):
        app = _make_app()
        # __init__ path (via _make_app which calls the real initialisers)
        assert hasattr(app, "_row_pool")
        assert hasattr(app, "_row_cells")
        assert app._row_pool == {}
        assert app._row_cells == {}

    def test_create_row_registers_in_pool(self):
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(_result(1), 1, c, c["card"], 50)
        assert isinstance(row, ft.Container)
        assert "STK001" in app._row_pool
        assert app._row_pool["STK001"] is row
        assert "STK001" in app._row_cells
        assert len(app._row_cells["STK001"]) == 18  # RESULT_COLS minus sparkline
        assert row._pool_ticker == "STK001"

    def test_create_row_defensive_when_pool_missing(self):
        """__new__-constructed app (tests bypassing __init__) must not crash."""
        app = _make_app()
        del app._row_pool
        del app._row_cells
        c = app.theme_colors
        row = app._create_row_controls(_result(2), 1, c, c["card"], 50)
        assert isinstance(row, ft.Container)
        assert hasattr(app, "_row_pool") and "STK002" in app._row_pool

    def test_update_row_tolerates_missing_pool(self):
        app = _make_app()
        app._row_pool = {}
        app._row_cells = {}
        assert app._update_row(_result(99), 1, app.theme_colors, 50) is False


class TestFullRebuildRendersRows:
    """The exact path that produced the empty grid."""

    def test_render_current_page_populates_table(self):
        app = _make_app()
        results = [_result(i, score=50 + (i % 40)) for i in range(150)]
        app.all_results = list(results)
        app.filtered_results = list(results)
        app.active_view = "dashboard"
        app.scanning = False
        app.sort_col = None
        app.page_size = 200  # default 100 would only render one page

        app._render_current_page()

        ctrls = app.table_column.controls
        # data rows only (no empty-state, no placeholder); header is pinned
        assert len(ctrls) == 150, f"expected 150 rows, got {len(ctrls)}"
        assert len(app.header_holder.controls) == 1  # pinned column header
        # every data row registered in the pool
        assert len(app._row_pool) == 150
        assert len(app._row_cells) == 150

    def test_pagination_bar_and_row_shown_when_results_exceed_page(self):
        app = _make_app()
        app.all_results = [_result(i) for i in range(150)]
        app.filtered_results = list(app.all_results)
        app.active_view = "dashboard"
        app.scanning = False
        app.sort_col = None
        app.page_size = 100

        app._render_current_page()

        assert app.pagination_bar.visible is True
        assert app.pagination_row.visible is True

        app.pagination_bar.visible = False
        app.pagination_row.visible = False
        app.all_results = app.all_results[:50]
        app.filtered_results = list(app.all_results)
        app._render_current_page()
        assert app.pagination_bar.visible is False
        assert app.pagination_row.visible is False

    def test_rows_have_pool_ticker_and_are_visible(self):
        app = _make_app()
        app.all_results = [_result(i) for i in range(40)]
        app.filtered_results = list(app.all_results)
        app.active_view = "dashboard"
        app.scanning = False
        app.sort_col = None

        app._render_current_page()

        data_rows = [
            c
            for c in app.table_column.controls
            if isinstance(c, ft.Container) and getattr(c, "_pool_ticker", None)
        ]
        assert len(data_rows) == 40
        for row in data_rows:
            # Regression: the old fade-in set the first 30 rows to opacity 0
            # and revealed them from timers; a dropped push left them blank.
            assert row.opacity != 0

    def test_summary_and_count_label_populated(self):
        app = _make_app()
        app.all_results = [_result(i) for i in range(10)]
        app.filtered_results = list(app.all_results)
        app.active_view = "dashboard"
        app.scanning = False

        app._render_current_page()

        assert "no scan yet" not in (app.result_count_label.value or "")
        assert "10 scanned" in app.result_count_label.value

    def test_second_render_takes_stream_path_without_error(self):
        app = _make_app()
        app.all_results = [_result(i) for i in range(10)]
        app.filtered_results = list(app.all_results)
        app.active_view = "dashboard"
        app.scanning = False
        app.sort_col = None

        app._render_current_page()  # full rebuild, fills pool
        first_count = len(app.table_column.controls)
        app._render_current_page()  # should hit streaming fast-path
        assert len(app.table_column.controls) >= first_count - 1  # header stays

    def test_pooled_path_applies_sort_and_reuses_rows(self):
        """Sort + active filter used to force a full rebuild every render;
        the pooled path must now reuse row objects with both active."""
        app = _make_app()
        app.all_results = [_result(i, score=50.0 + i) for i in range(10)]
        app.filtered_results = list(app.all_results)
        app.active_view = "dashboard"
        app.scanning = False
        app.sort_col = None
        app.page_size = 100
        # Make the filter active without hiding any row (scores 50-59).
        app.threshold_slider = type("S", (), {"value": 50})()
        assert app._is_filter_active() is True

        app._render_current_page()  # full rebuild, fills pool
        first = {c._pool_ticker: c for c in app.table_column.controls}
        assert len(first) == 10

        app.sort_col = 5  # close column
        app.sort_reverse = True
        app._render_current_page()  # pooled path despite sort + filter

        tickers = [c._pool_ticker for c in app.table_column.controls]
        assert tickers == [f"STK{i:03d}" for i in range(9, -1, -1)]
        assert all(app._row_pool[t] is first[t] for t in tickers)

    def test_scan_complete_clears_pool_and_rebuilds(self):
        app = _make_app()
        # simulate streaming state
        app.all_results = [_result(i) for i in range(8)]
        app.filtered_results = list(app.all_results)
        app.results = app.all_results
        app.active_view = "dashboard"
        app.scanning = True
        app._scan_cancelled = False
        app._row_pool = {"STK000": ft.Container()}
        app._row_cells = {"STK000": []}

        app._scan_complete()
        # Persist + cache-status refresh run on worker threads that touch the
        # db — join both so the db fixture can't tear down under them.
        app._persist_thread.join(timeout=5)
        app._cache_refresh_thread.join(timeout=5)

        assert app.scanning is False
        # pool was cleared then repopulated by the full rebuild
        assert len(app._row_pool) == 8
        ctrls = app.table_column.controls
        assert len(ctrls) == 8

    def test_scan_complete_persists_results(self, monkeypatch):
        """_scan_complete writes all_results through save_results."""
        import scanner.backend.settings_store as store_mod

        saved = []
        monkeypatch.setattr(store_mod, "save_results", saved.append)

        app = _make_app()
        app.all_results = [_result(i) for i in range(3)]
        app.filtered_results = list(app.all_results)
        app.results = app.all_results
        app.active_view = "dashboard"
        app.scanning = True
        app._scan_cancelled = False

        app._scan_complete()

        # _persist_results_bg hands the rows to a worker thread.
        wait_until(lambda: saved)
        app._cache_refresh_thread.join(timeout=5)
        assert len(saved) == 1
        assert [r["ticker"] for r in saved[0]] == ["STK000", "STK001", "STK002"]

    def test_stale_progress_after_complete_is_dropped(self):
        """A throttled progress flush landing after _scan_complete must not
        overwrite the final Done labels with a stale "Finalizing scan…"."""
        app = _make_app()
        app.scanning = True
        app._set_progress(0.9, "Scanning…")
        assert app.progress_label.value == "Scanning…"

        app.scanning = False  # _scan_complete already ran
        app._set_progress(0.99, "Finalizing scan…")

        assert app.progress_label.value == "Scanning…"
        assert app.status_label.value == "Status: Scanning…"
        assert app.progress_bar.value == 0.9


class TestGridFilters:
    """min-score is a live grid filter; chips reflect active filters."""

    def test_min_score_filters_sub_threshold_rows(self):
        app = _make_app()  # settings min_score=50, no slider → fallback
        low = _result(0, score=30.0)
        high = _result(1, score=70.0)
        assert app._row_matches_filters(low) is False
        assert app._row_matches_filters(high) is True

    def test_filter_chips_render_search_and_threshold(self):
        app = _make_app()
        app.filter_chips_row = ft.Row([])
        app.filter_text = "STK"
        app.all_results = [_result(0, score=70.0)]
        app.filtered_results = list(app.all_results)
        app.active_view = "dashboard"
        app.scanning = False
        app.sort_col = None

        app._render_current_page()

        texts = [c.content.value for c in app.filter_chips_row.controls]
        assert any("STK" in t for t in texts)
        assert any("score ≥" in t for t in texts)

    def test_threshold_zero_disables_score_filter(self):
        app = _make_app()
        app.threshold_slider = type("S", (), {"value": 0})()
        assert app._is_filter_active() is False or app.filter_text
        assert app._row_matches_filters(_result(0, score=1.0)) is True


class TestFiiDiiCheckboxFilter:
    """Show stocks with FII/DII data — per-row marker filter."""

    @staticmethod
    def _with_nse(i=0):
        r = _result(i, score=70.0)
        r["_fii_is_buying"] = False  # present-but-selling still counts
        return r

    @staticmethod
    def _with_shp(i=1):
        r = _result(i, score=70.0)
        r["_shareholding"] = {"series": {"domestic_institutions": {}}}
        return r

    def test_checkbox_filters_rows_without_markers(self):
        app = _make_app()
        app.inst_filter_cb = ft.Checkbox(label="cb", value=True)
        plain = _result(2, score=70.0)
        assert app._row_matches_filters(self._with_nse()) is True
        assert app._row_matches_filters(self._with_shp()) is True
        assert app._row_matches_filters(plain) is False

    def test_checkbox_counts_as_active_filter(self):
        app = _make_app()
        app.threshold_slider = type("S", (), {"value": 0})()
        assert app._is_filter_active() is False
        app.inst_filter_cb = ft.Checkbox(label="cb", value=True)
        assert app._is_filter_active() is True

    def test_toggle_refilters_and_updates_summary(self):
        app = _make_app()
        app.inst_filter_cb = ft.Checkbox(label="cb", value=True)
        app.all_results = [self._with_nse(0), _result(1, score=70.0)]
        app.active_view = "dashboard"
        app.scanning = False
        app.sort_col = None

        app._on_filter_toggled(None)

        assert [r["ticker"] for r in app.filtered_results] == ["STK000"]
        label = app.result_count_label.value
        assert "FII/DII data" in label
        # Shown count precedes the filter list so a narrow window cannot clip it.
        assert label.index("1 shown") < label.index("filter:")


class TestPriceAndFundCheckboxFilters:
    """Hide sub-₹100 / zero-fundamental rows — checkbox predicates."""

    def test_price_checkbox_hides_only_sub_100(self):
        app = _make_app()
        app.threshold_slider = type("S", (), {"value": 0})()
        cheap = _result(0, score=70.0)
        cheap["close"] = 50.0
        unpriced = _result(1, score=70.0)
        unpriced["close"] = None
        assert app._is_filter_active() is False

        app.price_filter_cb = ft.Checkbox(label="cb", value=True)

        assert app._is_filter_active() is True
        assert app._row_matches_filters(cheap) is False
        assert app._row_matches_filters(_result(2, score=70.0)) is True  # close=102
        assert app._row_matches_filters(unpriced) is True

    def test_fund_checkbox_hides_only_zero(self):
        app = _make_app()
        app.threshold_slider = type("S", (), {"value": 0})()
        zero = _result(0, score=70.0)
        zero["fundamentals"] = 0

        app.fund_filter_cb = ft.Checkbox(label="cb", value=True)

        assert app._is_filter_active() is True
        assert app._row_matches_filters(zero) is False
        assert app._row_matches_filters(_result(1, score=70.0)) is True  # fund=12


class TestKeyboardNav:
    """↑/↓ move grid selection; Esc leaves detail/settings."""

    def test_kb_move_selects_first_and_second_row(self):
        app = _make_app()
        app.all_results = [_result(i) for i in range(150)]
        app.filtered_results = list(app.all_results)
        app.active_view = "dashboard"
        app.scanning = False
        app.sort_col = None
        app.page_size = 100

        app._render_current_page()
        app._kb_move(1)
        assert app._kb_ticker == "STK000"
        app._kb_move(1)
        assert app._kb_ticker == "STK001"
        app._kb_move(-1)
        assert app._kb_ticker == "STK000"

    def test_kb_move_clamped_to_page(self):
        app = _make_app()
        app.all_results = [_result(i) for i in range(5)]
        app.filtered_results = list(app.all_results)
        app.active_view = "dashboard"
        app.scanning = False
        app.sort_col = None

        app._render_current_page()
        for _ in range(10):
            app._kb_move(1)
        assert app._kb_ticker == "STK004"

    def test_kb_gated_when_input_focused(self):
        app = _make_app()
        app.all_results = [_result(i) for i in range(5)]
        app.filtered_results = list(app.all_results)
        app.active_view = "dashboard"
        app.scanning = False
        app._render_current_page()

        app._input_focused = True
        app._kb_move(1)
        assert getattr(app, "_kb_ticker", None) is None

    def test_escape_leaves_settings(self):
        app = _make_app()
        app.active_view = "settings"
        app._rail_pills = {"dashboard": type("P", (), {"opacity": 0.0})()}
        app._restore_main_area = lambda: None  # needs full build
        app._kb_escape()
        assert app.active_view == "dashboard"


class TestFinalSync:
    """_final_sync merge semantics: engine results preferred, streaming fallback."""

    def _make_engine_result(self, results, cancelled=False, error=None):
        class R:
            pass

        r = R()
        r.results = results
        r.cancelled = cancelled
        r.error = error
        r.warnings = []
        return r

    def test_uses_engine_results_when_present(self):
        app = _make_app()
        engine_rows = [_result(i) for i in range(20)]
        app.all_results = [_result(i) for i in range(5)]  # stale streaming

        # Replicate _final_sync body (closure captures result)
        result = self._make_engine_result(engine_rows)
        final_results = result.results
        if not final_results and app.all_results:
            final_results = app.all_results
        with app._results_lock:
            app.results = final_results
            app.all_results = list(final_results)
            app.filtered_results = [
                r for r in final_results if app._row_matches_filters(r)
            ]

        assert len(app.all_results) == 20
        assert app.results is not app.all_results  # copied

    def test_falls_back_to_streaming_when_engine_empty(self):
        app = _make_app()
        streaming = [_result(i) for i in range(12)]
        app.all_results = list(streaming)

        result = self._make_engine_result([])  # engine lost the results
        final_results = result.results
        if not final_results and app.all_results:
            final_results = app.all_results
        with app._results_lock:
            app.results = final_results
            app.all_results = list(final_results)

        assert len(app.all_results) == 12

    def test_on_stream_batch_populates_all_results(self):
        app = _make_app()
        app.all_results = []
        app.filtered_results = []
        app.results = []
        app.active_view = "dashboard"
        app.scanning = True

        batch = [_result(i) for i in range(30)]
        app._on_stream_batch(batch)

        assert len(app.all_results) == 30
        assert app.results is app.all_results

    def test_on_stream_batch_upserts_by_ticker(self):
        app = _make_app()
        app.all_results = []
        app.filtered_results = []
        app.results = []

        app._on_stream_batch([_result(1, score=55)])
        app._on_stream_batch([_result(1, score=77)])  # update, not duplicate

        assert len(app.all_results) == 1
        assert app.all_results[0]["total"] == 77


class TestPageSize:
    def test_on_page_size_change_from_event_data(self):
        app = _make_app()
        app.page_size = 100

        class E:
            data = "500"
            control = None

        app._on_page_size_change(E())
        assert app.page_size == 500
        assert app.current_page == 0

    def test_on_page_size_change_from_control_value(self):
        app = _make_app()
        app.page_size = 100
        app.page_size_dd.value = "200"

        class Ctl:
            value = "200"

        class E:
            data = None
            control = Ctl()

        app._on_page_size_change(E())
        assert app.page_size == 200

    def test_on_page_size_change_garbage_falls_back(self):
        app = _make_app()
        app.page_size = 100
        app.page_size_dd.value = "not-a-number"

        class E:
            data = "???"
            control = None

        app._on_page_size_change(E())
        assert app.page_size == 100  # unchanged fallback

    def test_on_page_size_change_clamped_to_500(self):
        app = _make_app()

        class E:
            data = "9999"
            control = None

        app._on_page_size_change(E())
        assert app.page_size == 500

    def test_load_all_pages_sets_page_size(self):
        app = _make_app()
        app.all_results = [_result(i) for i in range(350)]
        app.filtered_results = list(app.all_results)
        app.active_view = "dashboard"
        app.scanning = False

        app._load_all_pages()
        assert app.page_size == 350

    def test_load_all_pages_empty(self):
        app = _make_app()
        app.all_results = []
        app.filtered_results = []
        app.active_view = "dashboard"

        app._load_all_pages()
        assert app.page_size == 500


class TestStopBeforeEngineCreated:
    """_stop_scan raced the worker thread: ``_scan_engine`` is assigned only
    after the heavy ScannerEngine import, so STOP during "Starting…" hit a
    bare attribute read and crashed ('ScannerApp' object has no attribute
    '_scan_engine'). The guard must tolerate a not-yet-created engine."""

    def test_action_click_while_starting_does_not_raise(self):
        app = _make_app()
        app.scanning = True  # _start_scan flipped it; worker not at engine= yet

        app._on_action_click()  # routes to _stop_scan — engine never set

        assert app._stop_requested is True
        assert app.action_btn_label.value == "◷  STOPPING…"
        assert app.action_btn.disabled is True
