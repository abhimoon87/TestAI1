"""Offline tests for the view-builder mixins in scanner.app.

The mixins (``LayoutViewMixin`` / ``ResultsViewMixin`` / ``SettingsViewMixin``)
build plain Flet controls, which need no running app or display to construct.
Harness lives in ``tests/ui/conftest.py`` (``make_app`` / ``FakePage``).
"""

import flet as ft

import scanner.backend.news_prefetch as news_prefetch_mod
import scanner.backend.settings_store as store_mod
import scanner.ui.app as app_mod
from scanner.shared.constants import score_of as _score_of
from scanner.shared.themes import THEMES
from scanner.ui.views_results import ResultsViewMixin

from .conftest import make_app as _make_app
from .conftest import wait_until


def _cell(row, idx):
    """The ft.Text inside results-grid cell ``idx`` of a data row."""
    cell = row.content.controls[idx]
    return cell.content


# ══════════════════════════════════════════════════════════════════════════════
# Dashboard build — exercises every LayoutViewMixin builder
# ══════════════════════════════════════════════════════════════════════════════


class TestBuildDashboard:
    def test_build_ui_creates_all_controls(self):
        """_build_ui assembles rail + sidebar + main + right panel without error."""
        app = _make_app()
        app._build_ui()

        # The page got exactly one top-level layout row
        assert len(app.page.controls) == 1
        assert len(app.page.controls[0].controls) == 4  # rail/sidebar/main/right

        # Sidebar controls the rest of the app reads after build
        for attr in (
            "universe_dd",
            "timeframe_dd",
            "period_dd",
            "trend_filter_dd",
            "rating_filter_dd",
            "threshold_slider",
            "action_btn",
            "progress_bar",
            "progress_label",
            "cache_status_lbl",
        ):
            assert hasattr(app, attr), f"missing sidebar control {attr}"

        # Main-area controls
        for attr in (
            "search_entry",
            "html_btn",
            "csv_btn",
            "clear_btn",
            "table_column",
            "main_area_box",
            "dashboard_content",
            "summary_cards",
            "insight_strip",
            "chart_bars",
            "pagination_bar",
        ):
            assert hasattr(app, attr), f"missing main-area control {attr}"

        # Right panel + rail
        for attr in (
            "status_label",
            "topicks_column",
            "log_column",
            "log_view",
            "_rail_pills",
        ):
            assert hasattr(app, attr), f"missing panel control {attr}"
        # Dashboard pill is visible; settings page builds from it
        assert app._rail_pills["dashboard"].opacity == 1.0

    def test_market_slot_sits_outside_gradient_pill(self):
        """NIFTY box is a sibling of the purple gradient pill, not inside it."""

        def _has(ctrl, target):
            if ctrl is target:
                return True
            kids = list(getattr(ctrl, "controls", None) or [])
            inner = getattr(ctrl, "content", None)
            if inner is not None:
                kids.append(inner)
            return any(_has(k, target) for k in kids)

        app = _make_app()
        app._build_ui()

        hero_row = app.hero.content
        pill = next(
            c for c in hero_row.controls if isinstance(c, ft.Container) and c.expand
        )
        assert app.market_slot in hero_row.controls
        assert _has(pill, app.hero_text_col)
        assert not _has(pill, app.market_slot)
        assert getattr(app.hero, "gradient", None) is None

    def test_build_insight_stats_creates_four_pills(self):
        """Strip stats are keyed inline labels (no bulky cards)."""
        app = _make_app()
        app.summary_cards = {}
        row = app._build_insight_stats()
        assert len(row.controls) == 4
        assert set(app.summary_cards) == {"avg", "high", "bull", "bear"}
        assert all(isinstance(v, ft.Text) for v in app.summary_cards.values())


