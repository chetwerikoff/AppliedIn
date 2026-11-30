"""In-process wake signal for the daemon's apply loop.

The loop sleeps a long interval while nothing is dispatchable (#439). Anything
in the same process that can create dispatchable work, or change what the loop
may dispatch, sets this event so the loop looks again at once instead of at the
next idle tick. Writers in another process cannot set it; the loop's idle
interval is the bound for them.
"""
from __future__ import annotations

import threading

APPLY_WAKE = threading.Event()


def wake() -> None:
    APPLY_WAKE.set()
