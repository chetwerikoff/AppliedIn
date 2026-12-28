"""A scorer must produce a current-run ADK-validated MatchScore before tailoring.

Only synthetic Test User / example-co data. The fake implements BaseLlm, so
ADK itself still builds the model requests, validates output_schema and runs
the real root/review SequentialAgent boundaries; no network or browser exists.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.adk.agents import BaseAgent
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import Field

from agent import graph as G
from agent import run as R
from core.models import Status
from core.storage.base import (
    guard_observation_matches, guard_patch, reader_compare_fields,
    reader_guard_matches,
)
from tools import posting_guard as pg
from tools.schema import MatchScore


JD = ("example-co seeks a synthetic platform engineer to maintain test services, "
      "design APIs, validate integration behavior, and document release gates. " * 2).strip()
SEED = r"Test User: synthetic engineer; \section{Experience} API engineering."
SYNTHETIC_STATE = {
    "pk": "example-co#synthetic-1", "company": "example-co",
    "jd_text": JD, "base_latex": SEED, "prefs_brief": "remote; backend engineering",
    "prefs_notes": "no travel", "tailor_note": "", "github_context": "",
}


def _response(text, *, partial=False):
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]),
                       partial=partial)


class _OfflineModel(G._PreparationModel):
    scripted: list[object] = Field(default_factory=list, exclude=True)
    requests: list[object] = Field(default_factory=list, exclude=True)

    async def _provider_responses(self, llm_request, stream=False):
        self.requests.append(deepcopy(llm_request))
        if not self.scripted:
            raise AssertionError("scorer exceeded its generation budget")
        response = self.scripted.pop(0)
        if isinstance(response, BaseException):
            raise response
        for item in response if isinstance(response, tuple) else (response,):
            yield item


class _StrictTracking:
    """Cloud storage dereferences Status.value; string statuses must be rejected."""

    def __init__(self, row):
        self.row = dict(row)
        self.writes = []
        self.r = None

    def get(self, pk):
        return dict(self.row)

    def get_current(self, pk):
        return self.get(pk)

    def update_posting_guard(self, pk, observed, inspected=None, *,
                             reviewed_generation=None, source_witness=False,
                             settle_refusal=False,
                             reader_recovery_display=None,
                             reader_observation=False):
        assert reader_recovery_display is None, "scorer runs settle no recovery display"
        current = self.get_current(pk)
        matches = reader_guard_matches if reader_observation else guard_observation_matches
        if current.get("pk") != pk or not matches(current, observed):
            return False
        patch = guard_patch(current, inspected,
                            reviewed_generation=reviewed_generation,
                            source_witness=source_witness,
                            settle_refusal=settle_refusal)
        if patch is None:
            return False
        self.row.update(patch)
        return True

    def set_status(self, pk, status, **kwargs):
        assert isinstance(status, Status), f"tracking received non-enum: {status!r}"
        self.writes.append((status, dict(kwargs)))
        self.row.update(status=status.value, **kwargs)

    def update_if_status(self, pk, expected_status, updates, *, expected_reader):
        """Model the tracking CAS without relaxing the scorer's real runner."""
        # The real CAS admits the narrow reader witness or the wider guarded
        # witness (original identity/guard/protection included); reject
        # arbitrary caller-selected keys exactly as the backends do.
        reader_fields = reader_compare_fields(expected_reader)
        status = getattr(expected_status, "value", expected_status)
        if self.row.get("pk") != pk or self.row.get("status") != status:
            return False
        if any(
            (field in self.row) != (field in expected_reader)
            or (field in expected_reader
                and self.row[field] != expected_reader[field])
            for field in reader_fields
        ):
            return False
        patch = dict(updates)
        if "status" in patch:
            patch["status"] = getattr(patch["status"], "value", patch["status"])
        self.row.update(patch)
        return True


class _NextAgent(BaseAgent):
    tracking: object
    observed: list[int] = Field(default_factory=list)

    async def _run_async_impl(self, ctx):
        # This is the next agent on the actual ADK graph. If a stale score
        # advances the graph, this assertion would see it before any side effect.
        current = MatchScore.model_validate(ctx.session.state.get("match_score"))
        self.observed.append(current.score)
        self.tracking.set_status(SYNTHETIC_STATE["pk"], Status.TAILORED,
                                 resume_s3_key="resumes/synthetic-new.pdf")
        if False:
            yield  # No real tailor, approval or applier can execute.


def _material(req):
    """The constructed model request contains expanded seed/JD/preferences."""
    parts = []
    system = getattr(getattr(req, "config", None), "system_instruction", None)
    if isinstance(system, str):
        parts.append(system)
    elif system is not None:
        parts.extend(p.text or "" for p in (getattr(system, "parts", None) or ()))
    for msg in getattr(req, "contents", ()):
        parts.extend(p.text or "" for p in (getattr(msg, "parts", None) or ()))
    return "\n".join(parts)


@pytest.fixture(params=[False, True], ids=["normal", "prepare_only"])
def harness(monkeypatch, request):
    prep = request.param
    pk = SYNTHETIC_STATE["pk"]
    row = {"pk": pk, "company": "example-co", "title": "Synthetic Platform Engineer",
           "jd_url": "https://example.com/jobs/synthetic", "jd_text": JD,
           "posting_guard": pg.analyze(JD)["posting_guard"],
           "status": "found", "match_score": 9,
           "resume_s3_key": "resumes/historical.pdf"}
    tracking = _StrictTracking(row)
    stores = SimpleNamespace(tracking=tracking)
    fake = _OfflineModel(model="offline-scorer", scripted=[])
    graph = G.review_agent if prep else G.root_agent
    scorer = graph.sub_agents[0]
    next_agent = _NextAgent(name="synthetic_next", tracking=tracking)
    next_agent.parent_agent = graph
    monkeypatch.setattr(scorer, "model", fake)
    monkeypatch.setattr(graph, "sub_agents", [scorer, next_agent])
    sessions = InMemorySessionService()
    monkeypatch.setattr(R, "_session_service", lambda: sessions)
    monkeypatch.setattr(R, "_session_state", lambda row, jd: dict(SYNTHETIC_STATE))
    monkeypatch.setattr(R, "_claim", lambda pk, stores: True)
    monkeypatch.setattr(R, "_release", lambda pk, stores: None)
    monkeypatch.setattr(R, "_min_score", lambda: 7)
    monkeypatch.setattr(G._steering, "instructions", lambda: "Synthetic steering: no invented claims")
    from core import steering
    from discovery.watchlist import Preferences
    monkeypatch.setattr(steering, "read", lambda: {"content": ""})
    monkeypatch.setattr(R, "_effective_prefs", lambda company: Preferences())

    async def _jd(_):
        # The runner consumes metadata, never an untracked plain-string fetch.
        return pg.analyze(JD)

    monkeypatch.setattr(R, "_jd_meta", _jd)
    saved = []
    monkeypatch.setattr(R, "_save_output", lambda pk, row, jd, stores: saved.append(dict(row)))
    # A previous session can contain 9. Neither the runner nor the scorer may
    # treat that stored value as a current terminal validation witness.
    R._run(sessions.create_session(app_name=R._APP, user_id=R._USER,
                                  session_id=pk,
                                  state={**SYNTHETIC_STATE, "match_score": {"score": 9}}))
    return SimpleNamespace(prep=prep, pk=pk, stores=stores, fake=fake,
                           next=next_agent, saved=saved)


def _run(h):
    return R.run_job(h.pk, h.stores, prepare_only=h.prep)


@pytest.mark.parametrize("score", [2, 9])
def test_skip_before_score_gate_cannot_be_revived(harness, monkeypatch, score):
    h = harness
    gate = R._score_gate

    def skip_then_score(*args):
        h.stores.tracking.set_status(h.pk, Status.SKIPPED, skip_reason="user_skipped")
        return gate(*args)

    monkeypatch.setattr(R, "_score_gate", skip_then_score)
    h.fake.scripted = [_response(f'{{"score":{score},"reasoning":"fit"}}')]
    assert _run(h)["result"] == "conflict"
    assert h.stores.tracking.row["status"] == "skipped"
    assert h.stores.tracking.row["skip_reason"] == "user_skipped"
    assert h.stores.tracking.row["resume_s3_key"] == "resumes/historical.pdf"
    assert h.next.observed == []


