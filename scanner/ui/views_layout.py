"""Dashboard shell builders — ``LayoutViewMixin`` for ``scanner.app.ScannerApp``.

Builds the four static panes of the app window (rail, sidebar, main area,
right panel) plus the small widgets they share (styled dropdowns, cache
cards, summary cards, top-pick cards).

The methods are mixins: they run against the ``ScannerApp`` instance (via
the MRO) and rely only on instance state such as ``self.theme_colors`` and
on the control attributes they create (``self.universe_dd`` etc.), which
the rest of the app reads after ``_build_ui()`` has run.
"""

import logging
import threading

import flet as ft
from flet.controls.alignment import Alignment

from ..shared.constants import score_of as _score_of
from ..shared.market import format_price, get_market, is_us, profile
from ..shared.universes import UNIVERSES
from .ui_kit import (
    ANIM_FAST,
    ANIM_NORMAL,
    FS_LG,
    FS_XL,
    OPTIONAL_COLS,
    RADIUS_LG,
    RADIUS_MD,
    RADIUS_SM,
    RADIUS_XL,
    ROW_H,
    _border_all,
    _card_shadow,
    _deep_shadow,
    _glass_bg,
    _glass_border,
    _margin_only,
    _padding_only,
    depth,
    glow,
    grad_v,
    score_color,
    themed_dropdown,
)
from .ui_kit import (
    label as micro_label,
)

logger = logging.getLogger(__name__)

# Fixed pane widths — single source of truth for the main-row geometry
# (must match _build_rail / _build_sidebar / _build_right_panel).
RAIL_W = 48
SIDE_W = 228
RIGHT_W = 260
# Hero geometry: market box width and its left margin.
MARKET_BOX_W = 190


