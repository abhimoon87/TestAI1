"""
10-category scoring engine, derived from the HMAxEMA Swing Trading
System Pine Script (reference file: HMA_EMA_Swing_Strategy_v2.pine).

Category caps are kept identical to the Pine v2 indicator, total = 100:

    Trend 15 | Momentum 15 | RSI 8 | MACD 7 | Stochastic 5 | OBV 5 |
    Volume 10 | Rel. strength 10 | Volatility 5 | Fundamentals 20

Pine-vs-Python parity, per category:

  Exact match (same formulas / points):
    - Momentum (1M/3M gradient with negative clamp)
    - RSI (peak at 55, band 40-70)
    - MACD (positive histogram + rising histogram)
    - Stochastic (healthy 20-80 band)
    - OBV (above OBV-MA + rising OBV)
    - Volatility (ATR% bands -> Medium/Low scores)
    - Fundamentals thresholds (P/E < 15 / < 25; EPS > 20 % / > 0 %;
      revenue > 15 % / > 0 %; ROE > 20 % / > 10 %) — same points,
      different data source (provider chain instead of TradingView
      financials; category scores 0 when fundamentals are unavailable)

  Intentional extensions (weights still capped at the Pine max):
    - Trend: Pine v2 sums close-vs-slow (10), fast-vs-slow (5) and
      ADX > 25 (2). The Python scorer re-weights the MA stack and adds
      volume-profile POC participation + crossover-recentness points,
      all under the same 15-point cap.
    - Relative strength: Pine v2 compares the stock against an index
      AND NIFTY (two request.security legs). Python fetches a single
      index (settings['index_symbol']) and approximates the second
      leg with absolute positive momentum; without index data both
      legs are proxied from 1M/3M price change.
    - Volume: Pine v2 only rewards a single-bar volume print above
      the volume MA / 1.2x / 50-bar average. The Python scorer blends
      the last-bar check with a 5-bar participation average, so a
      sustained move that accumulated volume over the breakout week
      is not zeroed out by one quiet closing day (still capped at 10).
    - Sideways: the Pine sideways test is "any one of ADX / Choppiness /
      slope". The Python scorer is direction-aware: a strong directional
      move (|1M change| >= 5%) requires two independent sideways
      evidences (weak ADX plus chop or flat slope) before it is
      classified as sideways, so strong rallies are not mislabelled
      choppy by the Choppiness index alone.

  Metadata only (never changes the total):
    - weekly HMA(40) x EMA(50) higher-timeframe state
    - sideways (ADX / Choppiness / slope) flags
    - combined-rating labels and entry-signal flags

Refactored into composable helpers:
  - detect_crossover() — shared MA crossover detection (used by filter & scorer)
  - _compute_indicators() — compute all core indicators at once
  - _compute_weekly_hma() — weekly higher-timeframe HMA crossover
  - _compute_sideways() — ADX / Choppiness / Slope sideways filter
  - _score_trend .. _score_fundamentals — per-category scoring (10 total)
  - compute_scores() — orchestrator that composes the above
"""

from __future__ import annotations

__all__ = [
    "bullish_candle",
    "bullish_candle_pattern",
    "check_filter",
    "check_hp_freshness",
    "check_hp_volume",
    "compute_scores",
    "detect_crossover",
    "get_direction",
    "get_ma",
    "is_hp_gate_active",
    "score_bar",
    "to_weekly",
]

import logging
import math
import threading

logger = logging.getLogger(__name__)

from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from ..shared.indicators import (
    adx,
    atr,
    ema,
    hull_ma,
    kama,
    macd,
    obv,
    price_change,
    rsi,
    sma,
    stochastic,
    volume_profile_poc,
    vwma,
)
from ..shared.trace import trace

if TYPE_CHECKING:
    from .settings_store import ScannerSettings

# ══════════════════════════════════════════════════════════════════════════════
# MOVING AVERAGE SELECTOR
# ══════════════════════════════════════════════════════════════════════════════


def get_ma(
    ma_type: str, src: pd.Series, length: int, volume: pd.Series | None = None
) -> pd.Series:
    """Universal MA selector matching the Pine Script get_ma function."""
    if ma_type == "HMA":
        return hull_ma(src, length)
    if ma_type == "EMA":
        return ema(src, length)
    if ma_type == "SMA":
        return sma(src, length)
    if ma_type == "KAMA":
        return kama(src, length)
    if ma_type == "VWMA":
        if volume is not None and not volume.empty:
            return vwma(src, volume, length)
        return ema(src, length)  # fallback if no volume
    return ema(src, length)


# ══════════════════════════════════════════════════════════════════════════════
# WEEKLY RESAMPLE
# ══════════════════════════════════════════════════════════════════════════════

_WEEKLY_CACHE: dict[int, tuple[pd.DataFrame, pd.DataFrame]] = {}
_WEEKLY_CACHE_MAX = 2048
_WEEKLY_CACHE_LOCK = threading.Lock()


def _weekly_cache_key(df: pd.DataFrame) -> int:
    """Content-based cache key — survives copies and attrs mutation."""
    try:
        return hash(df["close"].values.tobytes())
    except Exception:
        logger.info("Weekly cache key computation failed, using id()", exc_info=True)
        return id(df)


def to_weekly(df: pd.DataFrame) -> pd.DataFrame | None:
    """
    Resample an OHLCV DataFrame to weekly bars.

    Used to evaluate the higher-timeframe (weekly) entry condition
    independently of the analysis timeframe of the scan. If the data is
    already weekly (or cannot be resampled), it is returned as-is / None.

    The result is cached per caller DataFrame so repeated calls on the same
    data (e.g. Phase-1 and Phase-2 scoring) skip the expensive
    copy-resample.  The cache key is based on the close column content, so
    copies of the same DataFrame share the cache.  The cache is bounded;
    when full it is cleared and recomputed on demand.
    """
    if df is None or df.empty or "close" not in df.columns:
        return None
    if not isinstance(df.index, pd.DatetimeIndex):
        return None

    key = _weekly_cache_key(df)
    with _WEEKLY_CACHE_LOCK:
        entry = _WEEKLY_CACHE.get(key)
    if entry is not None:
        return entry[1]

    d = df.copy()
    if d.index.tz is not None:
        try:
            from ..shared.market import profile

            d.index = d.index.tz_convert(profile().timezone).tz_localize(None)
        except Exception:
            logger.info(
                "Timezone conversion failed, falling back to localize", exc_info=True
            )
            d.index = d.index.tz_localize(None)
    agg = {}
    for col in ["open", "high", "low", "close"]:
        if col in d.columns:
            agg[col] = {"open": "first", "high": "max", "low": "min", "close": "last"}[
                col
            ]
    if "volume" in df.columns:
        agg["volume"] = "sum"
    if not agg:
        return None
    resampled = d.resample("W").agg(agg)
    subset = ["close"] if "close" in resampled.columns else None
    resampled = resampled.dropna(subset=subset)
    result = resampled if not resampled.empty else None
    if result is not None:
        with _WEEKLY_CACHE_LOCK:
            if len(_WEEKLY_CACHE) >= _WEEKLY_CACHE_MAX:
                _WEEKLY_CACHE.clear()
            _WEEKLY_CACHE[key] = (df, result)
    return result