@pytest.mark.parametrize("failure", [G.ScorerModelError("synthetic failure"),
                                   RuntimeError("synthetic failure"),
                                   G.ScorerInvalidOutput("synthetic invalid")])
def test_skip_before_scorer_error_preserves_intent_and_releases_claim(
        harness, monkeypatch, failure):
    h = harness
    released = []
    monkeypatch.setattr(R, "_release", lambda *args: released.append(True))

    async def fail(*args, **kwargs):
        h.stores.tracking.set_status(h.pk, Status.SKIPPED, skip_reason="user_skipped")
        raise failure

    monkeypatch.setattr(R, "_drive_preparation", fail)
    if isinstance(failure, (G.ScorerInvalidOutput, G.ScorerModelError)):
        assert _run(h)["result"] == "conflict"
    else:
        with pytest.raises(type(failure)):
            _run(h)
    assert released == [True]
    assert h.stores.tracking.row["status"] == "skipped"
    assert h.stores.tracking.row["skip_reason"] == "user_skipped"
    assert h.stores.tracking.row["resume_s3_key"] == "resumes/historical.pdf"


@pytest.mark.parametrize("content,token", [("private fake model text", "schema_invalid"),
                                        ("", "no_terminal_output")])
def test_rejected_attempt_logs_only_diagnostic_class(harness, caplog, content, token):
    h = harness
    h.fake.scripted = [_response(content), _response(content)]
    _run(h)
    messages = [r.getMessage() for r in caplog.records
                if r.getMessage().startswith("scorer_output_rejected")]
    assert messages == [f"scorer_output_rejected class={token}"] * 2
    assert "private fake model text" not in caplog.text


def test_reopen_resets_same_seed_session_before_rescoring(harness, monkeypatch):
    h = harness
    sessions = R._session_service()
    deleted = []
    delete = sessions.delete_session

    async def record_delete(**kwargs):
        deleted.append(kwargs["session_id"])
        await delete(**kwargs)

    monkeypatch.setattr(sessions, "delete_session", record_delete)
    h.stores.tracking.row["rescore_requested"] = True
    h.fake.scripted = [_response('{"score":2,"reasoning":"fit"}')]
    _run(h)
    assert deleted == [h.pk]
    assert h.stores.tracking.row["rescore_requested"] is False
    assert len(h.fake.requests) == 1


@pytest.mark.parametrize("skip", [False, True])
def test_unsent_root_fallthrough_preserves_accepted_skip(harness, monkeypatch, skip):
    h = harness
    if h.prep:
        # Exercise the unsent branch using this fixture's fully offline graph;
        # the normal root singleton is not patched by the review-shell fixture.
        monkeypatch.setattr(R, "root_agent", G.review_agent)
    h.prep = False

    async def no_tool(self, ctx):
        if skip:
            h.stores.tracking.set_status(h.pk, Status.SKIPPED, skip_reason="user_skipped")
        if False:
            yield

    monkeypatch.setattr(_NextAgent, "_run_async_impl", no_tool)
    h.fake.scripted = [_response('{"score":9,"reasoning":"fit"}')]
    result = _run(h)
    assert result["result"] == ("conflict" if skip else "failed")
    row = h.stores.tracking.row
    assert row["status"] == ("skipped" if skip else "failed")
    if skip:
        assert row["skip_reason"] == "user_skipped"
    assert row["resume_s3_key"] == "resumes/historical.pdf"
    assert len(h.fake.requests) == 1


def test_reopen_session_delete_failure_never_reuses_stale_preferences(harness, monkeypatch):
    h = harness
    sessions = R._session_service()
    reads, released = [], []
    h.stores.tracking.row["rescore_requested"] = True

    async def cannot_delete(**kwargs):
        raise RuntimeError("synthetic session deletion failure")

    async def stale_but_readable(**kwargs):
        reads.append(kwargs["session_id"])
        return SimpleNamespace(state={
            **SYNTHETIC_STATE, "prefs_brief": "synthetic old preferences",
            "posting_guard_generation": h.stores.tracking.row["posting_guard"]["generation"]})

    monkeypatch.setattr(sessions, "delete_session", cannot_delete)
    monkeypatch.setattr(sessions, "get_session", stale_but_readable)
    monkeypatch.setattr(R, "_release", lambda *args: released.append(True))
    with pytest.raises(RuntimeError, match="synthetic session deletion failure"):
        _run(h)
    assert reads == [h.pk]
    assert released == [True]
    assert h.stores.tracking.row["status"] == "error"
    assert h.fake.requests == h.next.observed == []


def test_reopen_can_reset_a_genuinely_absent_session(harness, monkeypatch):
    sessions = R._session_service()

    async def missing(**kwargs):
        raise KeyError("synthetic absent session")

    async def absent(**kwargs):
        return None

    monkeypatch.setattr(sessions, "delete_session", missing)
    monkeypatch.setattr(sessions, "get_session", absent)
    R._run(R._reset_session(harness.pk, strict=True))


@pytest.mark.parametrize("kind", ["state_mismatch", "no_terminal_output", "model_error"])
def test_event_rejections_log_one_safe_token_per_attempt(monkeypatch, caplog, kind):
    """Cover ADK state drift and empty streams, not only malformed model text."""
    from google.adk.agents import LlmAgent
    from google.adk.events import Event, EventActions

    async def events(self, ctx):
        if kind == "model_error":
            yield Event(author="scorer", error_code="SERVICE_UNAVAILABLE",
                        error_message="private fake model text")
        if kind == "state_mismatch":
            yield Event(author="scorer", content=types.Content(role="model", parts=[
                types.Part(text='{"score":8,"reasoning":"private fake model text"}')]),
                actions=EventActions(state_delta={"match_score": {"score":2,"reasoning":"fit"}}))

    monkeypatch.setattr(LlmAgent, "_run_async_impl", events)
    monkeypatch.setattr(G._steering, "instructions", lambda: "")

    async def collect():
        return [event async for event in G.scorer._run_async_impl(
            SimpleNamespace(session=SimpleNamespace(state={}))) ]

    with pytest.raises(G.ScorerModelError if kind == "model_error" else G.ScorerInvalidOutput):
        R._run(collect())
    messages = [r.getMessage() for r in caplog.records
                if r.getMessage().startswith("scorer_output_rejected")]
    assert messages == [f"scorer_output_rejected class={kind}"] * (1 if kind == "model_error" else 2)
    assert "private fake model text" not in caplog.text


@pytest.mark.parametrize("failure", [TimeoutError("synthetic timeout"),
                                   RuntimeError("synthetic transport error")])
def test_model_timeout_or_exception_defers_and_releases_claim(harness, monkeypatch, failure):
    h = harness
    released = []
    monkeypatch.setattr(R, "_release", lambda *args: released.append(True))
    h.fake.scripted = [failure]
    assert _run(h)["result"] == "deferred"
    assert h.stores.tracking.row["status"] == "found"
    assert h.stores.tracking.row["match_score"] is None
    assert h.stores.tracking.row["jd_read_attempts"] == 0
    assert released == [True]


def _assert_same_context(h):
    assert len(h.fake.requests) == 2
    left, right = map(_material, h.fake.requests)
    for field in (SEED, JD, "remote; backend engineering", "no travel",
                  "example-co", "Synthetic steering: no invented claims"):
        assert field in left and field in right
    assert G._SCORER_FORMAT_CORRECTION not in left
    assert G._SCORER_FORMAT_CORRECTION in right
    canon = lambda text: " ".join(text.split())
    assert canon(left) == canon(right.replace(G._SCORER_FORMAT_CORRECTION, ""))
    assert h.fake.requests[0].model == h.fake.requests[1].model