class TestBuildSettingsView:
    def test_build_settings_view_makes_one_input_per_spec_field(self):
        """Every declared setting gets an input, keyed for the save handler."""
        app = _make_app()
        view = app._build_settings_view()

        spec_fields = sum(len(fields) for _, fields in app._SETTINGS_SPEC)
        assert view is not None
        assert len(app._settings_inputs) == spec_fields > 0
        # The stale-member age input exists in the spec
        assert (
            app._settings_inputs["stale_member_max_age_days"]._settings_kind == "float"
        )
        assert app._settings_inputs["stale_member_max_age_days"]._settings_lo == 7
        assert app._settings_inputs["stale_member_max_age_days"]._settings_hi == 730
        # spot-check representative keys are present and typed
        assert app._settings_inputs["fast_ma_len"]._settings_kind == "int"
        assert app._settings_inputs["fast_ma_type"]._settings_kind == "ma_type"
        assert app._settings_inputs["entry_mode"]._settings_kind == "entry_mode"
        assert "theme" not in app._settings_inputs  # dark-only UI: no theme field
        assert hasattr(app, "_settings_error")

    def test_stale_age_input_reflects_saved_value(self):
        """After a restart the settings page pre-fills the persisted value."""
        app = _make_app()
        app.settings = {**app_mod.DEFAULT_SETTINGS, "stale_member_max_age_days": 60.0}

        app._build_settings_view()

        assert app._settings_inputs["stale_member_max_age_days"].value == "60.0"

    def test_settings_build_creates_about_version_line(self):
        """Settings footer shows app, Flet and Python versions."""
        import flet as ft

        from scanner import __version__

        app = _make_app()
        app._build_settings_view()

        txt = app.about_label.value
        assert f"v{__version__}" in txt
        assert f"Flet {getattr(ft, '__version__', '?')}" in txt
        assert "Python" in txt

    def test_settings_build_creates_stale_audit_controls(self):
        """Settings page ships the audit button + Apply fixes button + status."""
        app = _make_app()

        view = app._build_settings_view()

        assert hasattr(app, "stale_audit_lbl")
        assert app.stale_audit_lbl.value == ""
        assert hasattr(app, "stale_fix_btn")
        assert app.stale_fix_btn.disabled is True  # only after an audit enables it
        assert view is not None

    def test_audit_report_core_runs_and_formats(self, monkeypatch):
        """_audit_report drives audit_stale_members and formats the table."""
        import scanner.backend.audit_stale_members as audit_mod

        fake_res = {
            "unannotated_stale": [("XXYYY", "2024-02-05")],
            "annotated_stale": [("GSPL", "2026-05-11")],
            "annotated_fresh": [],
            "missing": [],
            "neg_cache_skipped": [],
            "period": "3y",
            "max_age_days": 45.0,
            "tickers": 51,
            "fetched": 51,
            "stale_total": 2,
            "membership": {},
            "annotated": [],
        }
        captured = {}

        def fake_audit(t, max_age_days=45.0):
            captured["max_age_days"] = max_age_days
            return fake_res

        monkeypatch.setattr(audit_mod, "audit_stale_members", fake_audit)
        app = _make_app()
        app.settings["stale_member_max_age_days"] = 21.0

        res, report = app._audit_report("NIFTY 50")

        assert res is fake_res
        assert captured["max_age_days"] == 21.0
        assert "STALE — NOT ANNOTATED" in report
        assert "XXYYY" in report

    def test_audit_verdict_reports_fix_ready(self):
        """Verdict flags 'fixes ready' exactly when apply_fixes has work."""
        app = _make_app()
        res = {
            "unannotated_stale": [],
            "annotated_stale": [],
            "missing": [],
            "annotated_fresh": [],
            "rename_suggestions": {},
        }
        assert "fixes ready" not in app._audit_verdict(res)

        res["rename_suggestions"] = {"ASTER": "ASTERDM"}
        verdict = app._audit_verdict(res)
        assert "fixes ready" in verdict
        assert "1 rename(s) suggested" in verdict

        res["rename_suggestions"] = {}
        res["unannotated_stale"] = [("STALECO", "2025-11-10")]
        assert "fixes ready" in app._audit_verdict(res)

    def test_apply_fixes_core_runs_and_formats(self, monkeypatch):
        """_apply_fixes_core drives apply_fixes and formats the summary."""
        import scanner.backend.audit_stale_members as audit_mod

        fake_summary = {
            "changed": True,
            "renamed": [("ASTER", "ASTERDM", 2)],
            "annotated_added": [("STALECO", "2025-11-10")],
            "annotated_removed": [],
            "not_found": [],
            "backup": "/x/universes.py.bak",
        }
        monkeypatch.setattr(audit_mod, "apply_fixes", lambda res: fake_summary)
        app = _make_app()

        summary, text = app._apply_fixes_core({"rename_suggestions": {}})

        assert summary is fake_summary
        assert "ASTER -> ASTERDM" in text
        assert "STALECO to SUSPENDED_OR_DELISTED" in text

    def _audit_res(self, **over):
        res = {
            "unannotated_stale": [],
            "annotated_stale": [],
            "missing": [],
            "annotated_fresh": [],
            "rename_suggestions": {},
        }
        res.update(over)
        return res

    def test_apply_stale_fixes_opens_confirmation_dialog(self):
        """Clicking Apply fixes opens a modal dialog listing what will change."""
        app = _make_app()
        app._safe_update = lambda fn: fn()
        app._last_audit_res = self._audit_res(
            annotated_fresh=["RESUMEDCO"],
            rename_suggestions={"ASTER": "ASTERDM"},
        )

        app._apply_stale_fixes()

        assert len(app.page.shown) == 1
        dlg = app.page.shown[0]
        assert dlg.modal is True
        assert "1 rename(s), 1 annotation removal(s)" in dlg.content.value
        assert [a.content.value for a in dlg.actions] == ["Cancel", "Apply fixes"]

    def test_apply_stale_fixes_noop_without_fixable_result(self):
        """No dialog when there is no audit result or nothing to apply."""
        app = _make_app()
        app._safe_update = lambda fn: fn()

        app._apply_stale_fixes()  # no _last_audit_res yet
        assert app.page.shown == []

        app._last_audit_res = self._audit_res()  # empty findings
        app._apply_stale_fixes()
        assert app.page.shown == []

    def test_cancel_closes_dialog_without_applying(self):
        """Cancel closes the dialog and never touches universes.py."""
        app = _make_app()
        app._safe_update = lambda fn: fn()
        app._last_audit_res = self._audit_res(rename_suggestions={"ASTER": "ASTERDM"})
        app._apply_stale_fixes()
        dlg = app.page.shown[0]

        app._close_dialog(dlg)

        assert app.page.popped == 1
        assert app.page.shown == [dlg]  # no apply ran

    def test_run_apply_fixes_applies_logs_and_triggers_reauth(self, monkeypatch):
        """The threaded runner applies, logs the summary, and re-audits."""
        import scanner.backend.audit_stale_members as audit_mod

        app = _make_app()
        app._safe_update = lambda fn: fn()
        app._last_audit_res = self._audit_res(
            unannotated_stale=[("STALECO", "2025-11-10")]
        )
        fake_summary = {
            "changed": True,
            "renamed": [],
            "not_found": [],
            "annotated_added": [("STALECO", "2025-11-10")],
            "annotated_removed": [],
            "backup": "/x/universes.py.bak",
        }
        monkeypatch.setattr(audit_mod, "apply_fixes", lambda res: fake_summary)
        monkeypatch.setattr(
            app_mod.ScannerApp,
            "_reload_universes",
            lambda self: self.logged.append("RELOAD"),
        )
        monkeypatch.setattr(
            app_mod.ScannerApp,
            "_run_stale_audit",
            lambda self, e=None: self.logged.append("REAUDIT"),
        )

        app._run_apply_fixes()

        wait_until(lambda: not getattr(app, "stale_fix_running", False))
        log = " ".join(app.logged)
        assert "Fix done" in log
        assert "STALECO" in log
        assert "RELOAD" in app.logged and "REAUDIT" in app.logged
        assert app._last_audit_res is None

    def test_run_apply_fixes_keeps_newer_reauth_result(self, monkeypatch):
        """A re-audit result stored during the fix survives the finally."""
        import scanner.backend.audit_stale_members as audit_mod

        app = _make_app()
        app._safe_update = lambda fn: fn()
        fresh = {"fresh": True}
        app._last_audit_res = self._audit_res(
            unannotated_stale=[("STALECO", "2025-11-10")]
        )
        monkeypatch.setattr(
            audit_mod,
            "apply_fixes",
            lambda res: {
                "changed": True,
                "renamed": [],
                "not_found": [],
                "annotated_added": [("STALECO", "2025-11-10")],
                "annotated_removed": [],
                "backup": "/x/universes.py.bak",
            },
        )
        monkeypatch.setattr(app_mod.ScannerApp, "_reload_universes", lambda self: None)
        monkeypatch.setattr(
            app_mod.ScannerApp,
            "_run_stale_audit",
            lambda self, e=None: setattr(self, "_last_audit_res", fresh),
        )

        app._run_apply_fixes()

        wait_until(lambda: not getattr(app, "stale_fix_running", False))
        assert app._last_audit_res is fresh  # NOT clobbered to None

    def test_failed_audit_clears_result_and_disables_apply(self, monkeypatch):
        """A failed audit never leaves a stale fixable result actionable."""
        app = _make_app()
        app._safe_update = lambda fn: fn()
        app._build_settings_view()  # creates stale_fix_btn
        app._last_audit_res = self._audit_res(rename_suggestions={"ASTER": "ASTERDM"})
        app.stale_fix_btn.disabled = False  # as if a prior good audit ran

        def boom(universe):
            raise RuntimeError("network down")

        monkeypatch.setattr(app, "_audit_report", boom)

        app._run_stale_audit()

        wait_until(lambda: not getattr(app, "stale_audit_running", False))
        assert app._last_audit_res is None
        assert app.stale_fix_btn.disabled is True


# ══════════════════════════════════════════════════════════════════════════════
# Results mixin — sorting keys and data-row formatting
# ══════════════════════════════════════════════════════════════════════════════


def _row(**over):
    base = {
        "ticker": "TCS",
        "total": 45.0,
        "combined_rating": "POOR",
        "entry_signal": False,
        "close": 120.0,
        "trend": 8.0,
        "momentum": 9.0,
        "rsi": 5.0,
        "macd": 4.0,
        "volume": 6.0,
        "rel_str": 4.0,
        "fundamentals": 0.0,
        "pc1m": -2.5,
        "trend_dir": "Bear",
        "adx_val": 18.0,
        "is_sideways": True,
        "ma_crossed_above": False,
        "ma_bullish": False,
        "crossover_bars_ago": -1,
        "crossover_count": 0,
    }
    base.update(over)
    return base


class TestGetSortKey:
    def test_sorts_by_score_descending(self):
        app = _make_app()
        rows = [_row(ticker="A", total=30), _row(ticker="B", total=80)]
        ordered = sorted(rows, key=app._get_sort_key(2), reverse=True)
        assert ordered[0]["ticker"] == "B"

    def test_sorts_by_rating_order(self):
        app = _make_app()
        key = app._get_sort_key(3)
        rows = [
            _row(ticker="A", combined_rating="POOR"),
            _row(ticker="B", combined_rating="EXCELLENT"),
            _row(ticker="C", combined_rating="MODERATE"),
        ]
        by_rating = sorted(rows, key=key, reverse=True)
        assert [r["ticker"] for r in by_rating] == ["B", "C", "A"]

    def test_entry_rows_sort_above_non_entry(self):
        app = _make_app()
        key = app._get_sort_key(4)
        rows = [
            _row(ticker="A", entry_signal=False),
            _row(ticker="B", entry_signal=True),
        ]
        ordered = sorted(rows, key=key, reverse=True)
        assert ordered[0]["ticker"] == "B"

    def test_ma_column_prefers_fresh_crossover(self):
        """MA sort: fresh crossover > bullish > bearish."""
        app = _make_app()
        key = app._get_sort_key(6)
        rows = [
            _row(ticker="cross", ma_crossed_above=True),
            _row(ticker="bull", ma_bullish=True),
            _row(ticker="bear"),
        ]
        ordered = sorted(rows, key=key, reverse=True)
        assert [r["ticker"] for r in ordered] == ["cross", "bull", "bear"]


