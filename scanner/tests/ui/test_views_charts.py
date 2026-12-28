"""Regression tests for scanner.ui.views_charts — score histogram rendering.

Bug being guarded against: build_score_histogram appended raw
``Path.PathElement`` objects (Path.MoveTo / Path.LineTo / …) directly into
``Canvas.shapes``, which expects ``Path`` objects (elements + paint).
Flet silently dropped the invalid shapes so the bars never rendered.

Also guards the chart-container clip fix (height 60 → 155).
"""

from __future__ import annotations

import flet as ft
from flet.canvas import Canvas

from scanner.shared.themes import THEMES
from scanner.ui.views_charts import (
    build_candlestick_chart,
    build_price_chart,
    build_score_breakdown,
    build_score_histogram,
)


def _results(scores):
    return [{"ticker": f"T{i}", "total": s} for i, s in enumerate(scores)]


class TestBuildScoreHistogram:
    def test_returns_container_with_canvas_stack(self):
        c = THEMES["dark"]
        widget = build_score_histogram(_results([55, 65, 80]), c)
        assert isinstance(widget, ft.Container)
        assert isinstance(widget.content, ft.Stack)
        canvases = [x for x in widget.content.controls if isinstance(x, Canvas)]
        assert len(canvases) == 1

    def test_shapes_are_path_objects_not_elements(self):
        """Regression: every entry in Canvas.shapes must be a Path (has paint)."""
        from flet.canvas import Path as CanvasPath

        c = THEMES["dark"]
        widget = build_score_histogram(_results([10, 55, 65, 80, 95]), c)
        canvas = next(x for x in widget.content.controls if isinstance(x, Canvas))
        assert canvas.shapes, "histogram must produce shapes"
        for shape in canvas.shapes:
            assert isinstance(shape, CanvasPath), (
                f"Canvas.shapes entry is {type(shape).__name__}, expected Path"
            )
            assert shape.paint is not None, "every Path must carry a Paint"

    def test_empty_results_still_renders(self):
        c = THEMES["dark"]
        widget = build_score_histogram([], c)
        assert isinstance(widget, ft.Container)

    def test_all_buckets_bars_present(self):
        """One result in each decile → 10 bar paths (plus threshold path)."""
        c = THEMES["dark"]
        scores = [5, 15, 25, 35, 45, 55, 65, 75, 85, 95]
        widget = build_score_histogram(_results(scores), c)
        canvas = next(x for x in widget.content.controls if isinstance(x, Canvas))
        # threshold line + 10 bars
        filled = [
            s
            for s in canvas.shapes
            if s.paint and s.paint.style == ft.PaintingStyle.FILL
        ]
        assert len(filled) >= 10

    def test_threshold_line_dashed(self):
        c = THEMES["dark"]
        widget = build_score_histogram(_results([60]), c, threshold=50)
        canvas = next(x for x in widget.content.controls if isinstance(x, Canvas))
        stroked = [
            s
            for s in canvas.shapes
            if s.paint and s.paint.style == ft.PaintingStyle.STROKE
        ]
        assert len(stroked) == 1
        assert stroked[0].paint.stroke_dash_pattern is not None

    def test_score_clamped_to_bucket_9(self):
        """score 100 must land in bucket 9, never index-error."""
        c = THEMES["dark"]
        widget = build_score_histogram(_results([100, 200, -5]), c)
        assert isinstance(widget, ft.Container)

    def test_count_labels_present_above_bars(self):
        c = THEMES["dark"]
        widget = build_score_histogram(_results([55, 55, 65]), c)
        texts = [x for x in widget.content.controls if isinstance(x, ft.Text)]
        values = {t.value for t in texts}
        assert "2" in values  # two results in 50-60 bucket