@pytest.mark.parametrize("score", [7, 9])
def test_initial_valid_score_enters_next_agent_once_without_reask(harness, score):
    h = harness
    h.fake.scripted = [_response(f'{"{"}"score":{score},"reasoning":"fit"{"}"}')]
    _run(h)
    assert len(h.fake.requests) == 1
    assert h.next.observed == [score]
    assert h.stores.tracking.row["match_score"] == score
    assert h.saved[0]["match_score"] == score  # never the stale 9


def test_non_json_then_valid_keeps_original_model_and_material(harness):
    h = harness
    h.fake.scripted = [_response("I will not emit JSON"),
                       _response('{"score":8,"reasoning":"backend fit"}')]
    _run(h)
    _assert_same_context(h)
    assert h.next.observed == [8]
    assert h.stores.tracking.row["match_score"] == 8
    assert h.saved[0]["match_score"] == 8


@pytest.mark.parametrize("responses", [
    [_response("not-json"), _response("still not json")],
    [_response("not-json"), _response("  ")],
    [_response("  "), _response("not-json")],
    [LlmResponse(content=None), LlmResponse(content=None)],
    [(_response('{"score":9,"reasoning":"interim"}', partial=True),
      _response("  ")), _response("  ")],
])
def test_terminal_invalid_defers_both_graphs_without_artifacts(harness, monkeypatch, responses):
    h = harness
    now = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(R, "_utc_now", lambda: now)
    h.stores.tracking.row.update(rescore_requested=False, jd_read_attempts=1)
    h.fake.scripted = list(responses)
    result = _run(h)
    row = h.stores.tracking.row
    assert result["result"] == "deferred"
    assert result["reason"] == "scorer_invalid_output"
    # Not terminal: back in the ordinary FOUND pool with a FUTURE scorer deadline.
    assert row["status"] == Status.FOUND.value
    assert row.get("skip_reason") != "scorer_invalid_output"
    assert datetime.fromisoformat(row["scorer_retry_at"]) == now + R._SCORER_RETRY_DELAY
    assert row["match_score"] is None
    assert row["resume_s3_key"] == "resumes/historical.pdf"
    # The posting-reader budget and the manual re-score flag are untouched.
    assert row["jd_read_attempts"] == 0  # reset at admission, never spent by the scorer
    assert row.get("jd_read_retry_at") in (None, "")
    assert row["rescore_requested"] is False
    assert h.next.observed == []
    assert h.saved == []  # no diagnostic, tailoring, approval, enqueue, submit
    assert len(h.fake.requests) == 2
    assert not R._reader_eligible(row, now=now)

@pytest.mark.parametrize("score,override,expected_next", [(2, False, []), (7, False, [7]),
                                                           (2, True, [2])])
def test_threshold_and_explicit_override(harness, score, override, expected_next):
    h = harness
    h.stores.tracking.row["score_override"] = override
    h.fake.scripted = [_response(f'{"{"}"score":{score},"reasoning":"ordinary fit"{"}"}')]
    result = _run(h)
    assert len(h.fake.requests) == 1
    assert h.next.observed == expected_next
    assert h.stores.tracking.row["match_score"] == score
    if not expected_next:
        assert result["result"] == "skipped"
        assert h.stores.tracking.row["skip_reason"] == "low_score"


def test_schema_valid_refusal_remains_error_without_reask(harness):
    h = harness
    h.fake.scripted = [_response('{"score":0,"reasoning":"As an AI, I cannot score this"}')]
    result = _run(h)
    assert result == {"result": "error", "pk": h.pk, "reason": "scorer_refused"}
    assert h.stores.tracking.row["status"] == Status.ERROR.value
    assert h.next.observed == []
    assert len(h.fake.requests) == 1


@pytest.mark.parametrize("failure", [
    RuntimeError("synthetic provider unavailable"),
    LlmResponse(error_code="SERVICE_UNAVAILABLE", error_message="synthetic provider fault"),
])
def test_provider_failures_defer_even_for_manual_reopen(harness, failure):
    h = harness
    h.fake.scripted = [failure]
    assert _run(h)["result"] == "deferred"
    assert len(h.fake.requests) == 1
    assert h.stores.tracking.row["status"] == Status.FOUND.value
    assert h.stores.tracking.row["match_score"] is None
    assert h.stores.tracking.row["resume_s3_key"] == ""
    assert h.next.observed == []
    assert h.saved == []


@pytest.mark.parametrize("placeholder", [
    "", " none ", "N/A", " n/A ", "  NONE  ",
])
def test_no_claim_placeholder_canonicalizes_before_adk_state_save(
    harness, monkeypatch, placeholder,
):
    import json

    h = harness
    witnessed = []
    original = G._SafeScorer._run_async_impl

    async def capture(self, ctx):
        async for event in original(self, ctx):
            if event.author == "scorer" and event.is_final_response():
                text = "".join(p.text or "" for p in event.content.parts)
                witnessed.append((text, deepcopy(
                    event.actions.state_delta.get("match_score")
                )))
            yield event

    monkeypatch.setattr(G._SafeScorer, "_run_async_impl", capture)
    h.fake.scripted = [_response(json.dumps(
        {"score": 8, "reasoning": "synthetic fit", "dealbreaker": placeholder}
    ))]
    _run(h)
    assert len(h.fake.requests) == 1
    assert len(witnessed) == 1
    text, delta = witnessed[0]
    assert json.loads(text)["dealbreaker"] is None
    assert MatchScore.model_validate_json(text) == MatchScore.model_validate(delta)
    assert h.next.observed == [8]


@pytest.mark.parametrize("data", [
    {"score": 8, "reasoning": "fit"},
    {"score": 8, "reasoning": "fit", "dealbreaker": None},
    {"score": 8, "reasoning": "fit", "dealbreaker": {"kind": "location"}},
])
def test_valid_dealbreaker_requires_no_mutation_or_reask(harness, monkeypatch, data):
    import json

    h = harness
    original = json.dumps(data, indent=2)
    observed = []
    impl = G._SafeScorer._run_async_impl

    async def capture(self, ctx):
        async for event in impl(self, ctx):
            if event.author == "scorer" and event.is_final_response():
                observed.append("".join(p.text or "" for p in event.content.parts))
            yield event

    monkeypatch.setattr(G._SafeScorer, "_run_async_impl", capture)
    h.fake.scripted = [_response(original)]
    _run(h)
    assert observed == [original]
    assert len(h.fake.requests) == 1
    assert h.next.observed == [8]


@pytest.mark.parametrize("bad", [
    {"score": 8, "dealbreaker": "unknown"},
    {"score": 8, "dealbreaker": "APAC only"},
    {"score": 8, "dealbreaker": False},
    {"score": 8, "dealbreaker": []},
    {"score": 8, "dealbreaker": {}},
    {"score": 8, "dealbreaker": {"kind": "none"}},
    {"score": 8, "dealbreaker": {"quote": "synthetic JD quote"}},
    {"score": "8", "dealbreaker": "none"},
    {"score": True, "dealbreaker": "n/a"},
    {"score": 8.0, "dealbreaker": ""},
    {"score": 8, "reasoning": 42, "dealbreaker": "none"},
])
def test_bad_placeholder_or_other_fields_need_existing_one_reask(harness, bad):
    import json

    h = harness
    h.fake.scripted = [
        _response(json.dumps(bad)),
        _response('{"score":8,"reasoning":"corrected synthetic fit"}'),
    ]
    _run(h)
    _assert_same_context(h)
    assert h.next.observed == [8]
    assert h.stores.tracking.row["match_score"] == 8


def test_callback_mutation_failure_reasks_without_state_patch(harness, monkeypatch):
    # If callback mutation is unsupported, no ad hoc delta/state repair is safe.
    original = G._normalize_no_claim_response
    once = [True]

    def unavailable(*args):
        if once[0]:
            once[0] = False
            raise G._ScorerBadContent("schema_invalid")
        return original(*args)

    monkeypatch.setattr(G, "_normalize_no_claim_response", unavailable)
    h = harness
    h.fake.scripted = [
        _response('{"score":8,"reasoning":"fit","dealbreaker":"none"}'),
        _response('{"score":8,"reasoning":"second valid"}'),
    ]
    _run(h)
    assert len(h.fake.requests) == 2
    assert h.next.observed == [8]
    assert h.saved[0]["match_score"] == 8


NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


def _found(**extra):
    return {"pk": "example-co#due", "company": "example-co", "status": "found", **extra}


def test_deferred_scorer_retry_is_eligible_only_once_due():
    due = (NOW + timedelta(minutes=30)).isoformat()
    row = _found(scorer_retry_at=due)
    assert not R._reader_eligible(row, now=NOW)
    assert not R._reader_eligible(row, now=NOW + timedelta(minutes=29, seconds=59))
    assert R._reader_eligible(row, now=NOW + timedelta(minutes=30))
    # Independent of the posting-reader deadline and counter: three reader
    # attempts is a saturated display counter, never a terminal budget (#403),
    # so a due scorer retry stays eligible, and a not-yet-due one stays held.
    assert R._reader_eligible(
        _found(scorer_retry_at=due, jd_read_attempts=3), now=NOW + timedelta(hours=1))
    assert not R._reader_eligible(
        _found(scorer_retry_at=due, jd_read_attempts=3), now=NOW)
    # A corrupt deadline never authorizes an immediate retry.
    assert not R._reader_eligible(_found(scorer_retry_at="garbage"), now=NOW)
    assert not R._reader_eligible(_found(scorer_retry_at="2026-11-23T12:00:00"), now=NOW)
    assert R._reader_eligible(_found(), now=NOW)


def test_daemon_sweep_follows_the_scorer_deadline(monkeypatch):
    import daemon
    from core import flags

    clock = {"now": NOW}
    monkeypatch.setattr(R, "_utc_now", lambda: clock["now"])
    monkeypatch.setattr(flags, "skipped_companies", lambda: set())
    rows = [_found(pk="example-co#deferred",
                   scorer_retry_at=(NOW + timedelta(minutes=30)).isoformat()),
            {"pk": "example-co#skipped", "company": "example-co", "status": "skipped",
             "gate_reason": "approval", "match_score": 7}]
    queued = []
    stores = SimpleNamespace(
        tracking=SimpleNamespace(query_status=lambda status: [
            r for r in rows if r["status"] == status.value]),
        queue=SimpleNamespace(enqueue=lambda q, item: queued.append(item["pk"])),
        tailor_queue="tailor")
    daemon._sweep_found(stores)
    assert queued == []                       # not due yet
    clock["now"] = NOW + timedelta(minutes=31)
    daemon._sweep_found(stores)
    assert queued == ["example-co#deferred"]  # due: the normal lane claims it again
    # A historical SKIPPED/approval row is never swept into a new run.
    assert "example-co#skipped" not in queued


def test_second_invalid_run_defers_again_then_valid_score_proceeds(harness, monkeypatch):
    h = harness
    clock = {"now": NOW}
    monkeypatch.setattr(R, "_utc_now", lambda: clock["now"])
    h.fake.scripted = [_response("not-json"), _response("still not json")]
    assert _run(h)["result"] == "deferred"
    first = h.stores.tracking.row["scorer_retry_at"]
    # Not due: the run is refused without another generation.
    assert _run(h)["result"] == "already_done"
    assert len(h.fake.requests) == 2
    # Due, but invalid again: a LATER deadline, still FOUND, no spin.
    clock["now"] = NOW + timedelta(minutes=31)
    h.fake.scripted = [_response("not-json"), _response("still not json")]
    assert _run(h)["result"] == "deferred"
    second = h.stores.tracking.row["scorer_retry_at"]
    assert datetime.fromisoformat(second) > datetime.fromisoformat(first)
    assert h.stores.tracking.row["status"] == Status.FOUND.value
    assert h.next.observed == []
    # Due again with a valid score: ordinary score gate, deadline cleared.
    clock["now"] = NOW + timedelta(hours=2)
    h.fake.scripted = [_response('{"score":8,"reasoning":"fit"}')]
    _run(h)
    assert h.next.observed == [8]
    assert h.stores.tracking.row["match_score"] == 8
    assert not h.stores.tracking.row.get("scorer_retry_at")


class _SaveTailor(BaseAgent):
    """Fake tailor STAGE inside the real review graph. It runs after the real
    scorer, requires the scorer's current validated score in session state, then
    calls the REAL save_tailored_resume and reports its tool response as an event."""
    seen: list = Field(default_factory=list)
    tailored: str = ""

    async def _run_async_impl(self, ctx):
        from google.adk.events import Event

        state = ctx.session.state
        self.seen.append(MatchScore.model_validate(state.get("match_score")).score)
        result = G.save_tailored_resume(self.tailored, SimpleNamespace(state=state))
        yield Event(author=self.name, invocation_id=ctx.invocation_id,
                    content=types.Content(role="user", parts=[types.Part(
                        function_response=types.FunctionResponse(
                            name="save_tailored_resume", response=result))]))


@pytest.mark.parametrize("score", [7, 9])
def test_floor_score_prepare_only_saves_a_current_verified_pdf(monkeypatch, score):
    """AC3: score at/above the configured floor on the explicit review-only route
    runs the real review graph (real scorer, offline model) into a tailor stage that
    calls the real save, and settles `prepared` with a verified current PDF, with
    approval metadata present and no application-queue effect."""
    import json

    import fakeredis

    from core.apply_queue import ApplyQueue
    from core.models import JobRecord
    from core.storage.local import RedisTracking
    from discovery.watchlist import Preferences

    pk = "example-co#custom-1"
    seed = "\\role{example-co}{2024}\n\\item One"
    tracking = RedisTracking(fakeredis.FakeRedis(decode_responses=True))
    guarded = pg.analyze(JD)
    assert tracking.put_new(JobRecord(
        company="example-co", job_id="custom-1", ats="custom", title="Synthetic Engineer",
        jd_url="https://jobs.example.com/custom/synthetic-role", jd_text=guarded["text"],
        posting_guard=guarded["posting_guard"]))
    row = tracking.get_current(pk)
    row.update(gate_reason="approval")  # approval metadata must not block tailoring
    tracking.r.set(f"app:{pk}", json.dumps(row))
    store = {}

    def put(category, name, body, kind):
        key = category + "/" + name
        store[key] = body
        return key

    stores = SimpleNamespace(tracking=tracking,
                             artifacts=SimpleNamespace(put=put, get=lambda key: store[key]))
    queued = []
    monkeypatch.setattr(R, "_enqueue_apply",
                        lambda *a, **kw: queued.append("enqueue") or {"result": "queued"})
    monkeypatch.setattr(ApplyQueue, "put", lambda self, *a, **kw: queued.append("put") or True)
    monkeypatch.setattr("core.events.emit", lambda *a, **kw: None)
    monkeypatch.setattr(R, "_min_score", lambda: 7)
    monkeypatch.setattr(R, "_effective_prefs", lambda company: Preferences())
    monkeypatch.setattr("core.steering.read", lambda: {"content": ""})
    monkeypatch.setattr(G._steering, "instructions", lambda: "Synthetic steering")
    monkeypatch.setattr("tools.render.render_pdf", lambda source: b"%PDF-synthetic")
    monkeypatch.setattr("core.profiles.resolve_for", lambda row: None)
    sessions = InMemorySessionService()
    monkeypatch.setattr(R, "_session_service", lambda: sessions)
    monkeypatch.setattr(R, "_session_state",
                        lambda row, jd: {**SYNTHETIC_STATE, "pk": pk, "base_latex": seed})
    monkeypatch.setattr(R, "_save_output", lambda *a, **kw: None)

    async def _jd(_):
        return guarded

    monkeypatch.setattr(R, "_jd_meta", _jd)
    fake = _OfflineModel(model="offline-scorer",
                         scripted=[_response(f'{{"score":{score},"reasoning":"fit"}}')])
    scorer = G.review_agent.sub_agents[0]
    tailor_stage = _SaveTailor(name="synthetic_tailor", tailored=seed)
    tailor_stage.parent_agent = G.review_agent
    monkeypatch.setattr(scorer, "model", fake)
    monkeypatch.setattr(G.review_agent, "sub_agents", [scorer, tailor_stage])

    outcome = R.run_job(pk, stores, prepare_only=True)

    assert outcome["result"] == "prepared"
    assert len(fake.requests) == 1          # the real scorer ran, once, on the offline model
    assert tailor_stage.seen == [score]     # tailor stage got the scorer's current score
    final = tracking.get_current(pk)
    assert final["status"] == "tailored" and final["gate_reason"] == "approval"
    assert final["match_score"] == score
    assert final["resume_s3_key"].endswith(".pdf")
    assert store[final["resume_s3_key"]] == b"%PDF-synthetic"  # current verified bytes
    assert not final.get("apply_requested_at")
    assert queued == [] and ApplyQueue(tracking.r).pending() == []


