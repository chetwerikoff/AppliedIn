"""Offline production-adapter regression for quota exhaustion (#469).

The provider transport is synthetic; LiteLLM's real ChatGPT Responses adapter,
HTTP status translation, completion wrappers and retry machinery remain in the
path. The assertion includes a sanitized observation trace on failure, so the
first run can identify where the pinned library still carries reset evidence.
"""

from __future__ import annotations

import asyncio
import json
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
def quota_adapter(monkeypatch, tmp_path, request):
    mode = getattr(request, "param", "http")
    from core import config

    # The ChatGPT route is a configured stage here, so /stats top-level state
    # is expected to report its hold (unused providers are checked separately).
    monkeypatch.setenv("APPLIEDIN_ORCHESTRATOR_MODEL", _KWARGS["model"])
    config.get_settings.cache_clear()
    install()
    trace = []
    dispatches = []
    waits = []
    now = [100.0]
    observed_at = []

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

    def probe_quota(payload, headers=None, provider=None):
        observed_at.append(throttle.time.time())
        trace.append(("HTTP response hook", _has_reset(payload)))
        return observe_quota(payload, headers=headers, provider=provider)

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
        payload = {"error": {"type": _KIND, "message": _SENTINEL,
                             "resets_in": _RESET_SECONDS}}
        if mode == "short_then_quota" and len(dispatches) == 1:
            return httpx.Response(429, request=request, headers={"Retry-After": "1"},
                                  json={"error": {"type": "rate_limit_error",
                                                  "message": "rate limit"}})
        if mode in ("sse", "sse_failed"):
            event = ({"type": "error", **payload} if mode == "sse" else
                     {"type": "response.failed", "response": payload})
            data = ("data: " + json.dumps(event) + "\r\n\r\n").encode()
            return httpx.Response(200, request=request,
                                  headers={"Content-Type": "text/event-stream"},
                                  content=data)
        return httpx.Response(
            429, request=request, headers={"Retry-After": str(_RESET_SECONDS)},
            json=payload,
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
            len(dispatches) == (2 if mode == "short_then_quota" else 1)
            and ("provider dispatch", 1, True) in trace
            and ("HTTP response hook", True) in trace
            and all(wait < _RESET_SECONDS for wait in waits)
            and safe
            and isinstance(exc, throttle.QuotaUnavailable)
            and exc.kind == _KIND
            and exc.deadline.timestamp() == observed_at[-1] + _RESET_SECONDS
            and throttle.state()["limited_until"] == exc.limited_until
        ), (f"dispatches={len(dispatches)} waits={waits} sanitized={safe} "
            f"trace={trace}")

    try:
        yield verify
    finally:
        sync_client.close()
        asyncio.run(async_client.aclose())
        config.get_settings.cache_clear()


def test_sync_quota_error_does_not_dispatch_again(quota_adapter):
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        litellm.completion(**_KWARGS)
    quota_adapter(caught.value)


async def test_async_quota_error_does_not_dispatch_again(quota_adapter):
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        await litellm.acompletion(**_KWARGS)
    quota_adapter(caught.value)


def test_quota_episode_extension_and_short_cooldown(monkeypatch, caplog):
    # The project logger owns its handler. Capture here, without propagating
    # through pytest/ancestor handlers that can record the same event twice.
    monkeypatch.setattr(throttle.log, "handlers", [caplog.handler])
    monkeypatch.setattr(throttle.log, "propagate", False)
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


@pytest.mark.parametrize("quota_adapter", ["sse", "sse_failed"], indirect=True)
def test_sync_quota_from_stream_iteration_is_typed(quota_adapter):
    stream = litellm.completion(**_KWARGS, stream=True)
    assert throttle.quota_error() is None  # The external stream already exists.
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        list(stream)
    quota_adapter(caught.value)


@pytest.mark.parametrize("quota_adapter", ["sse", "sse_failed"], indirect=True)
async def test_async_quota_from_stream_iteration_is_typed(quota_adapter):
    stream = await litellm.acompletion(**_KWARGS, stream=True)
    assert throttle.quota_error() is None
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        async for _ in stream:
            pass
    quota_adapter(caught.value)


@pytest.mark.parametrize("quota_adapter", ["sse"], indirect=True)
def test_implicit_sync_collection_quota_is_typed(quota_adapter):
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        litellm.completion(**_KWARGS)
    quota_adapter(caught.value)


@pytest.mark.parametrize("quota_adapter", ["sse"], indirect=True)
async def test_implicit_async_collection_quota_is_typed(quota_adapter):
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        await litellm.acompletion(**_KWARGS)
    quota_adapter(caught.value)


