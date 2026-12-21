"""Modern Flet chrome: fuzzy palette, view-stack switching, toasts, sidebar.

Covers the toolkit-free palette matcher plus the app wiring, driven through
the same ``_make_app`` mock harness as the view tests (``_safe_update``
stubbed to run inline, as the existing error-path tests do).
"""

import threading

from scanner.tests.ui.conftest import make_app as _make_app
from scanner.ui.ui_kit import (
    PaletteAction,
    filter_actions,
    fuzzy_score,
    parse_watchlist_text,
)


def _ready_app():
    """Mock app with a built UI and the runtime state view switches read."""
    app = _make_app()
    app.results = []
    app.all_results = []
    app.filter_text = ""
    app.page_size = 100
    app.current_page = 0
    app.sort_col = None
    app.sort_reverse = False
    # Production uses a re-entrant lock: _render_current_page holds it while
    # _visible_results re-acquires it. A plain Lock would deadlock here.
    app._results_lock = threading.RLock()
    app._safe_update = lambda fn: fn()
    app._build_ui()
    return app


# ── Fuzzy matcher (pure, no page needed) ──────────────────────────────


def test_search_focus_toggles_glow_and_input_gate():
    """Focusing the ticker search lights an emerald ring and gates hotkeys."""
    app = _ready_app()
    assert app.search_box.shadow is None

    app.search_entry.on_focus(None)
    assert app._input_focused is True
    assert app.search_box.shadow

    app.search_entry.on_blur(None)
    assert app._input_focused is False
    assert app.search_box.shadow is None


def test_search_focus_respects_reduce_motion():
    """Reduce-motion users get the focus ring without the transition."""
    app = _make_app()
    app.settings["reduce_motion"] = True
    app._build_ui()
    assert app.search_box.animate is None


def test_fuzzy_exact_and_prefix_rank_first():
    actions = [
        PaletteAction("go-dashboard", "Go to Dashboard", "Ctrl+1"),
        PaletteAction("run-stop", "Run scan", "Ctrl+R"),
        PaletteAction("export-html", "Export HTML report", "Ctrl+E"),
    ]
    assert filter_actions("go-dashboard", actions)[0].action_id == "go-dashboard"
    assert filter_actions("dash", actions)[0].action_id == "go-dashboard"


def test_fuzzy_no_match_returns_empty():
    actions = [PaletteAction("run-stop", "Run scan", "Ctrl+R")]
    assert filter_actions("zzzqqq", actions) == []


def test_fuzzy_empty_query_returns_all():
    actions = [PaletteAction("a", "A", ""), PaletteAction("b", "B", "")]
    assert len(filter_actions("", actions)) == 2


def test_fuzzy_score_none_on_missing_letter():
    assert fuzzy_score("zxq", "dashboard") is None
    assert fuzzy_score("dash", "dashboard") is not None
    assert fuzzy_score("DASH", "dashboard") == fuzzy_score("dash", "dashboard")


# ── View-stack switching (exactly one pane visible) ───────────────────


def test_build_shows_only_dashboard():
    app = _ready_app()
    assert app.dashboard_view.visible is True
    assert app.settings_view.visible is False


def test_show_view_overlays_settings_without_hiding_dashboard():
    """Settings is an overlay — dashboard stays mounted/visible underneath."""
    app = _ready_app()
    app._show_settings()
    assert app.dashboard_view.visible is True
    assert app.settings_view.visible is True
    app._show_view("dashboard")
    assert app.dashboard_view.visible is True
    assert app.settings_view.visible is False
    assert app._rail_pills["dashboard"].opacity == 1.0