class TestMaText:
    def test_ma_text_labels(self):
        app = _make_app()
        assert (
            app._ma_text(
                _row(
                    ma_crossed_above=True,
                    ma_bullish=True,
                    crossover_bars_ago=3,
                    crossover_count=1,
                )
            )
            == "^ Bull · X3"
        )
        assert (
            app._ma_text(
                _row(
                    ma_crossed_above=True,
                    ma_bullish=True,
                    crossover_bars_ago=3,
                    crossover_count=2,
                )
            )
            == "^ Bull · X3(2)"
        )
        assert app._ma_text(_row(ma_bullish=True)) == "^ Bull"
        assert app._ma_text(_row()) == "v Bear"
        # Stale bullish cross, death cross since → bear state wins the word.
        assert (
            app._ma_text(_row(ma_crossed_above=True, crossover_bars_ago=10))
            == "v Bear · X10"
        )
        assert (
            app._ma_text(
                _row(
                    ma_bullish=False,
                    ma_crossed_below=True,
                    bear_crossover_bars_ago=2,
                )
            )
            == "v Bear · X2"
        )

    def test_ma_color_uses_theme(self):
        app = _make_app()
        c = app.theme_colors
        assert (
            app._ma_color(
                _row(
                    ma_crossed_above=True,
                    ma_bullish=True,
                    crossover_bars_ago=3,
                )
            )
            == c["green"]
        )
        assert app._ma_color(_row(ma_bullish=True)) == c["lime"]
        assert app._ma_color(_row()) == c["red"]
        # Stale cross on a bear row must not paint green.
        assert (
            app._ma_color(_row(ma_crossed_above=True, crossover_bars_ago=10))
            == c["red"]
        )


class TestDataRowColoring:
    def test_score_coloring_and_threshold_highlight(self):
        app = _make_app()
        c = app.theme_colors
        above = app._create_row_controls(
            _row(ticker="HIGH", total=72), 1, c, c["card"], 50
        )
        below = app._create_row_controls(
            _row(ticker="LOW", total=20), 2, c, c["main_bg"], 50
        )

        # Ticker cell: green when above threshold, theme text otherwise
        assert _cell(above, 1).value == "HIGH"
        assert _cell(above, 1).color == c["green"]
        assert _cell(below, 1).color == c["text"]

        # Score cell: just value text (no bar)
        above_score = _cell(above, 2)
        assert above_score.value == "72"
        assert above_score.color == c["green"]
        # 20 -> red
        below_score = _cell(below, 2)
        assert below_score.value == "20"
        assert below_score.color == c["red"]

    def test_rating_and_entry_cells(self):
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(
            _row(
                ticker="HDFC",
                combined_rating="EXCELLENT",
                entry_signal=True,
                is_sideways=False,
                trend_dir="Bull",
                pc1m=3.4,
            ),
            1,
            c,
            c["card"],
            50,
        )
        assert _cell(row, 3).value == "EXCELLENT"
        assert _cell(row, 3).color == c["green"]
        assert _cell(row, 4).value == "YES"
        assert _cell(row, 4).color == c["green"]
        assert _cell(row, 13).value == "+3.4%"  # 1M%
        assert _cell(row, 17).value == "OK"  # Chop

    def test_bearish_row_shows_down_arrow(self):
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(_row(ticker="SBI"), 1, c, c["card"], 50)
        assert _cell(row, 14).value == "v Bear"  # Dir


class TestEntryMissingTooltip:
    """Daily rows surface the failed entry gates on the ENTRY cell."""

    @staticmethod
    def _entry_cell(row):
        """The ENTRY cell Container (tooltip lives on the cell, not its Text)."""
        return row.content.controls[4]

    def test_entry_cell_shows_missing_gates(self):
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(
            _row(
                ticker="ABC",
                entry_signal=False,
                entry_missing=["green day", "NIFTY regime"],
            ),
            1,
            c,
            c["card"],
            50,
        )
        assert self._entry_cell(row).tooltip == "missing: green day, NIFTY regime"

    def test_entry_cell_no_tooltip_when_all_gates_pass(self):
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(
            _row(ticker="ABC", entry_signal=True, entry_missing=[]),
            1,
            c,
            c["card"],
            50,
        )
        assert self._entry_cell(row).tooltip is None

    def test_v4_state_tooltip_takes_precedence(self):
        """V4 rows have their own detail tooltip — entry_missing must not win."""
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(
            _row(
                ticker="XYZ",
                entry_signal=False,
                entry_missing=["green day"],
                state="ARMED",
                v4_missing=["above level"],
            ),
            1,
            c,
            c["card"],
            50,
        )
        assert "V4: ARMED" in self._entry_cell(row).tooltip
        assert "missing: green day" not in self._entry_cell(row).tooltip

    def test_update_row_refreshes_tooltip(self):
        app = _make_app()
        c = app.theme_colors
        r = _row(ticker="ABC", entry_signal=False, entry_missing=["green day"])
        row = app._create_row_controls(r, 1, c, c["card"], 50)
        assert self._entry_cell(row).tooltip == "missing: green day"
        r["entry_missing"] = ["NIFTY regime", "score"]
        assert app._update_row(r, 1, c, 50) is True
        assert self._entry_cell(row).tooltip == "missing: NIFTY regime, score"

    def test_update_row_clears_tooltip_when_entry_turns_on(self):
        app = _make_app()
        c = app.theme_colors
        r = _row(ticker="ABC", entry_signal=False, entry_missing=["green day"])
        row = app._create_row_controls(r, 1, c, c["card"], 50)
        r["entry_signal"] = True
        r["entry_missing"] = []
        assert app._update_row(r, 1, c, 50) is True
        assert self._entry_cell(row).tooltip is None

    def test_update_row_keeps_v4_detail(self):
        """An in-place update must not downgrade the rich V4 tooltip."""
        app = _make_app()
        c = app.theme_colors
        r = _row(
            ticker="ABC",
            entry_signal=False,
            state="ARMED",
            v4_cross_date="2026-09-01",
            v4_n=3,
            v4_level=3950.0,
            v4_missing=["green week"],
        )
        row = app._create_row_controls(r, 1, c, c["card"], 50)
        assert app._update_row(r, 1, c, 50) is True
        tip = self._entry_cell(row).tooltip
        assert "V4: ARMED" in tip
        assert "cross 2026-09-01" in tip
        assert "3/15 bars" in tip
        assert "missing: green week" in tip


# ══════════════════════════════════════════════════════════════════════════════
# Layout mixin — top-pick cards and summary updates
# ══════════════════════════════════════════════════════════════════════════════


class TestTopPicks:
    def test_empty_state_message(self):
        app = _make_app()
        app.topicks_column = ft.Column(spacing=0)
        app._render_topicks([])
        msg = app.topicks_column.controls[0].content.value
        assert "Run a scan" in msg

    def test_leader_cards_show_rank_and_score(self):
        app = _make_app()
        app.topicks_column = ft.Column(spacing=0)
        tops = [_row(ticker=f"T{i}", total=90 - i) for i in range(6)]
        app._render_topicks(tops)
        assert len(app.topicks_column.controls) == 5  # capped at top 5
        row = app.topicks_column.controls[0].content  # ft.Row of the #1 card
        rank = row.controls[0].content.value
        ticker = row.controls[1].controls[0].value
        assert rank == "1" and ticker == "T0"
        # controls[2] is now a Container with Stack > ProgressRing + Text score
        gauge_container = row.controls[2]
        stack = gauge_container.content
        from flet import Stack

        assert isinstance(stack, Stack)
        score_text = stack.controls[1].content  # the centered Text
        assert score_text.value == "90"


def test_summary_cards_update_values():
    app = _make_app()
    app.summary_cards = {
        k: ft.Text("—")
        for k in (
            "avg",
            "high",
            "bull",
            "bear",
        )
    }
    app._update_summary(
        [
            _row(ticker="A", total=70, entry_signal=True, trend_dir="Bull"),
            _row(ticker="B", total=40, trend_dir="Bull"),
            _row(ticker="C", total=30, trend_dir="Bear"),
        ]
    )
    assert app.summary_cards["avg"].value == "46.7"  # (70+40+30)/3
    assert app.summary_cards["bull"].value == "2"
    assert app.summary_cards["bear"].value == "1"
    assert app.summary_cards["high"].value == "70"


