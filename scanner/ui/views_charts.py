"""Canvas-based chart helpers for the HMAxEMA scanner dashboard.

All functions return plain Flet controls (``ft.Container`` wrapping
``flet.canvas.Canvas``) so they can be embedded anywhere in the UI
without introducing external charting libraries.

Charts use the Aurora v3 dark theme tokens passed via the ``c`` dict.
"""

import logging
import math
import time

import flet as ft
from flet.canvas import Canvas, Path
from flet.controls.alignment import Alignment

from ..shared.constants import score_of as _score_of
from ..shared.detail_specs import SCORE_CATS
from .ui_kit import (
    FONT_NUM,
    RADIUS_LG,
    RADIUS_SM,
    _border_all,
    _padding_only,
    depth,
    glow,
    score_color,
)

logger = logging.getLogger(__name__)

# ── Score Distribution Histogram ────────────────────────────────────


def build_score_histogram(
    results: list[dict],
    c: dict,
    threshold: float = 50.0,
    width: int = 520,
    height: int = 140,
    on_bucket=None,
) -> ft.Container:
    """Canvas histogram of score distribution (10 buckets: 0-10 … 90-100).

    Features:
    - Coloured bars (red → orange → lime → green) on faint per-bucket slots
    - Vertical dashed threshold line at ``threshold``
    - Bucket count labels (inside tall bars, above short ones)
    - X-axis labels (0, 10, 20, … 100)
    - ``on_bucket(i)``: optional tap handler — wraps the chart in a
      GestureDetector and reports the clicked bucket index (0-9)
    """
    buckets = [0] * 10
    for r in results:
        s = _score_of(r)
        idx = min(int(s // 10), 9)
        buckets[idx] += 1

    max_count = max(buckets) if buckets else 1
    if max_count == 0:
        max_count = 1

    pad_left, pad_right = 10, 12
    # Slim strips keep just enough room for the count/axis labels.
    pad_top = 24 if height >= 100 else 18
    pad_bottom = 22 if height >= 100 else 15
    chart_w = width - pad_left - pad_right
    chart_h = height - pad_top - pad_bottom
    bar_w = chart_w / 10
    gap = 2

    shapes: list = []
    labels: list[ft.Text] = []

    # ── Bars (per-bar coloured fills) over a faint full-height slot ──
    for i, count in enumerate(buckets):
        x0 = pad_left + i * bar_w + gap / 2
        x1 = pad_left + (i + 1) * bar_w - gap / 2
        # Slot on every bucket: empty deciles still read as chart
        # instead of a void next to the bars.
        shapes.append(
            Path(
                elements=[
                    Path.MoveTo(x0, pad_top),
                    Path.LineTo(x1, pad_top),
                    Path.LineTo(x1, pad_top + chart_h),
                    Path.LineTo(x0, pad_top + chart_h),
                    Path.Close(),
                ],
                paint=ft.Paint(
                    color=ft.Colors.with_opacity(0.04, ft.Colors.WHITE),
                    style=ft.PaintingStyle.FILL,
                ),
            )
        )
        bar_h = (count / max_count) * chart_h if count > 0 else 0
        y0 = pad_top + chart_h - bar_h
        y1 = pad_top + chart_h
        score_mid = i * 10 + 5
        color = score_color(score_mid, c)

        if bar_h > 0:
            r = min(3, bar_h / 2)
            shapes.append(
                Path(
                    elements=[
                        Path.MoveTo(x0 + r, y0),
                        Path.LineTo(x1 - r, y0),
                        Path.ArcTo(x1, y0, x1, y0 + r, r),
                        Path.LineTo(x1, y1),
                        Path.LineTo(x0, y1),
                        Path.LineTo(x0, y0 + r),
                        Path.ArcTo(x0, y0, x0 + r, y0, r),
                        Path.Close(),
                    ],
                    paint=ft.Paint(color=color, style=ft.PaintingStyle.FILL),
                )
            )

        # Count label: inside tall bars (keeps the top band clear for
        # the threshold tag), above the bar when it's too short.
        if count > 0:
            inside = bar_h >= 15
            labels.append(
                ft.Text(
                    str(count),
                    size=9,
                    weight=ft.FontWeight.BOLD,
                    color=c["main_bg"] if inside else color,
                    left=x0 + (x1 - x0) / 2 - 6,
                    top=y0 + 2 if inside else y0 - 16,
                    style=ft.TextStyle(letter_spacing=0.4),
                )
            )

        # X-axis label
        labels.append(
            ft.Text(
                str(i * 10),
                size=8,
                color=c["text_faint"],
                left=x0 + (x1 - x0) / 2 - 6,
                top=pad_top + chart_h + 4,
            )
        )

    # ── Threshold line ──────────────────────────────────────────────
    if 0 < threshold < 100:
        tx = pad_left + (threshold / 100) * chart_w
        shapes.append(
            Path(
                elements=[
                    Path.MoveTo(tx, pad_top),
                    Path.LineTo(tx, pad_top + chart_h),
                ],
                paint=ft.Paint(
                    color=c["cyan"],
                    stroke_width=1.5,
                    style=ft.PaintingStyle.STROKE,
                    stroke_dash_pattern=[4, 3],
                ),
            )
        )
        labels.append(
            ft.Text(
                f"{threshold:.0f}+",
                size=8,
                color=c["cyan"],
                left=tx + 3,
                top=1,
            )
        )

    canvas = Canvas(
        width=width,
        height=height,
        shapes=shapes,
    )

    # Overlay labels on top of the canvas using a Stack
    content = ft.Stack(
        controls=[canvas, *labels],
        width=width,
        height=height,
    )

    if on_bucket is not None:

        def _tap(e):
            pos = getattr(e, "local_position", None)
            x = getattr(pos, "x", None) if pos is not None else None
            if x is None or not (pad_left <= x <= pad_left + chart_w):
                return
            on_bucket(max(0, min(9, int((x - pad_left) / bar_w))))

        content = ft.GestureDetector(
            content=content,
            on_tap_down=_tap,
            tooltip="Click a bar to set min score",
        )

    container = ft.Container(content=content)

    def _hover(e):
        container.shadow = (
            glow(c["glow_emerald"], blur=14, spread=0) if e.data == "true" else None
        )
        container.update()

    container.on_hover = _hover
    return container


# ── Price Line Chart ────────────────────────────────────────────────


def build_price_chart(
    closes: list[float],
    c: dict | None = None,
    width: int = 600,
    height: int = 200,
    title: str = "",
) -> ft.Container:
    """Canvas line chart of closing prices.

    ``closes``: list of closing prices (most recent last).
    """
    if c is None:
        c = {}
    if not closes or len(closes) < 2:
        return ft.Container(
            content=ft.Text(
                "Insufficient price data", size=12, color=c.get("text_dim", "#8ca89a")
            ),
            bgcolor=c.get("card", "#152019"),
            border_radius=RADIUS_LG,
            width=width,
            height=height,
            alignment=Alignment.CENTER,
        )

    pad_l, pad_r, pad_t, pad_b = 8, 8, 24, 20
    chart_w = width - pad_l - pad_r
    chart_h = height - pad_t - pad_b

    n = len(closes)
    lo, hi = min(closes), max(closes)
    span = (hi - lo) or 1.0

    def _x(i: int) -> float:
        return pad_l + (i / max(n - 1, 1)) * chart_w

    def _y(v: float) -> float:
        return pad_t + chart_h - ((v - lo) / span) * chart_h

    shapes: list = []
    labels: list[ft.Text] = []

    # ── Close line ──────────────────────────────────────────────────
    pts = [(_x(i), _y(v)) for i, v in enumerate(closes)]
    line_elements: list[Path.PathElement] = [Path.MoveTo(pts[0][0], pts[0][1])]
    for x, y in pts[1:]:
        line_elements.append(Path.LineTo(x, y))
    shapes.append(
        Path(
            elements=line_elements,
            paint=ft.Paint(
                color=c.get("cyan", "#14b8a6"),
                stroke_width=1.5,
                style=ft.PaintingStyle.STROKE,
                stroke_cap=ft.StrokeCap.ROUND,
            ),
        )
    )

    # Fill area under close line
    fill_elements = list(line_elements) + [
        Path.LineTo(pts[-1][0], pad_t + chart_h),
        Path.LineTo(pts[0][0], pad_t + chart_h),
    ]
    shapes.append(
        Path(
            elements=fill_elements,
            paint=ft.Paint(
                color=ft.Colors.with_opacity(0.08, c.get("cyan", "#14b8a6")),
                style=ft.PaintingStyle.FILL,
            ),
        )
    )

    # ── Y-axis labels ───────────────────────────────────────────────
    for i in range(5):
        val = lo + span * i / 4
        y = _y(val)
        labels.append(
            ft.Text(
                f"{val:,.0f}",
                size=8,
                color=c.get("text_faint", "#5a7a6a"),
                left=0,
                top=y - 6,
            )
        )

    canvas = Canvas(width=width, height=height, shapes=shapes)
    content = ft.Stack(controls=[canvas, *labels], width=width, height=height)

    result = ft.Container(
        content=content,
        bgcolor=c.get("card", "#152019"),
        border_radius=RADIUS_LG,
        border=_border_all(1, c.get("border", "#1f3328")),
        padding=_padding_only(left=2, right=2, top=2, bottom=2),
        shadow=depth(),
    )
    if title:
        return ft.Container(
            content=ft.Column(
                [
                    ft.Text(
                        title,
                        size=12,
                        weight=ft.FontWeight.BOLD,
                        color=c.get("text", "#e8f5ee"),
                    ),
                    result,
                ],
                spacing=4,
            ),
        )
    return result


# ── Full OHLCV Candlestick Chart ────────────────────────────────────


def _safe_float(val) -> float | None:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _ma_polyline_shapes(
    values: list[float | None],
    x_fn,
    y_fn,
    color: str,
    width: float = 1.4,
) -> list[Path]:
    """Build stroke Paths for an overlay series, breaking cleanly at NaNs."""
    shapes: list[Path] = []
    seg: list[Path.PathElement] = []
    for i, v in enumerate(values):
        if v is None:
            if len(seg) >= 2:
                shapes.append(
                    Path(
                        elements=seg,
                        paint=ft.Paint(
                            color=color,
                            stroke_width=width,
                            style=ft.PaintingStyle.STROKE,
                            stroke_cap=ft.StrokeCap.ROUND,
                        ),
                    )
                )
            seg = []
            continue
        x, y = x_fn(i), y_fn(v)
        seg.append(Path.LineTo(x, y) if seg else Path.MoveTo(x, y))
    if len(seg) >= 2:
        shapes.append(
            Path(
                elements=seg,
                paint=ft.Paint(
                    color=color,
                    stroke_width=width,
                    style=ft.PaintingStyle.STROKE,
                    stroke_cap=ft.StrokeCap.ROUND,
                ),
            )
        )
    return shapes


def crosshair_index(x: float, pad_l: float, chart_w: float, n: int) -> int | None:
    """Map a local hover ``x`` pixel coordinate to a candle index in ``[0, n-1]``."""
    if n <= 0 or chart_w <= 0 or x < pad_l or x > pad_l + chart_w:
        return None
    idx = int(((x - pad_l) / chart_w) * n)
    return max(0, min(n - 1, idx))


def zoom_viewport(
    start: int,
    end: int,
    total: int,
    *,
    zoom_in: bool,
    anchor_ratio: float = 0.5,
    min_bars: int = 12,
) -> tuple[int, int]:
    """Zoom visible ``[start, end)`` bar window around ``anchor_ratio``."""
    if total <= 0:
        return 0, 0
    min_b = min(min_bars, total)
    s = max(0, min(start, total - 1))
    e = max(s + 1, min(end, total))
    span = e - s
    if zoom_in:
        new_span = max(min_b, int(round(span * 0.8)))
        if new_span == span and span > min_b:
            new_span = max(min_b, span - 1)
    else:
        new_span = min(total, max(span + 2, int(round(span * 1.25))))
    ratio = max(0.0, min(1.0, float(anchor_ratio)))
    anchor = s + ratio * span
    new_s = int(round(anchor - ratio * new_span))
    new_s = max(0, min(new_s, total - new_span))
    return new_s, new_s + new_span


def pan_viewport(start: int, end: int, total: int, delta_bars: int) -> tuple[int, int]:
    """Shift visible ``[start, end)`` window by ``delta_bars``, clamped to ``[0, total]``."""
    if total <= 0:
        return 0, 0
    span = max(1, min(end - start, total))
    new_s = max(0, min(start + delta_bars, total - span))
    return new_s, new_s + span


def build_candlestick_chart(
    df,
    c: dict | None = None,
    *,
    fast_ma=None,
    slow_ma=None,
    fast_label: str = "Fast MA",
    slow_label: str = "Slow MA",
    poc: float | None = None,
    cross_indices: list[tuple[int, str]] | None = None,
    width: int = 600,
    height: int = 280,
    price_decimals: int = 0,
    fallback_closes: list[float] | None = None,
    initial_bars: int | None = None,
    controls_out: dict | None = None,
) -> ft.Container:
    """Interactive OHLCV candlestick chart with volume, MAs, POC, zoom & pan.

    Falls back to ``build_price_chart`` if ``df`` is missing OHLC columns
    (e.g. close-only Market Lens fallback frames) or has fewer than 2 rows.
    """
    if c is None:
        c = {}

    cols = set(df.columns) if df is not None and hasattr(df, "columns") else set()
    has_ohlc = {"open", "high", "low", "close"}.issubset(cols)
    all_rows: list[tuple[float, float, float, float, float]] = []
    all_idx_labels: list[str] = []
    all_fast_vals: list[float | None] = []
    all_slow_vals: list[float | None] = []
    kept_map: dict[int, int] = {}

    if has_ohlc and len(df) >= 2:
        has_vol = "volume" in cols
        opens = df["open"].tolist()
        highs = df["high"].tolist()
        lows = df["low"].tolist()
        closes = df["close"].tolist()
        vols = df["volume"].tolist() if has_vol else [0.0] * len(closes)
        f_raw = (
            fast_ma.tolist()
            if fast_ma is not None and len(fast_ma) == len(df)
            else None
        )
        s_raw = (
            slow_ma.tolist()
            if slow_ma is not None and len(slow_ma) == len(df)
            else None
        )
        raw_idx = list(df.index)
        for i in range(len(closes)):
            o = _safe_float(opens[i])
            h = _safe_float(highs[i])
            lo_v = _safe_float(lows[i])
            cl = _safe_float(closes[i])
            if o is None or h is None or lo_v is None or cl is None:
                continue
            v = _safe_float(vols[i])
            kept_map[i] = len(all_rows)
            all_rows.append((o, h, lo_v, cl, v if v is not None and v > 0 else 0.0))
            all_fast_vals.append(_safe_float(f_raw[i]) if f_raw is not None else None)
            all_slow_vals.append(_safe_float(s_raw[i]) if s_raw is not None else None)
            all_idx_labels.append(str(raw_idx[i]))

    total_n = len(all_rows)
    if total_n < 2:
        fb = fallback_closes
        if not fb and "close" in cols:
            fb = [
                v
                for v in (_safe_float(x) for x in df["close"].tolist())
                if v is not None
            ]
        return build_price_chart(
            closes=fb or [],
            c=c,
            width=width,
            height=height,
            title="",
        )

    all_cross_indices = [
        (kept_map[idx], kind) for idx, kind in (cross_indices or []) if idx in kept_map
    ]

    pad_l = 56 if price_decimals > 0 else 50
    pad_r, pad_t, pad_b = 64, 12, 22
    chart_w = max(width - pad_l - pad_r, 40)
    total_h = max(height - pad_t - pad_b, 60)
    price_h = total_h * 0.76
    vol_top = pad_t + price_h + total_h * 0.06
    vol_h = total_h * 0.18
    poc_v = _safe_float(poc)

    up_c = c.get("green", "#10b981")
    dn_c = c.get("red", "#f87171")
    grid_c = ft.Colors.with_opacity(0.05, ft.Colors.WHITE)
    faint_c = c.get("text_faint", "#5a7a6a")

    init_start = (
        max(0, total_n - int(initial_bars))
        if initial_bars is not None and initial_bars > 0
        else 0
    )
    if total_n - init_start < 2:
        init_start = max(0, total_n - 2)
    vp = {"start": init_start, "end": total_n, "scroll_ts": 0.0, "drag_acc": 0.0}
    cur_view: dict = {
        "rows": all_rows,
        "idx_labels": all_idx_labels,
        "fast_vals": all_fast_vals,
        "slow_vals": all_slow_vals,
        "step": chart_w / total_n,
    }

    def _fmt_date(raw: str) -> str:
        s = raw.split(" ")[0].split("T")[0]
        return s[2:] if len(s) == 10 and s[4] == "-" else s[:10]

    cross_v = ft.Container(
        width=1,
        height=total_h,
        bgcolor=ft.Colors.with_opacity(0.45, c.get("cyan", "#14b8a6")),
        left=pad_l,
        top=pad_t,
        visible=False,
    )
    hud_txt = ft.Text(
        "",
        size=10,
        font_family=FONT_NUM,
        color=c.get("text", "#e8f5ee"),
        max_lines=1,
        overflow=ft.TextOverflow.ELLIPSIS,
    )
    hud_pill = ft.Container(
        content=hud_txt,
        bgcolor=ft.Colors.with_opacity(0.92, c.get("card2", "#1b2c24")),
        border=_border_all(1, c.get("border_light", "#315646")),
        border_radius=RADIUS_SM,
        padding=_padding_only(left=6, right=6, top=2, bottom=2),
        left=pad_l + 4,
        right=pad_r + 4,
        top=pad_t,
        visible=False,
    )
    hover_state = {"ts": 0.0, "idx": -1}

    def _build_viewport() -> tuple[list[Path], list[ft.Control]]:
        s, e = vp["start"], vp["end"]
        rows = all_rows[s:e]
        idx_labels = all_idx_labels[s:e]
        fast_vals = all_fast_vals[s:e]
        slow_vals = all_slow_vals[s:e]
        n = len(rows)
        step = chart_w / n
        body_w = max(1.0, min(10.0, step * 0.68))
        cur_view.update(
            rows=rows,
            idx_labels=idx_labels,
            fast_vals=fast_vals,
            slow_vals=slow_vals,
            step=step,
        )

        hi = max(r[1] for r in rows)
        lo = min(r[2] for r in rows)
        for fv in fast_vals + slow_vals:
            if fv is not None:
                hi = max(hi, fv)
                lo = min(lo, fv)
        span = (hi - lo) or 1.0
        vol_max = max((r[4] for r in rows), default=0.0) or 1.0

        def _x(i: int) -> float:
            return pad_l + (i + 0.5) * step

        def _y(val: float) -> float:
            return pad_t + price_h - ((val - lo) / span) * price_h

        shapes: list[Path] = []
        labels: list[ft.Control] = []

        # ── Horizontal gridlines & Y-axis price labels ──────────────────
        for i in range(5):
            val = lo + span * i / 4
            y = _y(val)
            shapes.append(
                Path(
                    elements=[Path.MoveTo(pad_l, y), Path.LineTo(pad_l + chart_w, y)],
                    paint=ft.Paint(
                        color=grid_c, stroke_width=1.0, style=ft.PaintingStyle.STROKE
                    ),
                )
            )
            labels.append(
                ft.Text(
                    f"{val:,.{price_decimals}f}",
                    size=10,
                    font_family=FONT_NUM,
                    color=faint_c,
                    left=2,
                    top=y - 7,
                )
            )

        # ── Volume pane hairline divider ────────────────────────────────
        div_y = vol_top - 4
        shapes.append(
            Path(
                elements=[
                    Path.MoveTo(pad_l, div_y),
                    Path.LineTo(pad_l + chart_w, div_y),
                ],
                paint=ft.Paint(
                    color=grid_c, stroke_width=1.0, style=ft.PaintingStyle.STROKE
                ),
            )
        )

        # ── Volume bars (batched into up/down Paths) ────────────────────
        if any(r[4] > 0 for r in rows):
            half_v = max(0.5, body_w / 2)
            vol_up: list[Path.PathElement] = []
            vol_dn: list[Path.PathElement] = []
            for i, (o, _h, _l, cl, vol) in enumerate(rows):
                if vol <= 0:
                    continue
                cx = _x(i)
                bh = (vol / vol_max) * vol_h
                y0 = vol_top + vol_h - bh
                y1 = vol_top + vol_h
                target = vol_up if cl >= o else vol_dn
                target.extend(
                    [
                        Path.MoveTo(cx - half_v, y0),
                        Path.LineTo(cx + half_v, y0),
                        Path.LineTo(cx + half_v, y1),
                        Path.LineTo(cx - half_v, y1),
                        Path.Close(),
                    ]
                )
            for elems, col in ((vol_up, up_c), (vol_dn, dn_c)):
                if elems:
                    shapes.append(
                        Path(
                            elements=elems,
                            paint=ft.Paint(
                                color=ft.Colors.with_opacity(0.32, col),
                                style=ft.PaintingStyle.FILL,
                            ),
                        )
                    )

        # ── Candles (batched into up/down wick and body Paths) ──────────
        half_b = body_w / 2
        wick_up: list[Path.PathElement] = []
        wick_dn: list[Path.PathElement] = []
        body_up: list[Path.PathElement] = []
        body_dn: list[Path.PathElement] = []
        for i, (o, h, lo_v, cl, _vol) in enumerate(rows):
            cx = _x(i)
            is_up = cl >= o
            (wick_up if is_up else wick_dn).extend(
                [Path.MoveTo(cx, _y(h)), Path.LineTo(cx, _y(lo_v))]
            )
            y_top = _y(max(o, cl))
            y_bot = _y(min(o, cl))
            if y_bot - y_top < 1.0:
                y_bot = y_top + 1.0
            (body_up if is_up else body_dn).extend(
                [
                    Path.MoveTo(cx - half_b, y_top),
                    Path.LineTo(cx + half_b, y_top),
                    Path.LineTo(cx + half_b, y_bot),
                    Path.LineTo(cx - half_b, y_bot),
                    Path.Close(),
                ]
            )
        for elems, col in ((wick_up, up_c), (wick_dn, dn_c)):
            if elems:
                shapes.append(
                    Path(
                        elements=elems,
                        paint=ft.Paint(
                            color=col, stroke_width=1.0, style=ft.PaintingStyle.STROKE
                        ),
                    )
                )
        for elems, col in ((body_up, up_c), (body_dn, dn_c)):
            if elems:
                shapes.append(
                    Path(
                        elements=elems,
                        paint=ft.Paint(color=col, style=ft.PaintingStyle.FILL),
                    )
                )

        # ── MA overlays ─────────────────────────────────────────────────
        if fast_vals:
            shapes.extend(
                _ma_polyline_shapes(fast_vals, _x, _y, c.get("blue", "#2dd4bf"))
            )
        if slow_vals:
            shapes.extend(
                _ma_polyline_shapes(slow_vals, _x, _y, c.get("orange", "#fb923c"))
            )

        # ── Latest close pill (hidden when panned into past history) ────
        show_last_pill = e == total_n
        last_o, _lh, _ll, last_c, _lv = rows[-1]
        last_col = up_c if last_c >= last_o else dn_c
        last_y = max(pad_t, min(pad_t + price_h - 14, _y(last_c) - 8))

        # ── POC reference line ──────────────────────────────────────────
        if poc_v is not None and lo <= poc_v <= hi:
            py = _y(poc_v)
            poc_c = c.get("yellow", "#facc15")
            shapes.append(
                Path(
                    elements=[
                        Path.MoveTo(pad_l, py),
                        Path.LineTo(pad_l + chart_w, py),
                    ],
                    paint=ft.Paint(
                        color=ft.Colors.with_opacity(0.85, poc_c),
                        stroke_width=1.1,
                        style=ft.PaintingStyle.STROKE,
                        stroke_dash_pattern=[4, 3],
                    ),
                )
            )
            poc_top = py - 7
            if show_last_pill and abs(poc_top - last_y) < 16:
                if last_y - 16 >= pad_t:
                    poc_top = last_y - 16
                else:
                    poc_top = min(pad_t + price_h - 14, last_y + 18)
            labels.append(
                ft.Text(
                    "POC",
                    size=10,
                    weight=ft.FontWeight.BOLD,
                    color=poc_c,
                    left=pad_l + chart_w + 4,
                    top=poc_top,
                )
            )

        # ── Crossover markers (bull ▲ / bear ▼) ─────────────────────────
        if all_cross_indices:
            bull_elems: list[Path.PathElement] = []
            bear_elems: list[Path.PathElement] = []
            for raw_i, kind in all_cross_indices:
                if not (s <= raw_i < e):
                    continue
                idx = raw_i - s
                cx = _x(idx)
                if kind == "bull":
                    yt = _y(rows[idx][2]) + 4
                    bull_elems.extend(
                        [
                            Path.MoveTo(cx, yt),
                            Path.LineTo(cx - 4, yt + 6),
                            Path.LineTo(cx + 4, yt + 6),
                            Path.Close(),
                        ]
                    )
                else:
                    yb = _y(rows[idx][1]) - 4
                    bear_elems.extend(
                        [
                            Path.MoveTo(cx, yb),
                            Path.LineTo(cx - 4, yb - 6),
                            Path.LineTo(cx + 4, yb - 6),
                            Path.Close(),
                        ]
                    )
            for elems, col in ((bull_elems, up_c), (bear_elems, dn_c)):
                if elems:
                    shapes.append(
                        Path(
                            elements=elems,
                            paint=ft.Paint(color=col, style=ft.PaintingStyle.FILL),
                        )
                    )

        if show_last_pill:
            labels.append(
                ft.Container(
                    content=ft.Text(
                        f"{last_c:,.{price_decimals}f}",
                        size=10,
                        font_family=FONT_NUM,
                        weight=ft.FontWeight.BOLD,
                        color=c.get("on_accent", "#052e16")
                        if last_c >= last_o
                        else "#ffffff",
                    ),
                    bgcolor=last_col,
                    border_radius=RADIUS_SM,
                    padding=_padding_only(left=4, right=4, top=1, bottom=1),
                    left=pad_l + chart_w + 3,
                    top=last_y,
                )
            )

        # ── X-axis date ticks (start / mid / end) ───────────────────────
        for i, left_pos in (
            (0, pad_l),
            (n // 2, pad_l + chart_w / 2 - 22),
            (n - 1, pad_l + chart_w - 48),
        ):
            labels.append(
                ft.Text(
                    _fmt_date(idx_labels[i]),
                    size=10,
                    font_family=FONT_NUM,
                    color=faint_c,
                    left=max(pad_l, left_pos),
                    top=height - 16,
                )
            )
        return shapes, labels

    def _on_hover(e):
        now = time.monotonic()
        if now - hover_state["ts"] < 0.025:
            return
        pos = getattr(e, "local_position", None)
        lx = getattr(pos, "x", None) if pos is not None else None
        if lx is None:
            return
        rows = cur_view["rows"]
        n = len(rows)
        idx = crosshair_index(lx, pad_l, chart_w, n)
        if idx is None or idx == hover_state["idx"]:
            return
        hover_state["ts"] = now
        hover_state["idx"] = idx
        o, h, lo_v, cl, vol = rows[idx]
        d = _fmt_date(cur_view["idx_labels"][idx])
        parts = [
            f"{d}",
            f"O:{o:,.{price_decimals}f}",
            f"H:{h:,.{price_decimals}f}",
            f"L:{lo_v:,.{price_decimals}f}",
            f"C:{cl:,.{price_decimals}f}",
        ]
        if vol > 0:
            parts.append(f"V:{vol / 1e6:.2f}M" if vol >= 1e6 else f"V:{vol:,.0f}")
        fv = cur_view["fast_vals"][idx]
        sv = cur_view["slow_vals"][idx]
        if fv is not None:
            parts.append(f"{fast_label}:{fv:,.{price_decimals}f}")
        if sv is not None:
            parts.append(f"{slow_label}:{sv:,.{price_decimals}f}")
        hud_txt.value = " · ".join(parts)
        cross_v.left = pad_l + (idx + 0.5) * cur_view["step"]
        cross_v.visible = True
        hud_pill.visible = True
        try:
            cross_v.update()
            hud_pill.update()
        except Exception:
            pass

    def _on_exit(_e):
        hover_state["idx"] = -1
        cross_v.visible = False
        hud_pill.visible = False
        try:
            cross_v.update()
            hud_pill.update()
        except Exception:
            pass

    shapes, labels = _build_viewport()
    canvas = Canvas(width=width, height=height, shapes=shapes)
    content = ft.Stack(width=width, height=height)

    def _redraw():
        hover_state["idx"] = -1
        cross_v.visible = False
        hud_pill.visible = False
        new_shapes, new_labels = _build_viewport()
        canvas.shapes = new_shapes
        content.controls = [canvas, *new_labels, cross_v, hud_pill, hover_layer]
        try:
            content.update()
        except Exception:
            pass

    def _apply_zoom(zoom_in: bool, anchor_ratio: float = 0.5):
        ns, ne = zoom_viewport(
            vp["start"], vp["end"], total_n, zoom_in=zoom_in, anchor_ratio=anchor_ratio
        )
        if ns != vp["start"] or ne != vp["end"]:
            vp["start"], vp["end"] = ns, ne
            _redraw()

    def _reset_zoom(_e=None):
        if vp["start"] != init_start or vp["end"] != total_n:
            vp["start"], vp["end"] = init_start, total_n
            _redraw()

    def _on_scroll(e):
        now = time.monotonic()
        if now - vp["scroll_ts"] < 0.025:
            return
        delta = getattr(e, "scroll_delta", None)
        dy = getattr(delta, "y", 0.0) if delta is not None else 0.0
        if not dy:
            return
        pos = getattr(e, "local_position", None)
        lx = getattr(pos, "x", None) if pos is not None else None
        ratio = (
            max(0.0, min(1.0, (lx - pad_l) / chart_w))
            if lx is not None and chart_w > 0
            else 0.5
        )
        vp["scroll_ts"] = now
        _apply_zoom(dy < 0, ratio)

    def _on_drag_start(_e):
        vp["drag_acc"] = 0.0

    def _on_drag_update(e):
        ld = getattr(e, "local_delta", None)
        dx = getattr(ld, "x", None) if ld is not None else None
        if dx is None:
            dx = getattr(e, "primary_delta", 0.0) or 0.0
        step = cur_view["step"] or 1.0
        vp["drag_acc"] += float(dx)
        shift = int(round(-vp["drag_acc"] / step))
        if shift == 0:
            return
        vp["drag_acc"] += shift * step
        ns, ne = pan_viewport(vp["start"], vp["end"], total_n, shift)
        if ns != vp["start"] or ne != vp["end"]:
            vp["start"], vp["end"] = ns, ne
            _redraw()

    hover_layer = ft.GestureDetector(
        content=ft.Container(width=width, height=height),
        on_hover=_on_hover,
        on_exit=_on_exit,
        on_scroll=_on_scroll,
        on_horizontal_drag_start=_on_drag_start,
        on_horizontal_drag_update=_on_drag_update,
        on_double_tap=_reset_zoom,
    )
    content.controls = [canvas, *labels, cross_v, hud_pill, hover_layer]

    if controls_out is not None:
        controls_out["zoom_in"] = lambda _e=None: _apply_zoom(True, 0.5)
        controls_out["zoom_out"] = lambda _e=None: _apply_zoom(False, 0.5)
        controls_out["reset"] = _reset_zoom
    return ft.Container(
        content=content,
        bgcolor=c.get("card", "#13161c"),
        border_radius=RADIUS_LG,
        border=_border_all(1, c.get("border", "#222631")),
        padding=_padding_only(left=2, right=2, top=2, bottom=2),
    )


# ── Score Breakdown Bar Chart ───────────────────────────────────────


def build_score_breakdown(
    row: dict, c: dict, width: int = 300, height: int = 200
) -> ft.Container:
    """Clean rounded progress rows showing the 10 score categories."""
    items: list[ft.Control] = []
    track_bg = c.get("progress_bg", "#1f242e")
    dim_c = c.get("text_dim", "#a1a1aa")
    for name, key, max_score, role, _css in SCORE_CATS:
        score = row.get(key, 0) or 0
        color = c[role]
        ratio = min(max(score / max_score, 0.0), 1.0) if max_score > 0 else 0.0
        items.append(
            ft.Row(
                [
                    ft.Text(name, size=10, color=dim_c, width=68),
                    ft.ProgressBar(
                        value=ratio,
                        height=6,
                        color=color,
                        bgcolor=track_bg,
                        border_radius=3,
                        expand=True,
                    ),
                    ft.Text(
                        f"{score:.0f}/{max_score}",
                        size=10,
                        font_family=FONT_NUM,
                        weight=ft.FontWeight.W_600,
                        color=color if score > 0 else dim_c,
                        width=38,
                        text_align=ft.TextAlign.RIGHT,
                    ),
                ],
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            )
        )
    return ft.Container(
        content=ft.Column(items, spacing=7),
        bgcolor=c.get("card", "#13161c"),
        border_radius=RADIUS_LG,
        border=_border_all(1, c.get("border", "#222631")),
        padding=_padding_only(left=12, right=12, top=10, bottom=10),
        width=width,
    )
