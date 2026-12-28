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
import tempfile
import threading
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
_OPENBAR_LOCK = threading.Lock()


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


def _dedupe_symbols(items: list | None) -> list[str]:
    """Strip, drop blanks, and dedupe symbols case-insensitively preserving order."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or []:
        if not isinstance(raw, str):
            continue
        s = raw.strip()
        key = s.upper()
        if s and key not in seen:
            out.append(s)
            seen.add(key)
    return out


def configure_openbar_settings(
    config_dir: Path | None,
    symbol: str,
    interval: str,
    port: int = 19836,
    add_watch: list[str] | None = None,
) -> int:
    """Pre-seed OpenBar's settings.json (no BOM) with symbol, interval, MAs & Watch.

    Returns the number of newly added WatchList entries (case-insensitive dedupe).
    """
    if config_dir is None:
        return 0
    cfg_dir = Path(config_dir)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "settings.json"
    data: dict = {}
    if cfg_file.is_file():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
        except (ValueError, OSError) as ex:
            raise OSError(f"Cannot read OpenBar settings.json: {ex}") from ex
        if not isinstance(loaded, dict):
            raise OSError("OpenBar settings.json must contain a JSON object")
        data = loaded
    data["LocalAPI"] = True
    data["LocalAPIPort"] = port
    data["Symbol"] = symbol
    data["Interval"] = interval
    data["Indicators"] = _ensure_ma_in_list(data.get("Indicators"))
    added = 0
    if add_watch:
        existing_watch = _dedupe_symbols(data.get("Watch"))
        merged = _dedupe_symbols([*existing_watch, *add_watch])
        added = len(merged) - len(existing_watch)
        data["Watch"] = merged
        data["ActiveDeck"] = ""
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
    # Atomic write, UTF-8 without BOM — Go's encoding/json rejects a leading BOM.
    fd, tmp_name = tempfile.mkstemp(dir=cfg_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2))
        os.replace(tmp_name, cfg_file)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return added


def _wait_for_state(base_url: str, wait_s: float) -> dict | None:
    """Poll OpenBar's /api/state until reachable or ``wait_s`` expires."""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        st = _get_state(base_url, timeout=0.5)
        if st is not None:
            return st
        time.sleep(0.25)
    return None


def _wait_until_stopped(base_url: str, wait_s: float = 2.0) -> bool:
    """Poll OpenBar's /api/state until unreachable or ``wait_s`` expires."""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if _get_state(base_url, timeout=0.3) is None:
            return True
        time.sleep(0.15)
    return False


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
        kwargs["creationflags"] = getattr(
            subprocess, "DETACHED_PROCESS", 0x00000008
        ) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    subprocess.Popen([str(exe_path)], **kwargs)


def _stop_openbar(exe_name: str = "OpenBar.exe") -> None:
    """Stop a running OpenBar process before rewriting settings.json."""
    if sys.platform == "win32":
        kwargs = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        }
        subprocess.run(["taskkill", "/IM", exe_name, "/F"], check=False, **kwargs)
    else:
        subprocess.run(
            ["pkill", "-x", Path(exe_name).stem],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def open_chart(
    base_url: str,
    symbol: str,
    timeframe: str = "D",
    timeout: float = 3.0,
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

    with _OPENBAR_LOCK:
        try:
            sync_ma_indicator(cfg_dir, fast_type, fast_len, slow_type, slow_len)
        except OSError as ex:
            return False, f"Failed to write OpenBar MA script: {ex}"

        state = _get_state(base, timeout=0.6)
        if state is not None:
            ok, msg = open_chart(base, sym, timeframe)
            if not ok:
                if "not running" in msg:
                    return False, f"OpenBar did not respond to chart switch for {sym}"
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

        st = _wait_for_state(base, launch_wait_s)
        if st is not None:
            if st.get("symbol") != sym or st.get("interval") != iv:
                open_chart(base, sym, timeframe)
            return True, f"Launched OpenBar: {sym} ({iv}) · {ma_label}"
        return True, f"Launching OpenBar: {sym} ({iv}) · {ma_label}"


def open_watchlist_in_openbar(
    base_url: str,
    symbols: list[str],
    timeframe: str = "D",
    *,
    fast_ma: tuple[str, int] = ("HMA", 40),
    slow_ma: tuple[str, int] = ("EMA", 50),
    exe_path: Path | None = None,
    config_dir: Path | None = None,
    launch_wait_s: float = 6.0,
) -> tuple[bool, str]:
    """Add unique ``symbols`` to OpenBar's WatchList and open."""
    base = str(base_url or "").strip().rstrip("/")
    if not is_loopback_url(base):
        return False, "OpenBar URL must be a local loopback http:// address"
    ordered = _dedupe_symbols(symbols)
    if not ordered:
        return False, "Select at least one stock first"

    exe = exe_path if exe_path is not None else default_openbar_exe()
    if exe is None or not Path(exe).is_file():
        return False, "OpenBar.exe not found in %LOCALAPPDATA%\\OpenBar\\OpenBar"

    iv = map_timeframe(timeframe)
    fast_type, fast_len = fast_ma
    slow_type, slow_len = slow_ma
    cfg_dir = config_dir if config_dir is not None else default_openbar_config_dir()
    port = urllib.parse.urlparse(base).port or 19836

    with _OPENBAR_LOCK:
        try:
            sync_ma_indicator(cfg_dir, fast_type, fast_len, slow_type, slow_len)
            state = _get_state(base, timeout=0.6)
            if state is not None:
                existing_keys = {
                    str(w).strip().upper()
                    for w in (state.get("watchlist") or [])
                    if isinstance(w, str)
                }
                if all(s.upper() in existing_keys for s in ordered):
                    open_chart(base, ordered[0], timeframe)
                    return (
                        True,
                        f"Opened OpenBar WatchList (all {len(ordered)} already in list)",
                    )
                # OpenBar has no HTTP/MCP write endpoint for WatchList and overwrites
                # settings.json on exit, so force-stop before updating Watch if running.
                _stop_openbar(Path(exe).name)
                if not _wait_until_stopped(base, wait_s=2.0):
                    return (
                        False,
                        "Could not stop OpenBar before updating WatchList",
                    )
            added = configure_openbar_settings(
                cfg_dir, ordered[0], iv, port=port, add_watch=ordered
            )
            _launch_openbar(Path(exe))
        except OSError as ex:
            return False, f"Failed to open OpenBar WatchList: {ex}"

        skipped = len(ordered) - added
        if added == 0:
            detail = f"all {len(ordered)} already in list"
        elif skipped > 0:
            detail = f"{added} added, {skipped} already in list"
        else:
            detail = f"{added} stock(s) added"

        if _wait_for_state(base, launch_wait_s) is not None:
            return True, f"Opened OpenBar WatchList ({detail})"
        return True, f"Launching OpenBar WatchList ({detail})"