class TestInsightStrip:
    """Slim strip (stats + clickable histogram) replaces cards + chart card."""

    def test_strip_in_main_scroll_with_chart_hidden(self):
        app = _make_app()
        app._build_ui()
        assert app.insight_strip in app.main_scroll.controls
        assert app.chart_holder.visible is False
        assert app.chart_holder.content is app.chart_bars

    def test_render_chart_shows_slim_histogram(self):
        app = _make_app()
        app.threshold_slider = type("S", (), {"value": 50})()
        app.threshold_label = ft.Text("50+")
        app._render_chart([{"total": 70}, {"total": 40}])
        assert app.chart_holder.visible is True
        assert len(app.chart_bars.controls) == 1
        # Strips stay compact: bucket canvas never stretches past the cap.
        inner = app.chart_bars.controls[0].content
        while isinstance(inner, ft.GestureDetector):
            inner = inner.content
        assert inner.width <= 560

    def test_render_chart_hides_when_empty(self):
        app = _make_app()
        app.chart_holder.visible = True
        app._render_chart([])
        assert app.chart_holder.visible is False

    def test_bucket_click_sets_threshold_and_refilters(self):
        app = _make_app()
        app.threshold_slider = type("S", (), {"value": 50})()
        app.threshold_label = ft.Text("50+")
        app.all_results = [
            {"ticker": "A", "total": 70},
            {"ticker": "B", "total": 40},
        ]
        app.filtered_results = list(app.all_results)
        app._set_threshold_from_bucket(6)
        assert app.threshold_slider.value == 60
        assert app.settings["min_score"] == 60.0
        assert [r["ticker"] for r in app.filtered_results] == ["A"]

    def test_bucket_zero_clears_threshold(self):
        app = _make_app()
        app.threshold_slider = type("S", (), {"value": 50})()
        app.threshold_label = ft.Text("50+")
        app._set_threshold_from_bucket(0)
        assert app.threshold_slider.value == 0
        assert app._is_filter_active() is False

    def test_histogram_reports_bucket_from_tap(self):
        from scanner.ui.views_charts import build_score_histogram

        got = []
        chart = build_score_histogram(
            [{"total": 55}],
            THEMES["dark"],
            width=520,
            height=76,
            on_bucket=got.append,
        )
        gd = chart.content
        assert isinstance(gd, ft.GestureDetector)
        bar_w = (520 - 10 - 12) / 10
        tap = lambda x: type("E", (), {"local_position": type("P", (), {"x": x})()})()
        gd.on_tap_down(tap(10 + 6.5 * bar_w))
        assert got == [6]
        gd.on_tap_down(tap(5))  # outside the plot — ignored
        assert got == [6]

    def test_histogram_without_callback_has_no_gesture_wrapper(self):
        from scanner.ui.views_charts import build_score_histogram

        chart = build_score_histogram([], THEMES["dark"], width=520, height=76)
        assert not isinstance(chart.content, ft.GestureDetector)


def test_score_of_tolerates_missing_total():
    assert _score_of({}) == 0
    assert _score_of({"total": None}) == 0
    assert _score_of({"total": 55}) == 55


class TestHeroWarningRendering:
    """The results hero renders ScanResult.warnings amber under the summary."""

    class _FakeLabel:
        def __init__(self):
            self.value = self.color = self.size = None

    def _hero_ns(self, warnings):
        ns = type("NS", (), {})()
        ns.hero_sub = self._FakeLabel()
        ns.theme_colors = dict(THEMES["dark"])
        ns.scanning = False
        ns.settings = {"min_score": 50.0}
        ns.last_warnings = list(warnings)
        return ns

    def test_stale_member_warning_renders_amber(self):
        stale = (
            "1 universe member(s) have stale data (last bar > 45d old): "
            "GSPL (2026-05-11) — suspended/delisted?"
        )
        ns = self._hero_ns([stale])

        ResultsViewMixin._update_hero_status(
            ns, [{"total": 55.0, "entry_signal": True, "trend_dir": "Bull"}]
        )

        assert "⚠" in ns.hero_sub.value
        assert "GSPL (2026-05-11)" in ns.hero_sub.value
        # warning text forces the amber small-font style under the summary line
        assert ns.hero_sub.color == ns.theme_colors["orange"]
        assert ns.hero_sub.size == 11

    def test_clean_scan_uses_hero_style(self):
        ns = self._hero_ns([])

        ResultsViewMixin._update_hero_status(
            ns, [{"total": 55.0, "entry_signal": True}]
        )

        assert "⚠" not in ns.hero_sub.value
        # The status line sits on the gradient hero, so it uses the tinted
        # hero_sub token (not the flat text_dim used elsewhere).
        assert ns.hero_sub.color == ns.theme_colors["hero_sub"]
        assert ns.hero_sub.size == 12


# ══════════════════════════════════════════════════════════════════════════════
# Sentiment badge + table-view persistence
# ══════════════════════════════════════════════════════════════════════════════


class TestSentimentBadge:
    def test_badge_shown_next_to_ticker_when_articles_exist(self):
        """Rows with enrichment data get an arrow+count pill; ticker stays first."""
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(
            _row(ticker="TCS", _article_count=4, _sentiment_score=0.6),
            1,
            c,
            c["card"],
            50,
        )
        content = row.content.controls[1].content
        assert isinstance(content, ft.Row)
        assert content.controls[0].value == "TCS"  # ticker text is first
        badge = content.controls[1]
        assert badge.content.controls[1].value == "4"
        assert badge.content.controls[0].value == "↑"  # positive tone
        assert "positive" in badge.tooltip

    def test_no_badge_without_article_count(self):
        """Keyless rows keep a plain ticker Text (existing layout preserved)."""
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(_row(ticker="TCS"), 1, c, c["card"], 50)
        assert _cell(row, 1).value == "TCS"

    def test_badge_negative_tone(self):
        """Negative sentiment scores render a down arrow + red count."""
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(
            _row(ticker="XYZ", _article_count=2, _sentiment_score=-0.8),
            1,
            c,
            c["card"],
            50,
        )
        content = row.content.controls[1].content
        badge = content.controls[1]
        assert badge.content.controls[0].value == "↓"
        assert "negative" in badge.tooltip

    def test_news_scanner_finds_ticker_behind_badge(self):
        """_row_ticker_text resolves the ticker even when a badge Row wraps it."""
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(
            _row(ticker="HDFC", _article_count=3, _sentiment_score=0.0),
            1,
            c,
            c["card"],
            50,
        )
        ticker_text = app._row_ticker_text(row.content.controls[1])
        assert ticker_text.value == "HDFC"
        assert app._row_ticker_text(row.content.controls[0]) is None  # rank cell


class TestUiPrefsPersistence:
    def _app_with_pref_controls(self):
        app = _make_app()
        app.page_size_options = ["50", "100", "200", "500"]
        app.rating_filter_dd = type("DD", (), {"value": "All"})()
        app.page_size_dd = type("DD", (), {"value": "100"})()
        return app

    def test_save_ui_prefs_writes_sort_size_and_rating(self, monkeypatch):
        """Sort / page size / rating filter persist to settings.json."""
        app = self._app_with_pref_controls()
        app.sort_col = 18  # the 1M sparkline column
        app.sort_reverse = True
        app.page_size = 200
        app.rating_filter_dd.value = "Good"
        written = {}
        monkeypatch.setattr(store_mod, "save_settings", lambda s: written.update(s))

        app._save_ui_prefs()

        assert written["ui_sort_col"] == 18
        assert written["ui_sort_reverse"] is True
        assert written["ui_page_size"] == 200
        assert written["ui_rating_filter"] == "GOOD"

    def test_load_ui_prefs_restores_saved_view(self):
        """After a restart the saved sort/size/filter are re-applied."""
        app = self._app_with_pref_controls()
        app.settings = {
            **app_mod.DEFAULT_SETTINGS,
            "ui_sort_col": 18,
            "ui_sort_reverse": True,
            "ui_page_size": 200,
            "ui_rating_filter": "GOOD",
        }

        app._load_ui_prefs()

        assert app.sort_col == 18
        assert app.sort_reverse is True
        assert app.page_size == 200
        assert app.page_size_dd.value == "200"
        assert app.rating_filter_dd.value == "Good"

    def test_load_ui_prefs_ignores_out_of_range_sort_col(self):
        """A stale sort column (UI changed between versions) is not applied."""
        app = self._app_with_pref_controls()
        app.sort_col = None  # normally set by ScannerApp.__init__
        app.settings = {**app_mod.DEFAULT_SETTINGS, "ui_sort_col": 999}

        app._load_ui_prefs()

        assert app.sort_col is None