# ══════════════════════════════════════════════════════════════════════════════
# SHARED CROSSOVER DETECTION
# ══════════════════════════════════════════════════════════════════════════════


def detect_crossover(
    fast_ma: pd.Series,
    slow_ma: pd.Series,
    lookback: int = 20,
    *,
    bearish: bool = False,
) -> dict:
    """
    Detect MA crossovers within the last *lookback* bars.

    By default detects bullish crossovers (fast MA crossing above slow MA).
    Set ``bearish=True`` to detect bearish crossovers (fast crossing below).

    Returns:
        {
            "crossed": bool,           # any matching crossover found
            "bars_ago": int,           # bars since most recent crossover (-1 if none)
            "level": float | None,     # slow MA value at crossover point
            "count": int,              # total crossovers in lookback window
            "dates": list[int],        # bar offsets of all crossovers (1 = most recent)
        }
    """
    result = {"crossed": False, "bars_ago": -1, "level": None, "count": 0, "dates": []}

    lb = min(lookback, len(fast_ma) - 1)
    for i in range(1, lb + 1):
        ic, ip = -i, -i - 1
        if ip < -len(fast_ma):
            break
        fc, fp = fast_ma.iloc[ic], fast_ma.iloc[ip]
        sc, sp = slow_ma.iloc[ic], slow_ma.iloc[ip]
        if any(map(np.isnan, (fc, fp, sc, sp))):
            continue
        crossed_cond = (fc < sc and fp >= sp) if bearish else (fc > sc and fp <= sp)
        if crossed_cond:
            result["count"] += 1
            result["dates"].append(i)
            if not result["crossed"]:
                result["crossed"] = True
                result["bars_ago"] = i
                result["level"] = float(sc)

    return result


def is_hp_gate_active(settings: dict | None) -> bool:
    """Return True if high-probability entry gates should be enforced."""
    if settings is None:
        return False
    entry_mode = settings.get("entry_mode", "classic")
    return entry_mode == "high_probability" or (
        entry_mode == "custom"
        and (
            settings.get("hp_freshness_max_bars", 0) > 0
            or settings.get("hp_counter_signal_penalty", False)
            or settings.get("hp_volume_confirmation", False)
        )
    )


def check_hp_freshness(xo: dict, settings: dict | None) -> bool:
    """Return True if the crossover passes the freshness gate (or gate is off)."""
    if settings is None or not is_hp_gate_active(settings):
        return True
    max_bars = settings.get("hp_freshness_max_bars", 2)
    return max_bars <= 0 or xo["bars_ago"] <= max_bars


def check_hp_volume(volume, xo: dict, settings: dict | None) -> bool:
    """Return True if the crossover bar has sufficient volume (or gate is off)."""
    if settings is None or not is_hp_gate_active(settings):
        return True
    if not settings.get("hp_volume_confirmation", True):
        return True
    vol_ma_len = settings.get("vol_ma_len", 20)
    bars_ago = xo["bars_ago"]
    if bars_ago >= len(volume):
        return True
    vol_idx = -bars_ago if bars_ago > 0 else -1
    vol_at_xo = volume.iloc[vol_idx]
    vol_ma_val = volume.rolling(vol_ma_len).mean().iloc[vol_idx]
    if np.isnan(vol_ma_val):
        return True
    return vol_at_xo >= vol_ma_val * 0.8


# ══════════════════════════════════════════════════════════════════════════════
# MODEL 1: STOCK FILTER
# ══════════════════════════════════════════════════════════════════════════════


def check_filter(
    df: pd.DataFrame,
    fast_ma_type: str = "HMA",
    fast_ma_len: int = 40,
    slow_ma_type: str = "EMA",
    slow_ma_len: int = 50,
    crossover_lookback: int = 20,
    settings: dict | None = None,
    direction: str = "bull",
) -> dict | None:
    """
    Model 1 — Stock Filter.

    Checks for a recent MA crossover on the given OHLCV data according to
    ``direction``: ``"bull"`` (fast above slow), ``"bear"`` (fast below slow),
    or ``"both"`` (either crossover within ``crossover_lookback`` bars).

    Returns:
        dict with filter metadata if the crossover condition is met,
        or None if the stock is filtered out.
    """
    if df is None or df.empty:
        return None

    n = len(df)
    min_bars = max(fast_ma_len, slow_ma_len) + crossover_lookback + 10
    if n < min_bars:
        return None

    close = df["close"]
    volume = df["volume"]

    fast_ma = get_ma(fast_ma_type, close, fast_ma_len, volume)
    slow_ma = get_ma(slow_ma_type, close, slow_ma_len, volume)

    if np.isnan(fast_ma.iloc[-1]) or np.isnan(slow_ma.iloc[-1]):
        return None

    _empty = {"crossed": False, "bars_ago": -1, "level": None}
    xo_bull = (
        detect_crossover(fast_ma, slow_ma, crossover_lookback)
        if direction in ("bull", "both")
        else _empty
    )
    xo_bear = (
        detect_crossover(fast_ma, slow_ma, crossover_lookback, bearish=True)
        if direction in ("bear", "both")
        else _empty
    )
    bull_ok = xo_bull["crossed"] and check_hp_freshness(xo_bull, settings) and check_hp_volume(volume, xo_bull, settings)
    bear_ok = xo_bear["crossed"]
    if not bull_ok and not bear_ok:
        return None
    if bull_ok and bear_ok:
        crossover_dir = "bull" if xo_bull["bars_ago"] <= xo_bear["bars_ago"] else "bear"
    else:
        crossover_dir = "bull" if bull_ok else "bear"

    return {
        "ma_crossed_above": bool(bull_ok),
        "ma_crossed_below": bool(bear_ok),
        "crossover_dir": crossover_dir,
        "crossover_level": xo_bull["level"] if bull_ok else xo_bear["level"],
        "crossover_bars_ago": (
            xo_bull["bars_ago"] if bull_ok else xo_bear["bars_ago"]
        ),
        "bear_crossover_bars_ago": xo_bear["bars_ago"] if bear_ok else -1,
        "bear_crossover_level": xo_bear["level"] if bear_ok else None,
        "ma_bullish": bool(fast_ma.iloc[-1] > slow_ma.iloc[-1]),
        "close": float(close.iloc[-1]),
        "fast_ma": float(fast_ma.iloc[-1]),
        "slow_ma": float(slow_ma.iloc[-1]),
    }