class LayoutViewMixin:
    def _build_rail(self) -> ft.Container:
        c = self.theme_colors

        def rail_icon(icon_data, accent, tip, on_click):
            return ft.Container(
                content=ft.Icon(icon_data, color=accent, size=20),
                width=36,
                height=36,
                border_radius=RADIUS_SM,
                alignment=Alignment.CENTER,
                tooltip=tip,
                on_click=lambda e: on_click(),
                ink=True,
            )

        def rail_unit(icon, slot):
            return ft.Row(
                controls=[slot, icon],
                spacing=3,
                alignment=ft.MainAxisAlignment.CENTER,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            )

        def pill_slot():
            return ft.Container(
                width=2,
                height=20,
                border_radius=1,
                bgcolor=c["green"],
                opacity=1.0,
                animate_opacity=ANIM_NORMAL,
            )

        def empty_slot():
            return ft.Container(
                width=2,
                height=20,
                opacity=0.0,
                animate_opacity=ANIM_NORMAL,
                bgcolor=c["green"],
            )

        self._rail_pills = {}
        home_pill = pill_slot() if self.active_view == "dashboard" else empty_slot()
        settings_pill = pill_slot() if self.active_view == "settings" else empty_slot()
        self._rail_pills["dashboard"] = home_pill
        self._rail_pills["settings"] = settings_pill

        logo = ft.Container(
            content=ft.Text(
                "ABHI",
                color=c["green"],
                size=10,
                weight=ft.FontWeight.BOLD,
            ),
            width=36,
            height=36,
            border_radius=RADIUS_SM,
            bgcolor=c["card"],
            border=_border_all(1, c["border_light"]),
            alignment=Alignment.CENTER,
            tooltip="HMAxEMA Scanner",
        )

        rail_items = ft.Column(
            controls=[
                rail_unit(
                    rail_icon(
                        ft.Icons.DASHBOARD_ROUNDED,
                        c["text"],
                        "Scanner (Ctrl+1)",
                        lambda: self._show_view("dashboard"),
                    ),
                    home_pill,
                ),
                rail_unit(
                    rail_icon(
                        ft.Icons.TUNE_ROUNDED,
                        c["text_dim"],
                        "Settings (Ctrl+2)",
                        self._show_settings,
                    ),
                    settings_pill,
                ),
                ft.Container(height=6),
                rail_unit(
                    rail_icon(
                        ft.Icons.PLAY_ARROW_ROUNDED,
                        c["green"],
                        "Run / Stop scan (Ctrl+R)",
                        self._on_action_click,
                    ),
                    empty_slot(),
                ),
            ],
            spacing=8,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
        )

        return ft.Container(
            content=ft.Column(
                controls=[
                    rail_unit(logo, empty_slot()),
                    ft.Container(height=16),
                    rail_items,
                    ft.Container(expand=True),
                    ft.Container(height=12),
                ],
                spacing=0,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            width=RAIL_W,
            bgcolor=c["rail_bg"],
            border=ft.Border(right=ft.BorderSide(1, c["border"])),
            padding=_padding_only(top=12),
        )

    def _styled_dropdown(self, options, value, on_select=None) -> ft.Dropdown:
        """Full-width modern dropdown matching the app theme."""
        # Fixed 160px truncated values ("NSE ALL (Live ~2,200)") and wrapped
        # menu options — stretch to the sidebar field width instead.
        dd = themed_dropdown(
            options,
            value,
            self.theme_colors,
            width=SIDE_W - 28,
            on_select=on_select,
        )
        dd.height = 44
        dd.menu_height = 280
        return dd

    def _cache_card(self, title, status_lbl, clear_btn) -> ft.Container:
        """Labeled cache row: title + clear action on top, status below."""
        c = self.theme_colors
        return ft.Container(
            content=ft.Column(
                [
                    ft.Row(
                        [
                            ft.Text(
                                title,
                                size=11,
                                weight=ft.FontWeight.BOLD,
                                color=c["text"],
                            ),
                            ft.Container(expand=True),
                            clear_btn,
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    status_lbl,
                ],
                spacing=3,
            ),
            bgcolor=_glass_bg(),
            border=_glass_border(),
            border_radius=RADIUS_LG,
            shadow=_card_shadow(),
            padding=_padding_only(left=10, right=4, top=7, bottom=7),
        )

    def _build_sidebar(self) -> ft.Container:
        c = self.theme_colors

        def section(t):
            return ft.Container(
                content=micro_label(t, c["text_faint"]),
                padding=_padding_only(left=14, top=12, right=14, bottom=4),
            )

        def field(ctrl):
            return ft.Container(ctrl, padding=_padding_only(left=14, right=14))

        # Watchlist file picker (Flet 1.0 client action — no server round-trip
        # to open the dialog). Services register on page.services, NOT
        # page.overlay (overlay is for renderable controls — a Service there
        # makes the client show "Unknown control"). Best-effort: the headless
        # test harness has no services list.
        self.file_picker = ft.FilePicker(on_result=self._on_watchlist_picked)
        try:
            self.page.services.append(self.file_picker)
        except Exception:
            logger.info(
                "FilePicker service registration failed (headless?)", exc_info=True
            )

        p = profile()
        self.brand_market_label = ft.Text(
            f"{p.label} Screener", size=11, color=c["text_dim"]
        )
        self.market_toggle = ft.SegmentedButton(
            segments=[
                ft.Segment(value="IN", label=ft.Text("India", size=12)),
                ft.Segment(value="US", label=ft.Text("US", size=12)),
            ],
            selected=[get_market()],
            allow_empty_selection=False,
            show_selected_icon=False,
            on_change=self._on_market_change,
        )
        self.universe_dd = self._styled_dropdown(
            list(UNIVERSES.keys()),
            p.default_universe,
            on_select=self._on_universe_change,
        )
        self.universe_count_label = ft.Text(
            f"{len(UNIVERSES[p.default_universe])} stocks",
            size=10,
            color=c["text_dim"],
        )

        self.timeframe_dd = self._styled_dropdown(
            ["Daily", "Weekly", "Monthly"],
            "Daily",
            on_select=self._on_sidebar_filter_change,
        )
        self.strategy_dd = self._styled_dropdown(
            ["Daily Screener", "Weekly V4 Swing"],
            "Daily Screener",
            on_select=self._on_sidebar_filter_change,
        )
        self.period_dd = self._styled_dropdown(
            ["6 Months", "1 Year", "2 Years"],
            "1 Year",
            on_select=self._on_sidebar_filter_change,
        )
        self.trend_filter_dd = self._styled_dropdown(
            ["All", "Bullish Only", "Bearish Only", "Bullish + Candle"],
            "All",
            on_select=self._on_sidebar_filter_change,
        )
        self.rating_filter_dd = self._styled_dropdown(
            ["All", "Excellent", "Good", "Moderate", "Poor"],
            "All",
            on_select=self._on_rating_change,
        )
        self.threshold_slider = ft.Slider(
            min=0,
            max=100,
            value=50,
            divisions=20,
            expand=True,
            active_color=c["purple"],
            inactive_color=c["progress_bg"],
            thumb_color=c["purple"],
            on_change=self._on_threshold_change,
        )
        self.threshold_label = ft.Text(
            "50+", size=13, weight=ft.FontWeight.BOLD, color=c["green"]
        )
        threshold_chip = ft.Container(
            content=self.threshold_label,
            bgcolor=c["card2"],
            border=_border_all(1, c["border"]),
            border_radius=RADIUS_SM,
            padding=_padding_only(left=10, right=10, top=2, bottom=2),
        )

        self.action_btn_label = ft.Text(
            "▶  Run Scan", size=13, weight=ft.FontWeight.W_600
        )
        self.action_btn = ft.Button(
            content=self.action_btn_label,
            expand=True,
            height=40,
            bgcolor=c["green"],
            color=c["on_accent"],
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=RADIUS_SM)),
            on_click=self._on_action_click,
        )
        self._run_glow_box = ft.Container(content=self.action_btn)
        self.progress_bar = ft.ProgressBar(
            height=6,
            color=c["progress_fg"],
            bgcolor=c["progress_bg"],
            value=0,
            border_radius=RADIUS_SM,
        )
        self.progress_label = ft.Text("Ready", size=10, color=c["text_dim"])

        self.cache_status_lbl = ft.Text(
            "Dead-symbol cache: empty", size=10, color=c["text_dim"]
        )
        self.cache_clear_btn = ft.TextButton(
            content=ft.Text("Clear", size=11),
            on_click=self._clear_negative_cache,
            style=ft.ButtonStyle(color=c["red"]),
        )
        self.enrich_cache_status_lbl = ft.Text(
            "Enrichment cache: empty", size=10, color=c["text_dim"]
        )
        self.enrich_cache_clear_btn = ft.TextButton(
            content=ft.Text("Clear", size=11),
            on_click=self._clear_enrichment_cache,
            style=ft.ButtonStyle(color=c["red"]),
        )
        self.price_cache_status_lbl = ft.Text(
            "Price cache: —", size=10, color=c["text_dim"]
        )
        self.price_cache_prune_btn = ft.TextButton(
            content=ft.Text("Prune", size=11),
            on_click=self._prune_price_cache,
            style=ft.ButtonStyle(color=c["orange"]),
        )

        self.universe_count_container = ft.Container(
            self.universe_count_label,
            padding=_padding_only(left=18, top=4),
            visible=False,
        )
        self.watchlist_import_container = ft.Container(
            content=ft.TextButton(
                content=ft.Text("Import watchlist…", size=11),
                tooltip="Import tickers from a CSV/TXT file",
                style=ft.ButtonStyle(color=c["cyan"]),
                action=ft.PickFiles(
                    self.file_picker,
                    dialog_title="Import watchlist",
                    file_type=ft.FilePickerFileType.CUSTOM,
                    allowed_extensions=["csv", "txt"],
                ),
            ),
            padding=_padding_only(left=16, right=16),
            visible=False,
        )

        controls = ft.Column(
            controls=[
                ft.Container(
                    content=ft.Column(
                        [
                            ft.Text(
                                "Filters",
                                size=15,
                                weight=ft.FontWeight.W_600,
                                color=c["text"],
                            ),
                            self.brand_market_label,
                        ],
                        spacing=1,
                    ),
                    padding=_padding_only(left=14, top=14, bottom=6),
                ),
                ft.Divider(height=1, color=c["border"]),
                section("Market"),
                field(self.market_toggle),
                section("Stock Universe"),
                field(self.universe_dd),
                self.universe_count_container,
                self.watchlist_import_container,
                section("Strategy"),
                field(self.strategy_dd),
                section("Timeframe"),
                field(self.timeframe_dd),
                section("Data Period"),
                field(self.period_dd),
                section("Trend Filter"),
                field(self.trend_filter_dd),
                section("Rating Filter"),
                field(self.rating_filter_dd),
                section("Min Score"),
                ft.Container(
                    content=ft.Row(
                        [
                            self.threshold_slider,
                            threshold_chip,
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    padding=_padding_only(left=8, right=14),
                ),
                ft.Container(expand=True),
            ],
            spacing=0,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

        # Cache controls live inside Settings › Storage & Cache (keeps the
        # filter rail uncluttered while preserving every control attribute).
        bottom = ft.Column(
            controls=[
                self._run_glow_box,
                self.progress_bar,
                self.progress_label,
            ],
            spacing=6,
        )

        return ft.Container(
            content=ft.Column(
                controls=[
                    controls,
                    ft.Divider(height=1, color=c["border"]),
                    ft.Container(content=bottom, padding=12),
                ],
                spacing=0,
                expand=True,
            ),
            width=SIDE_W,
            bgcolor=c["panel_bg"],
            border=ft.Border(right=ft.BorderSide(1, c["border"])),
        )

    # ── Grid view menus (Density / Columns) ──────────────────────────
    # Items are rebuilt each time the menu opens, so checkmarks track live
    # state even though prefs load *after* the UI is built.

    def _density_items(self) -> list:
        c = self.theme_colors
        cur = self._row_density()
        return [
            ft.PopupMenuItem(
                content=ft.Text(
                    f"{name.title()}  ·  {h}px rows", size=11, color=c["text"]
                ),
                checked=name == cur,
                height=32,
                on_click=lambda e, n=name: self._set_density(n),
            )
            for name, h in ROW_H.items()
        ]

    def _columns_items(self) -> list:
        c = self.theme_colors
        hidden = self._hidden_cols()
        return [
            ft.PopupMenuItem(
                content=ft.Text(
                    name,
                    size=11,
                    color=c["text"] if name not in hidden else c["text_faint"],
                ),
                checked=name not in hidden,
                height=32,
                on_click=lambda e, n=name: self._toggle_user_col(n),
            )
            for name in OPTIONAL_COLS
        ]

    def _sync_menu_checks(self) -> None:
        """Reflect live density/hidden-column state in the menu checkmarks.

        Items are mutated in place: replacing the ``items`` list reassigns
        control ids, and an open menu then dispatches taps against the old
        ids — the handler silently never fires.
        """
        if getattr(self, "density_menu", None) is None:
            return
        c = self.theme_colors
        cur = self._row_density()
        for i, name in enumerate(ROW_H):
            if i < len(self.density_menu.items):
                self.density_menu.items[i].checked = name == cur
        hidden = self._hidden_cols()
        for i, name in enumerate(OPTIONAL_COLS):
            item = (
                self.columns_menu.items[i] if i < len(self.columns_menu.items) else None
            )
            if item is None:
                continue
            shown = name not in hidden
            item.checked = shown
            if isinstance(item.content, ft.Text):
                item.content.color = c["text"] if shown else c["text_faint"]

    def _on_search_focus(self, _e=None):
        self._input_focused = True
        self._apply_search_focus(True)

    def _on_search_blur(self, _e=None):
        self._input_focused = False
        self._apply_search_focus(False)

    def _apply_search_focus(self, focused: bool):
        """Emerald ring on the search pill while the ticker filter is focused."""
        box = getattr(self, "search_box", None)
        if box is None:
            return
        box.shadow = (
            glow(self.theme_colors["glow_emerald"], blur=14, spread=-2)
            if focused
            else None
        )
        try:
            box.update()
        except Exception:
            # Headless unit-test apps have no live page to push to.
            logger.debug("Search focus update skipped", exc_info=True)

    def _build_main_area(self) -> ft.Container:
        c = self.theme_colors
        self.topbar_title = ft.Text(
            "Scanner", size=FS_LG, weight=ft.FontWeight.BOLD, color=c["text"]
        )
        self.search_entry = ft.TextField(
            hint_text="Filter by ticker…",
            width=260,
            height=36,
            text_size=12,
            bgcolor=c["card"],
            color=c["text"],
            border_color=c["border"],
            border_width=1,
            border_radius=18,
            focused_border_color=c["green"],
            focused_border_width=1,
            prefix_icon=ft.Icons.SEARCH,
            suffix=ft.IconButton(
                icon=ft.Icons.CLOSE,
                icon_size=14,
                icon_color=c["text_dim"],
                tooltip="Clear filter",
                width=28,
                height=28,
                on_click=lambda e: self._clear_search_filter(),
            ),
            cursor_color=c["green"],
            selection_color=ft.Colors.with_opacity(0.3, c["green"]),
            content_padding=_padding_only(left=10, top=4, bottom=4),
            on_change=self._on_search_change,
            on_focus=self._on_search_focus,
            on_blur=self._on_search_blur,
        )
        self.search_box = ft.Container(
            content=self.search_entry,
            border_radius=18,
            animate=None if self._motion_reduced() else ANIM_FAST,
        )

        self.html_btn = ft.IconButton(
            icon=ft.Icons.SAVE_ALT,
            icon_color=c["cyan"],
            icon_size=18,
            tooltip="Export HTML report",
            on_click=lambda e: self._export_html(),
            disabled=True,
        )
        self.csv_btn = ft.IconButton(
            icon=ft.Icons.TABLE_CHART,
            icon_color=c["blue"],
            icon_size=18,
            tooltip="Export CSV",
            on_click=lambda e: self._export_csv(),
            disabled=True,
        )
        self.clear_btn = ft.IconButton(
            icon=ft.Icons.CLOSE,
            icon_color=c["red"],
            icon_size=18,
            tooltip="Clear results",
            on_click=lambda e: self._clear_results(),
            disabled=True,
        )

        self.picks_toggle_btn = ft.IconButton(
            icon=ft.Icons.LEADERBOARD_ROUNDED,
            icon_color=c["text_dim"],
            icon_size=18,
            tooltip="Toggle Top Picks drawer",
            on_click=lambda e: self._toggle_right_panel(),
        )
        self.topbar = ft.Container(
            content=ft.Row(
                controls=[
                    self.topbar_title,
                    ft.Container(width=12),
                    self.search_box,
                    ft.Container(expand=True),
                    self.picks_toggle_btn,
                    self.html_btn,
                    self.csv_btn,
                    self.clear_btn,
                ],
                alignment=ft.MainAxisAlignment.START,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            height=48,
            bgcolor=c["panel_bg"],
            border=ft.Border(bottom=ft.BorderSide(1, c["border"])),
            padding=_padding_only(left=14, right=10),
        )

        self.hero_text = ft.Text(
            "HMAxEMA Scanner",
            size=FS_LG,
            weight=ft.FontWeight.W_600,
            color=c["hero_title"],
        )
        self.hero_sub = ft.Text(
            "Pick a universe and run scan",
            size=11,
            color=c["hero_sub"],
        )
        # Live market readout (NIFTY / S&P level) — hidden until data arrives.
        self.market_label = ft.Text(
            profile().hero_label,
            size=9,
            weight=ft.FontWeight.BOLD,
            color=c["text_faint"],
        )
        self.market_value = ft.Text(
            "—",
            size=16,
            weight=ft.FontWeight.BOLD,
            color=c["hero_title"],
            selectable=True,
        )
        self.market_change = ft.Text("", size=10, color=c["hero_sub"], selectable=True)
        self.market_box = ft.Container(
            content=ft.Column(
                controls=[self.market_label, self.market_value, self.market_change],
                spacing=0,
                horizontal_alignment=ft.CrossAxisAlignment.END,
            ),
            width=MARKET_BOX_W,
            border_radius=RADIUS_SM,
            border=_border_all(1, c["border"]),
            bgcolor=c["card"],
            padding=_padding_only(left=12, right=12, top=6, bottom=6),
            visible=False,
        )
        self.market_loading = ft.Container(
            content=ft.ProgressRing(
                width=14, height=14, stroke_width=2, color=c["text_faint"]
            ),
            width=MARKET_BOX_W,
            height=40,
            alignment=Alignment.CENTER,
            tooltip="Fetching live market data…",
        )
        self.market_slot = ft.Stack(
            controls=[self.market_box, self.market_loading],
            width=MARKET_BOX_W,
        )
        self.market_strip = ft.Row(spacing=6, scroll=ft.ScrollMode.AUTO, visible=False)
        self.hero_text_col = ft.Column(
            controls=[self.hero_text, self.hero_sub],
            spacing=2,
        )
        # Compact flat obsidian market strip (keeps market_slot outside pill).
        self.hero = ft.Container(
            content=ft.Row(
                controls=[
                    ft.Container(
                        content=ft.Row(
                            controls=[
                                self.hero_text_col,
                                ft.Container(expand=True),
                                self.market_strip,
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            spacing=12,
                        ),
                        bgcolor=c["card"],
                        border=_border_all(1, c["border"]),
                        border_radius=RADIUS_MD,
                        padding=_padding_only(left=14, right=12, top=8, bottom=8),
                        expand=True,
                    ),
                    ft.Container(width=10),
                    self.market_slot,
                ],
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            margin=_margin_only(bottom=8),
        )

        self.summary_cards = {}
        self.insight_stats = self._build_insight_stats()

        self.chart_sub = ft.Text("tap a bar = min score", size=9, color=c["text_faint"])
        self.chart_bars = ft.Row(
            spacing=2,
            vertical_alignment=ft.CrossAxisAlignment.END,
            alignment=ft.MainAxisAlignment.CENTER,
        )
        self.chart_holder = ft.Container(
            content=self.chart_bars, height=76, visible=False
        )
        # Slim insight strip: unique scan stats (left) + clickable score
        # histogram (right) — replaces the old 8-card row + full chart card
        # (~300px) with ~90px, giving the grid five more visible rows.
        self.insight_strip = ft.Container(
            content=ft.Row(
                [
                    self.insight_stats,
                    ft.Container(expand=True),
                    self.chart_sub,
                    ft.Container(width=8),
                    self.chart_holder,
                ],
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=8,
            ),
            bgcolor=c["card"],
            border=_border_all(1, c["border"]),
            border_radius=RADIUS_MD,
            padding=_padding_only(left=14, right=14, top=6, bottom=6),
        )

        self.result_count_label = ft.Text("no scan yet", size=11, color=c["text_dim"])
        self.scan_inline_label = ft.Text(
            "", size=11, weight=ft.FontWeight.BOLD, color=c["green"], visible=False
        )
        cur = profile().currency
        self.inst_filter_cb = ft.Checkbox(
            label="Show stocks with FII/DII data",
            value=False,
            visible=not is_us(),
            label_style=ft.TextStyle(size=11, color=c["text_dim"]),
            active_color=c["green"],
            check_color=c["on_accent"],
            tooltip="Only rows carrying per-stock FII/DII data (NSE activity or screener shareholding)",
            on_change=self._on_filter_toggled,
        )
        self.price_filter_cb = ft.Checkbox(
            label=f"Hide stocks below {cur}100",
            value=False,
            label_style=ft.TextStyle(size=11, color=c["text_dim"]),
            active_color=c["green"],
            check_color=c["on_accent"],
            tooltip=f"Hide rows whose last close price is under {cur}100",
            on_change=self._on_filter_toggled,
        )
        self.fund_filter_cb = ft.Checkbox(
            label="Hide zero fundamental score",
            value=True,
            label_style=ft.TextStyle(size=11, color=c["text_dim"]),
            active_color=c["green"],
            check_color=c["on_accent"],
            tooltip="Hide rows whose fundamental score is 0 (no fundamentals data)",
            on_change=self._on_filter_toggled,
        )
        self.filter_chips_row = ft.Row(
            [], spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER
        )
        # Density + Columns: the grid's two view toggles. Shared pill style
        # so they read as buttons beside the filter checkboxes.
        menu_style = ft.ButtonStyle(
            bgcolor=c["option_bg"],
            side=ft.BorderSide(1, c["border"]),
            shape=ft.RoundedRectangleBorder(radius=RADIUS_SM),
            padding=6,
        )
        self.density_menu = ft.PopupMenuButton(
            content=ft.Text("Density", size=11, color=c["text_dim"]),
            items=self._density_items(),
            bgcolor=c["option_drop"],
            elevation=8,
            menu_position=ft.PopupMenuPosition.UNDER,
            style=menu_style,
            tooltip="Row height: Comfort or Compact",
        )
        self.columns_menu = ft.PopupMenuButton(
            content=ft.Text("Columns", size=11, color=c["text_dim"]),
            items=self._columns_items(),
            bgcolor=c["option_drop"],
            elevation=8,
            menu_position=ft.PopupMenuPosition.UNDER,
            style=menu_style,
            tooltip="Show or hide optional columns",
        )
        self.open_watchlist_btn = ft.TextButton(
            content=ft.Row(
                [
                    ft.Icon(
                        ft.Icons.PLAYLIST_ADD_CHECK_ROUNDED,
                        size=15,
                        color=c["cyan"],
                    ),
                    ft.Text("Open WatchList", size=11, color=c["cyan"]),
                ],
                spacing=4,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            tooltip="Open selected stocks in OpenBar WatchList",
            on_click=self._open_watchlist_in_openbar,
            style=ft.ButtonStyle(
                padding=_padding_only(left=6, right=6, top=2, bottom=2)
            ),
        )
        self.section_header = ft.Container(
            content=ft.Column(
                controls=[
                    ft.Row(
                        controls=[
                            ft.Text(
                                "Scan Results",
                                size=FS_XL,
                                weight=ft.FontWeight.BOLD,
                                color=c["text"],
                            ),
                            ft.Container(width=8),
                            self.scan_inline_label,
                            ft.Container(expand=True),
                            self.result_count_label,
                            ft.Container(width=8),
                            self.density_menu,
                            ft.Container(width=6),
                            self.columns_menu,
                            ft.Container(width=6),
                            self.open_watchlist_btn,
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Row(
                        controls=[
                            self.inst_filter_cb,
                            self.price_filter_cb,
                            self.fund_filter_cb,
                            self.filter_chips_row,
                        ],
                        spacing=10,
                        wrap=True,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                ],
                spacing=4,
            ),
            padding=_padding_only(left=8, right=8, top=8, bottom=4),
        )

        self.table_column = ft.Column(spacing=0, expand=True, scroll=ft.ScrollMode.AUTO)
        # Column header lives OUTSIDE the row scroll pane (Flet has no sticky
        # headers) so labels stay pinned above the grid while rows scroll.
        self.header_holder = ft.Column(spacing=0)

        self.page_prev_btn = ft.TextButton(
            content=ft.Text("◀ Prev", size=12), on_click=lambda e: self._change_page(-1)
        )
        self.page_label = ft.Text("Page 1 / 1", size=11, color=c["text_dim"])
        self.page_next_btn = ft.TextButton(
            content=ft.Text("Next ▶", size=12), on_click=lambda e: self._change_page(1)
        )
        self.page_size_options = ["50", "100", "200", "500"]
        # Shared themed dropdown — same surface as every other select.
        self.page_size_dd = themed_dropdown(
            self.page_size_options,
            "100",
            c,
            width=96,
            on_select=self._on_page_size_change,
        )
        self.load_all_btn = ft.TextButton(
            content=ft.Text("Load All", size=12),
            on_click=lambda e: self._load_all_pages(),
            style=ft.ButtonStyle(color=c["text_dim"]),
        )
        self.pagination_row = ft.Row(
            controls=[
                self.page_prev_btn,
                self.page_label,
                self.page_next_btn,
                ft.Container(width=8),
                ft.Text("Rows:", size=11, color=c["text_dim"]),
                self.page_size_dd,
                ft.Container(expand=True),
                self.load_all_btn,
            ],
            spacing=10,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            visible=False,
        )
        self.pagination_bar = ft.Container(
            content=self.pagination_row,
            gradient=grad_v(c["grad_surface"]),
            border=_glass_border(),
            border_radius=RADIUS_LG,
            shadow=depth(),
            padding=_padding_only(left=12, right=12, top=7, bottom=7),
            margin=_margin_only(left=6, right=6, top=10, bottom=14),
            visible=False,
        )

        self.empty_label = ft.Container(
            content=ft.Column(
                controls=[
                    ft.Icon(ft.Icons.SEARCH_OFF, size=44, color=c["text_faint"]),
                    ft.Text(
                        "No results yet",
                        size=15,
                        weight=ft.FontWeight.BOLD,
                        color=c["text"],
                    ),
                    ft.Text(
                        "Pick a starter action or press Ctrl+R",
                        size=11,
                        color=c["text_dim"],
                    ),
                    ft.Row(
                        [
                            ft.Button(
                                content=ft.Text(
                                    "RUN SCAN", size=12, weight=ft.FontWeight.BOLD
                                ),
                                on_click=lambda e: self._on_action_click(e),
                                style=ft.ButtonStyle(
                                    bgcolor=c["green"], color=c["on_accent"]
                                ),
                            ),
                            ft.TextButton(
                                content=ft.Text(
                                    "Import Watchlist", size=11, color=c["cyan"]
                                ),
                                on_click=lambda _: self._open_watchlist_picker(),
                            ),
                            ft.TextButton(
                                content=ft.Text(
                                    "Open History", size=11, color=c["text_dim"]
                                ),
                                on_click=lambda _: self._open_scan_history(),
                            ),
                        ],
                        spacing=8,
                        alignment=ft.MainAxisAlignment.CENTER,
                    ),
                ],
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=8,
            ),
            alignment=Alignment.CENTER,
            padding=40,
        )
        self.table_column.controls.append(self.empty_label)

        # Split scroll regions: overview (hero/cards/chart) takes its natural
        # height; the pinned section+column headers sit above the grid, which
        # scrolls independently in the remaining space.
        # ponytail: split panes instead of sticky — one scrollport per region
        self.main_scroll = ft.Column(
            controls=[
                self.hero,
                self.insight_strip,
            ],
            spacing=0,
        )
        self.results_head = ft.Column(
            controls=[self.section_header, self.header_holder],
            spacing=0,
        )

        def _toggle_log_drawer(_e=None):
            drawer = getattr(self, "_log_drawer", None)
            if drawer is not None:
                drawer.visible = not drawer.visible
                try:
                    self.page.update()
                except Exception:
                    pass

        self._log_drawer = ft.Container(
            content=self.log_view,
            height=132,
            padding=_padding_only(left=10, right=10, top=6, bottom=6),
            bgcolor=c["rail_bg"],
            border=ft.Border(top=ft.BorderSide(1, c["border"])),
            visible=False,
        )
        self.status_bar = ft.Container(
            content=ft.Row(
                [
                    ft.Container(
                        width=6, height=6, border_radius=3, bgcolor=c["green"]
                    ),
                    self.status_label,
                    ft.Container(expand=True),
                    ft.TextButton(
                        content=ft.Row(
                            [
                                ft.Icon(
                                    ft.Icons.TERMINAL_ROUNDED,
                                    size=13,
                                    color=c["text_dim"],
                                ),
                                ft.Text("Activity Log", size=10, color=c["text_dim"]),
                            ],
                            spacing=4,
                        ),
                        on_click=_toggle_log_drawer,
                        style=ft.ButtonStyle(
                            padding=_padding_only(left=6, right=6, top=0, bottom=0)
                        ),
                    ),
                ],
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            height=28,
            bgcolor=c["rail_bg"],
            border=ft.Border(top=ft.BorderSide(1, c["border"])),
            padding=_padding_only(left=12, right=8),
        )

        self.dashboard_content = ft.Column(
            controls=[
                self.topbar,
                ft.Container(
                    content=self.main_scroll,
                    padding=_padding_only(left=10, right=10, top=8),
                ),
                ft.Container(
                    content=self.results_head,
                    padding=_padding_only(left=10, right=10),
                ),
                ft.Container(
                    content=self.table_column,
                    expand=True,
                    padding=_padding_only(left=10, right=10),
                ),
                self.pagination_bar,
                self._log_drawer,
                self.status_bar,
            ],
            spacing=0,
            expand=True,
        )

        # Dashboard stays permanently mounted and visible. Settings is an
        # opaque overlay on top — switching never touches dashboard layout.
        # Both panes are positioned fill (left/top/right/bottom=0): Flet's
        # expand only works under Column/Row/View/Page, and StackFit.EXPAND
        # alone left the dashboard Column collapsed to topbar height.
        # ponytail: overlay not routes — split panes only if both must show.
        self.bulk_bar_label = ft.Text(
            "0 selected", size=11, weight=ft.FontWeight.BOLD, color=c["text"]
        )
        self.bulk_bar = ft.Container(
            content=ft.Row(
                [
                    self.bulk_bar_label,
                    ft.Container(width=1, height=16, bgcolor=c["border"]),
                    ft.TextButton(
                        content=ft.Row(
                            [
                                ft.Icon(
                                    ft.Icons.CANDLESTICK_CHART_ROUNDED,
                                    size=14,
                                    color=c["cyan"],
                                ),
                                ft.Text("Open in OpenBar", size=11, color=c["cyan"]),
                            ],
                            spacing=4,
                        ),
                        on_click=self._open_watchlist_in_openbar,
                    ),
                    ft.TextButton(
                        content=ft.Text("Clear", size=11, color=c["text_dim"]),
                        on_click=lambda _: self._clear_watchlist_selection(),
                    ),
                ],
                spacing=6,
                tight=True,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            bgcolor=c["card2"],
            border=_border_all(1, c["border_light"]),
            border_radius=RADIUS_XL,
            shadow=_deep_shadow(),
            padding=_padding_only(left=14, right=10, top=4, bottom=4),
            visible=False,
        )
        self.bulk_bar_row = ft.Row(
            [self.bulk_bar],
            alignment=ft.MainAxisAlignment.CENTER,
            bottom=36,
            left=0,
            right=0,
            visible=False,
        )
        self.dashboard_view = ft.Container(
            content=self.dashboard_content,
            left=0,
            top=0,
            right=0,
            bottom=0,
            visible=True,
            opacity=1.0,
        )

        settings_body = self._build_settings_view()
        self.settings_view = ft.Container(
            content=settings_body,
            left=0,
            top=0,
            right=0,
            bottom=0,
            bgcolor=c["main_bg"],
            visible=getattr(self, "active_view", "dashboard") == "settings",
            opacity=1.0,
            animate_opacity=ANIM_NORMAL,
        )

        self.main_area_box = ft.Stack(
            controls=[
                ft.Container(
                    left=0,
                    top=0,
                    right=0,
                    bottom=0,
                    bgcolor=c["main_bg"],
                    gradient=ft.RadialGradient(
                        center=Alignment(x=-1.0, y=-1.0),
                        colors=[c["bg_radial"], c["main_bg"]],
                    ),
                ),
                self.dashboard_view,
                self.bulk_bar_row,
                self.settings_view,
            ],
            expand=True,
        )
        if getattr(self, "_last_market", None) is not None:
            self._render_market(self._last_market)
        return self.main_area_box

    def _build_insight_stats(self) -> ft.Row:
        """Inline stat pills for the insight strip (unique metrics only).

        TOTAL/PASSED/ENTRY live in the hero line + section header; DEAD-SKIP
        is a scan diagnostic that the log already prints — neither earns
        permanent strip space.
        """
        c = self.theme_colors
        stats = [
            ("AVG", "avg", c["lime"]),
            ("HIGH", "high", c["green"]),
            ("BULL", "bull", c["green"]),
            ("BEAR", "bear", c["red"]),
        ]
        pills = []
        for label, key, color in stats:
            val_label = ft.Text(
                "—",
                size=14,
                weight=ft.FontWeight.BOLD,
                color=color,
                animate_opacity=ANIM_FAST,
            )
            self.summary_cards[key] = val_label
            pill = ft.Container(
                content=ft.Row(
                    [
                        ft.Container(
                            width=6,
                            height=6,
                            border_radius=3,
                            gradient=grad_v(
                                [color, ft.Colors.with_opacity(0.35, color)]
                            ),
                        ),
                        micro_label(label, c["text_faint"]),
                        val_label,
                    ],
                    spacing=6,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                bgcolor=c["card"],
                border=_border_all(1, c["border"]),
                border_radius=RADIUS_SM,
                padding=_padding_only(left=9, right=9, top=4, bottom=4),
            )
            pill.on_hover = lambda e, p=pill: self._on_card_hover(e, p)
            pills.append(pill)
        return ft.Row(pills, spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER)

    def _on_card_hover(self, e, card):
        """Scale up + intensify shadow on hover for summary/top-pick cards."""
        try:
            if self._motion_reduced():
                return
            if e.data == "true":
                card.scale = ft.Scale(1.04)
                card.opacity = 0.92
                card.shadow = glow(self.theme_colors["glow_emerald"], blur=32, spread=0)
            else:
                card.scale = ft.Scale(1.0)
                card.opacity = 1.0
                card.shadow = _card_shadow()
            card.update()
        except Exception:
            logger.info("Card hover animation update failed", exc_info=True)

    def _build_right_panel(self) -> ft.Container:
        c = self.theme_colors

        self.status_label = ft.Text("Status: Ready", size=10, color=c["text_dim"])
        self.handle_label = ft.Text(
            f"@{'us' if is_us() else 'indian'}_markets",
            size=10,
            color=c["text_faint"],
        )

        self.topicks_column = ft.Column(spacing=0)
        self._render_topicks([])

        self.log_column = ft.Column(
            spacing=2,
            scroll=ft.ScrollMode.AUTO,
            auto_scroll=True,
            expand=True,
        )
        self.log_clear_btn = ft.TextButton(
            content=ft.Text("Clear", size=10),
            on_click=lambda e: self._clear_log(),
            style=ft.ButtonStyle(color=c["text_dim"]),
        )
        self.log_view = ft.Container(
            content=ft.Column(
                [
                    ft.Row(
                        [
                            micro_label("Recent Activity", c["text_faint"]),
                            ft.Container(expand=True),
                            self.log_clear_btn,
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    self.log_column,
                ],
                spacing=2,
                expand=True,
            ),
            expand=True,
            bgcolor=c["rail_bg"],
            padding=_padding_only(left=6, right=6, top=2, bottom=2),
        )

        panel_content = ft.Column(
            controls=[
                ft.Container(
                    content=ft.Row(
                        [
                            micro_label("Top Picks", c["text_dim"], size=11),
                            ft.Container(expand=True),
                            ft.IconButton(
                                icon=ft.Icons.CLOSE_ROUNDED,
                                icon_size=15,
                                icon_color=c["text_faint"],
                                tooltip="Hide Top Picks",
                                on_click=lambda e: self._toggle_right_panel(),
                            ),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    padding=_padding_only(left=14, right=6, top=10, bottom=6),
                ),
                ft.Divider(height=1, color=c["border"]),
                ft.Container(
                    content=self.topicks_column,
                    padding=_padding_only(left=10, right=10, top=8),
                ),
            ],
            spacing=0,
            expand=True,
        )

        return ft.Container(
            content=panel_content,
            width=RIGHT_W,
            bgcolor=c["panel_bg"],
            border=ft.Border(left=ft.BorderSide(1, c["border"])),
            visible=False,
        )

    def _make_score_gauge(
        self, score: float, color: str, size: int = 30
    ) -> ft.Container:
        """Compact circular score display using a progress ring + centered text."""
        return ft.Container(
            content=ft.Stack(
                controls=[
                    ft.ProgressRing(
                        width=size,
                        height=size,
                        stroke_width=3,
                        value=score / 100.0,
                        color=color,
                        bgcolor=ft.Colors.with_opacity(0.12, ft.Colors.WHITE),
                    ),
                    ft.Container(
                        content=ft.Text(
                            str(int(score)),
                            size=9,
                            weight=ft.FontWeight.BOLD,
                            color=color,
                        ),
                        alignment=Alignment.CENTER,
                    ),
                ],
                width=size,
                height=size,
            ),
            width=size,
            height=size,
        )

    def _render_topicks(self, top):
        c = self.theme_colors
        self.topicks_column.controls.clear()
        if not top:
            if self.scanning:
                msg, color = "Scoring batches — leaders appear here…", c["green"]
            else:
                msg, color = "Run a scan to see leaders", c["text_dim"]
            self.topicks_column.controls.append(
                ft.Container(
                    content=ft.Text(msg, size=10, color=color),
                    padding=6,
                )
            )
            return
        for i, r in enumerate(top[:5], 1):
            score = _score_of(r)
            color = score_color(score, c)
            card = ft.Container(
                content=ft.Row(
                    controls=[
                        ft.Container(
                            content=ft.Text(
                                str(i), size=11, weight=ft.FontWeight.BOLD, color=color
                            ),
                            width=28,
                            height=28,
                            border_radius=RADIUS_LG,
                            gradient=grad_v(
                                [
                                    ft.Colors.with_opacity(0.4, color),
                                    ft.Colors.with_opacity(0.15, color),
                                ]
                            ),
                            alignment=Alignment.CENTER,
                        ),
                        ft.Column(
                            controls=[
                                ft.Text(
                                    r.get("ticker", "?"),
                                    size=12,
                                    weight=ft.FontWeight.BOLD,
                                    color=c["text"],
                                ),
                                ft.Text(
                                    f"{format_price(r.get('close', 0))}  ·  {r.get('trend_dir', '')}",
                                    size=9,
                                    color=c["text_dim"],
                                ),
                            ],
                            spacing=1,
                            expand=True,
                        ),
                        self._make_score_gauge(score, color),
                    ],
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                bgcolor=_glass_bg(),
                border_radius=RADIUS_LG,
                border=_glass_border(),
                shadow=_card_shadow(),
                padding=_padding_only(left=10, right=12, top=7, bottom=7),
                margin=_margin_only(bottom=4),
                animate_scale=ft.Animation(200, ft.AnimationCurve.EASE_OUT),
                animate_opacity=ft.Animation(200, ft.AnimationCurve.EASE_OUT),
            )
            card.on_hover = lambda e, _card=card: self._on_card_hover(e, _card)
            self.topicks_column.controls.append(card)

    # ── Market readout (hero card) ────────────────────────────────────────

    @staticmethod
    def _quote_from_df(df) -> dict | None:
        """{level, change, pct} from an OHLCV frame's close column."""
        try:
            if df is None or "close" not in df.columns:
                return None
            closes = df["close"].dropna()
            if len(closes) < 2:
                return None
            last = float(closes.iloc[-1])
            prev = float(closes.iloc[-2])
            if not last or not prev:
                return None
            return {
                "level": last,
                "change": last - prev,
                "pct": (last - prev) / prev * 100.0,
            }
        except Exception:
            logger.info("Quote extraction from dataframe failed", exc_info=True)
            return None

    @staticmethod
    def _fetch_index_bounded(symbol: str, period: str = "1y", timeout: float = 8.0):
        """fetch_index_data capped at ``timeout`` s (daemon thread join)."""
        box: dict = {}

        def _run():
            try:
                from ..api.data_fetcher import fetch_index_data

                box["v"] = fetch_index_data(symbol, period=period)
            except Exception:
                logger.info("Bounded index fetch failed", exc_info=True)
                box["v"] = None

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            return None
        return box.get("v")

    def _market_snapshot(self) -> dict | None:
        """Active-market hero index quote + secondary-index quotes."""
        p = profile()
        info = self._quote_from_df(self._fetch_index_bounded(p.hero_symbol))
        quotes = []
        for symbol, label in p.extra_indices:
            q = self._quote_from_df(self._fetch_index_bounded(symbol))
            if q is not None:
                quotes.append({"label": label, **q})
        out = dict(info or {})
        out["quotes"] = quotes
        return out if "level" in out else None

    def _market_chip(self, q: dict) -> ft.Container:
        """One compact index readout chip for the hero ticker strip."""
        c = self.theme_colors
        up = q["change"] >= 0
        move_color = "#6ee7b7" if up else "#fca5a5"
        return ft.Container(
            content=ft.Row(
                [
                    ft.Text(
                        q["label"],
                        size=9,
                        weight=ft.FontWeight.BOLD,
                        color=ft.Colors.with_opacity(0.85, c["hero_sub"]),
                    ),
                    ft.Text(
                        f"{q['level']:,.1f}",
                        size=13,
                        weight=ft.FontWeight.BOLD,
                        color=c.get("hero_value", c["hero_title"]),
                    ),
                    ft.Text(
                        f"{'▲' if up else '▼'} {q['pct']:+.2f}%",
                        size=10,
                        weight=ft.FontWeight.BOLD,
                        color=move_color,
                    ),
                ],
                spacing=7,
                vertical_alignment=ft.CrossAxisAlignment.BASELINE,
            ),
            bgcolor=c["card2"],
            border_radius=RADIUS_SM,
            border=_border_all(1, c["border"]),
            padding=_padding_only(left=14, right=14, top=7, bottom=7),
            tooltip=f"{q['label']} · day change",
        )

    def _render_market(self, info: dict | None):
        """Apply a market snapshot to the hero readout + strip (UI thread)."""
        box = getattr(self, "market_box", None)
        self._last_market = info or None
        if box is None:
            return
        if not info:
            box.visible = False
            if getattr(self, "market_strip", None) is not None:
                self.market_strip.visible = False
            self._dismiss_market_loading()
            return
        c = self.theme_colors
        self.market_label.value = profile().hero_label
        up = info["change"] >= 0
        self.market_value.value = f"{info['level']:,.1f}"
        self.market_change.value = (
            f"{'▲' if up else '▼'} {abs(info['change']):,.1f} ({info['pct']:+.2f}%)"
        )
        self.market_change.color = c["green"] if up else c["red"]
        self.market_value.color = c["green"] if up else c["red"]
        self._dismiss_market_loading()
        box.visible = True
        strip = getattr(self, "market_strip", None)
        if strip is not None:
            chips = [self._market_chip(q) for q in info.get("quotes", [])]
            strip.controls = chips
            strip.visible = bool(chips)

    def _dismiss_market_loading(self):
        """Hide the hero loading placeholder once (UI thread)."""
        loading = getattr(self, "market_loading", None)
        if loading is not None:
            loading.visible = False

    def _warm_market(self):
        """Refresh the hero readout from disk cache / providers (daemon)."""
        info = self._market_snapshot()
        if info is not None:
            self._safe_update(lambda: self._render_market(info))
        else:
            # No data (offline / all providers failed) — stop the spinner
            # rather than letting it spin for the whole session.
            self._safe_update(self._dismiss_market_loading)
