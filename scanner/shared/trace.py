"""
Centralized trace logging for the entire HMAxEMA Scanner application.

Creates a single `trace.log` that captures:
- App lifecycle (startup, theme, view switches)
- Scan pipeline (universe resolve -> batch download -> filter -> scoring -> display)
- Data fetch (yfinance, nselib, cache hits/misses)
- Scoring (filter decisions, scores)
- Provider enrichment (sentiment, fundamentals, macro)
- UI events (button clicks, searches, exports)
- Errors with full stack traces

Usage:
    from .trace import setup_trace, trace

    setup_trace()  # call once at startup (idempotent)
    @trace
    def my_func(...): ...

All existing `logging.getLogger(__name__)` calls automatically flow to
`trace.log` because setup_trace() configures the root logger.

Log file: scanner/trace.log (rotating, 5 MB x 5 backups)
"""

from __future__ import annotations

import functools
import logging
import logging.handlers
import os
import re
import sys
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path

# ── Constants ────────────────────────────────────────────────────────────────

SCANNER_DIR = Path(__file__).parent
PROJECT_ROOT = SCANNER_DIR.parent.parent
APPLOG_DIR = PROJECT_ROOT / "AppLog"
DEFAULT_TRACE_FILE = APPLOG_DIR / "trace.log"
MAX_BYTES = 5 * 1024 * 1024  # 5 MB
BACKUP_COUNT = 5

# Custom TRACE level (below DEBUG) for ultra-verbose entry/exit
TRACE_LEVEL = 5
logging.addLevelName(TRACE_LEVEL, "TRACE")

# API keys travel in provider URLs/query params (Finnhub, Alpha Vantage,
# MarketAux). requests' exception text embeds the full URL, so logging
# `logger.info("... failed: %s", e)` used to write keys to trace.log.
_SECRET_QUERY_RE = re.compile(
    r"(?i)\b(token|apikey|api_key|api_token|access_key)=([^&\s\"']+)"
)


def redact_secrets(text: str) -> str:
    """Mask API-key query params in log text."""
    return _SECRET_QUERY_RE.sub(r"\1=***", text)