# ══════════════════════════════════════════════════════════════════════════════
# MODEL 2: BULLISH / BEARISH
# ══════════════════════════════════════════════════════════════════════════════


def get_direction(filter_result: dict | None) -> str | None:
    """
    Model 2 — Bullish / Bearish classification.

    Args:
        filter_result: Output dict from check_filter().

    Returns:
        "Bull" if Fast MA crossed above Slow MA (bullish crossover),
        "Bear" if Fast MA crossed below Slow MA (bearish crossover).
    """
    if filter_result is None:
        return None
    return "Bull" if filter_result["ma_bullish"] else "Bear"


def bullish_candle_pattern(df: pd.DataFrame) -> str | None:
    """
    Bullish candlestick confirmation on the latest bar(s).

    Single-bar: "doji" (body <= 10% of the bar's range), "hammer"
    (lower shadow >= 2x body, upper shadow <= body).
    Multi-bar: "engulfing" (prior red, latest green covering its body),
    "piercing" (prior red, latest green opening below prior close and
    closing above the prior body's midpoint), "morning_star" (red bar,
    small-body star, green close above the red bar's midpoint),
    "three_white_soldiers" (three rising green bars, each opening inside
    the prior body). Degenerate bars (NaN, h<=l, fewer than 2 rows)
    return None.
    """
    if df is None or len(df) < 2:
        return None
    try:
        o, h, l, cl = (float(df[k].iloc[-1]) for k in ("open", "high", "low", "close"))
        prev_o, prev_c = float(df["open"].iloc[-2]), float(df["close"].iloc[-2])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if any(map(math.isnan, (o, h, l, cl, prev_o, prev_c))):
        return None

    body = abs(cl - o)
    if h <= l:
        return None

    # Doji: negligible body relative to range — indecision / reversal hint.
    if body <= 0.10 * (h - l):
        return "doji"

    prev_red = prev_c < prev_o
    green = cl > o

    # Bullish engulfing: prior red bar, latest green bar covering its body.
    if prev_red and green and o <= prev_c and cl >= prev_o:
        return "engulfing"

    # Piercing: prior red, latest green opens below prior close, closes
    # above the prior body's midpoint but below its open.
    if prev_red and green and o < prev_c and cl > (prev_o + prev_c) / 2 and cl < prev_o:
        return "piercing"

    # Hammer: long lower shadow, small/no upper shadow.
    lower = min(o, cl) - l
    upper = h - max(o, cl)
    if lower >= 2 * body and upper <= body:
        return "hammer"

    if len(df) < 3:
        return None
    try:
        o_a, c_a = float(df["open"].iloc[-3]), float(df["close"].iloc[-3])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if math.isnan(o_a) or math.isnan(c_a):
        return None

    # Morning star: red bar, small-body star, latest green closing above
    # the red bar's midpoint.
    if (
        c_a < o_a
        and abs(prev_o - prev_c) <= 0.5 * abs(o_a - c_a)
        and green
        and cl > (o_a + c_a) / 2
    ):
        return "morning_star"

    # Three white soldiers: three rising green bars, each opening inside
    # the prior bar's body.
    if (
        c_a > o_a
        and prev_c > prev_o
        and green
        and o_a < prev_o < c_a
        and prev_o < o < prev_c
        and c_a < prev_c < cl
    ):
        return "three_white_soldiers"

    return None


def bullish_candle(
    df: pd.DataFrame,
    *,
    require_green: bool = False,
    require_pattern: bool = False,
) -> bool:
    """Latest-bar bullish confirmation for the "Bullish + Candle" filter.

    By default, True for any green candle (close > open) OR a recognized
    bullish pattern. Set ``require_green=True`` to reject red-bodied hammers
    or non-green dojis, and ``require_pattern=True`` to require one of the
    recognized patterns rather than a bare green bar. Degenerate/NaN bars are False.
    """
    if df is None or len(df) < 1:
        return False
    try:
        green = float(df["close"].iloc[-1]) > float(df["open"].iloc[-1])
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    if require_green and not green:
        return False
    if bullish_candle_pattern(df) is not None:
        return True
    return False if require_pattern else green


# ══════════════════════════════════════════════════════════════════════════════
# INDICATOR COMPUTATION (shared by scoring pipeline)
# ══════════════════════════════════════════════════════════════════════════════


def _compute_indicators(df: pd.DataFrame, settings: dict) -> dict:
    """
    Compute all core technical indicators for a stock.

    Returns a dict of Series and scalar values used downstream by scoring
    functions and the main compute_scores orchestrator.
    """
    close = df["close"]
    high = df["high"]
    low = df["low"]
    volume = df["volume"]

    fast_ma_type = settings.get("fast_ma_type", "HMA")
    fast_ma_len = settings.get("fast_ma_len", 40)
    slow_ma_type = settings.get("slow_ma_type", "EMA")
    slow_ma_len = settings.get("slow_ma_len", 50)
    rsi_len = settings.get("rsi_len", 14)
    vol_ma_len = settings.get("vol_ma_len", 20)
    atr_len = settings.get("atr_len", 14)
    adx_len = settings.get("adx_len", 14)

    fast_ma = get_ma(fast_ma_type, close, fast_ma_len, volume)
    slow_ma = get_ma(slow_ma_type, close, slow_ma_len, volume)
    rsi_val = rsi(close, rsi_len)
    _, _, macd_hist = macd(close)
    stoch_k = stochastic(high, low, close)
    obv_val = obv(close, volume)
    obv_ma = sma(obv_val, 20)
    vol_ma = sma(volume, vol_ma_len)
    atr_val = atr(high, low, close, atr_len)
    adx_val = adx(high, low, close, adx_len)

    return {
        "close": close,
        "high": high,
        "low": low,
        "volume": volume,
        "fast_ma": fast_ma,
        "slow_ma": slow_ma,
        "rsi_val": rsi_val,
        "macd_hist": macd_hist,
        "stoch_k": stoch_k,
        "obv_val": obv_val,
        "obv_ma": obv_ma,
        "vol_ma": vol_ma,
        "atr_val": atr_val,
        "adx_val": adx_val,
    }


