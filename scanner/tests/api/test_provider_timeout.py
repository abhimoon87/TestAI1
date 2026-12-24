"""Timeout helper tests: the process socket default must round-trip cleanly."""

import socket
import threading
import time

from scanner.api.providers import TIMEOUT, call_with_timeout


def test_call_with_timeout_restores_default_timeout():
    old = socket.getdefaulttimeout()
    try:
        socket.setdefaulttimeout(None)
        assert call_with_timeout(lambda: socket.getdefaulttimeout(), 1.0) == 1.0
        # old=None used to be skipped on restore, leaking the timeout forever.
        assert socket.getdefaulttimeout() is None

        # A timed-out worker that later finishes must still restore the default.
        assert call_with_timeout(lambda: time.sleep(0.2), 0.01) is TIMEOUT
        deadline = time.monotonic() + 2.0
        while socket.getdefaulttimeout() is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert socket.getdefaulttimeout() is None
    finally:
        socket.setdefaulttimeout(old)


def test_overlapping_calls_do_not_clobber_default():
    old = socket.getdefaulttimeout()
    entered = threading.Event()
    release = threading.Event()
    out = {}

    def slow():
        entered.set()
        release.wait(5)
        return "slow-done"

    try:
        socket.setdefaulttimeout(None)
        th = threading.Thread(
            target=lambda: out.setdefault("first", call_with_timeout(slow, 5.0))
        )
        th.start()
        assert entered.wait(2)
        # Overlapping call runs at the tighter 1s timeout; after it exits the
        # still-active 5s call reasserts its own timeout.
        assert call_with_timeout(lambda: socket.getdefaulttimeout(), 1.0) == 1.0
        assert socket.getdefaulttimeout() == 5.0
        release.set()
        th.join(5)
        assert out.get("first") == "slow-done"
        assert socket.getdefaulttimeout() is None
    finally:
        release.set()
        socket.setdefaulttimeout(old)


def test_short_inner_timeout_restores_outer_timeout_on_exit():
    """A short overlapping call exiting must restore the longer active timeout."""
    old = socket.getdefaulttimeout()
    entered = threading.Event()
    release = threading.Event()
    out = {}

    def outer():
        entered.set()
        release.wait(5)
        return "outer-done"

    try:
        socket.setdefaulttimeout(None)
        th = threading.Thread(
            target=lambda: out.setdefault("outer", call_with_timeout(outer, 30.0))
        )
        th.start()
        assert entered.wait(2)
        assert socket.getdefaulttimeout() == 30.0

        assert call_with_timeout(lambda: socket.getdefaulttimeout(), 1.0) == 1.0
        # Short call exited while outer 30s call is still active -> restored to 30.0
        assert socket.getdefaulttimeout() == 30.0

        release.set()
        th.join(5)
        assert out.get("outer") == "outer-done"
        assert socket.getdefaulttimeout() is None
    finally:
        release.set()
        socket.setdefaulttimeout(old)
