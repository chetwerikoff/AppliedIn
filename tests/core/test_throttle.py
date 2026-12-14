"""Offline production-adapter regression for quota exhaustion (#469).

The provider transport is synthetic; LiteLLM's real ChatGPT Responses adapter,
HTTP status translation, completion wrappers and retry machinery remain in the
path. The assertion includes a sanitized observation trace on failure, so the
first run can identify where the pinned library still carries reset evidence.
"""

from __future__ import annotations

import asyncio
import traceback
from types import SimpleNamespace

import httpx
import litellm
import pytest
import tenacity
from litellm.integrations.custom_logger import CustomLogger
from litellm.llms.chatgpt.authenticator import Authenticator
from litellm.llms.custom_httpx import llm_http_handler
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler

from core import throttle
from core.chatgpt_stream import install

_KIND = "usage_limit_reached"
_RESET_SECONDS = 7200
_SENTINEL = "synthetic-provider-private-message"
_MESSAGES = [{"role": "user", "content": "Synthetic request"}]
_KWARGS = {
    # The offline bundled LiteLLM 1.92.0 map registers this model in
    # Responses mode. An unregistered alias can select the chat adapter.
    "model": "chatgpt/gpt-5.4",
    "messages": _MESSAGES,
    "api_base": "https://example.invalid/backend-api/codex",
}


def _has_reset(value):
    if not isinstance(value, dict):
        return False
    error = value.get("error", value)
    return (
        isinstance(error, dict)
        and error.get("type") == _KIND
        and error.get("resets_in") == _RESET_SECONDS
    )


@pytest.fixture
def quota_adapter(monkeypatch, tmp_path):
    install()
    trace = []
    dispatches = []
    waits = []
    now = [100.0]

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    async def async_sleep(seconds):
        sleep(seconds)

    # Advance only the shared brake's clock and retry sleeps. The actual
    # retry predicates and dispatch code must execute, including retries
    # inside a single outer completion invocation.
    monkeypatch.setattr(
        throttle, "time",
        SimpleNamespace(monotonic=lambda: now[0],
                        time=lambda: 1_800_000_000 + now[0] - 100, sleep=sleep),
    )
    for name in ("_resume_at", "_cooldown", "_last_limit", "_quota_until"):
        monkeypatch.setattr(throttle, name, 0.0)
    sync_retry_init = tenacity.Retrying.__init__
    async_retry_init = tenacity.AsyncRetrying.__init__

    def retry_init(self, *args, **kwargs):
        kwargs["sleep"] = sleep
        sync_retry_init(self, *args, **kwargs)

    def async_retry(self, *args, **kwargs):
        kwargs["sleep"] = async_sleep
        async_retry_init(self, *args, **kwargs)

    # The async shared brake also uses the synthetic clock.
    monkeypatch.setattr(throttle.asyncio, "sleep", async_sleep)
    monkeypatch.setattr(tenacity.Retrying, "__init__", retry_init)
    monkeypatch.setattr(tenacity.AsyncRetrying, "__init__", async_retry)
    monkeypatch.setattr(litellm, "num_retries", 4)
    monkeypatch.setattr(litellm, "callbacks", [])
    throttle.install()

    # Never read or refresh a real account. This stubs authentication, not
    # provider error translation or the provider's retry path.
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    monkeypatch.setattr(Authenticator, "get_access_token", lambda self: "synthetic-token")
    monkeypatch.setattr(Authenticator, "get_account_id", lambda self: "synthetic-account")
    monkeypatch.setattr(Authenticator, "get_api_base", lambda self: _KWARGS["api_base"])

    def observe(surface, exc):
        response = getattr(exc, "response", None)
        try:
            response_body = response.json() if response is not None else None
        except (ValueError, RuntimeError):
            response_body = None
        # Keep the trace structural. No provider body, request, headers,
        # credentials, prompt or exception text belongs in diagnostics.
        trace.append((
            surface, type(exc).__name__,
            _has_reset(response_body),
            _has_reset(getattr(exc, "body", None)),
            _KIND in str(exc) and str(_RESET_SECONDS) in str(exc),
        ))

    observe_quota = throttle.note_quota

    def probe_quota(payload):
        trace.append(("HTTP response hook", _has_reset(payload)))
        return observe_quota(payload)

    monkeypatch.setattr(throttle, "note_quota", probe_quota)

    class Probe(CustomLogger):
        def log_failure_event(self, kwargs, response_obj, start_time, end_time):
            observe("sync callback", kwargs.get("exception"))

        async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
            observe("async callback", kwargs.get("exception"))

    litellm.callbacks = [*litellm.callbacks, Probe()]

    sync_post = HTTPHandler.post
    async_post = AsyncHTTPHandler.post

    def observe_sync_post(self, *args, **kwargs):
        try:
            return sync_post(self, *args, **kwargs)
        except Exception as exc:
            observe("sync HTTP handler", exc)
            raise

    async def observe_async_post(self, *args, **kwargs):
        try:
            return await async_post(self, *args, **kwargs)
        except Exception as exc:
            observe("async HTTP handler", exc)
            raise

    monkeypatch.setattr(HTTPHandler, "post", observe_sync_post)
    monkeypatch.setattr(AsyncHTTPHandler, "post", observe_async_post)

    def response(request):
        dispatches.append(len(dispatches) + 1)
        expected_endpoint = (
            request.url.host == "example.invalid"
            and request.url.path == "/backend-api/codex/responses"
        )
        trace.append(("provider dispatch", dispatches[-1], expected_endpoint))
        assert expected_endpoint
        return httpx.Response(
            429, request=request, headers={"Retry-After": str(_RESET_SECONDS)},
            json={"error": {"type": _KIND, "message": _SENTINEL,
                            "resets_in": _RESET_SECONDS}},
        )

    # Inject the transport via the actual Responses handler's client
    # factories, bypassing only connection creation and cached real clients.
    # HTTPHandler.post, AsyncHTTPHandler.post, status translation and all
    # library retry decisions still execute.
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

    def verify(exc):
        observe("outer completion", exc)
        safe = _SENTINEL not in "".join(traceback.format_exception(exc))
        assert (
            len(dispatches) == 1
            and ("provider dispatch", 1, True) in trace
            and ("HTTP response hook", True) in trace
            and all(wait < _RESET_SECONDS for wait in waits)
            and safe
            and isinstance(exc, throttle.QuotaUnavailable)
            and exc.kind == _KIND
            and exc.deadline.timestamp() == 1_800_000_000 + _RESET_SECONDS
            and throttle.state()["limited_until"] == exc.limited_until
        ), (f"dispatches={len(dispatches)} waits={waits} sanitized={safe} "
            f"trace={trace}")

    try:
        yield verify
    finally:
        sync_client.close()
        asyncio.run(async_client.aclose())