def test_below_floor_with_approval_metadata_is_not_promoted(harness):
    h = harness
    h.stores.tracking.row.update(gate_reason="approval", match_score=None)
    h.fake.scripted = [_response('{"score":6,"reasoning":"weak fit"}')]
    result = _run(h)
    assert result["result"] == "skipped"
    assert h.stores.tracking.row["skip_reason"] == "low_score"
    assert h.next.observed == []


@pytest.mark.parametrize("reason", ["user_skipped", "review_rejected", "low_score",
                                    "title_filter", "preferences"])
def test_historical_skipped_approval_rows_are_not_eligible(reason):
    row = {"pk": "example-co#old", "company": "example-co", "status": "skipped",
           "skip_reason": reason, "gate_reason": "approval", "match_score": 8}
    assert not R._reader_eligible(row, now=NOW)


def test_deferred_review_only_attempt_stays_review_only_on_the_due_retry(harness, monkeypatch):
    """The daemon sweep calls run_job() without prepare_only; the deferred row must
    carry its review-only choice so the retry never falls back to root_agent."""
    h = harness
    if not h.prep:
        pytest.skip("the review-only graph is the one patched by the prepare_only fixture")
    clock = {"now": NOW}
    monkeypatch.setattr(R, "_utc_now", lambda: clock["now"])
    chosen = []
    real_runner = R.Runner
    monkeypatch.setattr(R, "Runner", lambda **kw: chosen.append(kw["agent"]) or real_runner(**kw))
    h.fake.scripted = [_response("not-json"), _response("still not json")]
    assert R.run_job(h.pk, h.stores, prepare_only=True)["result"] == "deferred"
    assert h.stores.tracking.row["jd_read_prepare_only"] is True
    # Due: the sweep path (no prepare_only argument) with a valid score.
    clock["now"] = NOW + timedelta(minutes=31)
    h.fake.scripted = [_response('{"score":8,"reasoning":"fit"}')]
    R.run_job(h.pk, h.stores)
    assert chosen[-1] is G.review_agent
    assert chosen[0] is G.review_agent
    assert h.next.observed == [8]


def test_deferred_normal_attempt_does_not_invent_review_only(harness):
    h = harness
    if h.prep:
        pytest.skip("normal-route variant")
    h.fake.scripted = [_response("not-json"), _response("still not json")]
    assert _run(h)["result"] == "deferred"
    assert not h.stores.tracking.row.get("jd_read_prepare_only")


def _http_failure(code):
    import httpx

    request = httpx.Request("POST", "https://example.invalid/model")
    return httpx.HTTPStatusError("synthetic model fault", request=request,
                                 response=httpx.Response(code, request=request))


def test_two_http_404_deferrals_then_valid_score_without_spending_tries(harness, monkeypatch):
    h = harness
    clock = [NOW]
    monkeypatch.setattr(R, "_utc_now", lambda: clock[0])
    h.stores.tracking.row.update(attempts=0, jd_read_attempts=0)
    h.fake.scripted = [_http_failure(404), _http_failure(404),
                       _response('{"score":8,"reasoning":"fit"}')]
    for count in (1, 2):
        result = _run(h)
        row = h.stores.tracking.row
        assert result["result"] == "deferred"
        assert row["status"] == "found" and row["attempts"] == row["jd_read_attempts"] == 0
        assert row["match_score"] is None and not row.get("resume_s3_key")
        assert h.saved == [] and h.next.observed == []
        deadline = datetime.fromisoformat(row["scorer_retry_at"])
        assert deadline > clock[0]
        assert _run(h)["result"] == "already_done"
        assert len(h.fake.requests) == count
        clock[0] = deadline
    _run(h)
    assert h.next.observed == [8] and len(h.fake.requests) == 3
    assert h.stores.tracking.row["match_score"] == 8
    assert h.stores.tracking.row["attempts"] == h.stores.tracking.row["jd_read_attempts"] == 0


@pytest.mark.parametrize("code", [401, 429, 500, 503])
def test_http_failure_classification(harness, code):
    harness.fake.scripted = [_http_failure(code)]
    assert _run(harness)["result"] == "deferred"
    assert harness.stores.tracking.row["jd_read_attempts"] == 0
    assert not harness.saved and not harness.next.observed


def test_tailor_provider_failure_uses_post_score_witness(harness, monkeypatch):
    from google.adk.agents import LlmAgent

    h = harness
    graph = G.review_agent if h.prep else G.root_agent
    tailor_model = _OfflineModel(model="offline-tailor", scripted=[_http_failure(503)])
    stage = LlmAgent(name="tailor", model=tailor_model, instruction="Synthetic tailoring.")
    stage.parent_agent = graph
    monkeypatch.setattr(graph, "sub_agents", [graph.sub_agents[0], stage])
    h.fake.scripted = [_response('{"score":8,"reasoning":"fit"}')]
    h.stores.tracking.row.update(attempts=0, jd_read_attempts=0)
    result = _run(h)
    assert result["result"] == "deferred" and len(tailor_model.requests) == 1
    row = h.stores.tracking.row
    assert row["status"] == "found" and row["match_score"] is None
    assert row["attempts"] == row["jd_read_attempts"] == 0
    assert not row.get("resume_s3_key") and not h.saved


def test_local_scorer_fault_is_not_model_deferral(harness, monkeypatch):
    def local_fault(*args):
        raise RuntimeError("synthetic local fault")

    monkeypatch.setattr(G, "_effective_scorer_score", local_fault)
    harness.fake.scripted = [_response('{"score":8,"reasoning":"fit"}')]
    with pytest.raises(RuntimeError, match="synthetic local fault"):
        _run(harness)
    assert harness.stores.tracking.row["status"] == "error"
    assert not harness.stores.tracking.row.get("scorer_retry_at")


def test_quota_defers_to_provider_reset_and_blocks_new_admission(harness, monkeypatch):
    from core import throttle

    h = harness
    clock = [NOW]
    monkeypatch.setattr(R, "_utc_now", lambda: clock[0])
    monkeypatch.setattr(throttle, "time", SimpleNamespace(
        time=lambda: clock[0].timestamp(), monotonic=lambda: 100.0))
    for name in ("_quota_until", "_resume_at", "_cooldown", "_last_limit"):
        monkeypatch.setattr(throttle, name, 0.0)
    original = _OfflineModel._provider_responses

    async def provider(self, llm_request, stream=False):
        if not self.requests:
            outcome = throttle.note_quota({"error": {
                "type": "usage_limit_reached", "resets_in": 7200}})
            self.scripted = [outcome]
        async for response in original(self, llm_request, stream):
            yield response

    monkeypatch.setattr(_OfflineModel, "_provider_responses", provider)
    released = []
    monkeypatch.setattr(R, "_release", lambda *a: released.append(True))
    h.stores.tracking.row.update(attempts=0, jd_read_attempts=0)
    result = _run(h)
    row = h.stores.tracking.row
    reset = NOW + timedelta(hours=2)
    assert result["result"] == "deferred" and result["reason"] == "usage_limit_reached"
    assert datetime.fromisoformat(row["scorer_retry_at"]) == reset
    assert row["status"] == "found" and row["match_score"] is None
    assert row["attempts"] == row["jd_read_attempts"] == 0
    assert not row.get("resume_s3_key") and not h.saved and not h.next.observed
    assert released == [True]
    for when in (NOW + timedelta(minutes=31), reset - timedelta(seconds=1)):
        clock[0] = when
        assert not R._reader_eligible(row)
        assert not R._reader_eligible({"pk": "example-co#new", "status": "found"})
        assert _run(h)["result"] == "already_done"
        assert len(h.fake.requests) == 1
    clock[0] = reset
    assert R._reader_eligible(row)
    h.fake.scripted = [_response('{"score":8,"reasoning":"fit"}')]
    _run(h)
    assert len(h.fake.requests) == 2 and h.next.observed == [8]


