"""OpenCode Go contract at the shared LiteLLM boundary (offline, synthetic).

Go requires an application-owned User-Agent and one stable x-opencode-session
per conversation, and its usage-limit 429 is a GoUsageLimitError body plus
Retry-After. These pin exact headers/gating, session isolation, settings and
the existing #472 quota hold without any network or owner data.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import threading
from types import SimpleNamespace

import httpx
import litellm
import pytest
import tenacity
from litellm.llms.custom_httpx import llm_http_handler as llm_http
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler

from core import config, llm_access, reply_classifier, throttle
from core.chatgpt_stream import (
    current_session_id,
    install,
    job_session_id,
    reply_session,
    reply_session_id,
    session_scope,
)

_GO_MODEL = "deepseek/deepseek-v4.1-flash"
_GO_BASE = "https://opencode.example.invalid/inference/go/openai/v1"
_OTHER_BASE = "https://other.example.invalid/v1"
_GO_KEY = "synthetic-go-key-not-a-real-credential"
_MESSAGES = [{"role": "user", "content": "Synthetic Test User request"}]
_PROVIDER_SENTINEL = "synthetic-provider-private-message"

# Captured OpenCode Go gateway contract: HTTP 429, Retry-After seconds and an
# error envelope with error.type GoUsageLimitError plus workspace/limitName.
_GO_QUOTA_BODY = {
    "type": "error",
    "error": {
        "type": "GoUsageLimitError",
        "message": (
            "5-hour usage limit reached. Resets in 2hr 15min. "
            f"{_PROVIDER_SENTINEL}"
        ),
        "metadata": {
            "workspace": "synthetic-workspace",
            "limitName": "5 hour",
        },
    },
}
_GO_QUOTA_HEADERS = {"Retry-After": "8100"}
_GO_RESET_SECONDS = 8100


def _completion_body() -> dict:
    return {
        "id": "chatcmpl-synthetic",
        "object": "chat.completion",
        "created": 1,
        "model": "deepseek-v4.1-flash",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@pytest.fixture(autouse=True)
def _isolate_go_environment(monkeypatch):
    for name in ("OPENCODE_API_KEY", "OPENCODE_GO_API_KEY",
                 "APPLIEDIN_OPENCODE_GO_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("_quota_until", "_resume_at", "_cooldown", "_last_limit"):
        monkeypatch.setattr(throttle, name, 0.0)
    config.get_settings.cache_clear()
    yield
    config.get_settings.cache_clear()


@pytest.fixture
def go_settings(_isolate_go_environment, monkeypatch):
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_MODEL", _GO_MODEL)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_API_BASE", _GO_BASE)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_REASONING_EFFORT", "high")
    monkeypatch.setenv("OPENCODE_API_KEY", _GO_KEY)
    config.get_settings.cache_clear()
    yield


class _Clock:
    def __init__(self, monkeypatch):
        self.now = 1_800_000_000.0
        self.waits: list[float] = []

        def sleep(seconds):
            self.waits.append(seconds)
            self.now += seconds

        async def async_sleep(seconds):
            sleep(seconds)

        monkeypatch.setattr(throttle, "time", SimpleNamespace(
            time=lambda: self.now,
            monotonic=lambda: 100.0 + (self.now - 1_800_000_000.0),
            sleep=sleep,
        ))
        monkeypatch.setattr(throttle.asyncio, "sleep", async_sleep)
        sync_retry = tenacity.Retrying.__init__
        async_retry = tenacity.AsyncRetrying.__init__

        def retry_init(self, *args, **kwargs):
            kwargs["sleep"] = sleep
            sync_retry(self, *args, **kwargs)

        def async_retry_init(self, *args, **kwargs):
            kwargs["sleep"] = async_sleep
            async_retry(self, *args, **kwargs)

        monkeypatch.setattr(tenacity.Retrying, "__init__", retry_init)
        monkeypatch.setattr(tenacity.AsyncRetrying, "__init__", async_retry_init)
        monkeypatch.setattr(litellm, "num_retries", 4)
        monkeypatch.setattr(litellm, "callbacks", [])
        throttle.install()


@pytest.fixture
def clock(monkeypatch):
    return _Clock(monkeypatch)


def _user_agent() -> str:
    return f"appliedin/{importlib.metadata.version('appliedin')}"


def test_sync_wrapper_headers_gate_and_settings(monkeypatch, go_settings):
    """Go endpoint gets exact headers/settings; other bases/providers are unchanged."""
    seen = []
    caller_kwargs = {"model": _GO_MODEL, "messages": _MESSAGES}

    def fake(*_args, **kwargs):
        seen.append(dict(kwargs))
        return "ok"

    monkeypatch.setattr(litellm, "completion", fake)
    install()
    install()  # idempotent; never double-wrap a call

    with session_scope(pk="example-co#synthetic-1", role="scorer"):
        expected_session = job_session_id("example-co#synthetic-1", "scorer")
        assert litellm.completion(**caller_kwargs) == "ok"
        assert litellm.completion(
            model=_GO_MODEL, messages=_MESSAGES, api_base=_GO_BASE,
            extra_headers={"X-Keep": "yes"},
        ) == "ok"
        assert litellm.completion(
            model="openai/gpt-5-mini", messages=_MESSAGES, api_base=_GO_BASE,
        ) == "ok"
        assert litellm.completion(
            model=_GO_MODEL, messages=_MESSAGES, api_base=_OTHER_BASE,
            api_key="other-key", reasoning_effort="low",
        ) == "ok"
        assert litellm.completion(model="openai/gpt-5-mini", messages=_MESSAGES) == "ok"
        assert litellm.completion(
            model="chatgpt/gpt-5.4", messages=_MESSAGES,
            api_base=_GO_BASE, stream=True,
        ) == "ok"

    assert "extra_headers" not in caller_kwargs  # caller kwargs not mutated
    first, second, other_model_go_base, other_base, openai_call, chatgpt_call = seen
    assert first["api_base"] == _GO_BASE
    assert first["api_key"] == _GO_KEY
    assert first["reasoning_effort"] == "high"
    assert first["extra_headers"] == {
        "User-Agent": _user_agent(),
        "x-opencode-session": expected_session,
    }
    # Existing caller headers are preserved, while endpoint equality alone gates Go headers.
    assert second["extra_headers"]["X-Keep"] == "yes"
    assert second["extra_headers"]["User-Agent"] == _user_agent()
    assert second["extra_headers"]["x-opencode-session"] == expected_session
    assert other_model_go_base["extra_headers"] == {
        "User-Agent": _user_agent(),
        "x-opencode-session": expected_session,
    }
    # Other base URL and other providers get no Go-only values or headers.
    assert other_base["api_base"] == _OTHER_BASE
    assert other_base["api_key"] == "other-key"
    assert other_base["reasoning_effort"] == "low"
    assert "extra_headers" not in other_base
    assert "api_base" not in openai_call
    assert "extra_headers" not in openai_call
    assert "reasoning_effort" not in openai_call
    # The ChatGPT route keeps its own auth/stream behavior even on that base.
    assert chatgpt_call["api_base"] == _GO_BASE
    assert "extra_headers" not in chatgpt_call
    assert "reasoning_effort" not in chatgpt_call
    assert "api_key" not in chatgpt_call


async def test_async_wrapper_headers_and_settings(monkeypatch, go_settings):
    seen = []

    async def fake(*_args, **kwargs):
        seen.append(dict(kwargs))
        return "ok"

    monkeypatch.setattr(litellm, "acompletion", fake)
    install()

    with session_scope(pk="example-co#synthetic-1", role="tailor"):
        expected = job_session_id("example-co#synthetic-1", "tailor")
        assert await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES) == "ok"
        assert await litellm.acompletion(
            model=_GO_MODEL, messages=_MESSAGES, api_base=_OTHER_BASE,
            api_key="other-key",
        ) == "ok"
        assert await litellm.acompletion(model="openai/gpt-5-mini", messages=_MESSAGES) == "ok"
    go_call, other_base, other_provider = seen
    assert go_call["api_base"] == _GO_BASE
    assert go_call["api_key"] == _GO_KEY
    assert go_call["reasoning_effort"] == "high"
    assert go_call["extra_headers"]["User-Agent"] == _user_agent()
    assert go_call["extra_headers"]["x-opencode-session"] == expected
    assert other_base["api_base"] == _OTHER_BASE
    assert "extra_headers" not in other_base
    assert other_base["api_key"] == "other-key"
    assert "extra_headers" not in other_provider
    assert "api_base" not in other_provider


def test_headers_reach_the_real_litellm_request_path(monkeypatch, go_settings):
    seen = []

    def responder(request):
        seen.append(request)
        return httpx.Response(200, request=request, json=_completion_body())

    install()
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        handler = HTTPHandler(client=client)
        monkeypatch.setattr(llm_http, "_get_httpx_client", lambda *a, **kw: handler)
        with session_scope(pk="example-co#synthetic-2", role="scorer"):
            expected = job_session_id("example-co#synthetic-2", "scorer")
            litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
            litellm.completion(
                model=_GO_MODEL, messages=_MESSAGES, api_base=_OTHER_BASE,
                api_key="other-key",
            )
    assert len(seen) == 2
    go_request, other_request = seen
    assert str(go_request.url) == _GO_BASE + "/chat/completions"
    assert go_request.headers["user-agent"] == _user_agent()
    assert go_request.headers["x-opencode-session"] == expected
    assert go_request.headers["authorization"] == f"Bearer {_GO_KEY}"
    assert json.loads(go_request.content)["thinking"] == {"type": "enabled"}
    assert other_request.headers.get("x-opencode-session") is None
    assert other_request.headers["user-agent"] != _user_agent()
    assert other_request.headers["authorization"] == "Bearer other-key"


async def test_async_headers_reach_the_real_litellm_request_path(monkeypatch, go_settings):
    seen = []

    def responder(request):
        seen.append(request)
        return httpx.Response(200, request=request, json=_completion_body())

    install()
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(responder))
    try:
        monkeypatch.setattr(AsyncHTTPHandler, "create_client",
                            lambda _self, *a, **kw: async_client)
        async_handler = AsyncHTTPHandler()
        monkeypatch.setattr(llm_http, "get_async_httpx_client",
                            lambda *a, **kw: async_handler)
        with session_scope(pk="example-co#synthetic-2", role="critic"):
            expected = job_session_id("example-co#synthetic-2", "critic")
            await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES)
    finally:
        await async_client.aclose()
    assert len(seen) == 1
    request = seen[0]
    assert str(request.url) == _GO_BASE + "/chat/completions"
    assert request.headers["user-agent"] == _user_agent()
    assert request.headers["x-opencode-session"] == expected
    assert request.headers["authorization"] == f"Bearer {_GO_KEY}"


def test_sessions_are_hashed_stable_and_isolated(monkeypatch, go_settings):
    pk = "example-co#secret-owner-job-identifier"
    role = "scorer"
    job = job_session_id(pk, role)
    assert job == job_session_id(pk, role)
    assert job != job_session_id(pk, "tailor")
    assert job != job_session_id("example-co#synthetic-other", role)
    assert pk not in job and "example-co" not in job
    reply = reply_session_id("synthetic-record-id")
    assert reply == reply_session_id("synthetic-record-id")
    assert reply != reply_session_id("synthetic-record-2")
    assert "synthetic-record-id" not in reply
    assert job != reply
    default = current_session_id()
    assert default and default == current_session_id()
    assert default not in (job, reply)
    with reply_session("synthetic-record-id") as bound:
        assert bound == reply
        assert current_session_id() == reply
    assert current_session_id() == default

    seen = []

    async def fake(*_args, **kwargs):
        await asyncio.sleep(0.01)
        session = kwargs["extra_headers"]["x-opencode-session"]
        seen.append(session)
        return session

    monkeypatch.setattr(litellm, "acompletion", fake)
    install()

    async def unit(session_kwargs, calls=2):
        if session_kwargs is None:
            results = [await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES)
                       for _ in range(calls)]
            return results
        with session_scope(**session_kwargs) as expected:
            results = [await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES)
                       for _ in range(calls)]
        assert results == [expected] * calls
        return results

    async def concurrent():
        return await asyncio.gather(
            unit({"pk": "example-co#synthetic-a", "role": "scorer"}),
            unit({"pk": "example-co#synthetic-a", "role": "tailor"}),
            unit({"pk": "example-co#synthetic-b", "role": "scorer"}),
            unit(None),
        )

    results = asyncio.run(concurrent())
    by_unit = [set(rows) for rows in results]
    assert all(len(values) == 1 for values in by_unit)
    assert len({next(iter(values)) for values in by_unit}) == 4
    assert next(iter(by_unit[3])) == default
    assert len(seen) == 8
    assert all("example-co" not in value for value in seen)
    assert all(_GO_KEY not in value for value in seen)


def test_secret_and_session_absent_from_error_diagnostics(monkeypatch, go_settings, caplog):
    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic upstream failure")

    monkeypatch.setattr(litellm, "completion", fail)
    install()
    with session_scope(pk="example-co#synthetic-error", role="writer"):
        session = job_session_id("example-co#synthetic-error", "writer")
        with pytest.raises(RuntimeError) as caught:
            litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
    diagnostic = str(caught.value) + caplog.text
    assert _GO_KEY not in diagnostic
    assert session not in diagnostic
    assert "example-co#synthetic-error" not in diagnostic


def _go_quota_response(request):
    if request.url.path.endswith("/chat/completions"):
        return httpx.Response(429, request=request,
                              headers=_GO_QUOTA_HEADERS, json=_GO_QUOTA_BODY)
    raise AssertionError(f"unexpected URL {request.url}")


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_go_quota_contract_holds_and_releases_without_retry(
        monkeypatch, go_settings, clock, caplog, mode):
    monkeypatch.setattr(throttle.log, "handlers", [caplog.handler])
    monkeypatch.setattr(throttle.log, "propagate", False)
    dispatches = []

    def responder(request):
        dispatches.append(request)
        assert request.headers.get("x-opencode-session")
        assert request.headers.get("user-agent") == _user_agent()
        return _go_quota_response(request)

    install()
    if mode == "sync":
        with httpx.Client(transport=httpx.MockTransport(responder)) as client:
            handler = HTTPHandler(client=client)
            monkeypatch.setattr(llm_http, "_get_httpx_client", lambda *a, **kw: handler)
            with pytest.raises(throttle.QuotaUnavailable) as caught:
                with session_scope(pk="example-co#synthetic-quota", role="scorer"):
                    litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
            # A held worker is released with a typed outcome; a new attempt is
            # refused before dispatch, not parked in a sleep or retry.
            with pytest.raises(throttle.QuotaUnavailable):
                litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
    else:
        async_client = httpx.AsyncClient(transport=httpx.MockTransport(responder))
        try:
            monkeypatch.setattr(AsyncHTTPHandler, "create_client",
                                lambda _self, *a, **kw: async_client)
            async_handler = AsyncHTTPHandler()
            monkeypatch.setattr(llm_http, "get_async_httpx_client",
                                lambda *a, **kw: async_handler)
            with pytest.raises(throttle.QuotaUnavailable) as caught:
                with session_scope(pk="example-co#synthetic-quota", role="scorer"):
                    await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES)
            with pytest.raises(throttle.QuotaUnavailable):
                await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES)
        finally:
            await async_client.aclose()

    outcome = caught.value
    assert len(dispatches) == 1
    assert clock.waits == []
    assert outcome.kind == "usage_limit_reached"
    assert outcome.deadline.timestamp() == clock.now + _GO_RESET_SECONDS
    assert throttle.state()["kind"] == "usage_limit_reached"
    assert throttle.state()["limited_until"] == outcome.limited_until
    assert _PROVIDER_SENTINEL not in str(outcome)
    assert _PROVIDER_SENTINEL not in caplog.text
    assert sum("model quota exhausted:" in rec.getMessage()
               for rec in caplog.records) == 1


def test_go_quota_makes_reply_poller_return_without_waiting(
        monkeypatch, go_settings, clock):
    dispatches = []

    def forbidden_wait(*_args, **_kwargs):
        pytest.fail("reply poller waited on a Go quota hold")

    monkeypatch.setattr(threading.current_thread(), "name", "imap-replies")
    monkeypatch.setattr(throttle, "wait", forbidden_wait)
    monkeypatch.setattr(throttle, "wait_async", forbidden_wait)
    monkeypatch.setattr(llm_access, "missing_access", lambda _settings: [])

    def responder(request):
        dispatches.append(request)
        return _go_quota_response(request)

    install()
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        handler = HTTPHandler(client=client)
        monkeypatch.setattr(llm_http, "_get_httpx_client", lambda *a, **kw: handler)
        assert reply_classifier.classify("Synthetic recruiter reply") == "unclassified"
        assert throttle.state()["kind"] == "usage_limit_reached"
        assert throttle.state()["limited_until"]
        assert reply_classifier.classify("Another synthetic reply") == "unclassified"
    assert len(dispatches) == 1
    assert clock.waits == []


def test_ordinary_go_429_keeps_short_cooldown_not_quota(monkeypatch, go_settings, clock):
    dispatches = []

    def responder(request):
        dispatches.append(request)
        return httpx.Response(
            429, request=request, headers={"Retry-After": "5"},
            json={"error": {"type": "rate_limit_error",
                            "message": "synthetic congestion"}},
        )

    monkeypatch.setattr(threading.current_thread(), "name", "imap-replies")
    install()
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        handler = HTTPHandler(client=client)
        monkeypatch.setattr(llm_http, "_get_httpx_client", lambda *a, **kw: handler)
        with pytest.raises(throttle.CooldownUnavailable):
            litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
    assert len(dispatches) == 1
    assert throttle.quota_error() is None
    assert throttle.state()["kind"] == "rate_limit"
    assert throttle.state()["seconds_left"] == 4.0


def test_go_quota_reset_validation_and_expiry(monkeypatch, clock, caplog):
    monkeypatch.setattr(throttle.log, "handlers", [caplog.handler])
    monkeypatch.setattr(throttle.log, "propagate", False)
    # Invalid/missing reset evidence never creates a long hold.
    no_reset = {"error": {"type": "GoUsageLimitError", "message": "limit reached"}}
    assert throttle.note_quota(no_reset) is None
    assert throttle.note_quota(no_reset, headers={"Retry-After": "not-a-date"}) is None
    assert throttle.note_quota(
        {"error": {"type": "GoUsageLimitError", "resets_in": None}}) is None
    assert throttle.state()["kind"] is None
    first = throttle.note_quota(_GO_QUOTA_BODY, headers=_GO_QUOTA_HEADERS)
    assert first.deadline.timestamp() == clock.now + _GO_RESET_SECONDS
    assert throttle.note_quota(
        _GO_QUOTA_BODY, headers=_GO_QUOTA_HEADERS).deadline == first.deadline
    clock.now = first.deadline.timestamp()
    assert throttle.state()["kind"] is None
    assert throttle.quota_error() is None
    # A new episode after expiry may warn once again.
    second = throttle.note_quota(_GO_QUOTA_BODY, headers=_GO_QUOTA_HEADERS)
    assert second.deadline.timestamp() == clock.now + _GO_RESET_SECONDS
    assert sum("model quota exhausted:" in rec.getMessage()
               for rec in caplog.records) == 2
    assert _PROVIDER_SENTINEL not in caplog.text


def _chatgpt_completion_response(request):
    events = [
        {"type": "response.output_text.delta", "item_id": "msg_synthetic",
         "output_index": 0, "content_index": 0, "delta": "ok"},
        {"type": "response.completed", "response": {
            "id": "resp_synthetic", "object": "response", "model": "gpt-5.4",
            "created_at": 1, "status": "completed",
            "output": [{"id": "msg_synthetic", "type": "message",
                        "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "ok",
                                     "annotations": []}]}],
            "error": None, "incomplete_details": None,
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                      "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}},
        }},
    ]
    data = "".join("data: " + json.dumps(event) + "\r\n\r\n" for event in events)
    return httpx.Response(200, request=request,
                          headers={"Content-Type": "text/event-stream"},
                          content=data.encode())


def _cross_provider_transport(monkeypatch, tmp_path, *, hold, seen, plain=None):
    from litellm.llms.chatgpt.authenticator import Authenticator

    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    monkeypatch.setattr(Authenticator, "get_access_token",
                        lambda self: "synthetic-token")
    monkeypatch.setattr(Authenticator, "get_account_id",
                        lambda self: "synthetic-account")
    monkeypatch.setattr(Authenticator, "get_api_base",
                        lambda self: "https://example.invalid/backend-api/codex")

    def plain_rate_limit(request):
        return httpx.Response(
            429, request=request, headers={"Retry-After": "7"},
            json={"error": {"type": "rate_limit_error",
                            "message": "synthetic rate limit"}})

    def response(request):
        seen.append(request.url.path)
        path = request.url.path
        if path == "/backend-api/codex/responses":
            if hold == "chatgpt":
                return httpx.Response(
                    429, request=request, headers={"Retry-After": "7200"},
                    json={"error": {"type": "usage_limit_reached",
                                    "resets_in": 7200,
                                    "message": _PROVIDER_SENTINEL}})
            if plain == "chatgpt":
                return plain_rate_limit(request)
            return _chatgpt_completion_response(request)
        if path.endswith("/chat/completions"):
            if hold == "go":
                return _go_quota_response(request)
            if plain == "go":
                return plain_rate_limit(request)
            return httpx.Response(200, request=request, json=_completion_body())
        raise AssertionError(f"unexpected URL {request.url}")

    sync_client = httpx.Client(transport=httpx.MockTransport(response))
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(response))
    monkeypatch.setattr(AsyncHTTPHandler, "create_client",
                        lambda self, *args, **kwargs: async_client)
    sync_handler = HTTPHandler(client=sync_client)
    async_handler = AsyncHTTPHandler()
    monkeypatch.setattr(llm_http, "_get_httpx_client",
                        lambda *args, **kwargs: sync_handler)
    monkeypatch.setattr(llm_http, "get_async_httpx_client",
                        lambda *args, **kwargs: async_handler)
    return sync_client, async_client


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("hold", ["chatgpt", "go"])
async def test_quota_hold_is_scoped_to_owning_provider(
        monkeypatch, go_settings, clock, tmp_path, mode, hold):
    monkeypatch.setattr(litellm, "callbacks", [])
    monkeypatch.setattr(litellm, "num_retries", 0)
    install()
    seen = []
    sync_client, async_client = _cross_provider_transport(
        monkeypatch, tmp_path, hold=hold, seen=seen)
    chatgpt_kwargs = {
        "model": "chatgpt/gpt-5.4", "messages": _MESSAGES,
        "api_base": "https://example.invalid/backend-api/codex",
    }
    go_kwargs = {"model": _GO_MODEL, "messages": _MESSAGES}
    held_kwargs, other_kwargs = (
        (chatgpt_kwargs, go_kwargs) if hold == "chatgpt"
        else (go_kwargs, chatgpt_kwargs))
    try:
        if mode == "sync":
            with pytest.raises(throttle.QuotaUnavailable):
                litellm.completion(**held_kwargs)
            assert len(seen) == 1
            with pytest.raises(throttle.QuotaUnavailable):
                litellm.completion(**held_kwargs)
            assert len(seen) == 1
            result = litellm.completion(**other_kwargs)
        else:
            with pytest.raises(throttle.QuotaUnavailable):
                await litellm.acompletion(**held_kwargs)
            assert len(seen) == 1
            with pytest.raises(throttle.QuotaUnavailable):
                await litellm.acompletion(**held_kwargs)
            assert len(seen) == 1
            result = await litellm.acompletion(**other_kwargs)
        assert len(seen) == 2
        assert result.choices[0].message.content == "ok"
        if hold == "chatgpt":
            assert throttle.quota_error(throttle.CHATGPT_PROVIDER) is not None
            assert throttle.quota_error(throttle.GO_PROVIDER) is None
        else:
            assert throttle.quota_error(throttle.GO_PROVIDER) is not None
            assert throttle.quota_error(throttle.CHATGPT_PROVIDER) is None
    finally:
        sync_client.close()
        await async_client.aclose()


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("held", ["chatgpt", "opencode-go"])
async def test_short_cooldown_is_scoped_to_owning_provider(
        monkeypatch, go_settings, clock, tmp_path, mode, held):
    monkeypatch.setattr(litellm, "callbacks", [])
    monkeypatch.setattr(litellm, "num_retries", 0)
    install()
    seen = []
    sync_client, async_client = _cross_provider_transport(
        monkeypatch, tmp_path, hold="none", seen=seen)
    other = "opencode-go" if held == "chatgpt" else "chatgpt"
    try:
        assert throttle.note_rate_limit(held) == 4.0
        assert throttle.note_rate_limit(held) == 8.0
        assert throttle.holding(held)
        assert not throttle.holding(other)
        with pytest.raises(throttle.CooldownUnavailable):
            throttle.admit_now(held)
        throttle.admit_now(other)
        if other == "opencode-go":
            if mode == "sync":
                result = litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
            else:
                result = await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES)
        else:
            kwargs = {
                "model": "chatgpt/gpt-5.4", "messages": _MESSAGES,
                "api_base": "https://example.invalid/backend-api/codex",
            }
            if mode == "sync":
                result = litellm.completion(**kwargs)
            else:
                result = await litellm.acompletion(**kwargs)
        assert result.choices[0].message.content == "ok"
        assert len(seen) == 1
        assert clock.waits == []
    finally:
        sync_client.close()
        await async_client.aclose()


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("limited", ["chatgpt", "go"])
async def test_plain_rate_limit_callback_records_owning_provider_only(
        monkeypatch, go_settings, clock, tmp_path, mode, limited):
    monkeypatch.setattr(litellm, "callbacks", [])
    monkeypatch.setattr(litellm, "num_retries", 0)
    throttle.install()
    install()
    seen = []
    sync_client, async_client = _cross_provider_transport(
        monkeypatch, tmp_path, hold="none", plain=limited, seen=seen)
    held = (throttle.CHATGPT_PROVIDER if limited == "chatgpt"
            else throttle.GO_PROVIDER)
    other = (throttle.GO_PROVIDER if limited == "chatgpt"
             else throttle.CHATGPT_PROVIDER)
    kwargs = (
        {"model": "chatgpt/gpt-5.4", "messages": _MESSAGES,
         "api_base": "https://example.invalid/backend-api/codex"}
        if limited == "chatgpt"
        else {"model": _GO_MODEL, "messages": _MESSAGES}
    )
    try:
        if mode == "sync":
            with pytest.raises(litellm.RateLimitError):
                litellm.completion(**kwargs)
        else:
            with pytest.raises(litellm.RateLimitError):
                await litellm.acompletion(**kwargs)
        assert throttle.holding(held)
        assert not throttle.holding(other)
        state = throttle.state()
        assert state["providers"][held]["kind"] == "rate_limit"
        assert state["providers"].get(other, {}).get("kind") is None
        assert len(seen) == 1
    finally:
        sync_client.close()
        await async_client.aclose()


def test_reply_classifier_checks_its_own_model_provider(
        monkeypatch, go_settings):
    monkeypatch.setattr(llm_access, "missing_access", lambda _settings: [])
    calls = []

    def completion(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="assessment"))])

    monkeypatch.setattr(litellm, "completion", completion)
    throttle.note_quota(
        {"error": {"type": "usage_limit_reached", "resets_in": 7200}},
        provider=throttle.CHATGPT_PROVIDER)
    assert reply_classifier.classify("Synthetic recruiter reply") == "assessment"
    assert len(calls) == 1 and calls[0]["model"] == _GO_MODEL

    calls.clear()
    monkeypatch.setenv("APPLIEDIN_ORCHESTRATOR_MODEL", "chatgpt/gpt-5.4")
    config.get_settings.cache_clear()
    assert reply_classifier.classify("Synthetic recruiter reply") == "unclassified"
    assert calls == []


def test_state_reports_provider_holds_and_ignores_unused_provider_top_level(
        monkeypatch, go_settings, clock):
    payload = {"error": {"type": "usage_limit_reached", "resets_in": 7200}}
    chatgpt = throttle.note_quota(payload, provider=throttle.CHATGPT_PROVIDER)
    state = throttle.state()
    assert not state["cooling_down"] and state["kind"] is None
    assert state["limited_until"] is None
    assert state["providers"]["chatgpt"]["kind"] == "usage_limit_reached"
    assert state["providers"]["chatgpt"]["limited_until"] == chatgpt.limited_until
    assert state["providers"][throttle.GO_PROVIDER]["kind"] is None

    go = throttle.note_quota(_GO_QUOTA_BODY, headers=_GO_QUOTA_HEADERS,
                             provider=throttle.GO_PROVIDER)
    state = throttle.state()
    assert state["cooling_down"] and state["kind"] == "usage_limit_reached"
    assert state["limited_until"] == max(chatgpt.deadline, go.deadline).isoformat()
    assert state["providers"]["chatgpt"]["limited_until"] == chatgpt.limited_until
    assert state["providers"][throttle.GO_PROVIDER]["kind"] == "usage_limit_reached"
    assert state["providers"][throttle.GO_PROVIDER]["limited_until"] == go.limited_until


def test_state_top_level_ignores_unused_go_hold_with_chatgpt_stages(
        monkeypatch, clock):
    monkeypatch.setenv("APPLIEDIN_ORCHESTRATOR_MODEL", "chatgpt/gpt-5.4")
    config.get_settings.cache_clear()
    go = throttle.note_quota(_GO_QUOTA_BODY, headers=_GO_QUOTA_HEADERS,
                             provider=throttle.GO_PROVIDER)
    state = throttle.state()
    assert not state["cooling_down"] and state["kind"] is None
    assert state["limited_until"] is None
    assert state["providers"][throttle.GO_PROVIDER]["kind"] == "usage_limit_reached"
    assert state["providers"][throttle.GO_PROVIDER]["limited_until"] == go.limited_until


_COMMANDCODE_BASE = "https://api.commandcode.ai/provider/v1"
_COMMANDCODE_LOOKALIKE_BASE = "https://api.commandcode.ai.example.com/provider/v1"
_DEFAULT_BASE = "https://opencode.ai/inference/go/openai/v1"


@pytest.fixture
def commandcode_settings(_isolate_go_environment, monkeypatch):
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_MODEL", _GO_MODEL)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_API_BASE", _COMMANDCODE_BASE)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_REASONING_EFFORT", "high")
    monkeypatch.setenv("OPENCODE_API_KEY", _GO_KEY)
    config.get_settings.cache_clear()
    yield


def _lower_headers(headers):
    return {str(key).lower(): value for key, value in (headers or {}).items()}


def test_commandcode_sync_request_carries_configured_session_header(
        monkeypatch, commandcode_settings):
    seen = []

    def fake(*_args, **kwargs):
        seen.append(dict(kwargs))
        return "ok"

    monkeypatch.setattr(litellm, "completion", fake)
    install()
    with session_scope(pk="example-co#synthetic-cc", role="scorer"):
        expected = current_session_id()
        assert expected == job_session_id("example-co#synthetic-cc", "scorer")
        assert litellm.completion(model=_GO_MODEL, messages=_MESSAGES) == "ok"
        assert litellm.completion(
            model=_GO_MODEL, messages=_MESSAGES,
            extra_headers={"commandcode-session-id": "caller-stale",
                           "X-Keep": "yes"},
        ) == "ok"
    assert len(seen) == 2
    for call in seen:
        headers = _lower_headers(call["extra_headers"])
        assert call["api_base"] == _COMMANDCODE_BASE
        assert call["api_key"] == _GO_KEY
        assert call["reasoning_effort"] == "high"
        assert headers["user-agent"] == _user_agent()
        assert headers["x-opencode-session"] == expected
        assert headers["commandcode-session-id"] == expected
        assert sum(str(key).lower() == "commandcode-session-id"
                   for key in call["extra_headers"]) == 1
    assert seen[1]["extra_headers"]["X-Keep"] == "yes"


async def test_commandcode_async_request_carries_configured_session_header(
        monkeypatch, commandcode_settings):
    seen = []

    async def fake(*_args, **kwargs):
        seen.append(dict(kwargs))
        return "ok"

    monkeypatch.setattr(litellm, "acompletion", fake)
    install()
    with session_scope(pk="example-co#synthetic-cc-async", role="tailor"):
        expected = current_session_id()
        assert await litellm.acompletion(
            model=_GO_MODEL, messages=_MESSAGES,
            extra_headers={"CommandCode-Session-Id": "caller-stale"},
        ) == "ok"
    assert len(seen) == 1
    call = seen[0]
    headers = _lower_headers(call["extra_headers"])
    assert call["api_base"] == _COMMANDCODE_BASE
    assert call["api_key"] == _GO_KEY
    assert call["reasoning_effort"] == "high"
    assert headers["user-agent"] == _user_agent()
    assert headers["x-opencode-session"] == expected
    assert headers["commandcode-session-id"] == expected


def test_commandcode_session_header_is_stable_and_pk_isolated(
        monkeypatch, commandcode_settings):
    seen = []

    def fake(*_args, **kwargs):
        seen.append(dict(kwargs))
        return "ok"

    monkeypatch.setattr(litellm, "completion", fake)
    install()
    with session_scope(pk="example-co#synthetic-a", role="scorer") as first:
        litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
        litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
    with session_scope(pk="example-co#synthetic-b", role="scorer") as second:
        litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
    values = [
        _lower_headers(call["extra_headers"])["commandcode-session-id"]
        for call in seen
    ]
    assert values == [first, first, second]
    assert first != second


async def test_production_job_boundary_binds_commandcode_session_per_pk(
        monkeypatch, commandcode_settings):
    from agent import run as agent_run

    sessions = []

    async def fake_acompletion(*_args, **kwargs):
        headers = _lower_headers(kwargs.get("extra_headers"))
        sessions.append(headers["commandcode-session-id"])
        return "ok"

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    install()
    stores = SimpleNamespace(
        tracking=SimpleNamespace(get=lambda pk: {"pk": pk}))

    class Runner:
        def __init__(self, pk):
            self.pk = pk

        async def run_async(self, *, user_id, session_id, new_message):
            assert session_id == self.pk
            await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES)
            await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES)
            raise RuntimeError("synthetic boundary stop")
            yield  # pragma: no cover

    async def run_one(pk):
        with pytest.raises(RuntimeError, match="synthetic boundary stop"):
            await agent_run._drive_async(Runner(pk), pk, None, stores)
        return sessions[-2:]

    default = current_session_id()
    pk_a = "example-co#synthetic-boundary-a"
    pk_b = "example-co#synthetic-boundary-b"
    a_first = await run_one(pk_a)
    a_second = await run_one(pk_a)
    b_only = await run_one(pk_b)
    expected_a = job_session_id(pk_a, "")
    expected_b = job_session_id(pk_b, "")
    assert a_first == a_second == [expected_a, expected_a]
    assert b_only == [expected_b, expected_b]
    assert expected_a != expected_b
    assert current_session_id() == default


@pytest.mark.parametrize("base", [_DEFAULT_BASE, _COMMANDCODE_LOOKALIKE_BASE])
def test_commandcode_header_absent_for_default_and_lookalike_hosts(
        monkeypatch, _isolate_go_environment, base):
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_MODEL", _GO_MODEL)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_API_BASE", base)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_REASONING_EFFORT", "high")
    monkeypatch.setenv("OPENCODE_API_KEY", _GO_KEY)
    config.get_settings.cache_clear()
    seen = []

    def fake(*_args, **kwargs):
        seen.append(dict(kwargs))
        return "ok"

    monkeypatch.setattr(litellm, "completion", fake)
    install()
    with session_scope(pk="example-co#synthetic-nocc", role="scorer") as expected:
        litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
    assert len(seen) == 1
    call = seen[0]
    headers = _lower_headers(call["extra_headers"])
    assert call["api_base"] == base
    assert call["api_key"] == _GO_KEY
    assert call["reasoning_effort"] == "high"
    assert headers["x-opencode-session"] == expected
    assert "commandcode-session-id" not in headers


def test_commandcode_header_reaches_the_real_litellm_request_path(
        monkeypatch, commandcode_settings):
    seen = []

    def responder(request):
        seen.append(request)
        return httpx.Response(200, request=request, json=_completion_body())

    install()
    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        handler = HTTPHandler(client=client)
        monkeypatch.setattr(llm_http, "_get_httpx_client", lambda *a, **kw: handler)
        with session_scope(pk="example-co#synthetic-cc-real", role="scorer"):
            expected = current_session_id()
            litellm.completion(model=_GO_MODEL, messages=_MESSAGES)
    assert len(seen) == 1
    request = seen[0]
    assert str(request.url) == _COMMANDCODE_BASE + "/chat/completions"
    assert request.headers["user-agent"] == _user_agent()
    assert request.headers["x-opencode-session"] == expected
    assert request.headers["commandcode-session-id"] == expected
    assert request.headers["authorization"] == f"Bearer {_GO_KEY}"
    assert json.loads(request.content)["thinking"] == {"type": "enabled"}


async def test_commandcode_async_header_reaches_the_real_litellm_request_path(
        monkeypatch, commandcode_settings):
    seen = []

    def responder(request):
        seen.append(request)
        return httpx.Response(200, request=request, json=_completion_body())

    install()
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(responder))
    try:
        monkeypatch.setattr(AsyncHTTPHandler, "create_client",
                            lambda _self, *a, **kw: async_client)
        async_handler = AsyncHTTPHandler()
        monkeypatch.setattr(llm_http, "get_async_httpx_client",
                            lambda *a, **kw: async_handler)
        with session_scope(pk="example-co#synthetic-cc-real-async",
                           role="critic"):
            expected = current_session_id()
            await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES)
    finally:
        await async_client.aclose()
    assert len(seen) == 1
    request = seen[0]
    assert str(request.url) == _COMMANDCODE_BASE + "/chat/completions"
    assert request.headers["user-agent"] == _user_agent()
    assert request.headers["x-opencode-session"] == expected
    assert request.headers["commandcode-session-id"] == expected
    assert request.headers["authorization"] == f"Bearer {_GO_KEY}"
    assert json.loads(request.content)["thinking"] == {"type": "enabled"}