class TestHtmlExportFilters:
    def test_export_passes_visible_rows_and_filter_state(self, monkeypatch):
        """Full scan exported (filters re-applied client-side); news stays scoped
        to the grid-visible rows so export time doesn't grow with the table."""
        import webbrowser

        import scanner.backend.report as report_mod

        app = _make_app()
        app.universe_dd = type("DD", (), {"value": "NIFTY 50"})()
        good = {"ticker": "AAA", "total": 80.0, "combined_rating": "GOOD"}
        poor = {"ticker": "BBB", "total": 40.0, "combined_rating": "POOR"}
        app.all_results = [good, poor]
        app.results = [good, poor]
        app.filtered_results = [good]  # the grid shows only AAA right now
        app.rating_filter_dd.value = "Good"
        app.filter_text = ""
        app.inst_filter_cb = type("CB", (), {"value": True})()
        app.price_filter_cb = type("CB", (), {"value": False})()
        app.fund_filter_cb = type("CB", (), {"value": False})()

        captured = {}

        def _capture(results, **kw):
            captured["rows"] = results
            captured.update(kw)
            return "<html></html>"

        monkeypatch.setattr(report_mod, "generate_html_report", _capture)
        monkeypatch.setattr(report_mod, "save_report", lambda *a, **k: None)
        monkeypatch.setattr(webbrowser, "open", lambda *a, **k: None)

        app._export_html()

        wait_until(lambda: captured)
        assert captured, "generate_html_report was never called"

        assert captured["rows"] == [good, poor]  # full scan
        assert captured["news_targets"] == [good]  # news prefetch stays visible-scoped
        filters = captured["filters"]
        assert filters["rating"] == "GOOD"
        assert filters["score"] == app.settings["min_score"]  # slider fallback
        assert filters["fii_dii"] is True
        assert filters["price100"] is False
        assert filters["fund0"] is False
        assert filters["scanned"] == 2
        assert filters["above"] == 1  # only AAA clears min_score (50)


# ══════════════════════════════════════════════════════════════════════════════
# Error paths — deferred UI updates must not NameError on exception variables
# ══════════════════════════════════════════════════════════════════════════════
# The scan runner and the HTML exporter used to build their error log as
# ``lambda: self._log(f"...{e}")`` inside an ``except`` block.  Python clears
# the exception target when the block exits, so a UI update that runs after
# the handler returns (as _safe_update does when marshalled to the UI thread)
# would NameError instead of logging.  Both now bind the message to a plain
# local first; these tests force each failure and run the deferred callbacks
# AFTER the except scope is gone, so the old pattern would fail them.


class TestErrorPaths:
    def _deferred_app(self):
        app = _make_app()
        app._deferred = []
        app._safe_update = app._deferred.append  # run later, off the except scope
        return app

    @staticmethod
    def _flush(app):
        for fn in list(app._deferred):
            fn()

    def test_scan_failure_logs_error_with_deferred_update(self, monkeypatch):
        """A crashing scan logs \"ERROR: …\" even when the UI update is deferred."""
        import scanner.backend.scanner_engine as se_mod

        app = self._deferred_app()
        app.universe_dd = type("DD", (), {"value": "NIFTY 50"})()
        app._scan_complete = lambda: None

        class _BoomEngine:
            def cancel(self):
                pass

            def set_progress_callback(self, *a):
                pass

            def set_log_callback(self, *a):
                pass

            def scan_stream(self, **k):
                raise RuntimeError("boom")

        monkeypatch.setattr(se_mod, "ScannerEngine", _BoomEngine)

        app._run_scan()
        self._flush(app)  # runs after the except block has exited

        assert any("ERROR: boom" in m for m in app.logged)

    def test_html_export_failure_logs_error_with_deferred_update(self, monkeypatch):
        """A crashing export logs the failure even with a deferred UI update."""
        app = self._deferred_app()
        app.results = [{"ticker": "TCS"}]
        app.universe_dd = type("DD", (), {"value": "NIFTY 50"})()

        def _boom(*a, **k):
            raise RuntimeError("export boom")

        import scanner.backend.report as report_mod

        monkeypatch.setattr(report_mod, "generate_html_report", _boom)

        app._export_html()

        # The export runs in a worker thread — wait for its except handler
        # to enqueue the deferred log before flushing.
        wait_until(lambda: app._deferred)
        self._flush(app)

        assert any("HTML export failed: export boom" in m for m in app.logged)

    def test_prune_price_cache_failure_is_logged(self, monkeypatch):
        """A failing prune logs the error (direct log path, no deferral)."""
        import scanner.api.cache_manager as cm_mod

        app = self._deferred_app()

        def _boom(*a, **k):
            raise RuntimeError("prune boom")

        monkeypatch.setattr(cm_mod, "prune_stale_cache", _boom)

        app._prune_price_cache()
        # Disk op runs in a worker thread — wait for it to defer the finish.
        wait_until(lambda: app._deferred)
        self._flush(app)

        assert any("Could not prune price cache: prune boom" in m for m in app.logged)

    def test_clear_negative_cache_failure_is_logged(self, monkeypatch):
        """A failing dead-symbol-cache clear logs the error."""
        import scanner.api.cache_manager as cm_mod

        app = self._deferred_app()
        monkeypatch.setattr(cm_mod, "negative_load", dict)

        def _boom(*a, **k):
            raise RuntimeError("neg boom")

        monkeypatch.setattr(cm_mod, "negative_update", _boom)

        app._clear_negative_cache()
        wait_until(lambda: app._deferred)
        self._flush(app)

        assert any(
            "Could not clear dead-symbol cache: neg boom" in m for m in app.logged
        )

    def test_clear_enrichment_cache_failure_is_logged(self, monkeypatch):
        """A failing enrichment-cache clear logs the error."""
        import scanner.api.cache_manager as cm_mod

        app = self._deferred_app()

        def _boom(*a, **k):
            raise RuntimeError("enrich boom")

        monkeypatch.setattr(cm_mod, "enrichment_clear", _boom)

        app._clear_enrichment_cache()
        wait_until(lambda: app._deferred)
        self._flush(app)

        assert any(
            "Could not clear enrichment cache: enrich boom" in m for m in app.logged
        )


# ══════════════════════════════════════════════════════════════════════════════
# Ticker click → inline news panel (loading placeholder / replace / collapse)
# ══════════════════════════════════════════════════════════════════════════════
# Regression guard: the "Loading news & sentiment…" placeholder used to carry
# the same ``_news_ticker`` marker as a real panel, so when a fetch finished
# ``_show_news`` mistook it for an already-open panel and collapsed it — the
# news (or the "No recent news found." message) never appeared.  Placeholders
# are flagged ``_news_loading`` and must be replaced, never collapsed.


