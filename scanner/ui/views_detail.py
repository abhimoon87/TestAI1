"""Per-stock detail view — ``DetailViewMixin`` for ``scanner.app.ScannerApp``.

Replaces the results table with a full-width detail panel for one stock:
header with score/rating/entry chips, price chart, score breakdown, key
signals, trade reasons and the institutional-positioning tiles, plus the
background loads that feed them.

The methods are mixins: they run against the ``ScannerApp`` instance (via
the MRO) and rely on state such as ``self.table_column`` /
``self.theme_colors``, on ``PanelsViewMixin`` (research/extra panels) and
on the row helpers in ``ResultsViewMixin`` (``_find_result_row``, …).
"""

import logging
import threading
from typing import ClassVar

import flet as ft

from ..shared.constants import score_of as _score_of
from ..shared.detail_specs import fmt_cr, fmt_pct, signal_specs
from ..shared.market import is_us, profile
from .ui_kit import (
    FS_2XL,
    FS_BASE,
    FS_LG,
    FS_MD,
    FS_XS,
    RADIUS_LG,
    RADIUS_MD,
    RADIUS_SM,
    _border_all,
    _card_shadow,
    _margin_only,
    _padding_only,
    rating_color,
    score_color,
)

logger = logging.getLogger(__name__)


class DetailViewMixin:
    # ── Per-stock detail view ────────────────────────────────────────

    def _show_stock_detail(self, ticker: str):
        """Replace the table with a full-width detail panel for ``ticker``."""
        if self.active_view != "dashboard":
            return
        prev = getattr(self, "_detail_ticker", None)
        self._detail_ticker = ticker
        self._kb_ticker = ticker
        if prev != ticker:
            # Fresh detail open → allow one background reload attempt.
            # Per-ticker slots: a slow earlier thread finishing for another
            # ticker must not clobber this ticker's attempt/done state.
            self._inst_attempted.discard(ticker)
            self._inst_done.discard(ticker)
            self._chart_attempted.discard(ticker)
        c = self.theme_colors

        row = self._find_result_row(ticker)
        if row is None:
            return

        # Build the detail panel
        panel = self._build_detail_panel(row, c)

        # Replace table content with the detail panel
        self.table_column.controls.clear()
        self.table_column.controls.append(panel)
        # Clear the row pool so _back_to_results takes the full-rebuild path
        # (streaming would only patch pooled rows never re-added to the pane).
        if hasattr(self, "_row_pool"):
            self._row_pool.clear()
        if hasattr(self, "_row_cells"):
            self._row_cells.clear()
        holder = getattr(self, "header_holder", None)
        if holder is not None:
            holder.controls = []
        for attr in ("insight_strip", "section_header"):
            ctrl = getattr(self, attr, None)
            if ctrl is not None:
                ctrl.visible = False
        self.pagination_bar.visible = False
        self.page.update()

    # ── Institutional positioning (detail panel) ──────────────────────────

    def _inst_tile(self, label, value, total, recent, c, state=None):
        """One compact tile: label → [arrow] value → total/recent sub-line."""
        arrow, arrow_c = "", c["text_dim"]
        if state == "loading":
            sub, sub_c = "loading…", c["text_dim"]
        elif state == "missing":
            sub, sub_c = "n/a", c["text_dim"]
        elif total is None:
            sub, sub_c = "no history", c["text_dim"]
        elif total == 0:
            sub, sub_c = "No change", c["text_dim"]
        else:
            up = total > 0
            arrow, arrow_c = ("▲" if up else "▼"), (c["green"] if up else c["red"])
            sub = f"total {fmt_pct(total)}"
            if recent is not None:
                sub += f" · recent {fmt_pct(recent)}"
            sub_c = arrow_c
        val_row = ft.Row(
            ([ft.Text(arrow, size=10, color=arrow_c)] if arrow else [])
            + [ft.Text(value, size=13, weight=ft.FontWeight.BOLD, color=c["text"])],
            spacing=3,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        return ft.Container(
            content=ft.Column(
                [
                    ft.Text(label, size=9, color=c["text_faint"]),
                    val_row,
                    ft.Text(sub, size=9, color=sub_c),
                ],
                spacing=2,
            ),
            bgcolor=c["card2"],
            border_radius=RADIUS_SM,
            border=_border_all(1, c["border"]),
            width=118,
            padding=_padding_only(left=10, right=10, top=6, bottom=6),
        )

    def _promoter_tile_data(self, ticker: str, pct):
        """{pct, total, recent} via today's snapshot + our history; None if no pct."""
        try:
            pct = float(pct)
        except (TypeError, ValueError):
            return None
        if not pct:
            return None
        try:
            from ..api.indian_fundamentals import (
                promoter_position_change,
                record_promoter_snapshot,
            )

            series = record_promoter_snapshot(ticker, pct)
            total, recent = promoter_position_change(series)
            return {"pct": pct, "total": total, "recent": recent}
        except Exception:
            logger.debug("Promoter snapshot failed for %s", ticker, exc_info=True)
            return {"pct": pct, "total": None, "recent": None}

    def _start_institutional_load(self, ticker: str) -> None:
        """Fetch cash-flow history + shareholding once per open."""
        if ticker in self._inst_attempted:
            return
        self._inst_attempted.add(ticker)

        def _run():
            try:
                from ..api.indian_market import fetch_fii_dii_history

                fetch_fii_dii_history()
            except Exception:
                logger.info("Market institutional fetch failed", exc_info=True)
            try:
                row = self._find_result_row(ticker)
                if row is not None:
                    shp = row.get("_shareholding")
                    if shp is None:
                        from ..api.indian_fundamentals import (
                            fetch_shareholding_pattern,
                        )

                        shp = fetch_shareholding_pattern(ticker)
                        if shp:
                            row["_shareholding"] = shp
                    has_promo = bool((shp or {}).get("series", {}).get("promoters"))
                    if not row.get("_promoter_holding") and not has_promo:
                        from ..api.indian_fundamentals import (
                            fetch_trendlyne_fundamentals,
                        )

                        fund = fetch_trendlyne_fundamentals(ticker)
                        if fund and fund.promoter_holding:
                            row["_promoter_holding"] = round(fund.promoter_holding, 2)
            except Exception:
                logger.info("Shareholding fetch failed for %s", ticker, exc_info=True)
            # Always settle the tiles (data → real values, failure → n/a) and
            # re-render once; the attempted guard stops any retry loop.
            self._inst_done.add(ticker)

            def _re():
                if getattr(self, "_detail_ticker", None) == ticker:
                    self._show_stock_detail(ticker)

            try:
                self._safe_update(_re)
            except Exception:
                logger.debug("Institutional re-render skipped", exc_info=True)

        t = threading.Thread(target=_run, daemon=True)
        self._inst_thread = t
        t.start()

    def _institutional_card(self, ticker: str, c: dict) -> ft.Container:
        """Shareholding % and promoter % as per-stock tiles."""
        flow = None
        try:
            from ..api.indian_market import fetch_fii_dii_history, flow_window_pcts

            flow = fetch_fii_dii_history(cache_only=True)
        except Exception:
            # a later raise keeps the reads that already succeeded above
            logger.debug("Institutional cache read failed", exc_info=True)
        row = self._find_result_row(ticker) or {}
        shp = row.get("_shareholding")
        pct = row.get("_promoter_holding")
        if not flow or shp is None:
            self._start_institutional_load(ticker)
        done = ticker in self._inst_done
        state = "missing" if done else "loading"
        pending = "—" if done else "…"

        series = (shp or {}).get("series", {})

        def _flow_tile(label, key):
            if flow:
                total, recent = flow_window_pcts(flow, key)
                return self._inst_tile(label, fmt_cr(flow[0][key]), total, recent, c)
            return self._inst_tile(label, pending, None, None, c, state=state)

        def _pct_tile(label, key, snap_pct=None, flow_key=None, marker_key=None):
            e = series.get(key)
            if e:
                return self._inst_tile(
                    label, f"{e['latest']:.1f}%", e["total"], e["recent"], c
                )
            snap = self._promoter_tile_data(ticker, snap_pct) if snap_pct else None
            if snap:
                return self._inst_tile(
                    label, f"{snap['pct']:.1f}%", snap["total"], snap["recent"], c
                )
            if flow_key and flow:
                return _flow_tile(label, flow_key)
            net = row.get(marker_key) if marker_key else None
            if net is not None:
                # scan-time NSE market net — the same markers the FII/DII
                # filter keys off, so a filtered row always renders a tile
                return self._inst_tile(label, fmt_cr(net), None, None, c)
            return self._inst_tile(label, pending, None, None, c, state=state)

        tiles = [
            _pct_tile(
                "FII", "foreign_institutions", flow_key="fii", marker_key="_fii_net"
            ),
            _pct_tile(
                "DII", "domestic_institutions", flow_key="dii", marker_key="_dii_net"
            ),
            _pct_tile("Promoters", "promoters", snap_pct=pct),
        ]

        # FPI flow and participant OI are published market-wide only — same
        # numbers every stock — so they stay out of this per-stock card.
        hint = "Shareholding"
        if shp and shp.get("quarter"):
            hint += f" · {shp['quarter']}"
        return ft.Container(
            content=ft.Column(
                [
                    ft.Text(
                        "Institutional Positioning",
                        size=FS_MD,
                        weight=ft.FontWeight.BOLD,
                        color=c["cyan"],
                    ),
                    ft.Row(tiles, spacing=6, wrap=True),
                    ft.Text(hint, size=FS_XS, color=c["text_faint"]),
                ],
                spacing=6,
            ),
            bgcolor=c["card"],
            border_radius=RADIUS_LG,
            border=_border_all(1, c["border"]),
            shadow=_card_shadow(),
            padding=12,
            margin=_margin_only(bottom=8),
        )

    # ── Full OHLCV chart & OpenBar launcher ──────────────────────────────

    _CHART_RANGES = ("3M", "6M", "1Y", "All")
    _RANGE_BARS: ClassVar[dict[str, dict[str, int | None]]] = {
        "D": {"3M": 63, "6M": 126, "1Y": 252, "All": None},
        "W": {"3M": 13, "6M": 26, "1Y": 52, "All": None},
        "M": {"3M": 3, "6M": 6, "1Y": 12, "All": None},
    }
    _MAX_CHART_CACHE = 20

    def _chart_cache_key(self, ticker: str) -> tuple[str, str, str]:
        s = getattr(self, "settings", {}) or {}
        period = str(s.get("data_period", "1y") or "1y")
        tf = str(s.get("timeframe", "D") or "D")
        return (ticker, period, tf)

    def _start_chart_load(self, ticker: str) -> None:
        """Fetch full OHLCV from cache/providers off the UI thread once per open."""
        if ticker in self._chart_attempted:
            return
        self._chart_attempted.add(ticker)
        key = self._chart_cache_key(ticker)
        _, period, tf = key

        def _run():
            df = None
            try:
                from ..api.data_fetcher import resample_ohlcv
                from ..api.data_providers import DataProvider

                raw = DataProvider(use_cache=True).fetch_stock(ticker, period)
                if raw is not None and not raw.empty:
                    df = resample_ohlcv(raw, tf)
            except Exception:
                logger.info("Detail OHLCV fetch failed for %s", ticker, exc_info=True)
            self._chart_dfs[key] = df
            while len(self._chart_dfs) > self._MAX_CHART_CACHE:
                oldest = next(iter(self._chart_dfs))
                self._chart_dfs.pop(oldest, None)

            def _re():
                if getattr(self, "_detail_ticker", None) == ticker:
                    self._show_stock_detail(ticker)

            try:
                self._safe_update(_re)
            except Exception:
                logger.debug("Chart re-render skipped", exc_info=True)

        t = threading.Thread(target=_run, daemon=True)
        self._chart_thread = t
        t.start()

    def _set_chart_range(self, ticker: str, rng: str) -> None:
        self._chart_range = rng
        if getattr(self, "_detail_ticker", None) == ticker:
            self._show_stock_detail(ticker)

    def _openbar_call_args(
        self,
    ) -> tuple[str, str, tuple[str, int], tuple[str, int], bool]:
        """Snapshot active settings needed by OpenBar launcher helpers."""
        s = getattr(self, "settings", {}) or {}
        url = str(s.get("openbar_url", "http://127.0.0.1:19836") or "")
        tf = str(s.get("timeframe", "D") or "D")
        fast_ma = (
            str(s.get("fast_ma_type", "HMA")),
            int(s.get("fast_ma_len", 40) or 40),
        )
        slow_ma = (
            str(s.get("slow_ma_type", "EMA")),
            int(s.get("slow_ma_len", 50) or 50),
        )
        return url, tf, fast_ma, slow_ma, is_us()

    def _run_openbar_toast(self, fn) -> None:
        """Run an OpenBar launcher call on a daemon thread and toast the result."""

        def _run():
            ok, msg = fn()
            kind = "success" if ok else "error"
            try:
                self._safe_update(lambda: self._toast(msg, kind))
            except Exception:
                logger.debug("OpenBar toast skipped", exc_info=True)

        threading.Thread(target=_run, daemon=True).start()

    def _open_in_openbar(self, ticker: str) -> None:
        """Launch OpenBar if needed, sync fast/slow MAs, and open ``ticker``."""
        url, tf, fast_ma, slow_ma, us = self._openbar_call_args()

        def _call():
            from ..api.openbar_client import (
                format_openbar_symbol,
                open_or_launch_chart,
            )

            sym = format_openbar_symbol(ticker, us=us)
            return open_or_launch_chart(url, sym, tf, fast_ma=fast_ma, slow_ma=slow_ma)

        self._run_openbar_toast(_call)

    def _detail_rail_rows(self) -> list:
        """Rows shown in the Master-Detail rail (matches j/k sort & filter)."""
        return (
            self._sorted_visible()
            if hasattr(self, "_sorted_visible")
            and hasattr(self, "all_results")
            and self.all_results
            else (getattr(self, "results", None) or [])
        )

    def _detail_chart_size(self, rail_rows: list | None = None) -> tuple[int, int]:
        """Compute responsive candlestick (width, height) for the detail pane."""
        from .views_layout import RAIL_W, RIGHT_W, SIDE_W

        page = getattr(self, "page", None)
        pw = int(getattr(page, "width", 0) or 1600)
        ph = int(getattr(page, "height", 0) or 900)
        sb = getattr(self, "sidebar", None)
        side_w = int(getattr(sb, "width", SIDE_W) or 0) if sb is not None else SIDE_W
        rp = getattr(self, "right_panel", None)
        right_w = RIGHT_W if (rp is not None and getattr(rp, "visible", False)) else 0
        rows = self._detail_rail_rows() if rail_rows is None else rail_rows
        rail_w = 168 if len(rows) > 1 else 0
        # 300px breakdown column + container paddings/gaps (~68px).
        chart_w = max(520, min(1400, pw - RAIL_W - side_w - right_w - rail_w - 368))
        # Leave room for topbar, detail header, toolbar, KEY SIGNALS, status bar.
        chart_h = max(320, min(620, ph - 310))
        return chart_w, chart_h

    def _price_chart_card(
        self,
        ticker: str,
        row: dict,
        c: dict,
        chart_size: tuple[int, int] | None = None,
    ) -> ft.Container:
        """Build the OHLCV chart card with MA/POC overlays and range chips."""
        from ..backend.scoring import get_ma
        from .views_charts import build_candlestick_chart, build_price_chart

        px_tail = row.get("px_tail") or []
        key = self._chart_cache_key(ticker)
        _, _period, tf = key
        tf_name = {"D": "Daily", "W": "Weekly", "M": "Monthly"}.get(tf, "Daily")
        chart_w, chart_h = (
            self._detail_chart_size() if chart_size is None else chart_size
        )

        if key not in self._chart_dfs:
            self._start_chart_load(ticker)
            base_chart = build_price_chart(
                closes=px_tail,
                c=c,
                width=chart_w,
                height=chart_h,
                title="",
            )
            return ft.Container(
                content=ft.Column(
                    [
                        ft.Row(
                            [
                                ft.Text(
                                    f"{ticker} · {tf_name}",
                                    size=12,
                                    weight=ft.FontWeight.BOLD,
                                    color=c["text"],
                                    expand=True,
                                ),
                                ft.Text(
                                    "Loading full chart…",
                                    size=FS_XS,
                                    color=c["text_dim"],
                                ),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        base_chart,
                    ],
                    spacing=4,
                )
            )

        df = self._chart_dfs.get(key)
        s = getattr(self, "settings", {}) or {}
        fast_type = str(s.get("fast_ma_type", "HMA"))
        fast_len = int(s.get("fast_ma_len", 40) or 40)
        slow_type = str(s.get("slow_ma_type", "EMA"))
        slow_len = int(s.get("slow_ma_len", 50) or 50)

        rng = self._chart_range if self._chart_range in self._CHART_RANGES else "6M"
        bars = self._RANGE_BARS.get(tf, self._RANGE_BARS["D"]).get(rng)

        fast_ma = None
        slow_ma = None
        view_df = df
        if df is not None and not df.empty and "close" in df.columns:
            vol_s = df["volume"] if "volume" in df.columns else None
            try:
                fast_ma = get_ma(fast_type, df["close"], fast_len, vol_s)
            except (ValueError, TypeError):
                logger.debug("Fast MA overlay skipped for %s", ticker, exc_info=True)
            try:
                slow_ma = get_ma(slow_type, df["close"], slow_len, vol_s)
            except (ValueError, TypeError):
                logger.debug("Slow MA overlay skipped for %s", ticker, exc_info=True)

        poc = row.get("vp_poc")
        cross_indices: list[tuple[int, str]] = []
        if fast_ma is not None and slow_ma is not None and len(fast_ma) == len(slow_ma):
            f_vals = fast_ma.tolist()
            s_vals = slow_ma.tolist()
            for i in range(1, len(f_vals)):
                try:
                    fp, sp = float(f_vals[i - 1]), float(s_vals[i - 1])
                    fc, sc = float(f_vals[i]), float(s_vals[i])
                except (TypeError, ValueError):
                    continue
                if fp <= sp and fc > sc:
                    cross_indices.append((i, "bull"))
                elif fp >= sp and fc < sc:
                    cross_indices.append((i, "bear"))
        chart_actions: dict = {}
        chart_ctrl = build_candlestick_chart(
            view_df,
            c=c,
            fast_ma=fast_ma,
            slow_ma=slow_ma,
            fast_label=f"{fast_type}{fast_len}",
            slow_label=f"{slow_type}{slow_len}",
            poc=poc,
            cross_indices=cross_indices,
            width=chart_w,
            height=chart_h,
            price_decimals=profile().price_decimals,
            fallback_closes=px_tail,
            initial_bars=bars,
            controls_out=chart_actions,
        )

        def _zoom_chip(glyph: str, tip: str, key_name: str) -> ft.Container:
            return ft.Container(
                content=ft.Text(
                    glyph,
                    size=FS_BASE,
                    weight=ft.FontWeight.BOLD,
                    color=c["text_dim"],
                ),
                bgcolor=c["card"],
                border=_border_all(1, c["border"]),
                border_radius=RADIUS_SM,
                padding=_padding_only(left=7, right=7, top=1, bottom=1),
                tooltip=tip,
                on_click=lambda _e, k=key_name: (
                    chart_actions[k]() if k in chart_actions else None
                ),
            )

        zoom_chips = [
            _zoom_chip("−", "Zoom out (scroll down)", "zoom_out"),
            _zoom_chip("+", "Zoom in (scroll up)", "zoom_in"),
            _zoom_chip("↺", "Reset zoom (double-click chart)", "reset"),
        ]

        range_chips = []
        for opt in self._CHART_RANGES:
            active = opt == rng
            range_chips.append(
                ft.Container(
                    content=ft.Text(
                        opt,
                        size=FS_XS,
                        weight=ft.FontWeight.BOLD if active else ft.FontWeight.NORMAL,
                        color=c["cyan"] if active else c["text_dim"],
                    ),
                    bgcolor=ft.Colors.with_opacity(0.14, c["cyan"])
                    if active
                    else c["card"],
                    border=_border_all(1, c["cyan"] if active else c["border"]),
                    border_radius=RADIUS_SM,
                    padding=_padding_only(left=7, right=7, top=2, bottom=2),
                    on_click=lambda _, r=opt, t=ticker: self._set_chart_range(t, r),
                )
            )

        legend_items = [
            ft.Text(f"{fast_type}{fast_len}", size=FS_XS, color=c["blue"]),
            ft.Text(f"{slow_type}{slow_len}", size=FS_XS, color=c["orange"]),
        ]
        if poc is not None:
            legend_items.append(ft.Text("POC", size=FS_XS, color=c["yellow"]))

        toolbar = ft.Row(
            [
                ft.Text(
                    f"{ticker} · {tf_name}",
                    size=12,
                    weight=ft.FontWeight.BOLD,
                    color=c["text"],
                ),
                ft.Row(legend_items, spacing=8),
                ft.Container(expand=True),
                ft.Row(zoom_chips, spacing=3),
                ft.Container(width=1, height=16, bgcolor=c["border"]),
                ft.Row(range_chips, spacing=4),
            ],
            spacing=8,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        return ft.Container(content=ft.Column([toolbar, chart_ctrl], spacing=4))

    def _build_detail_panel(self, row: dict, c: dict) -> ft.Container:
        """Build the full-width detail panel for a single stock."""
        from ..shared.trade_reasons import build_trade_reasons
        from .views_charts import build_score_breakdown

        ticker = row.get("ticker", "?")
        total = _score_of(row)
        rating = row.get("combined_rating", "POOR")
        entry = bool(row.get("entry_signal"))
        sell = bool(row.get("sell_signal"))
        ml_sector = str(row.get("_ml_sector") or "").strip()

        # ── Header with back button ──────────────────────────────────
        detail_watch_cb = ft.Checkbox(
            label="Add to WatchList",
            value=ticker in getattr(self, "_watchlist_selected", set()),
            label_style=ft.TextStyle(size=FS_BASE, color=c["text_dim"]),
            active_color=c["cyan"],
            check_color=c["main_bg"],
            tooltip=f"Include {ticker} in OpenBar WatchList",
        )
        detail_watch_cb.on_change = lambda _, t=ticker, box=detail_watch_cb: (
            self._toggle_watchlist_ticker(t, bool(box.value))
        )
        self._detail_watchlist_cb = detail_watch_cb

        title_col = ft.Column(
            [
                ft.Text(
                    ticker,
                    size=FS_2XL,
                    weight=ft.FontWeight.BOLD,
                    color=c["text"],
                ),
                *(
                    [ft.Text(ml_sector, size=FS_XS, color=c["text_faint"])]
                    if ml_sector
                    else []
                ),
            ],
            expand=True,
            spacing=0,
        )
        header = ft.Container(
            content=ft.Row(
                [
                    ft.IconButton(
                        icon=ft.Icons.ARROW_BACK_ROUNDED,
                        icon_size=18,
                        icon_color=c["cyan"],
                        tooltip="Back to results",
                        on_click=lambda _: self._back_to_results(),
                    ),
                    title_col,
                    ft.Container(
                        content=ft.Text(
                            f"{total:.0f}",
                            size=20,
                            weight=ft.FontWeight.BOLD,
                            color=score_color(total, c),
                        ),
                        bgcolor=ft.Colors.with_opacity(0.15, score_color(total, c)),
                        border_radius=RADIUS_SM,
                        padding=_padding_only(left=12, right=12, top=4, bottom=4),
                    ),
                    ft.Container(
                        content=ft.Text(
                            rating,
                            size=12,
                            weight=ft.FontWeight.BOLD,
                            color=rating_color(rating, c),
                        ),
                        bgcolor=ft.Colors.with_opacity(0.12, rating_color(rating, c)),
                        border_radius=RADIUS_SM,
                        padding=_padding_only(left=8, right=8, top=3, bottom=3),
                    ),
                    ft.Container(
                        content=ft.Text(
                            "ENTRY" if entry else ("SELL" if sell else "NO ENTRY"),
                            size=11,
                            weight=ft.FontWeight.BOLD,
                            color=c["green"]
                            if entry
                            else (c["red"] if sell else c["text_dim"]),
                        ),
                        bgcolor=ft.Colors.with_opacity(
                            0.12, c["green"] if entry else c["red"]
                        )
                        if (entry or sell)
                        else None,
                        border_radius=RADIUS_SM,
                        padding=_padding_only(left=8, right=8, top=3, bottom=3),
                    ),
                    *(
                        [
                            ft.IconButton(
                                icon=ft.Icons.CANDLESTICK_CHART_ROUNDED,
                                icon_size=16,
                                icon_color=c["cyan"],
                                tooltip="Open in OpenBar",
                                on_click=lambda _, t=ticker: self._open_in_openbar(t),
                            )
                        ]
                        if self.settings.get("openbar_enabled")
                        else []
                    ),
                    detail_watch_cb,
                    ft.IconButton(
                        icon=ft.Icons.SEARCH_ROUNDED,
                        icon_size=16,
                        icon_color=c["cyan"],
                        tooltip="Web research (Exa)",
                        on_click=lambda _, t=ticker: self._research_ticker(t),
                    ),
                    *(
                        []
                        if is_us()
                        else [
                            ft.IconButton(
                                icon=ft.Icons.GROUP_ROUNDED,
                                icon_size=16,
                                icon_color=c["cyan"],
                                tooltip="Sector peers (Market Lens)",
                                on_click=lambda _, t=ticker: self._show_extra(
                                    t, "peers"
                                ),
                            ),
                            ft.IconButton(
                                icon=ft.Icons.SHOW_CHART_ROUNDED,
                                icon_size=16,
                                icon_color=c["cyan"],
                                tooltip="Quarterly financials (Market Lens)",
                                on_click=lambda _, t=ticker: self._show_extra(
                                    t, "quarterly"
                                ),
                            ),
                        ]
                    ),
                ],
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            bgcolor=c["card"],
            border_radius=RADIUS_MD,
            border=_border_all(1, c["border"]),
            padding=_padding_only(left=12, right=12, top=8, bottom=8),
            margin=_margin_only(bottom=8),
        )

        # ── Price chart ──────────────────────────────────────────────
        pool_rows = self._detail_rail_rows()
        chart_w, chart_h = self._detail_chart_size(pool_rows)
        price_chart = self._price_chart_card(
            ticker, row, c, chart_size=(chart_w, chart_h)
        )

        # ── Score breakdown ──────────────────────────────────────────
        breakdown = build_score_breakdown(row, c, width=300, height=200)

        # ── Key signals ──────────────────────────────────────────────
        signals_data = [
            (label, value, c[role]) for label, value, role in signal_specs(row)
        ]

        signal_items = []
        for idx, (label, value, color) in enumerate(signals_data):
            if idx > 0:
                signal_items.append(
                    ft.Container(width=1, height=28, bgcolor=c["border"])
                )
            signal_items.append(
                ft.Container(
                    content=ft.Column(
                        [
                            ft.Text(label, size=FS_XS, color=c["text_faint"]),
                            ft.Text(
                                value,
                                size=FS_LG,
                                weight=ft.FontWeight.W_600,
                                color=color,
                            ),
                        ],
                        spacing=2,
                    ),
                    padding=_padding_only(left=12, right=12, top=4, bottom=4),
                )
            )

        signals_row = ft.Container(
            content=ft.Column(
                [
                    ft.Text(
                        "KEY SIGNALS",
                        size=FS_XS,
                        weight=ft.FontWeight.BOLD,
                        color=c["text_faint"],
                    ),
                    ft.Row(
                        signal_items,
                        spacing=0,
                        wrap=True,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                ],
                spacing=6,
            ),
            bgcolor=c["card"],
            border_radius=RADIUS_MD,
            border=_border_all(1, c["border"]),
            padding=_padding_only(left=14, right=14, top=10, bottom=10),
            margin=_margin_only(bottom=8),
        )

        # ── Trade reasons ────────────────────────────────────────────
        reasons = build_trade_reasons(row)
        reason_controls = []
        for r in reasons:
            is_risk = r.startswith("Risk:")
            icon_name = (
                ft.Icons.WARNING_ROUNDED if is_risk else ft.Icons.CHECK_CIRCLE_ROUNDED
            )
            icon_color = c["orange"] if is_risk else c["green"]
            reason_controls.append(
                ft.Row(
                    [
                        ft.Icon(icon_name, size=12, color=icon_color),
                        ft.Text(r, size=FS_BASE, color=c["text"], expand=True),
                    ],
                    spacing=6,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                )
            )

        reasons_panel = ft.Container(
            content=ft.Column(
                [
                    ft.Text(
                        "WHY THIS TRADE",
                        size=FS_XS,
                        weight=ft.FontWeight.BOLD,
                        color=c["text_faint"],
                    ),
                    ft.Divider(height=1, color=c["border"]),
                ]
                + (
                    reason_controls
                    if reason_controls
                    else [
                        ft.Text(
                            "No trade reasons available.",
                            size=FS_BASE,
                            color=c["text_dim"],
                        ),
                    ]
                ),
                spacing=6,
            ),
            bgcolor=c["card"],
            border_radius=RADIUS_MD,
            border=_border_all(1, c["border"]),
            padding=12,
            margin=_margin_only(bottom=8),
        )

        # ── Compose layout (Master-Detail rail when multiple rows) ──
        left_col = ft.Column(
            [
                price_chart,
                signals_row,
            ],
            spacing=8,
            expand=True,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )

        right_col = ft.Column(
            [
                breakdown,
                reasons_panel,
            ],
            spacing=8,
            width=300,
        )

        main_children: list[ft.Control] = []
        if len(pool_rows) > 1:
            rail_items = []
            for rr in pool_rows[:50]:
                rt = rr.get("ticker", "?")
                rsc = _score_of(rr)
                is_cur = rt == ticker
                pill_txt = (
                    "BUY"
                    if rr.get("entry_signal")
                    else ("SELL" if rr.get("sell_signal") else "")
                )
                pill_col = c["green"] if pill_txt == "BUY" else c["red"]
                rail_items.append(
                    ft.Container(
                        content=ft.Row(
                            [
                                ft.Text(
                                    rt,
                                    size=FS_BASE,
                                    weight=ft.FontWeight.BOLD
                                    if is_cur
                                    else ft.FontWeight.NORMAL,
                                    color=c["cyan"] if is_cur else c["text"],
                                    expand=True,
                                    max_lines=1,
                                    overflow=ft.TextOverflow.ELLIPSIS,
                                ),
                                *(
                                    [
                                        ft.Text(
                                            pill_txt,
                                            size=FS_XS,
                                            weight=ft.FontWeight.BOLD,
                                            color=pill_col,
                                        )
                                    ]
                                    if pill_txt
                                    else []
                                ),
                                ft.Text(
                                    f"{rsc:.0f}",
                                    size=FS_BASE,
                                    weight=ft.FontWeight.BOLD,
                                    color=score_color(rsc, c),
                                ),
                            ],
                            spacing=4,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        bgcolor=ft.Colors.with_opacity(0.14, c["cyan"])
                        if is_cur
                        else None,
                        border=_border_all(1, c["cyan"]) if is_cur else None,
                        border_radius=RADIUS_SM,
                        padding=_padding_only(left=8, right=8, top=5, bottom=5),
                        on_click=lambda _, tok=rt: self._show_stock_detail(tok),
                    )
                )
            main_children.append(
                ft.Container(
                    content=ft.Column(
                        [
                            ft.Text(
                                "RESULTS",
                                size=FS_XS,
                                weight=ft.FontWeight.BOLD,
                                color=c["text_faint"],
                            ),
                            ft.Column(
                                rail_items,
                                spacing=2,
                                scroll=ft.ScrollMode.AUTO,
                                expand=True,
                            ),
                        ],
                        spacing=6,
                    ),
                    width=168,
                    height=chart_h + 116,
                    bgcolor=c["card"],
                    border=_border_all(1, c["border"]),
                    border_radius=RADIUS_LG,
                    padding=8,
                )
            )
        main_children.extend([left_col, right_col])

        return ft.Container(
            content=ft.Column(
                [
                    header,
                    ft.Row(
                        main_children,
                        spacing=10,
                        expand=True,
                        vertical_alignment=ft.CrossAxisAlignment.START,
                    ),
                    # India-only full-width section: independent of "Why this
                    # trade?" in the right column above.
                    *([] if is_us() else [self._institutional_card(ticker, c)]),
                ],
                spacing=0,
            ),
            expand=True,
        )

    def _back_to_results(self):
        """Return from detail view to the results table."""
        self._detail_ticker = None
        self._detail_watchlist_cb = None
        self._render_current_page()
        self.page.update()
