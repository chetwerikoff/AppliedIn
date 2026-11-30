"""The apply loop must not busy poll while nothing is dispatchable (#439).

The code apply path has been frozen since 2026-11-04, so the loop spent its life
finding an empty queue every POLL_INTERVAL and holding the GIL while dashboard
requests waited. Idle now means a long sleep that an in-process `put` ends.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import fakeredis
import pytest

import daemon
from core import flags
from core.apply_queue import ApplyQueue
from core.apply_wake import APPLY_WAKE


@pytest.fixture
def loop(monkeypatch):
    q = ApplyQueue(fakeredis.FakeRedis(decode_responses=True))
    stores = SimpleNamespace(
        tracking=SimpleNamespace(r=q.r, get=lambda pk: {}, all=lambda: []),
        queue=SimpleNamespace(drain=lambda url: []),
        apply_queue="apply")
    calls = {"next": 0, "reclaim": 0}

    def _next(_q, _mode):
        calls["next"] += 1
        return None

    def _reclaim(_stores, _q):
        calls["reclaim"] += 1

    monkeypatch.setattr(daemon, "make_stores", lambda: stores)
    monkeypatch.setattr(daemon, "next_dispatchable", _next)
    monkeypatch.setattr(daemon, "_reclaim_orphans", _reclaim)
    monkeypatch.setattr(flags, "paused", lambda: False)
    monkeypatch.setattr(flags, "apply_mode", lambda: "auto")
    monkeypatch.setattr(flags, "apply_concurrency", lambda: 1)
    monkeypatch.setattr(daemon, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(daemon, "APPLY_IDLE_INTERVAL", 30.0)
    APPLY_WAKE.clear()
    stop = threading.Event()
    t = threading.Thread(target=daemon._apply_loop, args=(stop,), daemon=True)
    t.start()
    yield q, calls
    stop.set()
    APPLY_WAKE.set()
    t.join(5)
    assert not t.is_alive()


def _wait_for(pred, timeout=30.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_idle_default_is_at_least_a_minute():
    assert daemon.APPLY_IDLE_INTERVAL >= 60


def test_idle_loop_does_not_poll(loop):
    _q, calls = loop
    assert _wait_for(lambda: calls["next"] >= 1)
    time.sleep(0.5)                   # the old loop ticked ~50 times in this window
    assert calls["next"] == 1
    assert calls["reclaim"] == 1


def test_put_wakes_idle_loop_promptly(loop):
    q, calls = loop
    assert _wait_for(lambda: calls["next"] >= 1)
    time.sleep(0.1)
    before = dict(calls)
    q.put("acme#1", "Acme")
    assert _wait_for(lambda: calls["next"] > before["next"], timeout=10.0)


def test_orphan_recovery_still_runs_on_the_wake_pass(loop):
    q, calls = loop
    assert _wait_for(lambda: calls["reclaim"] >= 1)
    time.sleep(0.1)
    before = calls["reclaim"]
    q.done({"pk": "acme#1", "company": "Acme"})   # releasing a lease wakes it too
    assert _wait_for(lambda: calls["reclaim"] > before, timeout=10.0)


def test_flag_write_wakes_idle_loop(loop, monkeypatch):
    _q, calls = loop
    monkeypatch.setattr(flags, "_redis", lambda: fakeredis.FakeRedis(decode_responses=True))
    assert _wait_for(lambda: calls["next"] >= 1)
    time.sleep(0.1)
    before = calls["next"]
    flags.set_flag("apply_mode", "auto")
    assert _wait_for(lambda: calls["next"] > before, timeout=10.0)


def test_heartbeat_and_unrelated_flags_do_not_end_the_idle_wait(loop, monkeypatch):
    """The daemon's heartbeat writes a flag every 10 s in this same process. Waking
    on it turned the 60 s idle wait into a ~10 s one (#439 review)."""
    _q, calls = loop
    monkeypatch.setattr(flags, "_redis", lambda: fakeredis.FakeRedis(decode_responses=True))
    assert _wait_for(lambda: calls["next"] >= 1)
    time.sleep(0.1)
    before = dict(calls)
    flags.beat_workers(["apply", "worker"])
    flags.beat_workers(["apply", "worker"], now=1.0)
    for name in ("heartbeat", "last_discovery_at", "llm_error", "fetch_refused"):
        flags.set_flag(name, "x")
    time.sleep(0.5)
    assert calls == before


def test_manual_unpause_wakes_the_loop_to_dispatch_eligible_work(monkeypatch):
    """Resuming must start already queued work now, not at the next idle tick."""
    r = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(flags, "_redis", lambda: r)
    q = ApplyQueue(r)
    q.put("acme#1", "Acme")
    flags.set_manual_pause(True)
    APPLY_WAKE.clear()
    flags.set_manual_pause(False)
    assert APPLY_WAKE.is_set()
    assert flags.get_flag("paused") == "no"
    assert q.next() is not None            # the eligible item is there to dispatch


def test_release_auto_pause_wakes_the_loop(monkeypatch):
    r = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(flags, "_redis", lambda: r)
    r.hset("appliedin:flags", mapping={"paused": "yes", "paused_auto": flags.AUTO_PAUSE_MARKER,
                                      "paused_reason": flags.DISCONNECT_PAUSE_REASON})
    APPLY_WAKE.clear()
    assert flags.release_auto_pause() is True
    assert APPLY_WAKE.is_set()
