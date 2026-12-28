"""Shared Flet UI primitives for the HMAxEMA scanner GUI.

Pure control-construction helpers (no ScannerApp state) that are used by
scanner.app and by the view-builder mixins in views_layout,
views_results and views_settings. The command-palette matching
(fuzzy_score / filter_actions / PaletteAction) is deliberately
toolkit-free so it stays unit-testable without a page.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass

import flet as ft

from ..shared.constants import RESULT_COLS
from ..shared.market import is_us

# ── Animation presets ───────────────────────────────────────────────
ANIM_FAST = ft.Animation(200, ft.AnimationCurve.EASE_OUT)
ANIM_NORMAL = ft.Animation(300, ft.AnimationCurve.EASE_OUT)

# ── Corner-radius scale (single source of truth) ────────────────────
# Geometric radii (circles = width/2, pills = height/2, 2px micro-rails)
# are NOT part of this scale — they follow the control's size.
RADIUS_SM = 6  # chips, washes, rows, small cards
RADIUS_MD = 10  # inputs, dropdowns, medium cards
RADIUS_LG = 14  # cards, panels, buttons
RADIUS_XL = 16  # hero, large shells
RADIUS_XXL = 20  # extra-large panels / details
RADIUS_XXXL = 24  # heroic panels / splash screens

# ── Font-size roles (named scale; ad-hoc sizes predate this) ────────
# Used by restyled surfaces — a full sweep of every ``size=`` literal
# is deliberate debt, not a goal.
FS_XS = 10  # eyebrow / micro labels (raised floor for HiDPI clarity)
FS_BASE = 11  # body, table cells
FS_MD = 12  # secondary UI
FS_LG = 13  # primary UI
FS_XL = 16  # card titles
FS_2XL = 18  # detail ticker
FS_HERO = 21  # hero headline
FONT_NUM = "Consolas"  # aligned numeric readouts in chart axes & HUD

# ── Responsive width tiers ──────────────────────────────────────────
# Window floor is 1280 (app.py): compact = 1280–1399, standard =
# 1400–1599, wide >= 1600. Tier *changes* drive pane + column reflow.
TIER_WIDE = "wide"
TIER_STANDARD = "standard"
TIER_COMPACT = "compact"
_WIDTH_BREAKS = ((1600, TIER_WIDE), (1400, TIER_STANDARD))


def width_tier(w) -> str:
    """Map a window width (px) to its layout tier; unknown → wide."""
    try:
        w = float(w or 1600)
    except (TypeError, ValueError):
        w = 1600.0
    for cut, tier in _WIDTH_BREAKS:
        if w >= cut:
            return tier
    return TIER_COMPACT


# Columns dropped as the window narrows, in hide order (tail of
# RESULT_COLS only — the positional row specials at indexes 0/1/3/4/6
# must never shift, so nothing before index 9 may appear here).
COL_HIDE_ORDER = ("Chop", "Dir", "ADX", "F/20", "RS/10", "Vol/10")
# Columns the Columns menu may toggle: RESULT_COLS tail only, by the same
# rule as COL_HIDE_ORDER — the positional row specials at indexes 0/1/3/4/6
# shift cells in _create_row_controls if they were ever hidden.
OPTIONAL_COLS = tuple(RESULT_COLS[9:])

# Row height per density preset (Density menu) — Comfort is the default.
ROW_H = {"comfort": 34, "compact": 27}
_HIDDEN_AT_TIER = {
    TIER_WIDE: (),
    TIER_STANDARD: COL_HIDE_ORDER[:3],
    TIER_COMPACT: COL_HIDE_ORDER,
}


def hidden_cols(tier) -> frozenset[str]:
    """Column names hidden at ``tier`` (unknown tier → nothing hidden)."""
    return frozenset(_HIDDEN_AT_TIER.get(tier, ()))


def shimmer_cell(
    width: int = 100, height: int = 14, *, reduce_motion: bool = False
) -> ft.Container:
    """A single shimmer skeleton block for loading placeholders."""
    return ft.Container(
        width=width,
        height=height,
        bgcolor=ft.Colors.with_opacity(0.08, ft.Colors.WHITE),
        border_radius=RADIUS_SM,
        opacity=1.0 if reduce_motion else 0.72,
        animate_opacity=None if reduce_motion else ANIM_NORMAL,
    )


def shimmer_row(num_cells: int = 4, row_height: int = 34) -> ft.Container:
    """One skeleton row with ``num_cells`` shimmer blocks."""
    cells = [shimmer_cell(width=w) for w in (40, 120, 60, 80)[:num_cells]]
    return ft.Container(
        content=ft.Row(
            controls=cells, spacing=12, alignment=ft.MainAxisAlignment.START
        ),
        height=row_height,
        padding=ft.Padding(left=8, right=8, top=0, bottom=0),
    )


def _border_all(width: float, color: str) -> ft.Border:
    """Return a uniform ``ft.Border`` with ``ft.BorderSide`` on all sides."""
    side = ft.BorderSide(width=width, color=color)
    return ft.Border(top=side, bottom=side, left=side, right=side)


def _glass_bg() -> str:
    """Subtle translucent fill for flat obsidian surfaces."""
    return ft.Colors.with_opacity(0.03, ft.Colors.WHITE)


def _glass_card() -> ft.LinearGradient:
    """Flat subtle surface wash."""
    wash = ft.Colors.with_opacity(0.03, ft.Colors.WHITE)
    return ft.LinearGradient(
        begin=ft.Offset(0.0, 0.0),
        end=ft.Offset(0.0, 1.0),
        colors=[wash, wash],
    )


def _glass_border() -> ft.Border:
    side = ft.BorderSide(width=1, color=ft.Colors.with_opacity(0.07, ft.Colors.WHITE))
    return ft.Border(top=side, bottom=side, left=side, right=side)


def _card_shadow() -> list[ft.BoxShadow]:
    return []


def _deep_shadow() -> list[ft.BoxShadow]:
    """Soft neutral drop shadow reserved for floating overlays only."""
    return [
        ft.BoxShadow(
            blur_radius=24,
            spread_radius=-4,
            offset=ft.Offset(0, 8),
            color=ft.Colors.with_opacity(0.55, ft.Colors.BLACK),
        ),
    ]


def _soft_glow(color: str, blur: int = 16, spread: int = -4) -> list[ft.BoxShadow]:
    """Restrained elevation shadow."""
    return [
        ft.BoxShadow(
            blur_radius=blur, spread_radius=spread, offset=ft.Offset(0, 4), color=color
        )
    ]


def _neon_glow(color: str, blur: int = 12) -> list[ft.BoxShadow]:
    return []


# ── Surface helpers (Flet 1.1.4) ────────────────────────────────────
# Canvas Paint.gradient crashes the render tree — gradients live on
# Containers only. letter_spacing rides TextStyle, not Text directly.


def grad_v(colors: list[str], begin=(0.0, 0.0), end=(0.0, 1.0)) -> ft.LinearGradient:
    """Linear gradient for card/header surfaces (vertical by default)."""
    return ft.LinearGradient(
        begin=ft.Offset(begin[0], begin[1]),
        end=ft.Offset(end[0], end[1]),
        colors=colors,
    )


def depth(color: str = "#00000033") -> list[ft.BoxShadow]:
    """Minimal neutral shadow (no colored glow or inner bevel)."""
    return []


def glow(color: str, blur: int = 16, spread: int = -4) -> list[ft.BoxShadow]:
    """Subtle focus ring shadow (used on active search input)."""
    return [
        ft.BoxShadow(
            blur_radius=blur,
            spread_radius=spread,
            offset=ft.Offset(0, 2),
            color=color,
        )
    ]


def _inner_glow(color: str, blur: int = 12) -> list[ft.BoxShadow]:
    """Inner glow for pressed/active states."""
    return [
        ft.BoxShadow(
            blur_style=ft.BlurStyle.INNER,
            blur_radius=blur,
            offset=ft.Offset(0, 0),
            color=color,
        ),
    ]


def _press_shadow(color: str = "#00000033", blur: int = 12) -> list[ft.BoxShadow]:
    """Shadow for pressed/active button feedback."""
    return [
        ft.BoxShadow(
            blur_radius=blur,
            spread_radius=-2,
            offset=ft.Offset(0, 3),
            color=color,
        ),
    ]


def label(text: str, color: str, size: int = FS_XS) -> ft.Text:
    """Tracked uppercase micro-label (report ``th`` / section-label voice)."""
    return ft.Text(
        str(text).upper(),
        style=ft.TextStyle(
            size=size, weight=ft.FontWeight.W_700, color=color, letter_spacing=1.1
        ),
    )


def _padding_only(
    left: int = 0, top: int = 0, right: int = 0, bottom: int = 0
) -> ft.Padding:
    return ft.Padding(left=left, top=top, right=right, bottom=bottom)


def _margin_only(
    left: int = 0, top: int = 0, right: int = 0, bottom: int = 0
) -> ft.Margin:
    return ft.Margin(left=left, top=top, right=right, bottom=bottom)


def score_color(score: float, c: dict) -> str:
    """Tier color for a numeric score (single source of truth)."""
    try:
        s = float(score or 0)
    except (TypeError, ValueError):
        s = 0.0
    if s >= 70:
        return c["green"]
    if s >= 50:
        return c["lime"]
    if s >= 30:
        return c["orange"]
    return c["red"]


def rating_color(rating: str, c: dict) -> str:
    """Text color for a combined rating (single source of truth)."""
    return {
        "EXCELLENT": c["green"],
        "GOOD": c["lime"],
        "MODERATE": c["orange"],
    }.get((rating or "POOR").upper(), c["red"])


def themed_dropdown(
    options: list,
    value,
    c: dict,
    width: int = 160,
    height: int = 44,
    on_select=None,
    on_change=None,
) -> ft.Dropdown:
    """Theme-consistent flat Obsidian dropdown shared across the app.

    This Flet version's ``Dropdown`` only accepts ``on_select`` — an
    ``on_change`` handler is mapped onto it so callers keep working.
    """
    handler = on_select if on_select is not None else on_change
    return ft.Dropdown(
        options=[ft.dropdown.Option(v) if isinstance(v, str) else v for v in options],
        value=value,
        width=width,
        height=height,
        text_size=12,
        filled=True,
        fill_color=c["card"],
        hover_color=c["row_hover"],
        bgcolor=c["card2"],
        color=c["text"],
        border_color=c["border"],
        border_width=1,
        border_radius=RADIUS_SM,
        focused_border_color=c["green"],
        focused_border_width=1,
        # Keep vertical padding neutral so Flutter centers text and chevron together.
        content_padding=_padding_only(left=12, right=4),
        trailing_icon=ft.Icon(
            ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED, size=18, color=c["text_dim"]
        ),
        selected_trailing_icon=ft.Icon(
            ft.Icons.KEYBOARD_ARROW_UP_ROUNDED, size=18, color=c["green"]
        ),
        menu_style=ft.MenuStyle(
            bgcolor=c["card2"],
            elevation=6,
            padding=_padding_only(top=4, bottom=4),
            side=ft.BorderSide(1, c["border_light"]),
            shape=ft.RoundedRectangleBorder(radius=RADIUS_SM),
        ),
        on_select=handler,
    )


@dataclass
class PaletteAction:
    """One command-palette entry: labels plus the zero-arg callable to run."""

    action_id: str
    title: str
    hint: str = ""
    run: Callable[[], None] | None = None


def fuzzy_score(query: str, text: str) -> float | None:
    """Subsequence match score (higher is better), None when no match.

    Rewards: exact hits, prefix matches, word-boundary hits, compact
    (contiguous) matches, and shorter candidates. Case-insensitive.
    """
    q, t = query.strip().lower(), text.lower()
    if not q:
        return 0.0
    if q == t:
        return 1000.0
    pos, total_gap, boundary_hits = 0, 0, 0
    for ch in q:
        nxt = t.find(ch, pos)
        if nxt == -1:
            return None
        if nxt == 0 or t[nxt - 1] in " _-/\\:":
            boundary_hits += 2.0
        total_gap += nxt - pos
        pos = nxt + 1
    compact = max(0.0, 10.0 - total_gap)
    return 100.0 + boundary_hits * 10.0 + compact - len(t) * 0.1


def filter_actions(query: str, actions: list[PaletteAction]) -> list[PaletteAction]:
    """Actions matching ``query`` against title or id, best first (stable)."""
    scored = []
    for i, a in enumerate(actions):
        best: float | None = None
        for cand in (a.title, a.action_id):
            s = fuzzy_score(query, cand)
            if s is not None:
                best = s if best is None else max(best, s)
        if best is not None or not query.strip():
            scored.append((best if best is not None else 0.0, -i, a))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [a for _, _, a in scored]


# Header-ish first cells ("Ticker", "Symbol", ...) are never holdings.
_WATCHLIST_HEADERS = {
    "TICKER",
    "TICKERS",
    "SYMBOL",
    "SYMBOLS",
    "SCRIP",
    "SCRIPS",
    "STOCK",
    "STOCKS",
    "NAME",
    "NAMES",
    "HOLDING",
}
_WATCHLIST_TOKEN = re.compile(r"^[A-Z0-9&.\-]{1,24}$")


def parse_watchlist_text(text: str, limit: int = 1000) -> list[str]:
    """Tickers parsed from pasted/file text for watchlist import.

    Accepts plain ticker lists (one per line) and CSV (first column wins);
    Yahoo-style ``.NS`` / ``.BO`` suffixes are stripped, headers skipped,
    duplicates dropped, order preserved, capped at ``limit``.
    """
    seen: set[str] = set()
    out: list[str] = []
    us = is_us()
    for line in (text or "").splitlines():
        cell = line.split(",")[0].split(";")[0].strip().upper()
        if us:
            cell = cell.replace(".", "-").replace("/", "-")
        else:
            for suffix in (".NS", ".BO"):
                if cell.endswith(suffix):
                    cell = cell[: -len(suffix)]
                    break
            cell = cell.strip()
        if not cell or cell in seen or cell in _WATCHLIST_HEADERS:
            continue
        if not _WATCHLIST_TOKEN.match(cell):
            continue
        seen.add(cell)
        out.append(cell)
        if len(out) >= limit:
            break
    return out