@pytest.mark.parametrize("quota_adapter", ["short_then_quota"], indirect=True)
def test_actual_sync_short_429_can_retry(quota_adapter):
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        litellm.completion(**_KWARGS)
    quota_adapter(caught.value)


@pytest.mark.parametrize("quota_adapter", ["short_then_quota"], indirect=True)
async def test_actual_async_short_429_can_retry(quota_adapter):
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        await litellm.acompletion(**_KWARGS)
    quota_adapter(caught.value)


def test_duplicate_response_never_slides_relative_deadline(monkeypatch):
    from core.chatgpt_stream import _observe_response_quota

    now = [1_800_000_000.0]
    monkeypatch.setattr(throttle, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(throttle, "_quota_until", 0.0)
    response = httpx.Response(429)
    payload = {"error": {"type": _KIND, "resets_in": 7200}}
    first = _observe_response_quota(response, payload)
    now[0] += 100
    assert _observe_response_quota(response, payload).deadline == first.deadline
    now[0] += 7200
    assert _observe_response_quota(response, payload).deadline == first.deadline
    assert throttle.quota_error() is None


def test_short_waiter_stops_when_other_lane_observes_quota(monkeypatch):
    monotonic = [100.0]
    epoch = [1_800_000_000.0]
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        monotonic[0] += seconds
        epoch[0] += seconds
        throttle.note_quota({"error": {"type": _KIND, "resets_in": 7200}})

    monkeypatch.setattr(throttle, "time", SimpleNamespace(
        time=lambda: epoch[0], monotonic=lambda: monotonic[0], sleep=sleep))
    for name in ("_quota_until", "_resume_at", "_cooldown", "_last_limit"):
        monkeypatch.setattr(throttle, name, 0.0)
    throttle.note_rate_limit()
    with pytest.raises(throttle.QuotaUnavailable):
        throttle.wait()
    assert waits == [1.0]


def test_relevance_retains_deterministic_filter_and_safe_banner(quota_adapter, monkeypatch, caplog):
    from core import flags
    from core.models import JobRecord
    from discovery import relevance
    from discovery.watchlist import Preferences

    monkeypatch.setattr(relevance.log, "propagate", True)
    monkeypatch.setattr(relevance, "messages", lambda prompt: [
        {"role": "user", "content": prompt}])
    banner = []
    monkeypatch.setattr(flags, "note_llm_error", lambda *args: banner.append(args))
    jobs = [JobRecord(company="example-co", job_id=str(n), title=title,
                      jd_url="https://example.invalid/jobs/" + str(n), jd_text="Synthetic JD")
            for n, title in enumerate(("Platform Engineer", "Sales Representative"))]
    prefs = Preferences(titles=["Platform Engineer"])
    with pytest.raises(throttle.QuotaUnavailable) as caught:
        litellm.completion(**_KWARGS)
    assert relevance.relevant(jobs, prefs, model=_KWARGS["model"]) == jobs[:1]
    assert banner and banner[0][0] == "relevance screen"
    assert _KIND in banner[0][1] and _SENTINEL not in repr(banner)
    assert _SENTINEL not in caplog.text
    quota_adapter(caught.value)


def test_concurrent_quota_observations_warn_once_and_keep_later_deadline(monkeypatch, caplog):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from core.chatgpt_stream import _observe_response_quota

    now = 1_800_000_000.0
    monkeypatch.setattr(throttle, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(throttle, "_quota_until", 0.0)
    monkeypatch.setattr(throttle.log, "handlers", [caplog.handler])
    monkeypatch.setattr(throttle.log, "propagate", False)
    response = httpx.Response(429)
    later_response = httpx.Response(429)
    first = {"error": {"type": _KIND, "resets_in": 7200, "message": _SENTINEL}}
    later = {"error": {"type": _KIND, "resets_in": 7260, "message": _SENTINEL}}
    barrier = Barrier(3)

    def observe(response, payload):
        barrier.wait(timeout=5)
        return _observe_response_quota(response, payload)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(observe, response, first),
                   pool.submit(observe, response, first),
                   pool.submit(observe, later_response, later)]
        outcomes = [future.result(timeout=5) for future in futures]
    assert all(outcome.deadline.timestamp() in (now + 7200, now + 7260)
               for outcome in outcomes)
    assert throttle.quota_error().deadline.timestamp() == now + 7260
    assert sum("model quota exhausted:" in rec.getMessage() for rec in caplog.records) == 1
    assert _SENTINEL not in caplog.text