def test_sync_quota_error_does_not_dispatch_again(quota_adapter):
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        litellm.completion(**_KWARGS)
    quota_adapter(caught.value)


async def test_async_quota_error_does_not_dispatch_again(quota_adapter):
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        await litellm.acompletion(**_KWARGS)
    quota_adapter(caught.value)


def test_quota_episode_extension_and_short_cooldown(monkeypatch, caplog):
    clock = [100.0, 1_800_000_000.0]
    monkeypatch.setattr(throttle, "time", SimpleNamespace(
        monotonic=lambda: clock[0], time=lambda: clock[1]))
    for name in ("_quota_until", "_resume_at", "_cooldown", "_last_limit"):
        monkeypatch.setattr(throttle, name, 0.0)
    assert throttle.note_rate_limit() == 4
    assert throttle.note_rate_limit() == 8
    for _ in range(5):
        throttle.note_rate_limit()
    assert throttle.state()["current_penalty"] == 60
    payload = {"error": {"type": _KIND, "resets_in": 7200, "message": _SENTINEL}}
    first = throttle.note_quota(payload)
    clock[1] += 10
    assert throttle.note_quota({"error": {"type": _KIND,
        "resets_at": first.deadline.timestamp()}}).deadline == first.deadline
    throttle.note_rate_limit()
    assert throttle.quota_error().deadline == first.deadline
    later = throttle.note_quota({"error": {"type": _KIND,
        "resets_at": first.deadline.timestamp() + 60}})
    assert later.deadline > first.deadline
    assert sum("model quota exhausted:" in rec.message for rec in caplog.records) == 1
    assert _SENTINEL not in caplog.text
    clock[0] += 7260
    clock[1] = later.deadline.timestamp()
    assert throttle.state()["kind"] is None
    assert throttle.note_rate_limit() == 4
    throttle.note_quota(payload)
    assert sum("model quota exhausted:" in rec.message for rec in caplog.records) == 2


@pytest.mark.parametrize("reset", [None, True, -1, 0, float("inf"), float("nan"), "7200"])
def test_invalid_relative_reset_never_creates_long_quota(monkeypatch, reset):
    monkeypatch.setattr(throttle, "_quota_until", 0.0)
    assert throttle.note_quota({"error": {"type": _KIND, "resets_in": reset}}) is None
    assert throttle.quota_error() is None