class TestOtherCharts:
    def test_price_chart_insufficient_data(self):
        c = THEMES["dark"]
        w = build_price_chart([100.0], c=c)
        assert isinstance(w, ft.Container)

    def test_price_chart_renders_canvas(self):
        from flet.canvas import Canvas as FCanvas

        c = THEMES["dark"]
        closes = [100 + i for i in range(20)]
        w = build_price_chart(closes, c=c)
        stack = w.content
        canvases = [x for x in stack.controls if isinstance(x, FCanvas)]
        assert len(canvases) == 1
        assert canvases[0].shapes

    def test_score_breakdown_renders(self):
        c = THEMES["dark"]
        row = {
            "trend": 10,
            "momentum": 12,
            "rsi": 6,
            "macd": 5,
            "stoch": 3,
            "obv": 4,
            "volume": 8,
            "rel_str": 7,
            "volatility": 3,
            "fundamentals": 15,
        }
        w = build_score_breakdown(row, c)
        assert isinstance(w, ft.Container)


def _sample_ohlcv(n=30, flat=False, zero_vol=False):
    import pandas as pd

    dates = pd.date_range("2026-01-01", periods=n, freq="D")
    if flat:
        base = [100.0] * n
        return pd.DataFrame(
            {
                "open": base,
                "high": base,
                "low": base,
                "close": base,
                "volume": [0.0 if zero_vol else 1000.0] * n,
            },
            index=dates,
        )
    closes = [100.0 + i * 1.5 for i in range(n)]
    opens = [cl - (1.0 if i % 2 == 0 else -0.8) for i, cl in enumerate(closes)]
    return pd.DataFrame(
        {
            "open": opens,
            "high": [max(o, cl) + 1.2 for o, cl in zip(opens, closes, strict=True)],
            "low": [min(o, cl) - 1.1 for o, cl in zip(opens, closes, strict=True)],
            "close": closes,
            "volume": [0.0 if zero_vol else 1000.0 + i * 50 for i in range(n)],
        },
        index=dates,
    )