def test_tailor_quota_uses_latest_preparation_witness(harness):
    from core import throttle
    from google.adk.agents import LlmAgent
    from unittest.mock import patch

    h = harness
    reset = NOW + timedelta(hours=2)
    graph = G.review_agent if h.prep else G.root_agent
    model = _OfflineModel(model="offline-tailor",
                          scripted=[throttle.QuotaUnavailable(reset.timestamp())])
    stage = LlmAgent(name="tailor", model=model, instruction="Synthetic tailoring.")
    stage.parent_agent = graph
    h.fake.scripted = [_response('{"score":8,"reasoning":"fit"}')]
    with patch.object(graph, "sub_agents", [graph.sub_agents[0], stage]):
        result = _run(h)
    assert result["reason"] == "usage_limit_reached"
    row = h.stores.tracking.row
    assert row["status"] == "found" and row["match_score"] is None
    assert datetime.fromisoformat(row["scorer_retry_at"]) == reset
    assert not row.get("resume_s3_key") and not h.saved


@pytest.fixture
def active_quota(monkeypatch):
    from core import throttle

    monkeypatch.setattr(throttle, "_quota_until", 0.0)
    monkeypatch.setattr(throttle, "time", SimpleNamespace(
        time=lambda: NOW.timestamp(), monotonic=lambda: 100.0))
    return throttle.note_quota({"error": {
        "type": "usage_limit_reached", "resets_in": 7200}})


def test_active_quota_retailor_keeps_pending_note_and_authority(harness, active_quota, monkeypatch):
    h = harness
    row = h.stores.tracking.row
    row.update(status="tailored", tailor_note="Original note", apply_requested_at="synthetic",
               gate_reason="approval")
    original = deepcopy(row)
    released = []
    h.stores.queue = SimpleNamespace(
        claim_human_outcome=lambda _: True,
        release_human_outcome=lambda _: released.append("company"),
        in_flight=lambda: set(), has_pending=lambda _: True,
        remove=lambda _: pytest.fail("pending work withdrawn during known quota"))
    monkeypatch.setattr(R, "_release", lambda *a: released.append("preparation"))
    result = R.retailor(h.pk, "New note", h.stores)
    assert result["result"] == "refused" and result["reason"] == active_quota.kind
    assert result["limited_until"] == active_quota.limited_until
    assert h.stores.tracking.row == original
    assert released == ["company", "preparation"]


def test_inflight_retailor_quota_is_manual_error_not_found(harness, monkeypatch):
    from core import throttle

    h = harness
    h.stores.tracking.row.update(status="tailored", tailor_note="Original note")
    pending = [h.pk]
    h.stores.queue = SimpleNamespace(
        claim_human_outcome=lambda _: True, release_human_outcome=lambda _: None,
        in_flight=lambda: set(), has_pending=lambda pk: pk in pending,
        remove=lambda pk: not pending.remove(pk))
    reset = NOW + timedelta(hours=2)

    async def fail(*args):
        assert R._pdf_patch(h.pk, h.stores, {"resume_s3_key": "resumes/partial.pdf"}) is None
        raise throttle.QuotaUnavailable(reset.timestamp())

    monkeypatch.setattr(R, "_tailor_only", fail)
    result = R.retailor(h.pk, "New note", h.stores)
    row = h.stores.tracking.row
    assert result["reason"] == "usage_limit_reached"
    assert row["status"] == "error" and row["tailor_note"] == "New note"
    assert not row.get("resume_s3_key") and row["match_score"] is None
    assert not pending and not R._reader_eligible(row)


def test_active_quota_model_gate_does_not_bank_or_continue(harness, active_quota, monkeypatch):
    h = harness
    row = h.stores.tracking.row
    row.update(status="needs_human", gate_source="tailor", gate_call_id="synthetic-call",
               gate_reason="unknown_field", gate_pending={"question": "Synthetic question?"})
    # The gate belongs to the current posting/session, not a stale one.
    session = SimpleNamespace(state={"jd_text": row["jd_text"],
        "posting_guard_generation": row["posting_guard"].get("generation", "")})
    monkeypatch.setattr(R, "_session_service", lambda: SimpleNamespace(
        get_session=AsyncMock(return_value=session)))
    h.stores.answer_bank = SimpleNamespace(put=lambda *a, **k: pytest.fail("answer banked"))
    monkeypatch.setattr(R, "_resume_job_async", AsyncMock(side_effect=AssertionError("continued")))
    original = deepcopy(row)
    result = R.resume_job(h.pk, "Synthetic answer", h.stores)
    assert result["result"] == "refused" and result["reason"] == active_quota.kind
    assert result["limited_until"] == active_quota.limited_until
    assert h.stores.tracking.row == original


@pytest.mark.parametrize("conflict", [False, True])
def test_inflight_gate_quota_fails_closed_under_current_witness(harness, monkeypatch, conflict):
    from core import throttle

    h = harness
    row = h.stores.tracking.row
    row.update(status="needs_human", gate_source="tailor", gate_call_id="synthetic-call",
               gate_reason="unknown_field", gate_pending={"question": "Synthetic question?"})
    observed = deepcopy(row)
    deadline = NOW + timedelta(hours=2)

    async def fail(*args, **kwargs):
        if conflict:
            row.update(status="skipped", jd_read_revision=99)
        raise throttle.QuotaUnavailable(deadline.timestamp())

    monkeypatch.setattr(R, "_drive_preparation", fail)
    result = R._run(R._drive_async(None, h.pk, None, h.stores, gate_observed=observed))
    if conflict:
        assert result["result"] == "conflict" and row["status"] == "skipped"
    else:
        assert result["reason"] == "usage_limit_reached" and "Reopen" in result["detail"]
        assert row["status"] == "error" and not row["gate_call_id"]
        assert not row["resume_s3_key"] and row["match_score"] is None


