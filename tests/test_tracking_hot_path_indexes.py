"""Offline end-to-end proof for the local tracking hot paths (#471).

Only the external posting reader, preparation and unrelated runtime signals
are stubbed. The API, matcher, row writes and Redis projections are production
code over an isolated Redis-compatible store.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from datetime import date, datetime, timezone
from types import ModuleType, SimpleNamespace

import fakeredis
import pytest
from fastapi.testclient import TestClient

import server
from core.ids import make_pk
from core.models import JobRecord, Status
from core.storage.base import REPAIR_READER_FIELDS
from core.storage.local import RedisTracking, TrackingIndexUnavailable
from tools import jd, posting_guard as pg, submit_review


ASHBY = "https://jobs.ashbyhq.com/example-co/job-1"
GREENHOUSE = "https://boards.greenhouse.io/example-co/jobs/4242"
CUSTOM = "https://careers.example-co.test/jobs/engineer?gh_jid=4242"
TITLE = "Synthetic Platform Engineer"
BODY = ("Build reliable synthetic integrations and maintain safe offline tests. "
        "The posting and employer are fictional. ") * 10


def _identity(url):
    result = server._manual_role_identity(url)
    assert result is not None
    return result


def _row(url, *, company="Example Co", status="found", ats=None, job_id=None,
         **attrs):
    identity = _identity(url)
    jid = identity["job_id"] if job_id is None else job_id
    return {"pk": make_pk(company, jid), "company": company, "job_id": jid,
            "ats": identity["ats"] if ats is None else ats, "jd_url": url,
            "status": status, "title": TITLE, **attrs}


def _seed(tracking, row, *, key=None):
    # Deliberately bypass all new writers to represent existing pre-index rows.
    tracking.r.set("app:" + (key or row["pk"]), json.dumps(row))


def _snapshot(tracking):
    return {key: tracking.r.get(key)
            for key in tracking.r.scan_iter("app:*")}


@pytest.fixture
def world(monkeypatch):
    raw = fakeredis.FakeRedis(decode_responses=True)
    tracking = RedisTracking(raw)
    reads, runs, commands = [], [], []
    proofs = {}
    stores = SimpleNamespace(tracking=tracking)

    monkeypatch.setattr(server, "make_stores", lambda *_: stores)
    monkeypatch.setattr(submit_review, "recover_orphans", lambda: None)
    monkeypatch.setattr(server.submit_hold, "blocked", lambda *a, **k: False)
    monkeypatch.setattr(server, "_review_row_conflict", lambda row: False)
    monkeypatch.setattr(jd, "_workable_request", lambda *_: None)

    def page(url, headers, **kwargs):
        posting = {"@type": "JobPosting", "url": url, "title": TITLE,
                   "hiringOrganization": {"name": "Example Co"}}
        return ('<script type="application/ld+json">' + json.dumps(posting)
                + "</script><p>" + BODY + "</p>", url)

    def reader(url, **kwargs):
        reads.append(url)
        inspected = pg.analyze(BODY, html_variants=["<p>" + BODY + "</p>"],
                               source_required=True, source_complete=True)
        meta = {**inspected, "title": TITLE, "company": "Example Co",
                "source_kind": "ats_html", "source_url": url,
                "source_identity": {}}
        if url in proofs:
            meta["native_record_identity"] = proofs[url]
        return meta

    monkeypatch.setattr(jd, "_get", page)
    monkeypatch.setattr(jd, "fetch_jd_meta", reader)
    worker = ModuleType("agent.run")
    worker.run_job = lambda pk, storage: runs.append(pk)
    events = ModuleType("core.events")
    events.emit = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "agent.run", worker)
    monkeypatch.setitem(sys.modules, "core.events", events)

    from core import flags, preparation
    from discovery import handler
    from tools import browser_runtime
    import core.apply_queue as apply_queue

    monkeypatch.setattr(preparation, "snapshot", lambda: [])
    monkeypatch.setattr(handler, "scanning", lambda: [])
    monkeypatch.setattr(handler, "active", lambda: False)
    monkeypatch.setattr(browser_runtime, "browser_status", lambda settings: {})
    monkeypatch.setattr(server, "_discovery_running", lambda: False)
    monkeypatch.setattr(server, "_applying_now", lambda: 0)
    monkeypatch.setattr(server, "_throttle_state", lambda: {})
    for name, value in {"llm_error": None, "paused": False, "apply_mode": "manual",
                        "submit_review_enabled": False, "browser_headless": False,
                        "workers_down": []}.items():
        monkeypatch.setattr(flags, name, lambda value=value: value)

    class NoApplicationQueue:
        def __init__(self, client):
            assert client is raw

        def pending(self, **kwargs):
            return []

        def __getattr__(self, name):
            raise AssertionError("Unexpected queue operation: " + name)

    monkeypatch.setattr(apply_queue, "ApplyQueue", NoApplicationQueue)

    # Redis-py buffers pipeline operations separately from direct commands.
    # Recording both prevents a pipeline from concealing a full row walk.
    real_execute = raw.execute_command
    real_pipeline = raw.pipeline

    def execute(*args, **kwargs):
        commands.append(args)
        return real_execute(*args, **kwargs)

    def pipeline(*args, **kwargs):
        pipe = real_pipeline(*args, **kwargs)
        original = pipe.execute_command

        def execute_pipeline(*command, **options):
            commands.append(command)
            return original(*command, **options)

        pipe.execute_command = execute_pipeline
        return pipe

    monkeypatch.setattr(raw, "execute_command", execute)
    monkeypatch.setattr(raw, "pipeline", pipeline)
    with TestClient(server.create_app()) as client:
        yield SimpleNamespace(client=client, tracking=tracking, raw=raw,
                              reads=reads, runs=runs, proofs=proofs,
                              commands=commands)


def _post(world, url):
    world.commands.clear()
    return world.client.post("/actions/apply-role", json={"url": url})


def _hot_row_reads(commands):
    reads = []
    for command in commands:
        op = str(command[0]).upper()
        assert op not in {"SCAN", "KEYS", "SSCAN"}, command
        if op in {"GET", "MGET"}:
            reads.extend(key for key in command[1:]
                         if isinstance(key, str) and key.startswith("app:"))
    return reads


def _assert_refusal(world, url, error):
    before = _snapshot(world.tracking)
    runs = list(world.runs)
    result = _post(world, url)
    assert result.status_code == 200, result.text
    assert result.json() == {"ok": False, "error": error}
    reads = _hot_row_reads(world.commands)
    assert _snapshot(world.tracking) == before
    assert world.runs == runs
    return reads


@pytest.mark.parametrize("kind,status", [
    ("canonical", "applied"), ("native", "applied_manual"),
    ("legacy", "applied"), ("exact-native", "applied_manual"),
])
def test_preindex_duplicates_and_bounded_candidate_reads(world, kind, status):
    url = ASHBY
    if kind == "native":
        row = _row(url, company="Old Example Label", job_id="job-1", status=status)
    elif kind == "legacy":
        row = _row(url, company="Old Example Label", ats="custom",
                   job_id=hashlib.sha1(url.encode()).hexdigest()[:12], status=status)
    elif kind == "exact-native":
        url = "https://example-co.recruitee.com/o/engineer"
        row = _row(url, ats="recruitee", job_id="offer-123", status=status)
    else:
        row = _row(url, status=status)
    _seed(world.tracking, row)
    world.tracking.rebuild_indexes()
    reads = _assert_refusal(world, url, "duplicate_application")
    assert "app:" + row["pk"] in reads and not world.reads
    for i in range(120):
        # Write through the ready store; no maintenance scan is needed.
        world.tracking.put_new(JobRecord(
            company="Unrelated Example", job_id=f"unrelated-{i}", title=TITLE,
            jd_url=f"https://jobs.ashbyhq.com/unrelated-example/unrelated-{i}",
            jd_text="", ats="ashby"))
    assert _assert_refusal(world, url, "duplicate_application") == reads


def test_ambiguous_twins_direct_pk_and_exact_native_conflict(world):
    _seed(world.tracking, _row(ASHBY, company="Old Label", job_id="job-1"))
    _seed(world.tracking, _row(ASHBY, company="Another Label"))
    direct_url = "https://jobs.ashbyhq.com/example-co/direct"
    direct = _row(direct_url)
    direct["jd_url"] = "https://jobs.ashbyhq.com/other-co/direct"
    _seed(world.tracking, direct)
    exact = "https://example-co.recruitee.com/o/engineer"
    _seed(world.tracking, _row(exact, ats="recruitee", job_id="invalid offer ID"))
    world.tracking.rebuild_indexes()
    for url in (ASHBY, direct_url, exact):
        _assert_refusal(world, url, "ambiguous_posting_identity")
    assert not world.reads


def test_applied_twin_precedence_and_distinct_tenant_prepares_only(world):
    _seed(world.tracking, _row(ASHBY, company="Old Label", job_id="job-1",
                              status="applied"))
    _seed(world.tracking, _row(ASHBY, company="Another Label"))
    world.tracking.rebuild_indexes()
    _assert_refusal(world, ASHBY, "duplicate_application")
    distinct = "https://jobs.ashbyhq.com/other-co/job-1"
    result = _post(world, distinct)
    assert result.status_code == 200 and result.json()["ok"] is True
    assert result.json()["status"] == "running"
    pk = result.json()["pk"]
    assert world.runs == [pk] and world.reads == [distinct]
    assert world.tracking.get(pk)["jd_url"] == distinct
    assert not any(key.endswith("Old Label") for key in _hot_row_reads(world.commands))


def test_explicit_linkedin_aliases_and_short_link_original_lookup(world, monkeypatch):
    alias = "1234567890"
    linked = ASHBY + "?linkedin_job_id=" + alias
    row = _row(linked, status="applied_manual",
               posting_guard={"source_verified": True})
    _seed(world.tracking, row)
    short = "https://grnh.se/synthetic"
    short_row = _row(short, status="applied")
    _seed(world.tracking, short_row)
    world.tracking.rebuild_indexes()
    _assert_refusal(world, "https://www.linkedin.com/jobs/view/" + alias,
                    "protected_tracking_state")
    monkeypatch.setattr(server, "_resolve_short_link",
                        lambda url: GREENHOUSE if url == short else url)
    reads = _assert_refusal(world, short, "duplicate_application")
    assert "app:" + short_row["pk"] in reads
    assert not world.reads


def test_record_owned_greenhouse_conflict_keeps_malformed_storage_witness(world):
    # Contradictory exact source must win even over another applied witness.
    _seed(world.tracking, _row(CUSTOM, ats="greenhouse", job_id="4242",
                              status="applied", greenhouse_board="example-co"))
    conflicting = _row(CUSTOM, ats="greenhouse", job_id="wrong-id",
                       greenhouse_board="wrong-board")
    conflicting["pk"] = "malformed-pk"
    _seed(world.tracking, conflicting, key="actual-storage-key")
    world.proofs[GREENHOUSE] = {
        "source_url": GREENHOUSE, "company": "Example Co", "title": TITLE,
        "greenhouse_custom_url": CUSTOM, "greenhouse_job_id": "4242",
        "greenhouse_board": "example-co",
    }
    world.tracking.rebuild_indexes()
    reads = _assert_refusal(world, GREENHOUSE, "ambiguous_posting_identity")
    assert "app:actual-storage-key" in reads and world.reads == [GREENHOUSE]


def test_workday_contexts_do_not_share_candidate_membership(world):
    url = "https://example-co.wd5.myworkdayjobs.com/External/job/Remote/Role_JR0099"
    sibling = url.replace("/External/", "/Internal/")
    _seed(world.tracking, _row(url, status="applied"))
    world.tracking.rebuild_indexes()
    assert world.tracking.manual_candidates(_identity(sibling)) == []
    # The existing page-only identity rules remain separately covered by
    # test_server_row_identity; here use the reader's bound synthetic pair.
    world.proofs[sibling] = {"source_url": sibling, "company": "Example Co", "title": TITLE}
    result = _post(world, sibling)
    assert result.status_code == 200 and result.json()["ok"] is True, result.text
    assert result.json()["status"] == "running"
    assert world.runs == [result.json()["pk"]]
    _hot_row_reads(world.commands)


def test_unready_and_interrupted_rebuild_refuse_reads_and_writes(world, monkeypatch):
    row = _row(ASHBY, status="applied")
    _seed(world.tracking, row)
    original = _snapshot(world.tracking)

    def unavailable():
        for result in (_post(world, ASHBY), world.client.get("/stats")):
            assert result.status_code == 503
            assert result.json()["detail"] == "tracking_index_unavailable"
        assert not world.runs and not world.reads
        assert _snapshot(world.tracking) == original

    unavailable()
    real_mget = world.raw.mget

    def interrupted(keys, *args):
        with pytest.raises(TrackingIndexUnavailable):
            world.tracking.set_status("example-co#overlap", Status.FOUND)
        raise RuntimeError("synthetic rebuild interruption")

    with monkeypatch.context() as interrupted_patch:
        interrupted_patch.setattr(world.raw, "mget", interrupted)
        with pytest.raises(RuntimeError, match="synthetic rebuild interruption"):
            world.tracking.rebuild_indexes()
    assert world.raw.mget == real_mget
    unavailable()
    for _ in range(2):
        world.tracking.rebuild_indexes()
        _assert_refusal(world, ASHBY, "duplicate_application")
        assert _snapshot(world.tracking) == original
        assert world.client.get("/stats").json()["total_submitted"] == 1


@pytest.fixture
def local_day(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("POSIX host timezone required")
    old = os.environ.get("TZ")
    os.environ["TZ"] = "TST-03"
    time.tzset()
    instant = datetime(2030, 1, 1, 21, 15, tzinfo=timezone.utc)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.astimezone().replace(tzinfo=None)

    monkeypatch.setattr(server, "datetime", FrozenDatetime)
    try:
        yield date(2030, 1, 2)
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def test_indexed_stats_are_exact_and_do_not_read_historical_rows(world, local_day):
    stamps = [
        ("applied", "2030-01-01T20:59:59+00:00"),
        ("applied_manual", "2030-01-01T21:00:00Z"),
        ("applied", "2030-01-02T23:59:59+03:00"),
        ("applied_manual", "2030-01-03T00:00:00+03:00"),
        ("applied", None), ("applied_manual", "invalid"),
        ("applied", "2030-01-02T00:00:00"), ("found", "2030-01-02T05:00:00Z"),
    ]
    for i, (status, stamp) in enumerate(stamps):
        row = _row(ASHBY + f"-{i}", status=status, applied_at=stamp)
        _seed(world.tracking, row)
    _seed(world.tracking, {"pk": "meta#run#example", "status": "applied",
                           "applied_at": "2030-01-02T01:00:00Z"})
    before = _snapshot(world.tracking)
    world.tracking.rebuild_indexes()
    assert _snapshot(world.tracking) == before

    def stats(total, counts):
        world.commands.clear()
        response = world.client.get("/stats")
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["counts_by_status"] == counts
        assert payload["total_submitted"] == total
        assert payload["found_waiting"] == 1
        assert payload["today_submitted"] == 2
        assert _hot_row_reads(world.commands) == []
        assert not any(str(command[0]).upper() == "SMEMBERS"
                       and str(command[1]).startswith("status:")
                       for command in world.commands)

    stats(7, {"applied": 4, "applied_manual": 3, "found": 1})
    for i in range(150):
        world.tracking.set_status(f"example-co#historical-{i}", Status.APPLIED,
                                  applied_at="2000-01-01T00:00:00Z")
    stats(157, {"applied": 154, "applied_manual": 3, "found": 1})


def test_conditional_mutation_moves_identity_status_and_date_together(world, local_day):
    tracking = world.tracking
    tracking.rebuild_indexes()
    job = JobRecord(company="Example Co", job_id="job-1", title=TITLE,
                    jd_url=ASHBY, jd_text="", ats="ashby")
    assert tracking.put_new(job)
    assert not tracking.put_new(job)
    old_url = ASHBY
    new_url = ASHBY + "-new"
    row = tracking.get(job.pk)
    witness = {key: row[key] for key in REPAIR_READER_FIELDS if key in row}
    assert tracking.update_if_status(
        job.pk, Status.FOUND,
        {"status": "applied", "jd_url": new_url,
         "applied_at": "2030-01-02T00:00:00Z"}, expected_reader=witness)
    assert tracking.manual_candidates(_identity(old_url)) == []
    assert tracking.manual_candidates(_identity(new_url))[0]["pk"] == job.pk
    assert tracking.status_counts() == {"applied": 1}
    assert tracking.submitted_today(local_day) == 1
    current = tracking.get(job.pk)
    assert not tracking.update_if_status(
        job.pk, Status.FOUND, {"jd_url": old_url}, expected_reader=witness)
    assert tracking.get(job.pk) == current
    assert tracking.manual_candidates(_identity(old_url)) == []
    tracking.set_status(job.pk, Status.APPLIED_MANUAL,
                        applied_at="2000-01-01T00:00:00Z")
    assert tracking.status_counts() == {"applied_manual": 1}
    assert tracking.submitted_today(local_day) == 0
    tracking.set_status(job.pk, Status.FOUND, jd_url=old_url)
    assert tracking.status_counts() == {"found": 1}
    assert tracking.manual_candidates(_identity(new_url)) == []
    assert tracking.manual_candidates(_identity(old_url))[0]["pk"] == job.pk


def test_competing_create_cannot_publish_loser_memberships(world, monkeypatch):
    tracking = world.tracking
    tracking.rebuild_indexes()
    loser = JobRecord(company="Example Co", job_id="shared-pk", title=TITLE,
                      jd_url=ASHBY, jd_text="", ats="ashby")
    winner = loser.model_copy(update={"jd_url": ASHBY + "-winner"})
    original_pipeline = world.raw.pipeline
    injected = []

    def racing(*args, **kwargs):
        pipe = original_pipeline(*args, **kwargs)
        execute = pipe.execute

        def commit(*a, **kw):
            if not injected:
                injected.append(True)
                assert tracking.put_new(winner, status=Status.TAILORED)
            return execute(*a, **kw)

        pipe.execute = commit
        return pipe

    with monkeypatch.context() as race:
        race.setattr(world.raw, "pipeline", racing)
        assert not tracking.put_new(loser)
    assert injected
    assert tracking.get(winner.pk)["jd_url"] == winner.jd_url
    assert tracking.status_counts() == {"tailored": 1}
    assert tracking.manual_candidates(_identity(loser.jd_url)) == []
    assert tracking.manual_candidates(_identity(winner.jd_url))[0]["pk"] == winner.pk