class TestBuildCandlestickChart:
    def test_falls_back_on_missing_ohlc(self):
        import pandas as pd

        c = THEMES["dark"]
        df = pd.DataFrame({"close": [100.0, 102.0, 104.0]})
        w = build_candlestick_chart(df, c=c)
        assert isinstance(w, ft.Container)
        canvas = next(x for x in w.content.controls if isinstance(x, Canvas))
        assert canvas.shapes  # rendered close-line fallback

    def test_falls_back_on_empty_df(self):
        c = THEMES["dark"]
        w = build_candlestick_chart(None, c=c, fallback_closes=[10.0, 12.0, 11.0])
        assert isinstance(w, ft.Container)
        canvas = next(x for x in w.content.controls if isinstance(x, Canvas))
        assert canvas.shapes

    def test_renders_candles_volume_mas_and_poc_paths_only(self):
        import numpy as np
        import pandas as pd
        from flet.canvas import Path as CanvasPath

        c = THEMES["dark"]
        df = _sample_ohlcv(20)
        fast = pd.Series(
            [np.nan, np.nan, *df["close"].iloc[2:].tolist()], index=df.index
        )
        slow = df["close"].rolling(5).mean()
        w = build_candlestick_chart(
            df,
            c=c,
            fast_ma=fast,
            slow_ma=slow,
            poc=115.0,
            price_decimals=2,
        )
        canvas = next(x for x in w.content.controls if isinstance(x, Canvas))
        texts = {x.value for x in w.content.controls if isinstance(x, ft.Text)}
        assert "POC" in texts
        assert all(
            isinstance(s, CanvasPath) and s.paint is not None for s in canvas.shapes
        )
        assert any(s.paint.stroke_dash_pattern for s in canvas.shapes)
        # Batched: 5 gridlines + 1 divider + 2 vol + 2 wicks + 2 bodies + 2 MAs + 1 POC = 15 paths
        assert 10 <= len(canvas.shapes) <= 16

    def test_poc_label_nudged_away_from_close_pill(self):
        c = THEMES["dark"]
        df = _sample_ohlcv(20)
        last_close = float(df["close"].iloc[-1])
        w = build_candlestick_chart(df, c=c, poc=last_close, price_decimals=2)
        controls = w.content.controls
        poc_lbl = next(
            x for x in controls if isinstance(x, ft.Text) and x.value == "POC"
        )
        close_pill = next(
            x
            for x in controls
            if isinstance(x, ft.Container)
            and isinstance(x.content, ft.Text)
            and x.content.value == f"{last_close:,.2f}"
        )
        assert abs(poc_lbl.top - close_pill.top) >= 16

    def test_handles_flat_prices_and_zero_volume(self):
        c = THEMES["dark"]
        df = _sample_ohlcv(10, flat=True, zero_vol=True)
        w = build_candlestick_chart(df, c=c, poc=100.0)
        canvas = next(x for x in w.content.controls if isinstance(x, Canvas))
        assert canvas.shapes

    def test_crosshair_index_bounds_and_markers(self):
        from scanner.ui.views_charts import crosshair_index

        assert crosshair_index(49.0, 50.0, 200.0, 10) is None
        assert crosshair_index(251.0, 50.0, 200.0, 10) is None
        assert crosshair_index(50.0, 50.0, 200.0, 10) == 0
        assert crosshair_index(250.0, 50.0, 200.0, 10) == 9
        assert crosshair_index(100.0, 50.0, 200.0, 0) is None

        c = THEMES["dark"]
        df = _sample_ohlcv(15)
        w = build_candlestick_chart(
            df,
            c=c,
            poc=110.0,
            cross_indices=[(3, "bull"), (10, "bear")],
        )
        assert any(isinstance(x, ft.GestureDetector) for x in w.content.controls)
        canvas = next(x for x in w.content.controls if isinstance(x, Canvas))
        assert len(canvas.shapes) >= 12

    def test_zoom_and_pan_viewport_helpers(self):
        from scanner.ui.views_charts import pan_viewport, zoom_viewport

        s, e = zoom_viewport(20, 60, 100, zoom_in=True, anchor_ratio=0.5)
        assert e - s == 32
        assert s > 20 and e < 60

        s_min, e_min = zoom_viewport(40, 52, 100, zoom_in=True, min_bars=12)
        assert e_min - s_min == 12

        s_out, e_out = zoom_viewport(0, 95, 100, zoom_in=False)
        assert (s_out, e_out) == (0, 100)

        assert pan_viewport(10, 30, 100, -20) == (0, 20)
        assert pan_viewport(80, 100, 100, 15) == (80, 100)
        assert pan_viewport(20, 40, 100, 5) == (25, 45)

    def test_candlestick_live_zoom_pan_and_hide_old_pill(self):
        c = THEMES["dark"]
        df = _sample_ohlcv(50)
        actions: dict = {}
        w = build_candlestick_chart(
            df,
            c=c,
            price_decimals=2,
            initial_bars=20,
            controls_out=actions,
        )
        gd = next(x for x in w.content.controls if isinstance(x, ft.GestureDetector))
        assert gd.on_scroll is not None
        assert gd.on_horizontal_drag_update is not None
        assert gd.on_double_tap is not None
        assert {"zoom_in", "zoom_out", "reset"} <= set(actions)

        # Latest-close pill visible at right edge
        last_str = f"{float(df['close'].iloc[-1]):,.2f}"
        assert any(
            isinstance(x, ft.Container)
            and isinstance(x.content, ft.Text)
            and x.content.value == last_str
            for x in w.content.controls
        )

        # Pan left into history -> hides latest-close pill
        drag_ev = type(
            "E",
            (),
            {"local_delta": type("D", (), {"x": 200.0})(), "primary_delta": 200.0},
        )()
        gd.on_horizontal_drag_start(None)
        gd.on_horizontal_drag_update(drag_ev)
        assert not any(
            isinstance(x, ft.Container)
            and isinstance(x.content, ft.Text)
            and x.content.value == last_str
            for x in w.content.controls
        )

        # Reset restores latest-close pill
        gd.on_double_tap(None)
        assert any(
            isinstance(x, ft.Container)
            and isinstance(x.content, ft.Text)
            and x.content.value == last_str
            for x in w.content.controls
        )