def _last_values(ind: dict) -> dict:
    """
    Extract the last-bar values from computed indicators into a flat dict
    (the ``curr`` dict used by all scoring functions).
    """
    close = ind["close"]
    n = len(close)

    # Price changes (adaptive to data frequency)
    if n >= 100:  # Daily data (~250 bars/year)
        pc1m_period, pc3m_period = 21, 63
    elif n >= 40:  # Weekly data (~52 bars/year)
        pc1m_period, pc3m_period = 4, 13
    else:  # Monthly data (~12 bars/year)
        pc1m_period, pc3m_period = 1, 3

    return {
        "close": close.iloc[-1],
        "fast_ma": ind["fast_ma"].iloc[-1],
        "slow_ma": ind["slow_ma"].iloc[-1],
        "rsi": ind["rsi_val"].iloc[-1],
        "macd_hist": ind["macd_hist"].iloc[-1],
        "macd_hist_prev": ind["macd_hist"].iloc[-2]
        if len(ind["macd_hist"]) > 1
        else np.nan,
        "stoch_k": ind["stoch_k"].iloc[-1],
        "obv": ind["obv_val"].iloc[-1],
        "obv_prev": ind["obv_val"].iloc[-2] if len(ind["obv_val"]) > 1 else np.nan,
        "obv_ma": ind["obv_ma"].iloc[-1],
        "volume": ind["volume"].iloc[-1],
        "vol_ma": ind["vol_ma"].iloc[-1],
        "atr": ind["atr_val"].iloc[-1],
        "adx": ind["adx_val"].iloc[-1],
        "pc1m": price_change(close, pc1m_period).iloc[-1],
        "pc3m": price_change(close, pc3m_period).iloc[-1],
    }


# ══════════════════════════════════════════════════════════════════════════════
# WEEKLY HMA HIGHER-TIMEFRAME CHECK
# ══════════════════════════════════════════════════════════════════════════════


def _compute_weekly_hma(df: pd.DataFrame) -> dict:
    """
    Evaluate the weekly higher-timeframe crossover, HMA(40) x EMA(50).

    Matches the Pine v2 file's trigger: weekly HMA(fastMALen=40) crossing
    weekly EMA(slowMALen=50), evaluated as-of the last confirmed weekly bar.
    The old 44/50 constants predated the Pine file's weekly-trigger design.

    Returns:
        {"bull": bool, "cross": bool, "cross_bars_ago": int}
    """
    result = {"bull": False, "cross": False, "cross_bars_ago": -1}

    weekly_df = to_weekly(df)
    if weekly_df is None or len(weekly_df) < 2:
        return result

    w_close = weekly_df["close"]
    w_hma = hull_ma(w_close, 40)
    w_ema = ema(w_close, 50)

    if not np.isnan(w_hma.iloc[-1]) and not np.isnan(w_ema.iloc[-1]):
        result["bull"] = w_hma.iloc[-1] > w_ema.iloc[-1]

    xo = detect_crossover(w_hma, w_ema, lookback=12)
    if xo["crossed"]:
        result["cross"] = True
        result["cross_bars_ago"] = xo["bars_ago"]

    return result


# ══════════════════════════════════════════════════════════════════════════════
# SIDEWAYS FILTER (ADX + Choppiness + Slope)
# ══════════════════════════════════════════════════════════════════════════════


def _compute_sideways(df: pd.DataFrame, adx_val: pd.Series, settings: dict) -> dict:
    """
    Compute sideways / choppy market detection.

    Direction-aware: a strong directional move (|1M change| >= 5%) needs
    two independent sideways evidences (weak ADX plus chop *or* a flat
    MA slope) before the stock is classified sideways; otherwise a single
    trigger (as in the Pine reference) is enough. This stops strong
    rallies from being mislabelled choppy by the Choppiness index alone.

    Returns:
        {"is_sideways": bool, "reasons": list[str]}
    """
    close = df["close"]
    high = df["high"]
    low = df["low"]
    volume = df["volume"]

    adx_threshold = settings.get("adx_threshold", 20.0)
    chop_len = settings.get("chop_len", 14)
    chop_threshold = settings.get("chop_threshold", 61.8)
    slope_ma_type = settings.get("slope_ma_type", "EMA")
    slope_ma_len = settings.get("slope_ma_len", 50)
    slope_lookback = settings.get("slope_lookback", 10)
    flat_threshold = settings.get("flat_threshold", 0.5)
    strong_move_pct = settings.get("sideways_strong_move_pct", 5.0)

    # ADX filter
    adx_last = adx_val.iloc[-1]
    is_sideways_adx = adx_last < adx_threshold if not np.isnan(adx_last) else False

    # Choppiness filter
    atr1 = atr(high, low, close, 1)
    chop_sum = atr1.rolling(chop_len).sum()
    chop_range = high.rolling(chop_len).max() - low.rolling(chop_len).min()
    chop_safe_range = chop_range.replace(0, np.nan)
    chop_log_len = math.log10(max(chop_len, 2))
    chop_val = 100 * np.log10(chop_sum / chop_safe_range) / chop_log_len
    is_sideways_chop = (
        chop_val.iloc[-1] > chop_threshold if not np.isnan(chop_val.iloc[-1]) else False
    )

    # Slope filter
    selected_ma = get_ma(slope_ma_type, close, slope_ma_len, volume)
    if len(selected_ma) > slope_lookback and selected_ma.iloc[-1 - slope_lookback] != 0:
        ma_slope_pct = (
            abs(
                (selected_ma.iloc[-1] - selected_ma.iloc[-1 - slope_lookback])
                / selected_ma.iloc[-1 - slope_lookback]
            )
            * 100
        )
    else:
        ma_slope_pct = 0.0
    is_sideways_slope = ma_slope_pct < flat_threshold

    # Direction-awareness: a strong 1M move overrides the single-trigger rule
    lookback = 21 if len(close) >= 100 else (4 if len(close) >= 40 else 1)
    pc1m = price_change(close, min(lookback, len(close) - 2)).iloc[-1]
    strong_move = not np.isnan(pc1m) and abs(pc1m) >= strong_move_pct

    if strong_move:
        is_sideways = is_sideways_adx and (is_sideways_chop or is_sideways_slope)
    else:
        is_sideways = is_sideways_adx or is_sideways_chop or is_sideways_slope

    reasons = []
    if is_sideways_adx:
        reasons.append("ADX")
    if is_sideways_chop:
        reasons.append("Chop")
    if is_sideways_slope:
        reasons.append("Slope")
    if not is_sideways and reasons and strong_move:
        # Strong move overrode the flag — keep the reasons honest
        reasons = []

    return {"is_sideways": is_sideways, "reasons": reasons}


# ══════════════════════════════════════════════════════════════════════════════
# PER-CATEGORY SCORING FUNCTIONS
# ══════════════════════════════════════════════════════════════════════════════


def _score_trend(curr: dict) -> float:
    """Category 1: TREND (max 15 pts)."""
    s = 0.0
    if curr["ma_bullish"]:
        s += 4.0
    if curr["above_poc"]:
        s += 2.5
    if curr["close_above_both_ma"]:
        s += 2.5
    elif curr["close"] > curr["slow_ma"]:
        s += 1.0
    if curr["ma_crossed_above"]:
        bars = curr["crossover_bars_ago"]
        if bars <= 1:
            s += 3.0
        elif bars <= 2:
            s += 2.0
        elif bars <= 3:
            s += 1.0
        elif bars <= 4:
            s += 0.5
        else:
            s += 0.25
    if not np.isnan(curr["adx"]) and curr["adx"] > 25:
        s += 2.0
    return min(s, 15.0)