def test_show_view_rebuilds_table_after_settings():
    """Settings → Home must full-rebuild the grid, not leave it blank."""
    app = _ready_app()
    rows = [
        {
            "ticker": f"STK{i:03d}",
            "total": 60.0 + i,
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
        for i in range(5)
    ]
    app.results = list(rows)
    app.all_results = list(rows)
    app.filtered_results = list(rows)
    app._render_current_page()
    assert len(app.table_column.controls) == 5  # rows; header is pinned

    app._show_settings()
    app._show_view("dashboard")

    data_rows = [
        c for c in app.table_column.controls if getattr(c, "_pool_ticker", None)
    ]
    assert len(data_rows) == 5
    assert len(app._row_pool) == 5


# ── Palette dialog ────────────────────────────────────────────────────


def test_palette_opens_with_all_actions():
    app = _ready_app()
    app._open_palette()
    assert len(app.page.shown) == 1
    import flet as ft

    assert isinstance(app.page.shown[0], ft.AlertDialog)
    # List is capped at 8 of the 14 registered actions
    assert len(app._palette_state["shown"]) == 8
    assert len(app._palette_actions()) == 14


def test_palette_filters_on_typing():
    app = _ready_app()
    app._open_palette()
    app._palette_query.value = "scan"
    app._palette_query.on_change(None)
    shown = app._palette_state["shown"]
    assert shown and all("scan" in (a.title + a.action_id).lower() for a in shown)
    assert shown[0].action_id == "run-stop"


def test_palette_action_runs_and_closes():
    app = _ready_app()
    app._open_palette()
    app._palette_query.value = "settings"
    app._palette_query.on_change(None)
    top = app._palette_state["shown"][0]
    assert top.action_id == "go-settings"
    app._run_palette_action(top)
    assert app.active_view == "settings"
    assert app.settings_view.visible is True
    assert app.page.popped == 1


def test_palette_actions_cover_run_stop():
    app = _ready_app()
    ids = [a.action_id for a in app._palette_actions()]
    assert "run-stop" in ids
    run = [a for a in app._palette_actions() if a.action_id == "run-stop"][0]
    assert run.title == "Run scan"  # idle state


# ── Toasts ────────────────────────────────────────────────────────────


def test_toast_sets_snackbar_and_updates():
    import flet as ft

    app = _ready_app()

    # Production _safe_update pushes the page once after fn — emulate the
    # real wrapper so we can assert the toast costs exactly one push
    # (the old inner page.update() made every toast two full-page sends).
    def _safe(fn):
        fn()
        app.page.update()

    app._safe_update = _safe
    before = app.page.update_calls
    app._toast("Scan complete — 5 results", "success")
    assert len(app.page.shown) == 1
    bar = app.page.shown[0]
    assert isinstance(bar, ft.SnackBar)
    assert isinstance(bar.content, ft.Row)
    text = bar.content.controls[1]
    assert text.value == "Scan complete — 5 results"
    assert bar.open is True
    assert app.page.update_calls == before + 1


def test_toast_error_uses_white_text():
    app = _ready_app()
    app._toast("boom", "error")
    assert app.page.shown[0].content.controls[1].color == "#ffffff"


# ── Sidebar collapse + keyboard ───────────────────────────────────────


def test_collapse_survives_ui_rebuild():
    app = _ready_app()
    app._sidebar_collapsed = True
    app.sidebar.width = 0
    app._build_ui()  # theme-switch-style rebuild
    assert app.sidebar.width == 0


def test_keyboard_routes_shortcuts():
    app = _ready_app()

    class _Key:
        def __init__(self, key, ctrl=False):
            self.key = key
            self.ctrl = ctrl

    app._on_keyboard_event(_Key("2", ctrl=True))
    assert app.active_view == "settings"
    app._on_keyboard_event(_Key("1", ctrl=True))
    assert app.active_view == "dashboard"
    # Dark-only UI: Ctrl+T is unbound and changes nothing.
    app._on_keyboard_event(_Key("T", ctrl=True))
    assert app.current_theme == "dark"
    app._on_keyboard_event(_Key("/", ctrl=False))
    assert app.active_view == "dashboard"  # stray keys never crash
    app._on_keyboard_event(_Key("F1", ctrl=False))


def test_keyboard_run_stop_invokes_action(monkeypatch):
    app = _ready_app()
    calls = []
    monkeypatch.setattr(app, "_on_action_click", lambda *a, **k: calls.append(1))

    class _Key:
        def __init__(self, key, ctrl=False):
            self.key = key
            self.ctrl = ctrl

    app._on_keyboard_event(_Key("R", ctrl=True))
    assert calls == [1]


def test_scroll_to_top_without_loop_warns_nothing():
    """scroll_to() is a coroutine: without a running loop it must close the
    coroutine instead of dropping it (no RuntimeWarning), and never raise."""
    import warnings

    app = _ready_app()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        app._scroll_to_top()  # main_scroll built; no event loop here
    # Missing scroll area is also fine (early-init guards).
    app.main_scroll = None
    app._scroll_to_top()


def test_dark_is_the_only_theme():
    from scanner.shared.themes import THEMES

    assert set(THEMES) == {"dark"}


def test_stream_batch_multi_removal_keeps_grid_updating():
    """Several tickers dropping out of the filter in ONE batch must remove
    exactly those rows — the old mid-loop pop() shifted indices, deleting
    the wrong rows or raising IndexError (which the engine swallows, so the
    grid silently never updated)."""
    app = _ready_app()
    rendered = []
    app._render_current_page = lambda: rendered.append(1)
    app.filter_text = "A"  # only AAA matches; BBB/CCC/DDD drop out
    rows = [
        {"ticker": t, "total": 60.0, "fundamentals": 12.0}
        for t in ("AAA", "BBB", "CCC", "DDD")
    ]
    app.all_results = [dict(r) for r in rows]
    app.filtered_results = [dict(r) for r in rows]
    batch = [
        {"ticker": t, "total": 61.0, "fundamentals": 12.0}
        for t in ("AAA", "BBB", "CCC", "DDD")
    ]

    app._on_stream_batch(batch)  # must not raise

    assert [r["ticker"] for r in app.all_results] == ["AAA", "BBB", "CCC", "DDD"]
    assert [r["ticker"] for r in app.filtered_results] == ["AAA"]
    assert app.filtered_results[0]["total"] == 61.0  # winner replaced in place
    assert rendered  # grid refresh was still requested


# ── Watchlist parsing (pure) ──────────────────────────────────────────


def test_parse_plain_and_csv_lists():
    text = "Ticker,Price\nRELIANCE,2500\ntcs\nINFY.NS\n\n"
    assert parse_watchlist_text(text) == ["RELIANCE", "TCS", "INFY"]


def test_parse_dedupes_and_skips_garbage():
    text = "RELIANCE\nRELIANCE\n!!!\n X \nM&M\nHDFC-BANK\n"
    # Single letters pass (permissive on purpose — the engine simply finds
    # no data for unknown symbols); only junk is dropped.
    assert parse_watchlist_text(text) == ["RELIANCE", "X", "M&M", "HDFC-BANK"]


def test_parse_empty_and_limit():
    assert parse_watchlist_text("") == []
    assert parse_watchlist_text("AAA\nBBB\nCCC", limit=2) == ["AAA", "BBB"]


# ── Copy ticker + watchlist import (1.0 client actions) ───────────────


class _FakeServices:
    def register_service(self, svc):
        pass


def test_news_stats_row_ends_with_copy_action():
    import flet as ft
    from flet.controls.context import _context_page

    app = _ready_app()
    # Client actions resolve per-page services through Flet's page context
    # (as production click handlers provide it); the stub services registry
    # stands in for the real page's.
    app.page._services = _FakeServices()
    token = _context_page.set(app.page)
    try:
        row = app._news_stats_row(
            {"ticker": "TCS", "close": 2450.0, "rsi": 62.0, "pc1m": 4.2}
        )
    finally:
        _context_page.reset(token)
    assert isinstance(row, ft.Row)
    btn = row.controls[-1]
    assert isinstance(btn, ft.IconButton)
    assert btn.tooltip == "Copy TCS"
    assert isinstance(btn.action, ft.CopyToClipboard)
    assert btn.action.data == "TCS"


def test_news_stats_row_omits_copy_without_page_context():
    import flet as ft

    # Background flushes have no page context — chips render, button omitted.
    app = _ready_app()
    row = app._news_stats_row(
        {"ticker": "TCS", "close": 2450.0, "rsi": 62.0, "pc1m": 4.2}
    )
    assert isinstance(row, ft.Row)
    assert len(row.controls) == 3  # chips only, no copy button
    assert not any(isinstance(c, ft.IconButton) for c in row.controls)


def test_results_row_ticker_cell_gains_copy_action():
    import flet as ft
    from flet.controls.context import _context_page

    app = _ready_app()
    c = app.theme_colors
    app.page._services = _FakeServices()
    token = _context_page.set(app.page)
    try:
        row = app._create_row_controls(
            {"ticker": "TCS", "total": 45.0}, 1, c, c["card"], 50
        )
        badge_row = app._create_row_controls(
            {
                "ticker": "TCS",
                "total": 45.0,
                "_article_count": 4,
                "_sentiment_score": 0.6,
            },
            1,
            c,
            c["card"],
            50,
        )
    finally:
        _context_page.reset(token)
    cell = row.content.controls[1]
    # Ticker text stays first; the copy button rides at the cell's right edge.
    assert isinstance(cell.content, ft.Row)
    assert isinstance(cell.content.controls[0], ft.Text)
    copy_btn = cell.content.controls[-1]
    assert isinstance(copy_btn, ft.IconButton)
    assert copy_btn.tooltip == "Copy TCS"
    assert isinstance(copy_btn.action, ft.CopyToClipboard)
    assert copy_btn.action.data == "TCS"

    # With a sentiment badge too: ticker first, badge second, copy last.
    with_badge = badge_row.content.controls[1].content
    assert isinstance(with_badge, ft.Row)
    assert isinstance(with_badge.controls[0], ft.Text)
    assert with_badge.controls[1].content.controls[1].value == "4"
    assert isinstance(with_badge.controls[-1], ft.IconButton)
    assert with_badge.controls[-1].action.data == "TCS"


def test_watchlist_import_registers_universe(tmp_path):
    from types import SimpleNamespace

    import flet as ft

    from scanner.shared.universes import UNIVERSES

    app = _ready_app()
    assert isinstance(app.file_picker, ft.FilePicker)
    # Services register on page.services — never the overlay/control tree
    # (a Service there makes the client show "Unknown control").
    assert app.file_picker in app.page.services
    csv_file = tmp_path / "list.csv"
    csv_file.write_text("Ticker,Price\nRELIANCE,2500\ntcs\nINFY.NS\n", encoding="utf-8")
    event = SimpleNamespace(files=[SimpleNamespace(path=str(csv_file))])
    try:
        app._on_watchlist_picked(event)
        assert UNIVERSES["WATCHLIST (3)"] == ["RELIANCE", "TCS", "INFY"]
        keys = [getattr(o, "key", None) for o in app.universe_dd.options]
        assert "WATCHLIST (3)" in keys
        assert app.universe_dd.value == "WATCHLIST (3)"
    finally:
        UNIVERSES.pop("WATCHLIST (3)", None)


def test_watchlist_import_rejects_empty_file(tmp_path):
    from types import SimpleNamespace

    app = _ready_app()
    csv_file = tmp_path / "empty.csv"
    csv_file.write_text("Ticker\n", encoding="utf-8")
    before = len(app.page.shown)
    app._on_watchlist_picked(
        SimpleNamespace(files=[SimpleNamespace(path=str(csv_file))])
    )
    assert len(app.page.shown) == before + 1  # error toast shown
    assert "WATCHLIST (" not in str(getattr(app.universe_dd, "value", ""))


# ── Report-parity depth helpers (spike-verified) ──────────────────────


def test_grad_v_builds_vertical_linear_gradient():
    import flet as ft

    from scanner.ui.ui_kit import grad_v

    g = grad_v(["#1b2c24", "#141e19"])
    assert isinstance(g, ft.LinearGradient)
    assert g.colors == ["#1b2c24", "#141e19"]
    assert (g.begin.x, g.begin.y) == (0.0, 0.0)
    assert (g.end.x, g.end.y) == (0.0, 1.0)


def test_depth_has_drop_shadow_plus_inset_highlight():
    import flet as ft

    from scanner.ui.ui_kit import depth

    shadows = depth()
    assert len(shadows) == 2
    assert shadows[0].blur_style == ft.BlurStyle.NORMAL
    assert shadows[1].blur_style == ft.BlurStyle.INNER


def test_label_uppercases_with_letter_spacing():

    from scanner.ui.ui_kit import label

    t = label("Scan Results", "#8ca89a")
    assert t.value == "SCAN RESULTS"
    assert t.style.letter_spacing == 1.1


def test_theme_depth_tokens_exist():
    from scanner.shared.themes import THEMES

    c = THEMES["dark"]
    for key in ("grad_surface", "grad_header", "hero_sweep", "glow_emerald"):
        assert key in c, key
