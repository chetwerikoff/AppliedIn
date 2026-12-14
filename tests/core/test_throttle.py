"""Offline production-adapter regression for quota exhaustion (#469).

The provider transport is synthetic; LiteLLM's real ChatGPT Responses adapter,
HTTP status translation, completion wrappers and retry machinery remain in the
path. The assertion includes a sanitized observation trace on failure, so the
first run can identify where the pinned library still carries reset evidence.
"""

from __future__ import annotations

import traceback
from types import SimpleNamespace

import httpx
import litellm
import pytest
import tenacity
from litellm.integrations.custom_logger import CustomLogger
from litellm.llms.chatgpt.authenticator import Authenticator
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler

from core import throttle
from core.chatgpt_stream import install

_KIND = "usage_limit_reached"
_RESET_SECONDS = 7200
_SENTINEL = "synthetic-provider-private-message"
_MESSAGES = [{"role": "user", "content": "Synthetic request"}]
_KWARGS = {
    "model": "chatgpt/gpt-6-luna",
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
    for name in ("_resume_at", "_cooldown", "_last_limit"):
        monkeypatch.setattr(throttle, name, 0.0)
    sync_retry_init = tenacity.Retrying.__init__
    async_retry_init = tenacity.AsyncRetrying.__init__

    def retry_init(self, *args, **kwargs):
        kwargs["sleep"] = sleep
        sync_retry_init(self, *args, **kwargs)

    def async_retry(self, *args, **kwargs):
        kwargs["sleep"] = async_sleep
        async_retry_init(self, *args, **kwargs)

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
        assert request.url.host == "example.invalid"
        assert request.url.path.endswith("/responses")
        dispatches.append(len(dispatches) + 1)
        trace.append(("provider dispatch", dispatches[-1]))
        return httpx.Response(
            429, request=request, headers={"Retry-After": str(_RESET_SECONDS)},
            json={"error": {"type": _KIND, "message": _SENTINEL,
                            "resets_in": _RESET_SECONDS}},
        )

    def send(self, request, **kwargs):
        return response(request)

    async def asend(self, request, **kwargs):
        return response(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr(httpx.AsyncClient, "send", asend)

    def verify(exc):
        observe("outer completion", exc)
        safe = _SENTINEL not in "".join(traceback.format_exception(exc))
        assert (
            len(dispatches) == 1
            and all(wait < _RESET_SECONDS for wait in waits)
            and safe
            and _KIND in str(exc)
        ), (f"dispatches={len(dispatches)} waits={waits} sanitized={safe} "
            f"trace={trace}")

    return verify


def test_sync_quota_error_does_not_dispatch_again(quota_adapter):
    with pytest.raises(Exception) as caught:
        litellm.completion(**_KWARGS)
    quota_adapter(caught.value)


async def test_async_quota_error_does_not_dispatch_again(quota_adapter):
    with pytest.raises(Exception) as caught:
        await litellm.acompletion(**_KWARGS)
    quota_adapter(caught.value)