class TestTickerNewsToggle:
    class _NoopThread:
        """Captures the fetch worker without running it (no network in tests)."""

        def __init__(self, *a, **k):
            self.target = k.get("target")

        def start(self):
            pass

    @staticmethod
    def _app_with_row(monkeypatch):
        import scanner.ui.views_results as vr_mod

        monkeypatch.setattr(
            vr_mod.threading, "Thread", TestTickerNewsToggle._NoopThread
        )
        app = _make_app()
        app.table_column = ft.Column(spacing=0)
        c = app.theme_colors
        row = app._create_row_controls(_row(ticker="TCS"), 1, c, c["card"], 50)
        app.table_column.controls.append(row)
        return app

    @staticmethod
    def _frames(app):
        return [x for x in app.table_column.controls if hasattr(x, "_news_ticker")]

    @staticmethod
    def _body_text(frame):
        """Concatenate the text values inside a news/loading frame."""
        out = []
        stack = [frame]
        seen = set()
        while stack:
            node = stack.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            if isinstance(node, ft.Text):
                out.append(node.value or "")
            children = getattr(node, "content", None)
            if isinstance(children, (list, tuple)):
                stack.extend(children)
            elif children is not None:
                stack.append(children)
            stack.extend(getattr(node, "controls", None) or [])
        return " ".join(out)

    def test_click_inserts_loading_placeholder(self, monkeypatch):
        """First click shows the "fetching…" placeholder under the row."""
        app = self._app_with_row(monkeypatch)

        app._toggle_stock_news("TCS")

        frames = self._frames(app)
        assert len(frames) == 1
        assert getattr(frames[0], "_news_loading", False) is True
        assert "Loading news & sentiment" in self._body_text(frames[0])

    def test_duplicate_clicks_while_loading_are_ignored(self, monkeypatch):
        """Clicking again while a fetch is in flight adds no second placeholder."""
        app = self._app_with_row(monkeypatch)

        app._toggle_stock_news("TCS")
        app._toggle_stock_news("TCS")

        assert len(self._frames(app)) == 1

    def test_finished_fetch_replaces_loading_with_news_panel(self, monkeypatch):
        """The completed fetch swaps the placeholder for the real news panel
        (previously it collapsed the placeholder and showed nothing)."""
        app = self._app_with_row(monkeypatch)
        app._toggle_stock_news("TCS")

        app._show_news(
            "TCS",
            [
                {
                    "title": "TCS beats estimates",
                    "summary": "",
                    "date": "2026-08-01",
                    "provider": "Reuters",
                    "sentiment": "Good",
                }
            ],
        )

        frames = self._frames(app)
        assert len(frames) == 1
        assert getattr(frames[0], "_news_loading", False) is False
        body = self._body_text(frames[0])
        assert "TCS beats estimates" in body
        assert "1 Good" in body and "0 Bad" in body
        assert "Loading news" not in body

    def test_empty_fetch_shows_no_news_message(self, monkeypatch):
        """A fetch that returns nothing shows the empty message (not nothing)."""
        app = self._app_with_row(monkeypatch)
        app._toggle_stock_news("TCS")

        app._show_news("TCS", [])

        frames = self._frames(app)
        assert len(frames) == 1
        assert "No recent news found" in self._body_text(frames[0])
        assert getattr(frames[0], "_news_loading", False) is False

    def test_second_click_on_open_panel_collapses_it(self, monkeypatch):
        """Clicking a ticker whose panel is open closes it again (no re-fetch)."""
        app = self._app_with_row(monkeypatch)
        app._show_news(
            "TCS",
            [
                {
                    "title": "T",
                    "summary": "",
                    "date": "",
                    "provider": "",
                    "sentiment": "Neutral",
                }
            ],
        )
        assert len(self._frames(app)) == 1

        app._toggle_stock_news("TCS")

        assert self._frames(app) == []


# ══════════════════════════════════════════════════════════════════════════════
# Scan-time news prefetch (top-50 attach) + instant click-to-read rows
# ══════════════════════════════════════════════════════════════════════════════


class TestNewsPrefetch:
    """NewsPrefetcher attaches prefetched stories to the top rows."""

    @staticmethod
    def _app(rows):
        import threading

        from scanner.backend.news_prefetch import NewsPrefetcher

        app = _make_app()
        app._results_lock = threading.Lock()
        app.all_results = [dict(r) for r in rows]
        app.results = list(app.all_results)
        app._scan_epoch = 1
        app._scan_cancelled = False
        app._deferred = []
        app.logged = []
        app._safe_update = app._deferred.append  # record UI ops (never run them)
        app._news_prefetcher = NewsPrefetcher(
            get_results=lambda: app.all_results,
            results_lock=app._results_lock,
            get_epoch=lambda: app._scan_epoch,
            get_cancelled=lambda: app._scan_cancelled,
            on_update=lambda: app._deferred.append(app._flush_news_badges),
            on_log=lambda m: app.logged.append(m),
        )
        return app

    @staticmethod
    def _sample_items(n=2):
        return [
            {
                "title": f"Story {i}",
                "summary": "",
                "date": "2026-08-01",
                "provider": "Reuters",
                "sentiment": "Good",
            }
            for i in range(n)
        ]

    def test_attaches_news_and_badge_fields_to_top_rows(self, monkeypatch):
        rows = [
            _row(ticker="A", total=90),
            _row(ticker="B", total=80),
            _row(ticker="C", total=20),
        ]
        app = self._app(rows)

        def _mock_fetch(tickers, **_k):
            return {t: ([] if t == "C" else self._sample_items()) for t in tickers}

        monkeypatch.setattr(news_prefetch_mod, "fetch_news_batch", _mock_fetch)

        app._news_prefetcher.prefetch()

        by_t = {r["ticker"]: r for r in app.all_results}
        assert len(by_t["A"]["_news_items"]) == 2
        assert by_t["A"]["_article_count"] == 2
        assert by_t["A"]["_sentiment_score"] == 1.0  # all Good
        assert len(by_t["B"]["_news_items"]) == 2
        assert by_t["C"]["_news_items"] == []  # attached even when empty
        assert "_article_count" not in by_t["C"]
        # The flush that repaints badges was scheduled on the UI thread.
        assert any(fn == app._flush_news_badges for fn in app._deferred)
        assert any("News prefetched for 3/3 top stocks" in m for m in app.logged)

    def test_flush_news_badges_updates_pooled_rows_in_place(self):
        app = _make_app()
        row = _row(ticker="TCS", total=85)
        app.all_results = [row]
        app.filtered_results = [row]
        app.results = [row]
        app._render_current_page()
        assert "TCS" in app._row_pool

        # Initially no news badge: ticker cell has just Text (or Text + copy btn).
        ticker_cell = app._row_pool["TCS"].content.controls[1]
        assert not isinstance(ticker_cell.content, ft.Row)

        row["_article_count"] = 3
        row["_sentiment_score"] = 0.6
        app._flush_news_badges()

        # Pooled row was updated in place with the badge attached after ticker text.
        ticker_cell_after = app._row_pool["TCS"].content.controls[1]
        assert isinstance(ticker_cell_after.content, ft.Row)
        badge = ticker_cell_after.content.controls[1]
        assert badge.content.controls[1].value == "3"

    def test_keeps_existing_enrichment_counts(self, monkeypatch):
        row = _row(ticker="A", total=90, _article_count=7, _sentiment_score=0.5)
        app = self._app([row])
        monkeypatch.setattr(
            news_prefetch_mod,
            "fetch_news_batch",
            lambda tickers, **_k: {"A": self._sample_items()},
        )

        app._news_prefetcher.prefetch()

        got = app.all_results[0]
        assert got["_article_count"] == 7  # provider enrichment wins
        assert got["_sentiment_score"] == 0.5
        assert len(got["_news_items"]) == 2  # stories still attached

    def test_skips_rows_that_already_have_stories(self, monkeypatch):
        row = _row(ticker="A", total=90)
        row["_news_items"] = []
        app = self._app([row])
        called = []
        monkeypatch.setattr(
            news_prefetch_mod,
            "fetch_news_batch",
            lambda *a, **k: called.append(1) or {},
        )

        app._news_prefetcher.prefetch()

        assert called == []  # nothing left to prefetch — no fetch started

    def test_attach_dropped_when_newer_scan_started(self, monkeypatch):
        app = self._app([_row(ticker="A", total=90)])

        def _bump_epoch(tickers, **_k):
            app._scan_epoch = 2  # a new scan took over while we were fetching
            return {"A": self._sample_items()}

        monkeypatch.setattr(news_prefetch_mod, "fetch_news_batch", _bump_epoch)

        app._news_prefetcher.prefetch()

        assert "_news_items" not in app.all_results[0]

    def test_attach_skipped_when_scan_cancelled(self, monkeypatch):
        app = self._app([_row(ticker="A", total=90)])
        app._scan_cancelled = True
        monkeypatch.setattr(
            news_prefetch_mod,
            "fetch_news_batch",
            lambda tickers, **_k: {"A": self._sample_items()},
        )

        app._news_prefetcher.prefetch()

        assert "_news_items" not in app.all_results[0]