def _score_momentum(curr: dict) -> float:
    """Category 2: MOMENTUM (max 15 pts)."""
    s = 0.0
    if not np.isnan(curr["pc1m"]):
        if curr["pc1m"] > 0:
            s += min(7.0, 7.0 * (curr["pc1m"] / 5.0))
        else:
            s += max(-3.0, min(0.0, 7.0 * (curr["pc1m"] / 10.0)))
    if not np.isnan(curr["pc3m"]):
        if curr["pc3m"] > 0:
            s += min(8.0, 8.0 * (curr["pc3m"] / 10.0))
        else:
            s += max(-4.0, min(0.0, 8.0 * (curr["pc3m"] / 20.0)))
    return max(0.0, min(s, 15.0))


def _score_rsi(curr: dict) -> float:
    """Category 3: RSI (max 8 pts)."""
    if np.isnan(curr["rsi"]):
        return 0.0
    if 40 <= curr["rsi"] <= 70:
        return max(0.0, min(8.0 * (1.0 - abs(curr["rsi"] - 55.0) / 15.0), 8.0))
    return 0.0


def _score_macd(curr: dict) -> float:
    """Category 4: MACD (max 7 pts)."""
    s = 0.0
    if not np.isnan(curr["macd_hist"]):
        if curr["macd_hist"] > 0:
            s += 4.0
        if (
            not np.isnan(curr["macd_hist_prev"])
            and curr["macd_hist"] > curr["macd_hist_prev"]
        ):
            s += 3.0
    return min(s, 7.0)


def _score_stochastic(curr: dict) -> float:
    """Category 5: STOCHASTIC (max 5 pts)."""
    if np.isnan(curr["stoch_k"]):
        return 0.0
    return 5.0 if 20 <= curr["stoch_k"] <= 80 else 0.0


def _score_obv(curr: dict) -> float:
    """Category 6: OBV (max 5 pts)."""
    s = 0.0
    if not np.isnan(curr["obv"]) and not np.isnan(curr["obv_ma"]):
        if curr["obv"] > curr["obv_ma"]:
            s += 3.0
        if not np.isnan(curr["obv_prev"]) and curr["obv"] > curr["obv_prev"]:
            s += 2.0
    return min(s, 5.0)


def _score_volume(curr: dict) -> float:
    """Category 7: VOLUME (max 10 pts).

    Blends the last-bar print with 5-bar participation: a move that built
    volume over the breakout week still scores even if the latest single
    bar closed quietly (see module docstring for the Pine deviation).
    """
    s = 0.0
    if not np.isnan(curr["vol_ma"]) and curr["vol_ma"] > 0:
        if curr["volume"] > curr["vol_ma"]:
            s += 3.0
        vol_5 = curr.get("vol_5")
        if vol_5 is not None and not np.isnan(vol_5):
            if vol_5 > curr["vol_ma"]:
                s += 4.0
            if vol_5 > curr["vol_ma"] * 1.2:
                s += 2.0
        vol_t = curr.get("vol_t_50")
        above_50 = (
            vol_t is not None
            and not np.isnan(vol_t)
            and (
                curr["volume"] > vol_t
                or (vol_5 is not None and not np.isnan(vol_5) and vol_5 > vol_t)
            )
        )
        if above_50:
            s += 1.0
    return min(s, 10.0)


def _score_relative_strength(
    curr: dict,
    close: pd.Series,
    index_df: pd.DataFrame | None,
    rs_length: int,
    close_to_bar: pd.Series | None = None,
) -> float:
    """Category 8: RELATIVE STRENGTH (max 10 pts).

    Args:
        close_to_bar: close Series sliced to ``[:bar_idx+1]`` for backtest
            parity.  When *None* the full ``close`` is used (live scorer).
    """
    s = 0.0
    if index_df is not None and len(index_df) > rs_length + 5:
        idx_close = index_df["close"]
        idx_rs = (idx_close.iloc[-1] / idx_close.iloc[-1 - rs_length] - 1) * 100
        c = close_to_bar if close_to_bar is not None else close
        if len(c) > rs_length:
            stock_rs = (c.iloc[-1] / c.iloc[-1 - rs_length] - 1) * 100
        else:
            stock_rs = float("nan")
        if not np.isnan(stock_rs):
            if stock_rs > idx_rs:
                s += 5.0
            if stock_rs > 0:
                s += 5.0
        else:
            if not np.isnan(curr["pc1m"]) and curr["pc1m"] > 0:
                s += 5.0
            if not np.isnan(curr["pc3m"]) and curr["pc3m"] > 0:
                s += 5.0
    else:
        if not np.isnan(curr["pc1m"]) and curr["pc1m"] > 0:
            s += 5.0
        if not np.isnan(curr["pc3m"]) and curr["pc3m"] > 0:
            s += 5.0
    return min(s, 10.0)


def _score_volatility(curr: dict) -> tuple[float, float, str]:
    """Category 9: VOLATILITY (max 5 pts).

    Returns:
        (score, atr_pct, volatility_status)
    """
    if np.isnan(curr["atr"]) or np.isnan(curr["close"]) or curr["close"] <= 0:
        return 0.0, 0.0, "N/A"
    atr_pct = (curr["atr"] / curr["close"]) * 100
    volat_stat = "High" if atr_pct > 3 else ("Low" if atr_pct < 1 else "Medium")
    volat_score = 5.0 if volat_stat in ("Medium", "Low") else 0.0
    return volat_score, atr_pct, volat_stat


