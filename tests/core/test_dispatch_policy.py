"""Offline explicit company dispatch and posting-review guards."""

import pytest


def _posting_review_surface(monkeypatch):
    """Call local route closures directly: no HTTP, browser, Redis server or worker."""
    from types import SimpleNamespace

    import fakeredis
    import server
    from core.models import JobRecord, Status
    from core.storage.local import RedisTracking
    from tools import posting_guard as pg

    tracking = RedisTracking(fakeredis.FakeRedis(decode_responses=True))
    body = "Build useful synthetic systems for distributed teams. " * 20
    versions = {}
    for number in (1, 2):
        ident = f"job-{number}"
        pk = f"example-co#{ident}"
        guarded = pg.analyze(body, source_required=True)
        assert tracking.put_new(JobRecord(
            company="example-co", job_id=ident, title="Test role",
            jd_url=f"https://jobs.ashbyhq.com/example-co/{ident}",
            jd_text=guarded["text"], posting_guard=guarded["posting_guard"]))
        tracking.set_status(pk, Status.TAILORED, gate_reason="approval")
        versions[pk] = tracking.get_current(pk)["posting_guard"]["generation"]

    monkeypatch.setattr(server, "get_settings", lambda: SimpleNamespace(
        mode="local", config_dir="/synthetic", local_dir="/synthetic"))
    monkeypatch.setattr(server, "make_stores", lambda *args: SimpleNamespace(tracking=tracking))

    from core import apply_queue

    class FakeQueue:
        started = []
        inserted = []
        running = []

        def __init__(self, client):
            assert client is tracking.r

        def depth(self):
            return {"running": list(self.running)}

        def start_flush(self, company):
            self.started.append(company)
            return True

        def stop_flush(self, company):
            self.started.remove(company)

        def put(self, pk, company):
            self.inserted.append((pk, company))

    monkeypatch.setattr(apply_queue, "ApplyQueue", FakeQueue)
    app = server.create_app()
    routes = {item.path: item.endpoint for item in app.routes
              if getattr(item, "path", "").startswith("/actions/")}
    return SimpleNamespace(routes=routes, tracking=tracking,
                           versions=versions, queue=FakeQueue)


def test_batch_review_is_all_preflighted_before_grant_and_queue(monkeypatch):
    from fastapi import BackgroundTasks

    env = _posting_review_surface(monkeypatch)
    pks = list(env.versions)
    valid_first_invalid_second = {
        pks[0]: env.versions[pks[0]], pks[1]: "superseded-generation"}
    background = BackgroundTasks()
    result = env.routes["/actions/apply-selection"]({
        "company": "example-co", "pks": pks,
        "guard_generations": valid_first_invalid_second,
    }, background)
    assert result["ok"] is False
    assert not env.queue.started and not env.queue.inserted
    assert background.tasks == []
    assert all(not env.tracking.get_current(pk).get("reviewed_guard_generation")
               for pk in pks)

    completed = BackgroundTasks()
    result = env.routes["/actions/apply-selection"]({
        "company": "example-co", "pks": pks,
        "guard_generations": env.versions,
    }, completed)
    assert result["ok"] and result["queued"] == 2
    assert env.queue.inserted == [(pk, "example-co") for pk in pks]
    assert len(completed.tasks) == 1  # not executed in an offline endpoint test
    for pk in pks:
        row = env.tracking.get_current(pk)
        assert row["reviewed_guard_generation"] == env.versions[pk]
        assert row["status"] == "tailored"


def test_busy_company_does_not_persist_displayed_review_grant(monkeypatch):
    from fastapi import BackgroundTasks

    env = _posting_review_surface(monkeypatch)
    env.queue.running = ["example-co"]
    pk = next(iter(env.versions))
    response = env.routes["/actions/apply-selection"]({
        "company": "example-co", "pks": [pk],
        "guard_generations": {pk: env.versions[pk]},
    }, BackgroundTasks())
    assert response["ok"] is False
    assert not env.tracking.get_current(pk).get("reviewed_guard_generation")
    assert not env.queue.started and not env.queue.inserted


@pytest.mark.parametrize("supplied", [None, "", "old-review-token"])
def test_single_apply_now_requires_visible_exact_generation(monkeypatch, supplied):
    from fastapi import BackgroundTasks

    env = _posting_review_surface(monkeypatch)
    pk = next(iter(env.versions))
    response = env.routes["/actions/apply-now/{pk}"](
        pk, BackgroundTasks(), {"posting_guard_generation": supplied})
    assert response["ok"] is False
    assert "posting" in response["error"].lower()
    assert not env.tracking.get_current(pk).get("reviewed_guard_generation")
    assert not env.queue.inserted


def test_company_drain_folds_flat_work_and_stops_with_lease_released(monkeypatch):
    from types import SimpleNamespace

    import fakeredis
    import server
    from fastapi import BackgroundTasks
    from agent import run
    from core.apply_queue import ApplyQueue
    from core.models import JobRecord, Status
    from core.storage.local import RedisQueue, RedisTracking
    from tools import submit_hold

    redis = fakeredis.FakeRedis(decode_responses=True)
    tracking = RedisTracking(redis)
    flat = RedisQueue(redis)
    stores = SimpleNamespace(tracking=tracking, queue=flat, apply_queue="synthetic")
    q = ApplyQueue(redis)
    for company, ident in [("example-co", "first"), ("example-co", "second"),
                           ("other-co", "other"), ("example-co", "held")]:
        job = JobRecord(company=company, job_id=ident, title="Synthetic role",
                        jd_url="https://example.invalid/" + ident,
                        jd_text=f"Synthetic job description for {ident}.")
        assert tracking.put_new(job, status=Status.TAILORED)
    tracking.set_status("example-co#first", Status.TAILORED,
                        apply_requested_at="synthetic")
    submit_hold.mark("example-co#held", tracking=tracking)
    flat.enqueue(stores.apply_queue, {"pk": "example-co#first"})
    flat.enqueue(stores.apply_queue, {"pk": "example-co#held"})
    q.put("example-co#second", "example-co", queued_at=999999999999.0)
    q.put("other-co#other", "other-co")
    calls = []

    def fake_run(item, queue):
        assert item["company"] == "example-co"
        assert item["pk"] in queue.in_flight()
        calls.append(item)
        queue.done(item)
        queue.stop_flush("example-co")

    monkeypatch.setattr(run, "run_queued", fake_run)
    monkeypatch.setattr(server, "make_stores", lambda *args: stores)
    monkeypatch.setattr(server, "get_settings", lambda: SimpleNamespace(
        mode="local", config_dir="/synthetic", local_dir="/synthetic"))
    app = server.create_app()
    drain = next(route.endpoint for route in app.routes
                 if getattr(route, "path", "") == "/actions/drain-company")
    bg = BackgroundTasks()
    result = drain({"company": "example-co"}, bg)
    assert result["ok"] and result["queued"] == 2 and calls == []
    assert len(bg.tasks) == 1
    task = bg.tasks[0]
    task.func(*task.args, **task.kwargs)
    assert len(calls) == 1
    assert calls[0]["pk"] == "example-co#first" and calls[0]["requested"]
    assert q.in_flight() == set() and q.flushing() == set()
    assert {item["pk"] for item in q.pending()} == {
        "example-co#second", "other-co#other"}
    assert submit_hold.blocked("example-co#held", tracking.get("example-co#held"),
                               tracking=tracking)
