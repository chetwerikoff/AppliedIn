"""Offline proof that normal dashboard reads skip expensive history projection."""
from copy import deepcopy
from types import SimpleNamespace

import fakeredis
import pytest
from fastapi.testclient import TestClient

import server
from core import reply_ingest
from tools import submit_hold


def row(name, status="skipped", **fields):
    return {"pk": f"example-co#{name}", "company": "example-co",
            "title": f"Test Role {name}", "status": status, **fields}


@pytest.fixture
def dashboard(monkeypatch):
    history = [row(f"history-{i}", skip_reason="low_score") for i in range(1200)]
    visible = [
        row(status, status) for status in (
            "found", "tailored", "tailoring", "submitting", "applied",
            "applied_manual", "needs_human", "uncertain", "job_gone",
            "failed", "error", "capped")
    ] + [
        row("independent-hold"),
        row("possible", possible_submission=True),
        row("uncertain-kind", fail_kind="uncertain"),
        row("uncertain-gate", gate_reason="submit_uncertain"),
        row("matched-reply"),
        row("confirmed", confirmation_id="synthetic-confirmation"),
        row("family"),
        row("family~second", "applied"),
    ]
    internal = {"pk": "meta#dailycap", "status": "skipped"}
    rows = history + visible + [internal]
    redis = fakeredis.FakeRedis(decode_responses=True)
    tracking = SimpleNamespace(all=lambda: deepcopy(rows), r=redis)
    submit_hold.mark("example-co#independent-hold", tracking=tracking)
    stores = SimpleNamespace(
        tracking=tracking,
        artifacts=SimpleNamespace(exists=lambda *_: False, version=lambda *_: ""),
    )
    monkeypatch.setattr(server, "make_stores", lambda *_: stores)
    monkeypatch.setattr(reply_ingest, "local_credentials", lambda *_: object())
    monkeypatch.setattr(reply_ingest, "enabled", lambda: True)
    monkeypatch.setattr(reply_ingest, "read_records", lambda *_: [
        {"pk": "example-co#matched-reply", "record_id": "synthetic-reply",
         "label": "assessment", "date": "2026-01-01T00:00:00Z"},
        {"pk": "UNASSIGNED", "record_id": "synthetic-unassigned"},
    ])
    calls = {"ui": [], "hold": []}
    original_ui, original_hold = server._to_ui, server._project_submit_hold

    def project(raw, artifacts):
        calls["ui"].append(raw["pk"])
        return original_ui(raw, artifacts)

    def hold(pk, raw, tracking, **kwargs):
        calls["hold"].append(pk)
        return original_hold(pk, raw, tracking, **kwargs)

    monkeypatch.setattr(server, "_to_ui", project)
    monkeypatch.setattr(server, "_project_submit_hold", hold)
    # In-process ASGI transport; do not start the app lifespan or a listener.
    client = TestClient(server.create_app())
    return SimpleNamespace(client=client, rows=rows, history=history,
                           visible=visible, calls=calls, redis=redis)


def by_pk(payload):
    return {item["pk"]: item for item in payload["items"]}


def test_default_projects_only_needed_rows_and_full_is_complete(dashboard):
    d = dashboard
    original_rows = deepcopy(d.rows)
    original_hold = d.redis.get("submit_hold:example-co#independent-hold")
    response = d.client.get("/applications")
    assert response.status_code == 200
    default = response.json()
    expected = {r["pk"] for r in d.visible}
    assert default["partial"] is True
    assert default["omitted_skipped"] == len(d.history)
    assert set(by_pk(default)) == expected
    assert len(d.calls["ui"]) == len(expected)
    assert len(d.calls["hold"]) == len(expected)
    assert set(d.calls["ui"]) == set(d.calls["hold"]) == expected
    current = by_pk(default)
    for name in ("independent-hold", "possible", "uncertain-kind", "uncertain-gate"):
        assert current[f"example-co#{name}"]["submit_hold_state"] == "blocked"
    assert current["example-co#matched-reply"]["replies"][0]["record_id"] == "synthetic-reply"

    d.calls["ui"].clear()
    d.calls["hold"].clear()
    response = d.client.get("/applications?include_skipped=true")
    assert response.status_code == 200
    complete = response.json()
    assert complete["partial"] is False
    assert complete["omitted_skipped"] == 0
    all_rows = by_pk(complete)
    assert set(all_rows) == expected | {r["pk"] for r in d.history}
    assert set(d.calls["ui"]) == set(d.calls["hold"]) == set(all_rows)
    assert all(all_rows[pk] == item for pk, item in current.items())
    assert d.rows == original_rows
    assert d.redis.get("submit_hold:example-co#independent-hold") == original_hold

    # A status transition moves a row across the boundary without any write
    # by the handler; the next default request reflects the current snapshot.
    d.history[0]["status"] = "found"
    d.visible[0]["status"] = "skipped"
    refreshed = by_pk(d.client.get("/applications").json())
    assert d.history[0]["pk"] in refreshed
    assert d.visible[0]["pk"] not in refreshed


def test_hold_lookup_error_retains_history_for_fail_closed_projection(dashboard):
    d = dashboard
    # GET on the wrong type fails; MGET would return nil and hide the row.
    pk = d.history[0]["pk"]
    d.redis.lpush(f"submit_hold:{pk}", "synthetic-corruption")
    payload = d.client.get("/applications").json()
    assert payload["partial"] is False
    assert payload["omitted_skipped"] == 0
    assert by_pk(payload)[pk]["submit_hold_state"] == "blocked"
    assert len(payload["items"]) == len(d.rows) - 1


def test_reply_read_error_does_not_hide_potential_matched_rows(dashboard, monkeypatch):
    def unavailable(*_):
        raise RuntimeError("synthetic reply read failure")
    monkeypatch.setattr(reply_ingest, "read_records", unavailable)
    payload = dashboard.client.get("/applications").json()
    assert payload["partial"] is False
    assert payload["replies"] == []
    assert payload["error"] == "Recruiter replies are temporarily unavailable."
    assert len(payload["items"]) == len(dashboard.rows) - 1
