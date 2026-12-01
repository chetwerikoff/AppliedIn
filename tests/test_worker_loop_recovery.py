"""Offline regression for the evaluate worker's iteration recovery."""
import sys
import threading
from types import SimpleNamespace

import pytest
from redis.exceptions import TimeoutError

import daemon
from core import flags


def test_worker_loop_recovers_after_queue_timeout(monkeypatch):
    stop_event = threading.Event()
    events = []
    pk = "example-co#test-job"
    attempts = 0

    def drain(queue_name):
        nonlocal attempts
        attempts += 1
        events.append(("drain", queue_name))
        if attempts == 1:
            raise TimeoutError("synthetic queue timeout")
        if attempts == 2:
            return [{"pk": pk}]
        if attempts == 3:
            stop_event.set()
            return []
        pytest.fail("worker did not stop after the third iteration")

    stores = SimpleNamespace(queue=SimpleNamespace(drain=drain),
                             tailor_queue="test-tailor")
    monkeypatch.setattr(daemon, "make_stores", lambda: stores)
    monkeypatch.setattr(flags, "paused", lambda: False)
    monkeypatch.setattr(daemon, "_evaluate_one",
                        lambda job_pk: events.append(("evaluate", job_pk)))
    monkeypatch.setattr(daemon, "_sweep_found",
                        lambda _stores: events.append(("sweep",)))
    monkeypatch.setattr(daemon, "time",
                        SimpleNamespace(sleep=lambda seconds: events.append(("sleep", seconds))))
    monkeypatch.setattr(daemon.log, "exception",
                        lambda _message: events.append(("exception", type(sys.exc_info()[1]))))

    daemon._worker_loop(stop_event)

    # A transient failure must back off, process the next item, and reach
    # another iteration without requiring a new worker or a real Redis client.
    assert stop_event.is_set()
    assert events == [
        ("drain", "test-tailor"),
        ("exception", TimeoutError),
        ("sleep", daemon.POLL_INTERVAL),
        ("drain", "test-tailor"),
        ("evaluate", pk),
        ("sleep", daemon.POLL_INTERVAL),
        ("drain", "test-tailor"),
        ("sweep",),
        ("sleep", daemon.POLL_INTERVAL),
    ]