def _score_fundamentals_dict(fund: dict | None) -> tuple[float, dict]:
    """Category 10: FUNDAMENTALS (max 20 pts) — from a plain dict.

    Shared helper used by both the live scorer (which extracts fundamentals
    from ``df.attrs['_fundamentals']``) and the backtest scorer (which
    receives ``stock.fundamentals`` directly).

    Returns:
        (score, detail_dict)
    """
    fund_score = 0.0
    fund_detail = {}

    if not fund:
        return 0.0, {
            "pe": "N/A",
            "eps_growth": "N/A",
            "rev_growth": "N/A",
            "roe": "N/A",
        }

    calc_pe = fund.get("pe_ratio")
    eps_growth = fund.get("eps_growth")
    rev_growth = fund.get("rev_growth")
    roe = fund.get("roe")

    # P/E
    if calc_pe is not None and calc_pe > 0:
        if calc_pe < 15:
            fund_score += 5.0
            fund_detail["pe"] = "Strong"
        elif calc_pe < 25:
            fund_score += 3.0
            fund_detail["pe"] = "Fair"
        else:
            fund_detail["pe"] = "Expensive"
    else:
        fund_detail["pe"] = "N/A"

    # EPS Growth
    if eps_growth is not None:
        if eps_growth > 20:
            fund_score += 5.0
            fund_detail["eps_growth"] = "Strong"
        elif eps_growth > 0:
            fund_score += 3.0
            fund_detail["eps_growth"] = "Positive"
        else:
            fund_detail["eps_growth"] = "Negative"
    else:
        fund_detail["eps_growth"] = "N/A"

    # Revenue Growth
    if rev_growth is not None:
        if rev_growth > 15:
            fund_score += 5.0
            fund_detail["rev_growth"] = "Strong"
        elif rev_growth > 0:
            fund_score += 3.0
            fund_detail["rev_growth"] = "Positive"
        else:
            fund_detail["rev_growth"] = "Negative"
    else:
        fund_detail["rev_growth"] = "N/A"

    # ROE
    if roe is not None:
        if roe > 20:
            fund_score += 5.0
            fund_detail["roe"] = "Strong"
        elif roe > 10:
            fund_score += 3.0
            fund_detail["roe"] = "Fair"
        else:
            fund_detail["roe"] = "Weak"
    else:
        fund_detail["roe"] = "N/A"

    return min(fund_score, 20.0), fund_detail


def _score_institutional(settings: dict | None) -> float:
    """Flow bonus/penalty (−1..+3 pts) from enrichment keys on ``settings``.

    The live scorer passes the enriched settings dict (``_fii_is_buying``,
    ``_delivery_pct``, …) while the backtest passes plain defaults → 0.0, so
    scorer parity is preserved. Bounded outside the 100-pt category budget
    so no category has to be re-weighted.
    """
    if not settings:
        return 0.0

    def _gte(key: str, thresh: float) -> bool:
        try:
            return float(settings.get(key) or 0) >= thresh
        except (TypeError, ValueError):
            return False

    from ..shared.market import is_us

    s = 0.0
    if not is_us():
        fii = settings.get("_fii_is_buying")
        dii = settings.get("_dii_is_buying")
        if fii:
            s += 1.0
        if dii:
            s += 0.5
        if fii is False and dii is False:
            s -= 1.0
        if _gte("_delivery_pct", 55):
            s += 0.5
    if _gte("_sentiment_score", 0.3):
        s += 0.5
    if _gte("_insider_score", 0.3):
        s += 0.5
    return max(-1.0, min(s, 3.0))


# ══════════════════════════════════════════════════════════════════════════════
# SHARED SCORING ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════


def score_bar(
    curr: dict,
    close: pd.Series,
    bar_idx: int,
    index_df: pd.DataFrame | None,
    rs_length: int,
    fund: dict | None = None,
    settings: dict | None = None,
) -> dict:
    """Compute the category scores for a single bar.

    This is the **single source of truth** for per-bar scoring logic.
    Both the live scorer (``compute_scores``) and the backtest scorer
    (``compute_score_at_bar``) delegate here so each ``_score_*``
    function is called exactly once per invocation.

    Args:
        curr: Flat dict of indicator values at this bar (the same format
              used by the private ``_score_*`` helpers).  Must contain at
              least: ``close``, ``fast_ma``, ``slow_ma``, ``rsi``,
              ``macd_hist``, ``macd_hist_prev``, ``stoch_k``, ``obv``,
              ``obv_prev``, ``obv_ma``, ``volume``, ``vol_ma``, ``atr``,
              ``adx``, ``pc1m``, ``pc3m``, ``ma_bullish``,
              ``above_poc``, ``close_above_both_ma``, ``ma_crossed_above``,
              ``crossover_bars_ago``.
        close: Full close Series (live) or full-series (backtest).
        bar_idx: Index into ``close`` for the bar being scored.
        index_df: Index DataFrame for relative-strength comparison, or None.
        rs_length: Look-back period for relative-strength calculation.
        fund: Fundamentals dict (backtest) or None (live extracts from df).

    Returns:
        Dict with ``total``, the 10 category scores and the
        ``institutional`` bonus, rounded to 1 decimal.
    """
    close_to_bar = close.iloc[: bar_idx + 1]

    trend_score = _score_trend(curr)
    mom_score = _score_momentum(curr)
    rsi_score = _score_rsi(curr)
    macd_score = _score_macd(curr)
    stoch_score = _score_stochastic(curr)
    obv_score = _score_obv(curr)
    vol_score = _score_volume(curr)
    rs_score = _score_relative_strength(
        curr,
        close,
        index_df,
        rs_length,
        close_to_bar=close_to_bar,
    )
    volat_score, atr_pct, volat_stat = _score_volatility(curr)
    fund_score, fund_detail = _score_fundamentals_dict(fund)
    inst_score = _score_institutional(settings)

    total = (
        trend_score
        + mom_score
        + rsi_score
        + macd_score
        + stoch_score
        + obv_score
        + vol_score
        + rs_score
        + volat_score
        + fund_score
        + inst_score
    )

    # ── Counter-signal penalty (high-probability mode) ───────────────────
    if settings is not None:
        entry_mode = settings.get("entry_mode", "classic")
        is_hp = entry_mode == "high_probability" or (
            entry_mode == "custom" and settings.get("hp_counter_signal_penalty", False)
        )
        if is_hp:
            penalty = 0.0
            # Overbought + losing momentum
            if (
                not np.isnan(curr["rsi"])
                and curr["rsi"] > 75
                and not np.isnan(curr["macd_hist"])
                and not np.isnan(curr["macd_hist_prev"])
                and curr["macd_hist"] < curr["macd_hist_prev"]
            ):
                penalty += 5.0
            # Stochastic exhaustion
            if not np.isnan(curr["stoch_k"]) and curr["stoch_k"] > 85:
                penalty += 3.0
            # Extended beyond 3x ATR above slow MA
            if (
                not np.isnan(curr["atr"])
                and curr["close"] > 0
                and not np.isnan(curr["slow_ma"])
                and curr["atr"] > 0
            ):
                extended = (curr["close"] - curr["slow_ma"]) / curr["atr"]
                if extended > 3.0:
                    penalty += 4.0
            # Volume drying up while price rising
            vol_val = curr.get("volume")
            vol_ma_val = curr.get("vol_ma")
            if (
                vol_val is not None
                and not np.isnan(vol_val)
                and vol_ma_val is not None
                and not np.isnan(vol_ma_val)
                and vol_ma_val > 0
                and vol_val < vol_ma_val * 0.7
            ):
                penalty += 3.0
            total = max(0.0, total - penalty)

    total = max(0.0, min(total, 100.0))

    return {
        "total": round(total, 1),
        "trend": round(trend_score, 1),
        "momentum": round(mom_score, 1),
        "rsi": round(rsi_score, 1),
        "macd": round(macd_score, 1),
        "stoch": round(stoch_score, 1),
        "obv": round(obv_score, 1),
        "volume": round(vol_score, 1),
        "rel_str": round(rs_score, 1),
        "volatility": round(volat_score, 1),
        "fundamentals": round(fund_score, 1),
        "institutional": round(inst_score, 1),
        "atr_pct": round(atr_pct, 2),
        "volat_stat": volat_stat,
        "fund_detail": fund_detail,
    }


