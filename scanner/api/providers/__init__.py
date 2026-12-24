"""Shared timeout helpers for provider/fetcher calls that can hang."""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

TIMEOUT = object()  # Sentinel for timed-out provider calls

# Refcounted process-default socket timeout: overlapping call_with_timeout
# workers track their own deadline token so a short call exiting never leaves
# a longer active call stuck at the shorter timeout (or leaks on exit).
_timeout_lock = threading.Lock()
_active_timeouts: dict[int, float] = {}
_next_timeout_token = 0
_saved_default_timeout: float | None = None


def call_with_timeout(fn, timeout: float):
    """Run *fn* on a daemon thread; return ``TIMEOUT`` if it exceeds *timeout*.

    Sets a socket-level deadline so third-party HTTP libs that ignore
    ``requests`` timeout kwargs cannot hang past *timeout*.
    """
    import socket as _socket

    result = [None]
    exc = [None]

    def _apply_effective_timeout() -> None:
        if not _active_timeouts:
            _socket.setdefaulttimeout(_saved_default_timeout)
            return
        target = min(_active_timeouts.values())
        if _saved_default_timeout is not None:
            target = min(target, _saved_default_timeout)
        _socket.setdefaulttimeout(target)

    def _enter_timeout() -> int:
        global _next_timeout_token, _saved_default_timeout
        with _timeout_lock:
            if not _active_timeouts:
                _saved_default_timeout = _socket.getdefaulttimeout()
            _next_timeout_token += 1
            token = _next_timeout_token
            _active_timeouts[token] = timeout
            try:
                _apply_effective_timeout()
            except Exception:
                logger.debug("Failed to set socket timeout", exc_info=True)
            return token

    def _exit_timeout(token: int) -> None:
        with _timeout_lock:
            _active_timeouts.pop(token, None)
            try:
                _apply_effective_timeout()
            except Exception:
                logger.debug("Failed to restore socket timeout", exc_info=True)

    def _target():
        token = _enter_timeout()
        try:
            result[0] = fn()
        except Exception as e:
            exc[0] = e
        finally:
            _exit_timeout(token)

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout=timeout)
    if t.is_alive():
        logger.debug(
            "Provider %s timed out after %.1fs", getattr(fn, "__name__", "?"), timeout
        )
        return TIMEOUT
    if exc[0] is not None:
        raise exc[0]
    return result[0]