class TestPrefetchedRowClick:
    """Rows carrying prefetched _news_items open instantly, no fetch thread."""

    class _BoomThread:
        def __init__(self, *a, **k):
            raise AssertionError("prefetched rows must not start a fetch thread")

    @staticmethod
    def _app_with_prefetch(monkeypatch, items, **stats):
        app = _make_app()
        row = _row(ticker="TCS", **stats)
        row["_news_items"] = items
        app.all_results = [row]
        app.table_column = ft.Column(spacing=0)
        c = app.theme_colors
        app.table_column.controls.append(
            app._create_row_controls(dict(row), 1, c, c["card"], 50)
        )
        import scanner.ui.views_results as vr_mod

        monkeypatch.setattr(
            vr_mod.threading, "Thread", TestPrefetchedRowClick._BoomThread
        )
        return app

    def _open_panel(self, monkeypatch, items, **stats):
        app = self._app_with_prefetch(monkeypatch, items, **stats)
        app._toggle_stock_news("TCS")
        frames = [x for x in app.table_column.controls if hasattr(x, "_news_ticker")]
        assert len(frames) == 1
        return frames[0]

    def test_stories_render_instantly(self, monkeypatch):
        frame = self._open_panel(
            monkeypatch,
            [
                {
                    "title": "TCS profit beat",
                    "summary": "",
                    "date": "2026-08-01",
                    "provider": "Reuters",
                    "sentiment": "Good",
                }
            ],
        )
        body = TestTickerNewsToggle._body_text(frame)
        assert "TCS profit beat" in body
        assert "1 Good" in body and "0 Bad" in body
        assert "Loading news" not in body

    def test_stats_chips_in_panel_header(self, monkeypatch):
        frame = self._open_panel(
            monkeypatch,
            [
                {
                    "title": "T",
                    "summary": "",
                    "date": "2026-08-01",
                    "provider": "",
                    "sentiment": "Neutral",
                }
            ],
            close=2450.0,
            rsi=62.0,
            pc1m=4.2,
        )
        body = TestTickerNewsToggle._body_text(frame)
        assert "2,450" in body
        assert "RSI 62" in body
        assert "1M +4.2%" in body

    def test_no_stories_shows_empty_message_instantly(self, monkeypatch):
        frame = self._open_panel(monkeypatch, [])
        assert "No recent news found" in TestTickerNewsToggle._body_text(frame)
        assert getattr(frame, "_news_loading", False) is False


# ============================================================== =================
# UX polish - empty states, loading placeholders, transitions, reduce-motion
# ============================================================== =================


class TestUxPolish:
    def test_empty_state_has_run_cta(self, monkeypatch):
        """The never-scanned empty state offers a RUN SCAN button + hint."""
        app = _make_app()
        app._build_ui()
        col = app.empty_label.content
        texts = [ctl.value for ctl in col.controls if isinstance(ctl, ft.Text)]
        assert "No results yet" in texts
        assert any("Ctrl+R" in t for t in texts)
        action_row = next(ctl for ctl in col.controls if isinstance(ctl, ft.Row))
        buttons = [ctl for ctl in action_row.controls if isinstance(ctl, ft.Button)]
        assert len(buttons) == 1
        clicked = []
        monkeypatch.setattr(app, "_on_action_click", lambda *a, **k: clicked.append(1))
        buttons[0].on_click(None)
        assert clicked == [1]

    def test_market_loading_shown_until_first_snapshot(self):
        """The hero shows a loading ring in the market slot before data lands."""
        app = _make_app()
        app._build_ui()
        assert app.market_loading.visible is not False
        assert app.market_box.visible is False
        app._render_market(
            {"level": 25012.4, "change": 85.2, "pct": 0.34, "quotes": []}
        )
        assert app.market_loading.visible is False
        assert app.market_box.visible is True

    def test_market_loading_dismissed_when_snapshot_fails(self):
        """A failed fetch must not leave the hero spinner running forever."""
        app = _make_app()
        app._build_ui()
        app._render_market(None)
        assert app.market_loading.visible is False
        assert app.market_box.visible is False

    def test_view_switch_fades_when_motion_enabled(self):
        """Views carry animate_opacity and the fade two-step runs on switch."""
        app = _make_app()
        app._build_ui()
        assert app.settings_view.animate_opacity is not None
        before = app.page.update_calls
        app._show_settings()
        # fade = two pushes (opacity 0 frame, then animate-to-1 frame)
        assert app.page.update_calls == before + 2
        assert app.settings_view.opacity == 1.0

    def test_reduce_motion_collapses_fade_to_single_update(self):
        """With reduce_motion on, a view switch is one plain update."""
        app = _make_app()
        app.settings["reduce_motion"] = True
        app._build_ui()
        before = app.page.update_calls
        app._show_settings()
        assert app.page.update_calls == before + 1
        assert app.settings_view.visible is True


# ══════════════════════════════════════════════════════════════════════════════
# Results persistence — restore on launch, clear wipes disk
# ══════════════════════════════════════════════════════════════════════════════


class TestResultsPersistence:
    def _rows(self, n=3):
        return [
            {
                "ticker": f"STK{i:03d}",
                "total": 60.0,
                "close": 100.0,
                "combined_rating": "GOOD",
                "entry_signal": False,
                "trend_dir": "Bull",
                "ma_bullish": True,
            }
            for i in range(n)
        ]

    def test_restore_saved_results_populates_grid(self, monkeypatch):
        import scanner.backend.settings_store as store_mod

        rows = self._rows()
        monkeypatch.setattr(store_mod, "load_results", lambda: rows)

        app = _make_app()
        app.active_view = "dashboard"
        app._restore_saved_results()

        assert len(app.all_results) == 3
        assert len(app.filtered_results) == 3
        assert app.html_btn.disabled is False
        assert app.csv_btn.disabled is False
        assert app.clear_btn.disabled is False
        data_rows = [
            c for c in app.table_column.controls if getattr(c, "_pool_ticker", None)
        ]
        assert len(data_rows) == 3

    def test_restore_saved_results_noop_when_empty(self, monkeypatch):
        import scanner.backend.settings_store as store_mod

        monkeypatch.setattr(store_mod, "load_results", list)
        app = _make_app()
        app._restore_saved_results()
        assert app.all_results == []
        assert app.html_btn.disabled is True

    def test_restore_saved_results_swallows_errors(self, monkeypatch):
        import scanner.backend.settings_store as store_mod

        def _boom():
            raise RuntimeError("disk gone")

        monkeypatch.setattr(store_mod, "load_results", _boom)
        app = _make_app()
        app._restore_saved_results()  # must not raise
        assert app.all_results == []

    def test_restore_saved_results_uses_preloaded_rows(self):
        """Startup loads rows on a worker thread and hands them over."""
        app = _make_app()
        app.active_view = "dashboard"
        app._restore_saved_results(self._rows())
        assert len(app.all_results) == 3
        assert len(app.filtered_results) == 3

    def test_clear_results_persists_empty(self, monkeypatch):
        import scanner.backend.settings_store as store_mod

        saved = []
        monkeypatch.setattr(store_mod, "save_results", saved.append)

        app = _make_app()
        app.all_results = self._rows()
        app.filtered_results = list(app.all_results)
        app.results = app.all_results
        app._clear_results()
        # Persist runs on a background thread — wait for it (and join so the
        # monkeypatch is still active when it fires).
        wait_until(lambda: saved)
        app._persist_thread.join(timeout=5)

        assert saved == [[]]
        assert app.all_results == []