# ══════════════════════════════════════════════════════════════════════════════
# MODEL 3: COMBINED RATING
# ══════════════════════════════════════════════════════════════════════════════


def _get_combined_rating(
    total_score: float,
    ma_bullish: bool,
    above_poc: bool,
    close_above_both_ma: bool = False,
) -> str:
    """
    Generate combined rating based on key signals and score.

    Thresholds per setup (score cutoffs for EXCELLENT/GOOD/MODERATE):
    both-MAs + POC: 60/50/35; bullish + POC: 65/50/40;
    either: 68/53/40; neither: 70/55/40.
    """
    bands = (
        (60, 50, 35)
        if close_above_both_ma and above_poc
        else (65, 50, 40)
        if ma_bullish and above_poc
        else (68, 53, 40)
        if ma_bullish or above_poc
        else (70, 55, 40)
    )
    exc, good, mod = bands
    if total_score >= exc:
        return "EXCELLENT"
    if total_score >= good:
        return "GOOD"
    if total_score >= mod:
        return "MODERATE"
    return "POOR"


# ══════════════════════════════════════════════════════════════════════════════
# MODEL 3: SCORE ORCHESTRATOR
# ══════════════════════════════════════════════════════════════════════════════


@trace(level=5, log_args=False)
def compute_scores(
    df: pd.DataFrame,
    timeframe: str = "D",
    index_df: pd.DataFrame | None = None,
    settings: ScannerSettings | None = None,
) -> dict | None:
    """
    Compute the 10-category score for a stock.

    Args:
        df: OHLCV DataFrame with columns [open, high, low, close, volume]
        timeframe: Analysis timeframe ('D' daily, 'W' weekly, 'M' monthly).
        index_df: Index DataFrame for relative strength comparison.
        settings: Dict with scoring parameters (see DEFAULT_SETTINGS in
                  settings_store.py). Falls back to defaults if not provided.

    Category caps mirror the Pine v2 indicator (Trend 15, Momentum 15, ...
    Fundamentals 20; total 100), with documented per-category extensions —
    see the module docstring for the exact Pine-vs-Python mapping.

    Returns:
        Dictionary with all scores and metadata, or None if insufficient data.
    """
    if settings is None:
        settings = {}

    # Entry-gate config (mirrors backtest.py's min_adx_entry gate)
    min_adx_entry = float(settings.get("min_adx_entry", 0.0) or 0.0)
    # ENTRY's score gate tracks the user's min_score setting (the UI slider),
    # not a hardcoded 50 — a 70 threshold must also gate ENTRY.
    _ms = settings.get("min_score", 50.0)
    min_score = float(_ms) if _ms is not None else 50.0

    n = len(df)
    min_required = {"D": 100, "W": 50, "M": 25}.get(timeframe, 100)
    if n < min_required:
        return None  # Not enough data

    # ── Compute all indicators ─────────────────────────────────────────────
    ind = _compute_indicators(df, settings)
    curr = _last_values(ind)

    # ── Volume Profile POC (V4 parity: 12-week window, strict gate) ────────
    # Window = vp_weekly_lookback weeks of bars (x5 daily bars, x1 for
    # resampled W/M frames). Bins stay adaptive; the strict > matches the
    # V4/Pine gate and makes the NaN->close fallback fail closed.
    close = ind["close"]
    high = ind["high"]
    low = ind["low"]
    volume = ind["volume"]
    _look_w = int(settings.get("vp_weekly_lookback", 12))
    vp_bars = max(_look_w * (5 if timeframe == "D" else 1), 10)
    vp_bars = min(vp_bars, len(df))
    vp_poc = volume_profile_poc(high, low, close, volume, lookback=vp_bars)
    curr["vp_poc"] = (
        vp_poc.iloc[-1] if not np.isnan(vp_poc.iloc[-1]) else close.iloc[-1]
    )
    curr["above_poc"] = curr["close"] > curr["vp_poc"]
    curr["ma_bullish"] = curr["fast_ma"] > curr["slow_ma"]
    curr["close_above_both_ma"] = (
        curr["close"] > curr["fast_ma"] and curr["close"] > curr["slow_ma"]
    )

    # ── Volume references (used by _score_volume) ─────────────────────────
    # 50-bar average + participation average (mean of the last N bars, N is
    # volume_participation_len, default 5 — see the module docstring).
    vol_t_50 = sma(volume, 50).iloc[-1]
    curr["vol_t_50"] = vol_t_50
    vol_len = int(settings.get("volume_participation_len", 5))
    vol_len = max(1, min(vol_len, len(volume)))
    if len(volume) >= 1:
        curr["vol_5"] = float(volume.iloc[-vol_len:].mean())
    else:
        curr["vol_5"] = float("nan")

    # ── Crossover detection (shared helper) ────────────────────────────────
    crossover_lookback = settings.get("crossover_lookback", 20)
    xo = detect_crossover(ind["fast_ma"], ind["slow_ma"], crossover_lookback)
    curr["ma_crossed_above"] = xo["crossed"]
    curr["crossover_bars_ago"] = xo["bars_ago"] if xo["crossed"] else -1
    curr["crossover_count"] = xo["count"]
    curr["crossover_dates"] = xo["dates"]

    xo_bear = detect_crossover(
        ind["fast_ma"], ind["slow_ma"], crossover_lookback, bearish=True
    )
    curr["ma_crossed_below"] = xo_bear["crossed"]
    curr["bear_crossover_bars_ago"] = xo_bear["bars_ago"] if xo_bear["crossed"] else -1
    curr["bear_crossover_count"] = xo_bear["count"]

    # ── Weekly HMA higher-timeframe check ──────────────────────────────────
    weekly = _compute_weekly_hma(df)

    # ── Sideways filter ────────────────────────────────────────────────────
    sideways = _compute_sideways(df, ind["adx_val"], settings)
    curr["is_sideways"] = sideways["is_sideways"]

    # ── Per-category scoring (delegated to score_bar) ───────────────────
    fund_for_bar = df.attrs.get("_fundamentals")
    scores = score_bar(
        curr,
        close,
        len(close) - 1,
        index_df,
        settings.get("rs_length", 14),
        fund=fund_for_bar,
        settings=settings,
    )

    trend_score = scores["trend"]
    mom_score = scores["momentum"]
    rsi_score = scores["rsi"]
    macd_score = scores["macd"]
    stoch_score = scores["stoch"]
    obv_score = scores["obv"]
    vol_score = scores["volume"]
    rs_score = scores["rel_str"]
    volat_score = scores["volatility"]
    atr_pct = scores["atr_pct"]
    volat_stat = scores["volat_stat"]
    fund_score = scores["fundamentals"]
    fund_detail = scores["fund_detail"]
    total = scores["total"]

    # ── Daily 9-gate ENTRY stack (V4 spec-B parity, same-day evaluation) ──
    # Gates: cross, green day, break cross-day high, above both MAs, above
    # POC, index regime, score, ADX. Fail-open on a missing/short index
    # (backtest parity: no NIFTY data must not hide entries). The
    # cross-day-high gate subsumes the old close_above_crossover check and,
    # because close <= high on the cross bar itself, blocks same-bar entry
    # (V4's n>=1 semantics).
    entry_missing: list[str] = []
    if not curr["ma_crossed_above"]:
        entry_missing.append("cross")
    if not (curr["close"] > float(df["open"].iloc[-1])):
        entry_missing.append("green day")
    _bars_ago = curr["crossover_bars_ago"]
    _cross_high = (
        float(df["high"].iloc[-_bars_ago])
        if curr["ma_crossed_above"] and 1 <= _bars_ago <= len(df)
        else None
    )
    if _cross_high is None or not (curr["close"] > _cross_high):
        entry_missing.append("break cross high")
    if not curr["close_above_both_ma"]:
        entry_missing.append("above both MAs")
    if not curr["above_poc"]:
        entry_missing.append("above POC")
    regime_ok = True
    if settings.get("index_regime_filter", True) and index_df is not None:
        try:
            _ic = index_df["close"].dropna()
            _ema_len = int(settings.get("index_regime_ema_len", 50) or 50)
            if len(_ic) >= _ema_len:
                _ie = get_ma("EMA", _ic, _ema_len)
                regime_ok = not np.isnan(_ie.iloc[-1]) and (
                    float(_ic.iloc[-1]) > float(_ie.iloc[-1])
                )
        except (KeyError, TypeError, IndexError, ValueError):
            regime_ok = True  # fail-open: unusable index frame
    if not regime_ok:
        from ..shared.market import is_us

        entry_missing.append("index regime" if is_us() else "NIFTY regime")
    if total < min_score:
        entry_missing.append("score")
    adx_missing = min_adx_entry > 0 and (
        np.isnan(curr["adx"]) or curr["adx"] < min_adx_entry
    )
    if adx_missing:
        entry_missing.append("ADX")

    # ── Symmetric Sell signal gates (for Bearish Only screener) ────────────
    # Mirrors buy entry gates cleanly: bearish cross, red bar, close below
    # cross-bar low, below both MAs, below POC, and ADX trend confirmation.
    sell_missing: list[str] = []
    if not curr["ma_crossed_below"]:
        sell_missing.append("bear cross")
    if curr["ma_bullish"]:
        sell_missing.append("bear MAs")
    if not (curr["close"] < float(df["open"].iloc[-1])):
        sell_missing.append("red day")
    _b_ago = curr["bear_crossover_bars_ago"]
    _cross_low = (
        float(df["low"].iloc[-_b_ago])
        if curr["ma_crossed_below"] and 1 <= _b_ago <= len(df)
        else None
    )
    if _cross_low is None or not (curr["close"] < _cross_low):
        sell_missing.append("break cross low")
    if not (curr["close"] < curr["fast_ma"] and curr["close"] < curr["slow_ma"]):
        sell_missing.append("below both MAs")
    if curr["close"] >= curr["vp_poc"]:
        sell_missing.append("below POC")
    if adx_missing:
        sell_missing.append("ADX")

    candle_pattern = bullish_candle_pattern(df)

    # ── Build result ───────────────────────────────────────────────────────
    return {
        "total": round(total, 1),
        "trend": round(trend_score, 1),
        "momentum": round(mom_score, 1),
        "rsi": round(rsi_score, 1),
        "macd": round(macd_score, 1),
        "stoch": round(stoch_score, 1),
        "obv": round(obv_score, 1),
        "volume": round(vol_score, 1),
        "rel_str": round(rs_score, 1),
        "volatility": round(volat_score, 1),
        "fundamentals": round(fund_score, 1),
        "institutional": round(scores["institutional"], 1),
        # Key signals
        "ma_bullish": curr["ma_bullish"],
        "close_above_both_ma": curr["close_above_both_ma"],
        "ma_crossed_above": curr["ma_crossed_above"],
        "crossover_bars_ago": curr["crossover_bars_ago"],
        "crossover_count": curr["crossover_count"],
        "crossover_dates": curr["crossover_dates"],
        "ma_crossed_below": curr["ma_crossed_below"],
        "bear_crossover_bars_ago": curr["bear_crossover_bars_ago"],
        "bear_crossover_count": curr["bear_crossover_count"],
        "candle_pattern": candle_pattern,
        "above_poc": curr["above_poc"],
        "vp_poc": round(curr["vp_poc"], 2),
        # Weekly HMA(40) x EMA(50) higher-timeframe condition
        "weekly_hma_bull": weekly["bull"],
        "weekly_hma_cross": weekly["cross"],
        "weekly_hma_cross_bars_ago": weekly["cross_bars_ago"],
        # Sideways filter info
        "is_sideways": sideways["is_sideways"],
        "sideways_reasons": sideways["reasons"],
        # Metadata
        "close": round(curr["close"], 2),
        "rsi_val": round(curr["rsi"], 1) if not np.isnan(curr["rsi"]) else None,
        "adx_val": round(curr["adx"], 1) if not np.isnan(curr["adx"]) else None,
        "pc1m": round(curr["pc1m"], 2) if not np.isnan(curr["pc1m"]) else None,
        "pc3m": round(curr["pc3m"], 2) if not np.isnan(curr["pc3m"]) else None,
        "atr_pct": round(atr_pct, 2),
        "volat_stat": volat_stat,
        "trend_dir": ("Bull" if curr["close"] > curr["slow_ma"] else "Bear"),
        "trend_color": "bull" if curr["close"] > curr["slow_ma"] else "bear",
        # Fundamentals detail
        "fund_detail": fund_detail,
        # Combined rating
        "combined_rating": _get_combined_rating(
            total, curr["ma_bullish"], curr["above_poc"], curr["close_above_both_ma"]
        ),
        # Swing-trading ENTRY / SELL signals
        "entry_signal": not entry_missing,
        "entry_missing": entry_missing,
        "sell_signal": not sell_missing,
        "sell_missing": sell_missing,
        # Weekly HMA buy trigger
        "weekly_entry_signal": bool(weekly["cross"]),
    }
