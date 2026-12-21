"""Shared timeout helpers for provider/fetcher calls that can hang."""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

TIMEOUT = object()  # Sentinel for timed-out provider calls

# Refcounted process-default socket timeout: overlapping call_with_timeout
# workers must not restore each other's temporary value or leak it forever.
_timeout_lock = threading.Lock()
_timeout_depth = 0
_saved_default_timeout: float | None = None


def call_with_timeout(fn, timeout: float):
    """Run *fn* on a daemon thread; return ``TIMEOUT`` if it exceeds *timeout*.

    Sets a socket-level deadline so third-party HTTP libs that ignore
    ``requests`` timeout kwargs cannot hang past *timeout*.
    """
    import socket as _socket

    global _timeout_depth, _saved_default_timeout

    result = [None]
    exc = [None]

    def _enter_timeout():
        global _timeout_depth, _saved_default_timeout
        with _timeout_lock:
            if _timeout_depth == 0:
                _saved_default_timeout = _socket.getdefaulttimeout()
            try:
                cur = _socket.getdefaulttimeout()
                if cur is None or timeout < cur:
                    _socket.setdefaulttimeout(timeout)
            except Exception:
                logger.debug("Failed to set socket timeout", exc_info=True)
            _timeout_depth += 1

    def _exit_timeout():
        global _timeout_depth
        with _timeout_lock:
            _timeout_depth -= 1
            if _timeout_depth == 0:
                try:
                    _socket.setdefaulttimeout(_saved_default_timeout)
                except Exception:
                    logger.debug("Failed to restore socket timeout", exc_info=True)

    def _target():
        _enter_timeout()
        try:
            result[0] = fn()
        except Exception as e:
            exc[0] = e
        finally:
            _exit_timeout()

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
