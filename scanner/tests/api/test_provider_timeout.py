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
        # Overlapping call tightens the default and restores only when the
        # last active call finishes.
        assert call_with_timeout(lambda: socket.getdefaulttimeout(), 1.0) == 1.0
        assert socket.getdefaulttimeout() == 1.0
        release.set()
        th.join(5)
        assert out.get("first") == "slow-done"
        assert socket.getdefaulttimeout() is None
    finally:
        release.set()
        socket.setdefaulttimeout(old)