class _RedactSecretsFilter(logging.Filter):
    """Handler filter: redact secrets before a record is formatted/written."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        redacted = redact_secrets(msg)
        if redacted != msg:
            record.msg = redacted
            record.args = None
        return True


def _trace(self, msg, *args, **kwargs):
    if self.isEnabledFor(TRACE_LEVEL):
        self._log(TRACE_LEVEL, msg, args, **kwargs)


logging.Logger.trace = _trace  # type: ignore[attr-defined]

_configured = False
_trace_path: Path = DEFAULT_TRACE_FILE


def setup_trace(
    log_file: str | os.PathLike | None = None,
    level: int = logging.INFO,
    max_bytes: int = MAX_BYTES,
    backup_count: int = BACKUP_COUNT,
    console: bool = True,
) -> Path:
    """
    Configure root logging to file + console. Idempotent -- safe to call
    multiple times (reconfigures only once unless force=True).
    Returns the trace file path.
    """
    global _configured, _trace_path
    if _configured:
        return _trace_path

    if log_file is not None:
        _trace_path = Path(log_file)
    _trace_path.parent.mkdir(parents=True, exist_ok=True)

    # Formatter -- ms precision, thread, module.func:lineno
    fmt = (
        "%(asctime)s.%(msecs)03d | %(levelname)-5s | %(threadName)-12s | "
        "%(name)s.%(funcName)s:%(lineno)d | %(message)s"
    )
    datefmt = "%Y-%m-%d %H:%M:%S"
    formatter = logging.Formatter(fmt, datefmt=datefmt)

    root = logging.getLogger()
    root.setLevel(min(level, TRACE_LEVEL))

    # yfinance logs every missing symbol as ERROR -- a full-market scan is
    # thousands of expected misses. Its child loggers inherit this level;
    # scanner's own deduped warnings still log.
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)

    # ── Rotating file handler ─────────────────────────────────────────────
    fh = logging.handlers.RotatingFileHandler(
        str(_trace_path),
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    fh.setLevel(level)
    fh.setFormatter(formatter)
    root.addHandler(fh)

    # ── Console handler (stderr) ───────────────────────────────────────────
    if console:
        ch = logging.StreamHandler(sys.stderr)
        ch.setLevel(logging.INFO)  # console less verbose
        ch.setFormatter(formatter)
        root.addHandler(ch)

    # Provider errors echo request URLs — mask API keys before they land
    # in trace.log or the console.
    redactor = _RedactSecretsFilter()
    fh.addFilter(redactor)
    if console:
        ch.addFilter(redactor)

    # ── Uncaught exception hook ────────────────────────────────────────────
    _prev_excepthook = sys.excepthook

    def _excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logging.getLogger("unhandled").critical(
            "Uncaught exception", exc_info=(exc_type, exc_value, exc_tb)
        )
        # Chain to previous hook (e.g. pytest, Sentry)
        if _prev_excepthook is not sys.__excepthook__:
            _prev_excepthook(exc_type, exc_value, exc_tb)

    sys.excepthook = _excepthook

    # ── Thread exception hook (Python 3.8+) ────────────────────────────────
    _prev_thread_hook = getattr(threading, "excepthook", None)

    def _thread_excepthook(args):
        logging.getLogger("thread").error(
            "Thread exception: thread=%s exception=%s",
            args.thread.name if args.thread else "?",
            args.exc_value,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )
        if (
            _prev_thread_hook is not None
            and _prev_thread_hook is not threading.excepthook
        ):
            _prev_thread_hook(args)

    if hasattr(threading, "excepthook"):
        threading.excepthook = _thread_excepthook

    # ── Log startup banner ─────────────────────────────────────────────────
    logging.getLogger("trace").info(
        "Trace initialized -- file=%s level=%s maxBytes=%d backups=%d",
        _trace_path,
        logging.getLevelName(level),
        max_bytes,
        backup_count,
    )
    logging.getLogger("trace").info(
        "Python %s | Platform %s | CWD %s",
        sys.version.split()[0],
        sys.platform,
        os.getcwd(),
    )

    _configured = True
    return _trace_path


def trace(
    _func: Callable | None = None,
    *,
    level: int = TRACE_LEVEL,
    log_args: bool = True,
    log_result: bool = False,
    max_arg_len: int = 300,
) -> Callable:
    """
    Decorator that logs function entry, exit (with duration), and exceptions.

    @trace
    def foo(x, y): ...

    @trace(level=logging.DEBUG, log_args=False)
    def hot_path(...): ...
    """

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            logger = logging.getLogger(func.__module__)
            if not logger.isEnabledFor(level):
                return func(*args, **kwargs)

            # Build arg repr (truncate, hide large DataFrames)
            def _repr(v):
                try:
                    s = repr(v)
                    # For DataFrames, show shape instead of full data
                    if "DataFrame" in type(v).__name__:
                        shape = getattr(v, "shape", "?")
                        s = f"<DataFrame shape={shape}>"
                    if len(s) > max_arg_len:
                        s = s[:max_arg_len] + "..."
                    return s
                except Exception:
                    return f"<{type(v).__name__}>"

            if log_args:
                args_r = ", ".join(_repr(a) for a in args)
                kwargs_r = ", ".join(f"{k}={_repr(v)}" for k, v in kwargs.items())
                all_r = ", ".join(filter(None, [args_r, kwargs_r]))
                logger.log(level, "-> %s(%s)", func.__qualname__, all_r)
            else:
                logger.log(level, "-> %s", func.__qualname__)

            t0 = time.perf_counter()
            try:
                result = func(*args, **kwargs)
                dt = (time.perf_counter() - t0) * 1000
                if log_result:
                    logger.log(
                        level,
                        "<- %s ok %.1fms => %s",
                        func.__qualname__,
                        dt,
                        _repr(result),
                    )
                else:
                    logger.log(level, "<- %s ok %.1fms", func.__qualname__, dt)
                return result
            except Exception as e:
                dt = (time.perf_counter() - t0) * 1000
                logger.log(
                    logging.ERROR if level <= logging.DEBUG else level,
                    "<- %s FAIL %.1fms: %s\n%s",
                    func.__qualname__,
                    dt,
                    e,
                    traceback.format_exc(),
                )
                raise

        return wrapper

    if _func is not None:
        return decorator(_func)
    return decorator
