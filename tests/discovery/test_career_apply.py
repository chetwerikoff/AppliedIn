"""An Apply click authorizes exact rows, never the rest of a company's queue."""
# ruff: noqa: F811

import json
from unittest.mock import Mock

import pytest

from core.apply_queue import ApplyQueue
from core.models import Status
from discovery import career_apply
from discovery import career_ops as co
from tests.discovery.test_career_ops import board  # noqa: F401


def test_apply_request_is_durable_before_evaluation_can_start(board):
    stores, rows = board

    def enqueue(queue, message):
        record = stores.tracking.get(message["pk"])
        assert record["apply_requested_at"]
        assert record["discovery_source"] == "career_ops"
        assert queue == stores.tailor_queue

    stores.queue.enqueue.side_effect = enqueue
    result = co.prepare([rows[0]["id"]], apply_requested=True)
    assert len(result["pks"]) == 1
    assert stores.tracking.get("acme#two") is None


def test_manual_apply_queues_only_the_selected_job_without_dispatch(board, monkeypatch):
    # Selection retains the exact request for explicit processing. No daemon
    # worker may lease it or start another role at the same company.
    from agent import run

    stores, rows = board
    result = co.prepare([rows[0]["id"]], apply_requested=True)
    pk = result["pks"][0]
    queue = ApplyQueue(stores.tracking.r)
    queue.put("acme#unselected", "Acme")

    def tailor(key, st, **kwargs):
        assert key == pk and kwargs["prepare_only"]
        st.tracking.set_status(pk, Status.TAILORED, resume_s3_key="resume.pdf")
        return {"result": "prepared"}

    monkeypatch.setattr(run, "run_job", tailor)
    dispatch = Mock()
    monkeypatch.setattr(run, "run_queued", dispatch)
    career_apply.run_selected([pk], stores)
    pending = {item["pk"]: item for item in queue.pending()}
    assert set(pending) == {pk, "acme#unselected"}
    # pending() is a reporting view, not the stored dispatch payload.
    stored = {item["pk"]: item for item in map(
        json.loads, queue.r.lrange("applyq:co:acme", 0, -1))}
    assert stored[pk]["requested"] is True
    assert stored["acme#unselected"]["requested"] is False
    assert stores.tracking.get(pk)["gate_reason"] == ""  # not waiting on a question
    assert not queue.in_flight() and not queue.flushing()
    dispatch.assert_not_called()


def test_a_system_pause_holds_even_requested_roles(board, monkeypatch):
    # A non-releasable system pause stays held on the surviving heartbeat;
    # a queued request is not autonomous dispatch authority.
    import threading

    import daemon
    from agent import run
    from core import flags

    stores, _ = board
    queue = ApplyQueue(stores.tracking.r)
    queue.put("acme#one", "Acme", requested=True)
    monkeypatch.setattr(flags, "_redis", lambda: stores.tracking.r)
    monkeypatch.setattr(flags, "paused", lambda: flags.get_flag("paused") == "yes")
    assert flags.auto_pause(releasable=False)
    dispatch = Mock()
    monkeypatch.setattr(run, "run_queued", dispatch)
    lease = Mock(side_effect=AssertionError("heartbeat must never lease application work"))
    monkeypatch.setattr(ApplyQueue, "next", lease)
    stop = threading.Event()
    monkeypatch.setattr(daemon.time, "sleep", lambda seconds: stop.set())
    daemon._heartbeat_loop(stop, stores)
    assert flags.paused()
    assert flags.get_flag("paused_reason") == flags.DISCONNECT_PAUSE_REASON
    assert [item["pk"] for item in queue.pending()] == ["acme#one"]
    assert not queue.in_flight()
    lease.assert_not_called()
    dispatch.assert_not_called()


def test_a_browser_fault_keeps_the_owners_apply(board, monkeypatch):
    # Honeycomb and Docker sat for twelve days: the extension was disconnected,
    # the role went back as an ordinary queued job, and gated mode parked it
    # behind an approval nobody was asked for.
    from agent.run import _requeue_untouched

    stores, rows = board
    pk = co.prepare([rows[0]["id"]], apply_requested=True)["pks"][0]
    _requeue_untouched(pk, stores)
    assert stores.tracking.get(pk)["gate_reason"] == ""
    folded = []
    stores.queue.enqueue.side_effect = lambda q, m: folded.append(m)
    _requeue_untouched(pk, stores)
    assert folded == [{"pk": pk}]


@pytest.mark.parametrize(
    "status,pdf",
    [
        (Status.SKIPPED, ""),
        (Status.NEEDS_HUMAN, "resume.pdf"),
        (Status.FAILED, ""),
        (Status.TAILORED, ""),
    ],
)
def test_rejected_missing_resume_or_unanswered_questions_never_submit(
    board, monkeypatch, status, pdf
):
    from agent import run

    stores, rows = board
    pk = co.prepare([rows[0]["id"]], apply_requested=True)["pks"][0]
    monkeypatch.setattr(
        run, "run_job", lambda *_a, **_k: stores.tracking.set_status(pk, status, resume_s3_key=pdf)
    )
    submit = Mock()
    monkeypatch.setattr(run, "run_queued", submit)
    career_apply.run_selected([pk], stores)
    submit.assert_not_called()
    assert not ApplyQueue(stores.tracking.r).flushing()


def test_prepare_only_selection_does_not_authorize_manual_submit(board, monkeypatch):
    from agent import run

    stores, rows = board
    pk = co.prepare([rows[0]["id"]])["pks"][0]
    execute = Mock()
    monkeypatch.setattr(run, "run_job", execute)
    career_apply.run_selected([pk], stores)
    execute.assert_not_called()


@pytest.mark.parametrize(
    "outcome,authorized,expected",
    [
        ("prepared", True, True),
        ("prepared", False, False),
        ("gated", True, False),
        ("skipped", True, False),
        ("failed", True, False),
    ],
)
def test_completed_pipeline_advances_only_explicit_apply_requests(
    board, monkeypatch, outcome, authorized, expected
):
    from agent import run

    stores, rows = board
    pk = co.prepare([rows[0]["id"]], apply_requested=authorized)["pks"][0]

    async def review(*_args, **kwargs):
        assert kwargs["prepare_only"] is True
        return {"result": outcome}

    monkeypatch.setattr(run, "_run_job_async", review)
    queue = Mock(return_value={"result": "queued"})
    monkeypatch.setattr(run, "_enqueue_apply", queue)
    run.run_job(pk, stores)
    assert queue.called is expected
    if expected:
        queue.assert_called_once_with(pk, stores, priority=True)
