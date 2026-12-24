"""Minimal loopback-only client for OpenBar's opt-in local HTTP API.

OpenBar (https://github.com/margbug01/OpenBar) exposes an opt-in loopback
JSON API (disabled by default; enable under Settings › Data source) on
``127.0.0.1:19836``. This client stays stdlib-only and refuses non-loopback
URLs so scanner traffic can never leak off-machine.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_OPENBAR_URL = "http://127.0.0.1:19836"
MA_SCRIPT_NAME = "hmaxema_mas"
MA_INDICATOR_KIND = f"pine:{MA_SCRIPT_NAME}"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TF_MAP = {"D": "1d", "W": "1w", "M": "1M"}
_MA_FUNCS = {"HMA": "ta.hma", "EMA": "ta.ema", "SMA": "ta.sma", "VWMA": "ta.vwma"}


def is_loopback_url(url: str) -> bool:
    """Return True iff ``url`` uses HTTP and targets a local loopback host."""
    text = str(url or "").strip()
    if not text:
        return False
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme != "http" or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    return parsed.hostname.lower() in _LOOPBACK_HOSTS


def format_openbar_symbol(ticker: str, *, us: bool) -> str:
    """Normalize a scanner ticker into OpenBar symbol format (US:/NSE:/BSE:)."""
    t = str(ticker or "").strip().upper()
    if not t or t.startswith("^"):
        return t
    if ":" in t:
        return t
    if us:
        return f"US:{t.replace('.', '-').replace('/', '-')}"
    if t.endswith(".BO"):
        return f"BSE:{t[:-3]}"
    if t.endswith(".NS"):
        return f"NSE:{t[:-3]}"
    return f"NSE:{t}"


def map_timeframe(timeframe: str) -> str:
    """Map scanner timeframe (D/W/M) to OpenBar interval string."""
    return _TF_MAP.get(str(timeframe or "D").strip().upper(), "1d")


def default_openbar_exe() -> Path | None:
    """Return the installed OpenBar.exe path when present on Windows."""
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        cand = Path(local_app) / "OpenBar" / "OpenBar" / "OpenBar.exe"
        if cand.is_file():
            return cand
    return None


def default_openbar_config_dir() -> Path | None:
    """Return OpenBar's user config directory (``%APPDATA%\\OpenBar`` on Windows)."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "OpenBar"
    return Path.home() / ".config" / "OpenBar"


def _ma_expr(ma_type: str, length: int) -> str:
    mt = str(ma_type or "EMA").strip().upper()
    ln = max(1, int(length or 1))
    if mt == "KAMA":
        return f"kama(close, {ln})"
    return f"{_MA_FUNCS.get(mt, 'ta.ema')}(close, {ln})"


def build_ma_pine_script(
    fast_type: str,
    fast_len: int,
    slow_type: str,
    slow_len: int,
) -> str:
    """Generate a compact Pine v6 overlay plotting the configured fast & slow MAs."""
    ft = str(fast_type or "HMA").strip().upper()
    st = str(slow_type or "EMA").strip().upper()
    fl = max(1, int(fast_len or 40))
    sl = max(1, int(slow_len or 50))
    lines = [
        "//@version=6",
        'indicator("HMAxEMA MAs", "HMAxEMA", overlay = true)',
    ]
    if ft == "KAMA" or st == "KAMA":
        lines.extend(
            [
                "kama(src, length) =>",
                "    chg = math.abs(src - nz(src[length], src))",
                "    vol = math.sum(math.abs(src - nz(src[1], src)), length)",
                "    er = vol == 0 ? 0.0 : chg / vol",
                "    sc = math.pow(er * (2.0 / 3.0 - 2.0 / 31.0) + 2.0 / 31.0, 2)",
                "    var float k = na",
                "    k := na(k) ? src : k + sc * (src - k)",
                "    k",
            ]
        )
    lines.extend(
        [
            f"fast_ma = {_ma_expr(ft, fl)}",
            f"slow_ma = {_ma_expr(st, sl)}",
            f'plot(fast_ma, "{ft}{fl}", color = #2dd4bf, linewidth = 2)',
            f'plot(slow_ma, "{st}{sl}", color = #fb923c, linewidth = 2)',
            "",
        ]
    )
    return "\n".join(lines)


def sync_ma_indicator(
    config_dir: Path | None,
    fast_type: str,
    fast_len: int,
    slow_type: str,
    slow_len: int,
) -> Path | None:
    """Write ``hmaxema_mas.pine`` into OpenBar's ``indicators/`` folder."""
    if config_dir is None:
        return None
    ind_dir = Path(config_dir) / "indicators"
    ind_dir.mkdir(parents=True, exist_ok=True)
    path = ind_dir / f"{MA_SCRIPT_NAME}.pine"
    src = build_ma_pine_script(fast_type, fast_len, slow_type, slow_len)
    path.write_text(src, encoding="utf-8")
    return path


def _ensure_ma_in_list(inds: list | None) -> list[dict]:
    items = [dict(x) for x in (inds or []) if isinstance(x, dict)]
    if any(x.get("Kind") == MA_INDICATOR_KIND for x in items):
        return items
    next_id = max((int(x.get("ID") or 0) for x in items), default=0) + 1
    items.append({"ID": next_id, "Kind": MA_INDICATOR_KIND})
    return items