def test_production_adapter_quota_defers_guarded_row_until_reset(harness, monkeypatch, tmp_path):
    """Join the real ADK preparation model, pinned Responses adapter and row CAS.

    Only the external HTTP transport/auth and the harness's downstream synthetic
    stage are replaced. A successful provider response after expiry must pass
    the real scorer schema before that stage can execute.
    """
    import json

    import httpx
    import litellm
    from litellm.llms.chatgpt.authenticator import Authenticator
    from litellm.llms.custom_httpx import llm_http_handler
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler

    from core import throttle
    from core.chatgpt_stream import install

    h = harness
    clock = [NOW]
    reset = NOW + timedelta(hours=2)
    dispatches = []
    model = "chatgpt/gpt-5.4"
    api_base = "https://example.invalid/backend-api/codex"
    from core import config

    monkeypatch.setenv("APPLIEDIN_ORCHESTRATOR_MODEL", model)
    config.get_settings.cache_clear()
    monkeypatch.setattr(R, "_utc_now", lambda: clock[0])
    monkeypatch.setattr(throttle, "time", SimpleNamespace(
        time=lambda: clock[0].timestamp(),
        monotonic=lambda: 100.0 + (clock[0] - NOW).total_seconds(),
        sleep=lambda seconds: pytest.fail("unexpected throttle sleep")))
    for name in ("_quota_until", "_resume_at", "_cooldown", "_last_limit"):
        monkeypatch.setattr(throttle, name, 0.0)
    install()
    monkeypatch.setattr(litellm, "callbacks", [])
    monkeypatch.setattr(litellm, "num_retries", 4)
    throttle.install()
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    monkeypatch.setattr(Authenticator, "get_access_token", lambda self: "synthetic-token")
    monkeypatch.setattr(Authenticator, "get_account_id", lambda self: "synthetic-account")
    monkeypatch.setattr(Authenticator, "get_api_base", lambda self: api_base)

    def response(request):
        assert request.url.host == "example.invalid"
        assert request.url.path == "/backend-api/codex/responses"
        dispatches.append(clock[0])
        if clock[0] < reset:
            assert dispatches == [NOW], "provider retried inside active quota episode"
            return httpx.Response(429, request=request, headers={"Retry-After": "7200"},
                                  json={"error": {"type": "usage_limit_reached",
                                                  "resets_in": 7200,
                                                  "message": "synthetic private sentinel"}})
        # Standard Responses SSE: a text delta followed by the completed
        # response. Exercise the pinned stream collector, not a final mock.
        score = json.dumps({"score": 8, "reasoning": "fit"})
        part = {"type": "output_text", "text": score, "annotations": []}
        item = {"id": "msg_synthetic", "type": "message", "role": "assistant",
                "status": "completed", "content": [part]}
        completed = {"id": "resp_synthetic", "object": "response", "model": "gpt-5.4",
                     "created_at": int(clock[0].timestamp()), "status": "completed",
                     "output": [item], "error": None, "incomplete_details": None,
                     "usage": {"input_tokens": 10, "output_tokens": 10,
                               "total_tokens": 20,
                               "input_tokens_details": {"cached_tokens": 0},
                               "output_tokens_details": {"reasoning_tokens": 0}}}
        events = [
            {"type": "response.output_text.delta", "item_id": item["id"],
             "output_index": 0, "content_index": 0, "delta": score},
            {"type": "response.completed", "response": completed},
        ]
        data = "".join("data: " + json.dumps(event) + "\r\n\r\n" for event in events)
        return httpx.Response(200, request=request,
                              headers={"Content-Type": "text/event-stream"},
                              content=data.encode())

    sync_client = httpx.Client(transport=httpx.MockTransport(response))
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(response))
    sync_handler = HTTPHandler(client=sync_client)
    monkeypatch.setattr(AsyncHTTPHandler, "create_client",
                        lambda self, *args, **kwargs: async_client)
    async_handler = AsyncHTTPHandler()
    monkeypatch.setattr(llm_http_handler, "_get_httpx_client",
                        lambda *args, **kwargs: sync_handler)
    monkeypatch.setattr(llm_http_handler, "get_async_httpx_client",
                        lambda *args, **kwargs: async_handler)
    graph = G.review_agent if h.prep else G.root_agent
    monkeypatch.setattr(graph.sub_agents[0], "model", G._PreparationModel(model=model))
    released = []
    monkeypatch.setattr(R, "_release", lambda *args: released.append(args[0]))
    monkeypatch.setattr(R, "_enqueue_apply",
                        lambda *args, **kwargs: pytest.fail("application enqueued"))
    try:
        h.stores.tracking.row.update(attempts=0, jd_read_attempts=0)
        result = _run(h)
        row = h.stores.tracking.row
        assert result["result"] == "deferred" and result["reason"] == "usage_limit_reached"
        assert row["status"] == "found" and row["match_score"] is None
        assert datetime.fromisoformat(row["scorer_retry_at"]) == reset
        assert row["attempts"] == row["jd_read_attempts"] == 0
        assert not row.get("resume_s3_key") and not h.saved and not h.next.observed
        assert released == [h.pk] and dispatches == [NOW]
        for when in (NOW + timedelta(minutes=31), reset - timedelta(seconds=1)):
            clock[0] = when
            assert _run(h)["result"] == "already_done"
            # A different, never-deferred row is also refused before dispatch.
            other = {**row, "pk": "example-co#synthetic-2", "scorer_retry_at": None}
            original = deepcopy(other)
            h.stores.tracking.row = other
            try:
                blocked = R.run_job(other["pk"], h.stores, prepare_only=h.prep)
                assert blocked["reason"] == "usage_limit_reached"
                assert h.stores.tracking.row == original
            finally:
                h.stores.tracking.row = row
            assert dispatches == [NOW]
        clock[0] = reset
        assert R._reader_eligible(row)
        _run(h)
        assert dispatches == [NOW, reset] and h.next.observed == [8]
        assert h.stores.tracking.row["match_score"] == 8
        assert released == [h.pk, h.pk]
    finally:
        sync_client.close()
        R._run(async_client.aclose())
        config.get_settings.cache_clear()


def test_run_job_precheck_checks_configured_stage_provider(harness, monkeypatch):
    from core import throttle

    h = harness
    for name in ("_quota_until", "_resume_at", "_cooldown", "_last_limits"):
        monkeypatch.setattr(throttle, name, {})
    monkeypatch.setattr(throttle, "_last_limit", 0.0)
    active = throttle.note_quota(
        {"error": {"type": "usage_limit_reached", "resets_in": 7200}},
        provider=throttle.CHATGPT_PROVIDER)

    def settings_for(model):
        return SimpleNamespace(
            agent_model=lambda _agent: model,
            opencode_go_model=("deepseek/deepseek-v4.1-flash"
                               if model.startswith("deepseek/") else ""),
            opencode_go_api_base=(
                "https://opencode.example.invalid/inference/go/openai/v1"),
            orchestrator_model="",
            browser_model=model,
        )

    monkeypatch.setattr(R, "get_settings", lambda: settings_for("chatgpt/gpt-5.4"))
    original = deepcopy(h.stores.tracking.row)
    result = _run(h)
    assert result["result"] == "deferred" and result["reason"] == active.kind
    assert h.stores.tracking.row == original
    assert h.fake.requests == []

    monkeypatch.setattr(
        R, "get_settings",
        lambda: settings_for("deepseek/deepseek-v4.1-flash"))
    assert R._reader_eligible(h.stores.tracking.row)
    h.fake.scripted = [_response('{"score":2,"reasoning":"fit"}')]
    result = _run(h)
    assert result.get("reason") != active.kind
    assert len(h.fake.requests) == 1


_FALLBACK = "deepseek/deepseek-v4.1-flash"
_MAIN = "chatgpt/gpt-5.4"


@pytest.fixture
def fallback_wire(harness, monkeypatch, tmp_path):
    """Real preparation models over a fake transport, with a fallback configured."""
    import json

    import httpx
    import litellm
    from litellm.llms.chatgpt.authenticator import Authenticator
    from litellm.llms.custom_httpx import llm_http_handler
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    from core import config, throttle
    from core.chatgpt_stream import install

    state = SimpleNamespace(clock=NOW, hosts=[], limits={}, requests=[],
                            answers={})
    score = '{"score":8,"reasoning":"fit","dealbreaker":null}'
    monkeypatch.setenv("APPLIEDIN_FALLBACK_MODEL", _FALLBACK)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_MODEL", _FALLBACK)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_API_BASE",
                       "https://opencode.example.invalid/openai/v1")
    monkeypatch.setenv("OPENCODE_API_KEY", "synthetic-go-key")
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    config.get_settings.cache_clear()
    monkeypatch.setattr(R, "_utc_now", lambda: state.clock)
    monkeypatch.setattr(throttle, "time", SimpleNamespace(
        time=lambda: state.clock.timestamp(),
        monotonic=lambda: 100.0 + (state.clock - NOW).total_seconds(),
        sleep=lambda _s: pytest.fail("unexpected throttle sleep")))
    for name in ("_quota_until", "_resume_at", "_cooldown", "_last_limits",
                 "_switched"):
        monkeypatch.setattr(throttle, name, {})
    monkeypatch.setattr(throttle, "_last_limit", 0.0)
    install()
    monkeypatch.setattr(litellm, "callbacks", [])
    monkeypatch.setattr(litellm, "num_retries", 0)
    throttle.install()
    monkeypatch.setattr(Authenticator, "get_access_token", lambda _s: "synthetic-token")
    monkeypatch.setattr(Authenticator, "get_account_id", lambda _s: "synthetic-account")
    monkeypatch.setattr(Authenticator, "get_api_base",
                        lambda _s: "https://chatgpt.example.invalid/codex")

    def respond(request):
        host = request.url.host.split(".")[0]
        state.hosts.append(host)
        state.requests.append(request)
        if host in state.answers:
            return state.answers[host]()
        reset = state.limits.get(host)
        if reset is not None and state.clock < reset:
            return httpx.Response(429, json={"error": {
                "type": "usage_limit_reached", "resets_at": reset.timestamp()}})
        if host == "opencode":
            return httpx.Response(200, json={
                "id": "c_1", "object": "chat.completion", "model": "m",
                "created": int(state.clock.timestamp()),
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": score}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                          "total_tokens": 2}})
        item = {"id": "msg_1", "type": "message", "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": score, "annotations": []}]}
        done = {"id": "resp_1", "object": "response", "model": "gpt-5.4",
                "created_at": int(state.clock.timestamp()), "status": "completed",
                "output": [item],
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
        events = [{"type": "response.output_text.delta", "item_id": "msg_1",
                   "output_index": 0, "content_index": 0, "delta": score},
                  {"type": "response.completed", "response": done}]
        data = "".join(f"data: {json.dumps(event)}\r\n\r\n" for event in events)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              content=data.encode())

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(AsyncHTTPHandler, "create_client",
                        lambda _self, *a, **kw: client)
    handler = AsyncHTTPHandler()
    monkeypatch.setattr(llm_http_handler, "get_async_httpx_client",
                        lambda *a, **kw: handler)
    monkeypatch.setattr(R, "_release", lambda *args: None)
    try:
        yield state
    finally:
        R._run(client.aclose())
        config.get_settings.cache_clear()


