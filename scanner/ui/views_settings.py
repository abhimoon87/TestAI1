"""Scanner settings page — ``SettingsViewMixin`` for ``scanner.app.ScannerApp``.

Builds the parameter-editing page (grouped cards over a declarative spec)
and the input controls it is made of. ``_save_settings_page`` persists via
``scanner.app.save_settings``; it imports the module lazily at call time to
avoid a circular import, since ``scanner.app`` imports this mixin.

The methods are mixins: they run against the ``ScannerApp`` instance (via
the MRO) and rely on ``self.settings``, ``self.theme_colors`` and the
``_settings_inputs`` registry the builder creates.
"""

import logging
import platform
from typing import ClassVar

import flet as ft

from .. import __version__
from ..backend.settings_store import SETTING_BOUNDS, STRATEGY_LABELS
from ..shared.market import is_us, profile
from .ui_kit import (
    RADIUS_MD,
    RADIUS_SM,
    RADIUS_XL,
    _card_shadow,
    _glass_bg,
    _glass_border,
    _padding_only,
    themed_dropdown,
)

logger = logging.getLogger(__name__)


def _num_spec(key: str, label: str) -> tuple:
    kind, lo, hi = SETTING_BOUNDS[key]
    return (key, label, kind, lo, hi)


class SettingsViewMixin:
    _MA_TYPES: ClassVar[list[str]] = ["HMA", "EMA", "SMA", "KAMA", "VWMA"]

    # (key, label, kind, min, max) — kind in {"int", "float", "bool", "str", "ma_type", "entry_mode", "strategy"}.
    # Numeric bounds come from SETTING_BOUNDS so UI validation and DB sanitization agree.
    _SETTINGS_SPEC: ClassVar[list] = [
        (
            "Appearance",
            [
                (
                    "reduce_motion",
                    "Reduce motion (no transitions/animations)",
                    "bool",
                    None,
                    None,
                ),
            ],
        ),
        (
            "Strategy",
            [
                ("strategy", "Strategy", "strategy", None, None),
            ],
        ),
        (
            "Entry mode",
            [
                ("entry_mode", "Entry mode", "entry_mode", None, None),
                (
                    "index_regime_filter",
                    "Index regime gate (NIFTY close > EMA)",
                    "bool",
                    None,
                    None,
                ),
                _num_spec("index_regime_ema_len", "Regime EMA length"),
                _num_spec(
                    "hp_freshness_max_bars",
                    "Custom max signal age (bars, 0 = off)",
                ),
                (
                    "hp_volume_confirmation",
                    "Custom volume confirmation (80% MA)",
                    "bool",
                    None,
                    None,
                ),
                (
                    "hp_counter_signal_penalty",
                    "Custom counter-signal penalty",
                    "bool",
                    None,
                    None,
                ),
            ],
        ),
        (
            "Signal — HMA×EMA crossover",
            [
                ("fast_ma_type", "Fast MA type", "ma_type", None, None),
                _num_spec("fast_ma_len", "Fast MA length"),
                ("slow_ma_type", "Slow MA type", "ma_type", None, None),
                _num_spec("slow_ma_len", "Slow MA length"),
                _num_spec("crossover_lookback", "Crossover lookback (bars)"),
            ],
        ),
        (
            "Momentum & volume",
            [
                _num_spec("rsi_len", "RSI length"),
                _num_spec("vol_ma_len", "Volume MA length"),
                _num_spec(
                    "volume_participation_len",
                    "Volume participation window (bars)",
                ),
                _num_spec("rs_length", "Relative-strength length"),
            ],
        ),
        (
            "Trend strength & slope",
            [
                _num_spec("adx_len", "ADX length"),
                _num_spec("adx_threshold", "ADX threshold"),
                _num_spec("min_adx_entry", "Min ADX for entry signal"),
                ("slope_ma_type", "Slope MA type", "ma_type", None, None),
                _num_spec("slope_ma_len", "Slope MA length"),
                _num_spec("slope_lookback", "Slope lookback (bars)"),
                _num_spec("flat_threshold", "Flat-slope threshold"),
            ],
        ),
        (
            "Range / chop & ATR",
            [
                _num_spec("atr_len", "ATR length"),
                _num_spec("chop_len", "Chop length"),
                _num_spec("chop_threshold", "Chop threshold"),
                _num_spec(
                    "sideways_strong_move_pct",
                    "Strong-move sideways guard (% 1M move)",
                ),
            ],
        ),
        (
            "Volume profile",
            [
                _num_spec("vp_weekly_lookback", "VP lookback (weeks)"),
            ],
        ),
        (
            "Output & cache",
            [
                _num_spec(
                    "negative_cache_ttl_hours", "Dead-cache TTL (hours, 0 = off)"
                ),
                _num_spec("stale_member_max_age_days", "Stale-member age (days)"),
            ],
        ),
        (
            "Market Lens universe filter (off when blank/0)",
            [
                (
                    "ml_filter_sectors",
                    "Sectors (comma-separated, e.g. Banks, IT)",
                    "str",
                    None,
                    None,
                ),
                _num_spec("ml_filter_pe_max", "Max P/E (0 = off)"),
                _num_spec("ml_filter_mcap_min_cr", "Min market cap (₹ Cr, 0 = off)"),
            ],
        ),
        (
            "OpenBar (external chart)",
            [
                (
                    "openbar_enabled",
                    "Show 'Open in OpenBar' button in Stock Details",
                    "bool",
                    None,
                    None,
                ),
                (
                    "openbar_url",
                    "OpenBar local API URL (enable in Settings › Data source)",
                    "str",
                    None,
                    None,
                ),
            ],
        ),
    ]

    def _settings_input(self, key, label, kind, lo, hi):
        c = self.theme_colors
        if kind == "bool":
            ctrl = ft.Switch(
                value=bool(self.settings.get(key, False)),
                active_color=c["green"],
                active_track_color=ft.Colors.with_opacity(0.4, c["green"]),
                inactive_track_color=c["progress_bg"],
                inactive_thumb_color=c["text_faint"],
            )
        elif kind == "ma_type":
            opts = list(self._MA_TYPES)
            cur = str(self.settings.get(key, opts[0]))
            ctrl = themed_dropdown(opts, cur if cur in opts else opts[0], c, width=160)
        elif kind == "entry_mode":
            opts = ["classic", "high_probability", "custom"]
            cur = str(self.settings.get(key, "classic"))
            ctrl = themed_dropdown(
                opts, cur if cur in opts else "classic", c, width=190
            )
        elif kind == "strategy":
            labels = list(STRATEGY_LABELS.values())
            cur_key = str(self.settings.get(key, "daily_screener"))
            ctrl = themed_dropdown(
                labels, STRATEGY_LABELS.get(cur_key, labels[0]), c, width=190
            )
        else:
            ctrl = ft.TextField(
                value=str(self.settings.get(key, "")),
                width=160,
                height=42,
                text_size=13,
                bgcolor=c["card"],
                color=c["text"],
                border_color=c["border"],
                border_width=1,
                border_radius=RADIUS_MD,
                focused_border_color=c["green"],
                focused_border_width=1,
                content_padding=_padding_only(left=12, right=10, top=8, bottom=8),
            )
        ctrl._settings_key = key
        ctrl._settings_kind = kind
        ctrl._settings_lo = lo
        ctrl._settings_hi = hi
        self._settings_inputs[key] = ctrl
        return ft.Row(
            [
                ft.Text(label, size=12, color=c["text"], expand=True),
                ctrl,
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

    def _active_settings_spec(self):
        """Declarative spec for the active market (hides India-only bits)."""
        hero = profile().hero_label
        spec = []
        for title, fields in self._SETTINGS_SPEC:
            if is_us() and title.startswith("Market Lens"):
                continue
            rows = []
            for key, label, kind, lo, hi in fields:
                if key == "index_regime_filter":
                    label = f"Index regime gate ({hero} close > EMA)"
                rows.append((key, label, kind, lo, hi))
            spec.append((title, rows))
        return spec

    def _build_settings_view(self):
        c = self.theme_colors
        self._settings_inputs = {}
        cards = []
        for title, fields in self._active_settings_spec():
            rows = [
                self._settings_input(key, label, kind, lo, hi)
                for key, label, kind, lo, hi in fields
            ]
            cards.append(
                ft.Container(
                    content=ft.Column(
                        [
                            ft.Text(
                                title,
                                size=12,
                                weight=ft.FontWeight.BOLD,
                                color=c["cyan"],
                            ),
                            ft.Divider(height=1, color=c["border"]),
                            *rows,
                        ],
                        spacing=10,
                    ),
                    bgcolor=_glass_bg(),
                    border=_glass_border(),
                    border_radius=RADIUS_XL,
                    shadow=_card_shadow(),
                    padding=16,
                )
            )
        self._settings_error = ft.Text("", size=11, color=c["red"])
        header = ft.Container(
            content=ft.Column(
                [
                    ft.Row(
                        [
                            ft.Icon(ft.Icons.TUNE, size=18, color=c["cyan"]),
                            ft.Text(
                                "Scanner Settings",
                                size=18,
                                weight=ft.FontWeight.BOLD,
                                color=c["text"],
                            ),
                        ],
                        spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Text(
                        "Indicator parameters consumed by the HMA×EMA engine — applied on Save.",
                        size=11,
                        color=c["text_dim"],
                    ),
                ],
                spacing=2,
            ),
            padding=_padding_only(left=4, top=12, bottom=4),
        )
        body = ft.Column(
            controls=[*cards, self._settings_error],
            spacing=12,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )
        self.stale_audit_lbl = ft.Text("", size=10, color=c["text_dim"])
        # One outline style for both maintenance buttons — token border,
        # neutral label, soft hover wash.
        audit_btn_style = ft.ButtonStyle(
            side=ft.BorderSide(1, c["border_light"]),
            color=c["text_dim"],
            shape=ft.RoundedRectangleBorder(radius=RADIUS_SM),
            overlay_color=ft.Colors.with_opacity(0.08, c["text"]),
        )
        self.stale_fix_btn = ft.OutlinedButton(
            content=ft.Text("Apply fixes", size=12),
            on_click=self._apply_stale_fixes,
            style=audit_btn_style,
            disabled=True,  # enabled after an audit finds something fixable
        )
        audit_row = ft.Row(
            [
                ft.Text(
                    "Maintenance",
                    size=10,
                    weight=ft.FontWeight.BOLD,
                    color=c["text_faint"],
                ),
                ft.Container(expand=True),
                ft.OutlinedButton(
                    content=ft.Text("Check stale members", size=12),
                    on_click=self._run_stale_audit,
                    style=audit_btn_style,
                ),
                self.stale_fix_btn,
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        self.about_label = ft.Text(
            f"HMAxEMA Scanner v{__version__} | Flet {getattr(ft, '__version__', '?')} "
            f"| Python {platform.python_version()}",
            size=10,
            color=c["text_faint"],
            selectable=True,
        )
        footer = ft.Row(
            [
                self.about_label,
                ft.Container(expand=True),
                ft.TextButton(
                    content=ft.Text("Cancel", size=13),
                    on_click=lambda e: self._show_view("dashboard"),
                ),
                ft.Button(
                    content=ft.Text("Save Settings", size=13),
                    bgcolor=c["green"],
                    color=c["on_accent"],
                    on_click=lambda e: self._save_settings_page(),
                ),
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        storage_cards = [
            card
            for card in (
                self._cache_card(
                    "Dead symbols", self.cache_status_lbl, self.cache_clear_btn
                )
                if hasattr(self, "cache_status_lbl")
                else None,
                self._cache_card(
                    "Enrichment",
                    self.enrich_cache_status_lbl,
                    self.enrich_cache_clear_btn,
                )
                if hasattr(self, "enrich_cache_status_lbl")
                else None,
                self._cache_card(
                    "Price data",
                    self.price_cache_status_lbl,
                    self.price_cache_prune_btn,
                )
                if hasattr(self, "price_cache_status_lbl")
                else None,
            )
            if card is not None
        ]
        storage_row = (
            ft.Container(
                content=ft.Row(
                    [ft.Container(card, expand=True) for card in storage_cards],
                    spacing=10,
                ),
                padding=_padding_only(left=8, right=8, top=8),
            )
            if storage_cards
            else None
        )
        return ft.Column(
            controls=[
                header,
                body,
                *([storage_row] if storage_row is not None else []),
                ft.Container(
                    content=audit_row, padding=_padding_only(left=8, right=8, top=10)
                ),
                ft.Container(
                    content=self.stale_audit_lbl,
                    padding=_padding_only(left=8, right=8, bottom=6),
                ),
                ft.Container(
                    content=footer, padding=_padding_only(top=6, bottom=16, right=8)
                ),
            ],
            spacing=0,
            expand=True,
        )

    def _save_settings_page(self, e=None):
        bad = []
        updates = {}
        for key, ctrl in self._settings_inputs.items():
            kind = ctrl._settings_kind
            if kind == "bool":
                updates[key] = bool(ctrl.value)
                continue
            if kind == "strategy":
                # Dropdown stores labels; persist the enum key.
                rev = {v: k for k, v in STRATEGY_LABELS.items()}
                val = rev.get(ctrl.value or "")
                if val is None:
                    bad.append(key)
                    continue
            elif kind in ("ma_type", "entry_mode"):
                val = ctrl.value
                ok_opts = (
                    self._MA_TYPES
                    if kind == "ma_type"
                    else ["classic", "high_probability", "custom"]
                )
                if val not in ok_opts:
                    bad.append(key)
                    continue
            elif kind == "str":
                val = (ctrl.value or "").strip()
                if key == "openbar_url":
                    from ..api.openbar_client import is_loopback_url

                    val = val.rstrip("/")
                    if not is_loopback_url(val):
                        bad.append(key)
                        continue
            else:
                raw = (ctrl.value or "").strip()
                try:
                    val = int(float(raw)) if kind == "int" else float(raw)
                    lo, hi = ctrl._settings_lo, ctrl._settings_hi
                    if (lo is not None and val < lo) or (hi is not None and val > hi):
                        raise ValueError(key)
                except (ValueError, TypeError):
                    bad.append(key)
                    continue
            updates[key] = val
        if bad:
            self._settings_error.value = f"Invalid value: {', '.join(bad)}"
            self.page.update()
            return
        # Merge current sidebar choices before applying Settings-page updates so
        # Save keeps unsaved sidebar tweaks while letting Settings win on overlaps.
        merged = (
            self._collect_settings()
            if hasattr(self, "strategy_dd")
            else dict(self.settings)
        )
        merged.update(updates)
        self.settings = merged
        self._settings_error.value = ""
        # Local import: scanner.app imports this mixin at module load, so the
        # module-level helper is only resolvable once app.py has finished.
        from ..backend.settings_store import save_settings

        try:
            save_settings(self.settings)
        except Exception:
            logger.info("Failed to save settings", exc_info=True)
            self._settings_error.value = "Failed to save settings"
            return
        self._apply_cache_settings()
        self._log("Settings saved")
        self._toast("Settings saved", "success")
        self._load_settings_to_ui()
        self._show_view("dashboard")
