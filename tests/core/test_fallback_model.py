"""APPLIEDIN_FALLBACK_MODEL at the shared LiteLLM boundary (offline, synthetic).

Every request stops at a fake HTTP transport. Holds come from provider quota
responses read by the real adapters unless a test is about selection alone.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import litellm
import pytest
from litellm.llms.chatgpt.authenticator import Authenticator
from litellm.llms.custom_httpx import llm_http_handler as llm_http
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler

from core import config, llm_access, reply_classifier, throttle
from core.chatgpt_stream import install

_GO_MODEL = "deepseek/deepseek-v4.1-flash"
_GO_BASE = "https://opencode.example.invalid/inference/go/openai/v1"
_CC_BASE = "https://api.commandcode.ai/provider/v1"
_CHATGPT_BASE = "https://chatgpt.example.invalid/backend-api/codex"
_OTHER = "openai/gpt-5-mini"
_GO_KEY = "synthetic-go-key-not-a-real-credential"
_OTHER_KEY = "synthetic-other-key-not-a-real-credential"
_MESSAGES = [{"role": "user", "content": "Synthetic Test User request"}]
_NOW = datetime(2027, 1, 1, tzinfo=UTC).timestamp()
_RESET = _NOW + 7200
_GO_HEADERS = ("x-opencode-session", "commandcode-session-id")


@pytest.fixture(autouse=True)
def clock(monkeypatch, tmp_path):
    clock = SimpleNamespace(now=_NOW)
    monkeypatch.setattr(throttle, "time", SimpleNamespace(
        time=lambda: clock.now, monotonic=lambda: 100.0 + clock.now - _NOW,
        sleep=lambda _s: pytest.fail("unexpected throttle sleep")))
    for name in ("_quota_until", "_resume_at", "_cooldown", "_last_limits",
                 "_switched"):
        monkeypatch.setattr(throttle, name, {})
    monkeypatch.setattr(throttle, "_same_provider_reported", set())
    monkeypatch.setattr(throttle, "_last_limit", 0.0)
    monkeypatch.setenv("OPENCODE_API_KEY", _GO_KEY)
    monkeypatch.setenv("OPENAI_API_KEY", _OTHER_KEY)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_MODEL", _GO_MODEL)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_API_BASE", _GO_BASE)
    monkeypatch.setenv("APPLIEDIN_OPENCODE_GO_REASONING_EFFORT", "high")
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    (tmp_path / "auth.json").write_text("{}")
    install()
    monkeypatch.setattr(Authenticator, "get_access_token", lambda _s: "synthetic-token")
    monkeypatch.setattr(Authenticator, "get_account_id", lambda _s: "synthetic-account")
    monkeypatch.setattr(Authenticator, "get_api_base", lambda _s: _CHATGPT_BASE)
    monkeypatch.setattr(litellm, "callbacks", [])
    monkeypatch.setattr(litellm, "num_retries", 0)
    throttle.install()
    config.get_settings.cache_clear()
    yield clock
    config.get_settings.cache_clear()


@pytest.fixture
def lines(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(throttle.log, "warning",
                        lambda message, *args: seen.append(message % args))
    return seen


def _set(monkeypatch, **values):
    for name, value in values.items():
        monkeypatch.setenv("APPLIEDIN_" + name.upper(), value)
    config.get_settings.cache_clear()


def _ok(request):
    if request.url.path.endswith("/responses"):
        item = {"id": "msg_1", "type": "message", "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "other", "annotations": []}]}
        done = {"id": "resp_1", "object": "response", "model": "gpt-5.4",
                "created_at": int(_NOW), "status": "completed", "output": [item],
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
        events = [{"type": "response.output_text.delta", "item_id": "msg_1",
                   "output_index": 0, "content_index": 0, "delta": "other"},
                  {"type": "response.completed", "response": done}]
        data = "".join(f"data: {json.dumps(event)}\r\n\r\n" for event in events)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              content=data.encode())
    return httpx.Response(200, json={
        "id": "c_1", "object": "chat.completion", "created": int(_NOW), "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": "other"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


@pytest.fixture
def wire(monkeypatch):
    """One fake transport under every adapter; ``answers`` override success by host."""
    state = SimpleNamespace(requests=[], answers={})

    def respond(request):
        state.requests.append(request)
        answer = state.answers.get(request.url.host)
        return answer() if answer else _ok(request)

    client = httpx.Client(transport=httpx.MockTransport(respond))
    handler = HTTPHandler(client=client)
    monkeypatch.setattr(llm_http, "_get_httpx_client", lambda *a, **kw: handler)
    monkeypatch.setattr(litellm, "client_session", client)
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(AsyncHTTPHandler, "create_client",
                        lambda _self, *a, **kw: async_client)
    async_handler = AsyncHTTPHandler()
    monkeypatch.setattr(llm_http, "get_async_httpx_client",
                        lambda *a, **kw: async_handler)
    monkeypatch.setattr(litellm, "aclient_session", async_client)
    litellm.in_memory_llm_clients_cache.flush_cache()
    yield state
    litellm.in_memory_llm_clients_cache.flush_cache()
    client.close()


def _go_limit():
    return httpx.Response(429, headers={"Retry-After": "7200"}, json={
        "type": "error", "error": {"type": "GoUsageLimitError", "message": "limit"}})


def _chatgpt_limit():
    return httpx.Response(429, json={"error": {
        "type": "usage_limit_reached", "resets_at": _RESET}})


def _cc_limit(status, message=None):
    stamp = datetime.fromtimestamp(_RESET, UTC).strftime("%Y-%m-%dT%H:%M:%S.974Z")
    message = message or (
        "You've reached your weekly usage limit for your plan. Your limit resets "
        f"at {stamp}. Please wait for the window to reset or upgrade your plan to "
        "continue.")
    return lambda: httpx.Response(status, json={"error": {
        "type": "rate_limit_error", "code": "RATE_LIMITED", "message": message}})


def _call(model):
    return litellm.completion(model=model, messages=_MESSAGES)


def _assert_go(request, base):
    assert str(request.url) == base + "/chat/completions"
    assert request.headers["authorization"] == f"Bearer {_GO_KEY}"
    assert request.headers["x-opencode-session"]
    assert json.loads(request.content)["thinking"] == {"type": "enabled"}


def _assert_not_go(request, key):
    assert request.headers["authorization"] == f"Bearer {key}"
    assert not any(name in request.headers for name in _GO_HEADERS)
    assert _GO_KEY not in str(request.headers)
    body = json.loads(request.content)
    assert "thinking" not in body and "reasoning_effort" not in body


def test_fallback_from_go_to_another_provider_and_back(monkeypatch, wire, clock, lines):
    _set(monkeypatch, fallback_model=_OTHER)
    wire.answers["opencode.example.invalid"] = _go_limit
    with pytest.raises(throttle.QuotaUnavailable):
        _call(_GO_MODEL)
    assert len(wire.requests) == 1  # the discovering call is not replayed
    _assert_go(wire.requests[0], _GO_BASE)

    _call(_GO_MODEL)
    _call(_GO_MODEL)
    assert [r.url.host for r in wire.requests[1:]] == ["api.openai.com"] * 2
    _assert_not_go(wire.requests[1], _OTHER_KEY)

    wire.answers.clear()
    clock.now = _RESET + 1
    _call(_GO_MODEL)
    _call(_GO_MODEL)
    _assert_go(wire.requests[-1], _GO_BASE)
    switches = [line for line in lines if _GO_MODEL in line and _OTHER in line]
    assert len(switches) == 2 and "switching" in switches[0]
    assert "returning" in switches[1]


def test_fallback_to_go_carries_only_go_settings(monkeypatch, wire):
    main = "chatgpt/gpt-5.4"
    _set(monkeypatch, fallback_model=_GO_MODEL)
    wire.answers["chatgpt.example.invalid"] = _chatgpt_limit
    with pytest.raises(throttle.QuotaUnavailable):
        _call(main)
    litellm.completion(model=main, messages=_MESSAGES, api_key="main-key",
                       extra_headers={"X-Main": "main"}, reasoning_effort="low")
    request = wire.requests[-1]
    _assert_go(request, _GO_BASE)
    assert "x-main" not in request.headers
    assert "synthetic-token" not in str(request.headers)


@pytest.mark.parametrize("argument", ["headers", "client"])
def test_fallback_drops_caller_headers_and_clients(monkeypatch, wire, argument):
    from openai import OpenAI

    _set(monkeypatch, fallback_model=_OTHER)
    throttle.note_quota({"error": {"type": "usage_limit_reached", "resets_in": 60}},
                        provider=throttle.GO_PROVIDER)
    value = ({"x-opencode-session": "main-session"} if argument == "headers"
             else OpenAI(api_key=_GO_KEY, base_url=_GO_BASE,
                         http_client=litellm.client_session))
    litellm.completion(model=_GO_MODEL, messages=_MESSAGES, **{argument: value})
    assert [r.url.host for r in wire.requests] == ["api.openai.com"]
    assert wire.requests[0].headers["authorization"] == f"Bearer {_OTHER_KEY}"
    assert not any(name in wire.requests[0].headers for name in _GO_HEADERS)


@pytest.mark.parametrize("base,limit", [
    (_GO_BASE, _go_limit), (_CC_BASE, _cc_limit(402))])
def test_fallback_for_an_explicit_endpoint_with_an_unconfigured_model(
        monkeypatch, wire, base, limit):
    _set(monkeypatch, opencode_go_api_base=base, fallback_model=_OTHER)
    wire.answers[httpx.URL(base).host] = limit
    call = dict(model="openai/synthetic-other-alias", messages=_MESSAGES, api_base=base)
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        litellm.completion(**call)
    assert throttle.blocking_quota(
        caught.value.main_model, provider=caught.value.main_provider) is None

    litellm.completion(**call)
    assert wire.requests[-1].url.host == "api.openai.com"
    _assert_not_go(wire.requests[-1], _OTHER_KEY)


async def test_fallback_applies_to_async_calls(monkeypatch, wire):
    _set(monkeypatch, fallback_model=_OTHER)
    throttle.note_quota({"error": {"type": "usage_limit_reached", "resets_in": 60}},
                        provider=throttle.GO_PROVIDER)
    await litellm.acompletion(model=_GO_MODEL, messages=_MESSAGES)
    assert [r.url.host for r in wire.requests] == ["api.openai.com"]


@pytest.mark.parametrize("status", [429, 402])
def test_commandcode_quota_holds_only_commandcode_and_uses_fallback(
        monkeypatch, wire, status):
    _set(monkeypatch, opencode_go_api_base=_CC_BASE, fallback_model=_OTHER)
    wire.answers["api.commandcode.ai"] = _cc_limit(status)
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        _call(_GO_MODEL)
    assert caught.value.provider == throttle.COMMANDCODE_PROVIDER
    assert wire.requests[0].headers["commandcode-session-id"]
    hold = throttle.quota_error(throttle.COMMANDCODE_PROVIDER)
    assert hold.deadline.timestamp() == pytest.approx(_RESET + 0.974)
    assert throttle.quota_error(throttle.GO_PROVIDER) is None

    _call(_GO_MODEL)
    assert wire.requests[-1].url.host == "api.openai.com"
    _assert_not_go(wire.requests[-1], _OTHER_KEY)


@pytest.mark.parametrize("status", [429, 402])
@pytest.mark.parametrize("message", [
    "You've reached your weekly usage limit for your plan.",
    "Your usage limit resets at 2020-01-01T00:00:00Z.",
    "Too many requests, slow down.",
])
def test_commandcode_rate_limit_without_reset_creates_no_quota_hold(
        monkeypatch, wire, status, message):
    _set(monkeypatch, opencode_go_api_base=_CC_BASE, fallback_model=_OTHER)
    wire.answers["api.commandcode.ai"] = _cc_limit(status, message)
    with pytest.raises(Exception) as caught:
        _call(_GO_MODEL)
    assert not isinstance(caught.value, throttle.QuotaUnavailable)
    assert throttle.quota_error(throttle.COMMANDCODE_PROVIDER) is None
    assert throttle.holding(throttle.COMMANDCODE_PROVIDER)  # the short cooldown


def test_fallback_with_both_providers_held_reports_the_earlier_quota(monkeypatch, lines):
    _set(monkeypatch, fallback_model=_OTHER)
    for provider, seconds in ((throttle.GO_PROVIDER, 7200), ("openai", 3600)):
        throttle.note_quota(
            {"error": {"type": "usage_limit_reached", "resets_in": seconds}},
            provider=provider)
    assert throttle.fallback_for(_GO_MODEL) is None
    assert throttle.route_model(_GO_MODEL) == _GO_MODEL
    assert throttle.blocking_quota(_GO_MODEL).deadline.timestamp() == _NOW + 3600


def test_fallback_empty_on_same_provider_or_other_main(monkeypatch, lines):
    for provider in (throttle.GO_PROVIDER, "openai"):
        throttle.note_quota(
            {"error": {"type": "usage_limit_reached", "resets_in": 60}},
            provider=provider)
    assert throttle.route_model(_GO_MODEL) == _GO_MODEL  # setting empty
    _set(monkeypatch, fallback_model=_GO_MODEL)
    assert throttle.route_model(_OTHER) == _OTHER  # main creates no holds itself
    _set(monkeypatch, fallback_model="opencode-go/other")
    lines.clear()
    for _ in range(2):
        assert throttle.route_model(_GO_MODEL) == _GO_MODEL
        assert throttle.blocking_quota(_GO_MODEL) is not None
    assert len([line for line in lines if "same provider" in line]) == 1


def test_fallback_reply_classification(monkeypatch, wire):
    _set(monkeypatch, fallback_model=_OTHER)
    wire.answers["opencode.example.invalid"] = _go_limit
    assert reply_classifier.classify("Synthetic reply") == "unclassified"
    assert reply_classifier.classify("Synthetic reply") == "other"
    assert [r.url.host for r in wire.requests] == [
        "opencode.example.invalid", "api.openai.com"]


def test_fallback_model_is_in_the_credential_check(monkeypatch):
    _set(monkeypatch, fallback_model="chatgpt/gpt-5.4")
    assert "chatgpt/gpt-5.4" in llm_access.configured_models(config.get_settings())