def configure_openbar_settings(
    config_dir: Path | None,
    symbol: str,
    interval: str,
    port: int = 19836,
) -> None:
    """Pre-seed OpenBar's settings.json (no BOM) with target symbol, interval & MAs."""
    if config_dir is None:
        return
    cfg_dir = Path(config_dir)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "settings.json"
    data: dict = {}
    if cfg_file.is_file():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                data = loaded
        except (ValueError, OSError):
            data = {}
    data["LocalAPI"] = True
    data["LocalAPIPort"] = port
    data["Symbol"] = symbol
    data["Interval"] = interval
    data["Indicators"] = _ensure_ma_in_list(data.get("Indicators"))
    for container in (data, *(data.get("Tabs") or [])):
        if isinstance(container, dict) and isinstance(container.get("Charts"), list):
            charts = container["Charts"]
            if charts and isinstance(charts[0], dict):
                charts[0]["Symbol"] = symbol
                charts[0]["Interval"] = interval
                charts[0]["Indicators"] = _ensure_ma_in_list(
                    charts[0].get("Indicators")
                )
    if not isinstance(data.get("Charts"), list) or not data["Charts"]:
        data["Charts"] = [
            {
                "Symbol": symbol,
                "Interval": interval,
                "Indicators": _ensure_ma_in_list(None),
            }
        ]
    # Write UTF-8 without BOM — Go's encoding/json rejects a leading BOM.
    cfg_file.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _get_state(base_url: str, timeout: float = 1.0) -> dict | None:
    try:
        with urllib.request.urlopen(f"{base_url}/api/state", timeout=timeout) as resp:
            if 200 <= getattr(resp, "status", 200) < 300:
                return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    return None


def _launch_openbar(exe_path: Path) -> None:
    kwargs: dict = {"close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    subprocess.Popen([str(exe_path)], **kwargs)


def open_chart(
    base_url: str,
    symbol: str,
    timeframe: str = "D",
    timeout: float = 1.5,
) -> tuple[bool, str]:
    """Ask a running local OpenBar instance to switch to ``symbol``/``timeframe``."""
    base = str(base_url or "").strip().rstrip("/")
    if not is_loopback_url(base):
        return False, "OpenBar URL must be a local loopback http:// address"
    sym = str(symbol or "").strip()
    if not sym:
        return False, "Missing ticker symbol"
    payload = json.dumps({"symbol": sym, "interval": map_timeframe(timeframe)}).encode(
        "utf-8"
    )
    req = urllib.request.Request(
        f"{base}/api/chart",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 200)
            if 200 <= code < 300:
                return True, f"Opened {sym} in OpenBar"
            return False, f"OpenBar returned HTTP {code}"
    except urllib.error.HTTPError as ex:
        return False, f"OpenBar returned HTTP {ex.code}"
    except (urllib.error.URLError, TimeoutError, OSError):
        return False, "OpenBar is not running or local API is disabled"


def open_or_launch_chart(
    base_url: str,
    symbol: str,
    timeframe: str = "D",
    *,
    fast_ma: tuple[str, int] = ("HMA", 40),
    slow_ma: tuple[str, int] = ("EMA", 50),
    exe_path: Path | None = None,
    config_dir: Path | None = None,
    launch_wait_s: float = 6.0,
) -> tuple[bool, str]:
    """Sync active MAs, launch OpenBar if stopped, and open ``symbol``/``timeframe``."""
    base = str(base_url or "").strip().rstrip("/")
    if not is_loopback_url(base):
        return False, "OpenBar URL must be a local loopback http:// address"
    sym = str(symbol or "").strip()
    if not sym:
        return False, "Missing ticker symbol"
    iv = map_timeframe(timeframe)
    fast_type, fast_len = fast_ma
    slow_type, slow_len = slow_ma
    ma_label = f"{fast_type}{fast_len}/{slow_type}{slow_len}"
    cfg_dir = config_dir if config_dir is not None else default_openbar_config_dir()

    try:
        sync_ma_indicator(cfg_dir, fast_type, fast_len, slow_type, slow_len)
    except OSError as ex:
        return False, f"Failed to write OpenBar MA script: {ex}"

    state = _get_state(base, timeout=0.6)
    if state is not None:
        ok, msg = open_chart(base, sym, timeframe)
        if not ok:
            return ok, msg
        inds = state.get("indicators") or []
        if MA_INDICATOR_KIND in inds:
            return True, f"Opened {sym} ({iv}) · {ma_label}"
        return True, f"Opened {sym} ({iv}) — enable HMAxEMA MAs in Indicators"

    exe = exe_path if exe_path is not None else default_openbar_exe()
    if exe is None or not Path(exe).is_file():
        return False, "OpenBar.exe not found in %LOCALAPPDATA%\\OpenBar\\OpenBar"

    port = urllib.parse.urlparse(base).port or 19836
    try:
        configure_openbar_settings(cfg_dir, sym, iv, port=port)
        _launch_openbar(Path(exe))
    except OSError as ex:
        return False, f"Failed to launch OpenBar: {ex}"

    deadline = time.monotonic() + launch_wait_s
    while time.monotonic() < deadline:
        st = _get_state(base, timeout=0.5)
        if st is not None:
            if st.get("symbol") != sym or st.get("interval") != iv:
                open_chart(base, sym, timeframe)
            return True, f"Launched OpenBar: {sym} ({iv}) · {ma_label}"
        time.sleep(0.25)
    return True, f"Launching OpenBar: {sym} ({iv}) · {ma_label}"