class TestRestoreMainArea:
    def test_restore_main_area_clears_pool_and_rebuilds(self):
        """Settings→Home must clear the pool so the grid full-rebuilds."""
        app = _make_app()
        app.active_view = "dashboard"
        app._build_ui()
        rows = [
            {
                "ticker": f"STK{i:03d}",
                "total": 60.0,
                "close": 100.0,
                "combined_rating": "GOOD",
                "entry_signal": False,
                "trend_dir": "Bull",
                "ma_bullish": True,
                "fundamentals": 12.0,
            }
            for i in range(4)
        ]
        app.all_results = list(rows)
        app.filtered_results = list(rows)
        app.results = list(rows)
        app._render_current_page()
        assert len(app._row_pool) == 4

        # Simulate open settings overlay with stale pool refs
        app.dashboard_view.visible = True  # stays visible under overlay
        app.settings_view.visible = True
        app.active_view = "settings"

        app._restore_main_area()

        # Pool was cleared then repopulated by the full rebuild
        assert len(app._row_pool) == 4
        data_rows = [
            c for c in app.table_column.controls if getattr(c, "_pool_ticker", None)
        ]
        assert len(data_rows) == 4
        assert app.dashboard_view.visible is True
        assert app.settings_view.visible is False

    def test_restore_main_area_prefers_all_results(self):
        """When results and all_results diverge, all_results wins."""
        app = _make_app()
        app.active_view = "dashboard"
        app._build_ui()
        app.results = []  # stale/empty
        app.all_results = [
            {
                "ticker": "AAA",
                "total": 70.0,
                "close": 100.0,
                "combined_rating": "GOOD",
                "entry_signal": False,
                "trend_dir": "Bull",
                "ma_bullish": True,
                "fundamentals": 12.0,
            }
        ]
        app.filtered_results = list(app.all_results)

        app._restore_main_area()

        assert len(app.all_results) == 1
        data_rows = [
            c for c in app.table_column.controls if getattr(c, "_pool_ticker", None)
        ]
        assert len(data_rows) == 1

    def test_restore_main_area_toggles_visibility_under_stack(self):
        """main_area_box is the Stack; restore only dismisses the overlay."""
        app = _make_app()
        app.active_view = "settings"
        app._build_ui()
        app.dashboard_view.visible = True
        app.settings_view.visible = True
        stack = app.main_area_box

        app._restore_main_area()

        assert isinstance(stack, ft.Stack)
        assert stack.expand is True
        assert app.dashboard_view in stack.controls
        assert app.settings_view in stack.controls
        # Positioned fill — both panes pin to all edges (expand ignored in Stack).
        for pane in (app.dashboard_view, app.settings_view):
            assert pane.left == 0
            assert pane.top == 0
            assert pane.right == 0
            assert pane.bottom == 0
        # Dashboard never toggled — overlay dismissed only.
        assert app.dashboard_view.visible is True
        assert app.dashboard_view.opacity == 1.0
        assert app.settings_view.visible is False
        # Layout commit happens before hero/grid reload.
        assert app.page.update_calls >= 1

    def test_show_settings_toggles_visibility_under_stack(self):
        """Settings overlay on; dashboard stays visible underneath."""
        app = _make_app()
        app._build_ui()
        stack = app.main_area_box

        app._show_settings()

        assert isinstance(stack, ft.Stack)
        assert app.dashboard_view in stack.controls
        assert app.settings_view in stack.controls
        assert app.dashboard_view.visible is True
        assert app.settings_view.visible is True
        assert app.settings_view.opacity == 1.0
        # Dashboard content stays the live Column inside the fill wrapper.
        assert app.dashboard_view.content is app.dashboard_content
        assert app.dashboard_content.expand is True


class TestRowClickRouting:
    """Whole row opens detail; only the sentiment badge keeps news."""

    def test_body_click_detail_badge_click_news(self):
        app = _make_app()
        c = app.theme_colors
        row = app._create_row_controls(
            _row(ticker="TCS", _article_count=3, _sentiment_score=0.5),
            1,
            c,
            c["card"],
            50,
        )
        details, news = [], []
        app._show_stock_detail = lambda t: details.append(t)
        app._toggle_stock_news = lambda t: news.append(t)

        # Ticker cell carries no handler; the click bubbles to the row.
        assert row.content.controls[1].on_click is None
        row.on_click(None)
        assert details == ["TCS"]

        # Badge pill (inside the ticker cell) is the only news target.
        badge = row.content.controls[1].content.controls[1]
        badge.on_click(None)
        assert news == ["TCS"]

        assert row.tooltip == "Click for detail view"
        # Sparkline cell keeps its detail shortcut too.
        row.content.controls[-1].on_click(None)
        assert details == ["TCS", "TCS"]


class TestInstFilterCheckboxLayout:
    """The FII/DII checkbox sits beside Scan Results in the section header."""

    def test_checkbox_beside_scan_results(self):
        app = _make_app()
        app._build_ui()
        cb = app.inst_filter_cb
        assert cb.label == "Show stocks with FII/DII data"
        rows = app.section_header.content.controls
        top_row = rows[0].controls
        chip_row = rows[1].controls
        assert any(
            isinstance(c, ft.Text) and c.value == "Scan Results" for c in top_row
        )
        assert cb in chip_row
        assert cb.on_change is not None


class TestSettingsSaveAndCsvExport:
    def test_save_settings_validates_bounds_and_persists(self, monkeypatch):
        from scanner.backend import settings_store as store_mod

        app = _make_app()
        app._build_ui()
        app._build_settings_view()
        saved = {}
        monkeypatch.setattr(store_mod, "save_settings", lambda s: saved.update(s))
        toasts = []
        app._toast = lambda msg, kind="info": toasts.append((msg, kind))
        monkeypatch.setattr(
            app, "_show_view", lambda name: toasts.append(("view", name))
        )

        # Reject out-of-range fast_ma_len (< 2)
        app._settings_inputs["fast_ma_len"].value = "1"
        app._save_settings_page()
        assert "fast_ma_len" in app._settings_error.value
        assert not saved

        # Accept valid updated value without clobbering sidebar timeframe edits
        app.timeframe_dd.value = "Weekly"
        app._on_sidebar_filter_change()
        app._settings_inputs["fast_ma_len"].value = "21"
        app._save_settings_page()
        assert app._settings_error.value == ""
        assert saved["fast_ma_len"] == 21
        assert saved["timeframe"] == "W"
        assert app.timeframe_dd.value == "Weekly"
        assert ("Settings saved", "success") in toasts

    def test_show_settings_resets_cancelled_edits_and_start_scan_snapshots(
        self, monkeypatch
    ):
        """Re-opening Settings discards un-saved edits; _start_scan freezes settings."""
        import threading

        app = _make_app()
        app._build_ui()
        app._build_settings_view()

        app._settings_inputs["fast_ma_len"].value = "99"
        app._show_settings()
        assert app._settings_inputs["fast_ma_len"].value == str(
            app.settings["fast_ma_len"]
        )

        # Sidebar strategy dropdown syncs into Settings on open
        app.strategy_dd.value = "Weekly V4 Swing"
        app._on_sidebar_filter_change()
        app._show_settings()
        assert app._settings_inputs["strategy"].value == "Weekly V4 Swing"

        # _start_scan passes a frozen snapshot to the worker thread
        import scanner.ui.views_scan as vs_mod

        monkeypatch.setattr(vs_mod, "save_settings", lambda s: None)
        launched = {}

        class FakeThread:
            def __init__(self, target=None, args=(), daemon=False):
                launched["target"] = target
                launched["args"] = args

            def start(self):
                pass

        monkeypatch.setattr(threading, "Thread", FakeThread)
        app.threshold_slider.value = 65
        app._start_scan()
        app.settings["min_score"] = 10.0  # mutate after start
        assert launched["args"][0]["min_score"] == 65.0

    def test_export_csv_creates_file_in_reports_dir(self, monkeypatch, tmp_path):
        import csv

        import scanner.ui.views_export as exp_mod

        app = _make_app()
        app.results = [_row(ticker="TCS", total=78.0)]
        reports = tmp_path / "Reports"
        monkeypatch.setattr(exp_mod, "REPORTS_DIR", str(reports))
        app._toast = lambda msg, kind="info": app.logged.append(msg)

        app._export_csv()
        assert wait_until(lambda: list(reports.glob("scanner_results_*.csv")))
        csv_file = next(reports.glob("scanner_results_*.csv"))
        with open(csv_file, encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        assert rows[0][:3] == ["Rank", "Ticker", "Score"]
        assert rows[1][:3] == ["1", "TCS", "78.0"]

    def test_us_audit_defaults_to_sp500_when_universe_empty(self, monkeypatch):
        from scanner.shared.market import set_market

        set_market("US")
        app = _make_app()
        app.universe_dd = type("DD", (), {"value": ""})()
        seen = []
        app._audit_report = lambda u: (
            seen.append(u)
            or {
                "unannotated_stale": [],
                "annotated_stale": [],
                "missing": [],
                "annotated_fresh": [],
                "rename_suggestions": {},
            },
            "ok",
        )
        app._toast = lambda *a, **k: None
        app._run_stale_audit()
        assert wait_until(lambda: not getattr(app, "stale_audit_running", False))
        assert seen == ["S&P 500"]

    def test_sell_signal_renders_red_sell_badge_and_tooltip(self):
        """ENTRY column shows SELL in red when sell_signal is active."""
        from scanner.ui.views_results import _entry_cell_tooltip

        app = _make_app()
        r = _row(
            entry_signal=False,
            sell_signal=True,
            ma_bullish=False,
            trend_dir="Bear",
        )
        specs = app._row_specs(r, 1, app.theme_colors, 50)
        assert specs[4] == ("SELL", app.theme_colors["red"])
        assert "SELL signal" in (_entry_cell_tooltip(r) or "")