def _set_stage_models(monkeypatch, **values):
    from core import config

    for name, value in values.items():
        monkeypatch.setenv(name, value)
    config.get_settings.cache_clear()


def _other_row(h):
    h.stores.tracking.row = {**h.stores.tracking.row, "pk": "example-co#synthetic-2",
                             "status": "found", "scorer_retry_at": None,
                             "match_score": None}
    h.pk = h.stores.tracking.row["pk"]


@pytest.mark.parametrize("setting", [
    "APPLIEDIN_ORCHESTRATOR_MODEL", "APPLIEDIN_SCORER_MODEL", "APPLIEDIN_ADK_MODEL"])
def test_fallback_scores_the_row_that_hit_the_quota_and_returns(
        harness, fallback_wire, monkeypatch, setting):
    h, wire = harness, fallback_wire
    _set_stage_models(monkeypatch, **{setting: _MAIN})
    graph = G.review_agent if h.prep else G.root_agent
    monkeypatch.setattr(graph.sub_agents[0], "model", G._model("scorer"))
    wire.limits["chatgpt"] = NOW + timedelta(hours=2)

    assert _run(h)["reason"] == "usage_limit_reached"
    row = h.stores.tracking.row
    assert row["status"] == "found"
    assert datetime.fromisoformat(row["scorer_retry_at"]) == NOW  # next sweep
    assert R._reader_eligible(row)
    _run(h)
    assert wire.hosts == ["chatgpt", "opencode"] and h.next.observed == [8]

    wire.clock = NOW + timedelta(hours=2, seconds=1)
    _other_row(h)
    _run(h)
    assert wire.hosts[-1] == "chatgpt"


@pytest.mark.parametrize("main_hours,fallback_hours", [(1, 3), (3, 1)])
def test_fallback_and_main_quota_defer_until_the_earlier_reset(
        harness, fallback_wire, monkeypatch, main_hours, fallback_hours):
    h, wire = harness, fallback_wire
    _set_stage_models(monkeypatch, APPLIEDIN_ORCHESTRATOR_MODEL=_MAIN)
    graph = G.review_agent if h.prep else G.root_agent
    monkeypatch.setattr(graph.sub_agents[0], "model", G._model("scorer"))
    wire.limits["chatgpt"] = NOW + timedelta(hours=main_hours)
    wire.limits["opencode"] = NOW + timedelta(hours=fallback_hours)
    earlier = NOW + timedelta(hours=min(main_hours, fallback_hours))

    _run(h)  # discovers the main limit
    assert _run(h)["result"] == "deferred"  # the fallback discovers its own
    row = h.stores.tracking.row
    assert row["status"] == "found"
    assert datetime.fromisoformat(row["scorer_retry_at"]) == earlier
    assert wire.hosts == ["chatgpt", "opencode"]
    original = deepcopy(row)
    _other_row(h)
    refused = R.run_job(h.pk, h.stores, prepare_only=h.prep)
    assert refused["result"] == "deferred"
    assert datetime.fromisoformat(refused["limited_until"]) == earlier
    h.stores.tracking.row, h.pk = original, original["pk"]

    wire.clock = earlier
    _run(h)
    assert h.next.observed == [8]
    assert wire.hosts[-1] == ("chatgpt" if main_hours < fallback_hours else "opencode")


def test_fallback_retry_time_follows_the_critic_that_hit_the_quota(
        harness, fallback_wire, monkeypatch):
    from google.adk.agents import LlmAgent

    from core import throttle

    h = harness
    # The scorer's own provider stays free; it is not the model that failed.
    _set_stage_models(monkeypatch, APPLIEDIN_SCORER_MODEL="openai/gpt-5-mini",
                      APPLIEDIN_CRITIC_MODEL=_MAIN)
    graph = G.review_agent if h.prep else G.root_agent
    critic = LlmAgent(name="critic", model=G._model("critic"), instruction="Synthetic.")
    critic.parent_agent = graph
    monkeypatch.setattr(graph, "sub_agents", [graph.sub_agents[0], critic])
    for provider, hours in ((throttle.CHATGPT_PROVIDER, 3), (throttle.GO_PROVIDER, 1)):
        throttle.note_quota({"error": {"type": "usage_limit_reached",
                                       "resets_in": hours * 3600}}, provider=provider)
    h.fake.scripted = [_response('{"score":8,"reasoning":"fit"}')]

    assert _run(h)["result"] == "deferred"
    row = h.stores.tracking.row
    assert row["status"] == "found"
    assert datetime.fromisoformat(row["scorer_retry_at"]) == NOW + timedelta(hours=1)
    assert not R._reader_eligible(row)


@pytest.mark.parametrize("status", [429, 402])
def test_fallback_scorer_after_a_commandcode_quota_response(
        harness, fallback_wire, monkeypatch, status):
    import httpx

    from core import throttle

    h, wire = harness, fallback_wire
    reset = NOW + timedelta(hours=2)
    _set_stage_models(
        monkeypatch, APPLIEDIN_ORCHESTRATOR_MODEL=_FALLBACK,
        APPLIEDIN_OPENCODE_GO_API_BASE="https://api.commandcode.ai/provider/v1",
        APPLIEDIN_FALLBACK_MODEL=_MAIN)
    graph = G.review_agent if h.prep else G.root_agent
    monkeypatch.setattr(graph.sub_agents[0], "model", G._model("scorer"))
    message = ("You've reached your weekly usage limit for your plan. Your limit "
               f"resets at {reset.strftime('%Y-%m-%dT%H:%M:%SZ')}.")
    wire.answers["api"] = lambda: httpx.Response(status, json={"error": {
        "type": "rate_limit_error", "code": "RATE_LIMITED", "message": message}})

    assert _run(h)["reason"] == "usage_limit_reached"
    hold = throttle.quota_error(throttle.COMMANDCODE_PROVIDER)
    assert hold.deadline == reset
    assert throttle.quota_error(throttle.GO_PROVIDER) is None
    row = h.stores.tracking.row
    assert datetime.fromisoformat(row["scorer_retry_at"]) == NOW
    assert R._reader_eligible(row)

    _run(h)
    assert wire.hosts == ["api", "chatgpt"] and h.next.observed == [8]
    first, second = wire.requests
    assert first.headers["commandcode-session-id"]
    assert second.headers["authorization"] == "Bearer synthetic-token"
    assert "commandcode-session-id" not in second.headers
    assert "x-opencode-session" not in second.headers
    assert "synthetic-go-key" not in str(second.headers)
