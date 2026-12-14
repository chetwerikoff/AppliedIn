"""Make ``chatgpt/`` models usable from non-streaming LiteLLM calls.

The ChatGPT subscription backend only puts the completion on the stream.
LiteLLM 1.92's non-streaming path raises ``APIConnectionError``
(``ChatgptException - Unknown items in responses API response: []``) inside
``transform_response``. The same call with ``stream=True`` returns the text,
including when ``response_format`` is ``json_object``. Relevance, the crawler,
field mapping, the writer, and ADK's ``LiteLlm`` all call without ``stream=True``,
so those calls are streamed here and handed back as a normal ``ModelResponse``.
"""

from __future__ import annotations

import json
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from . import throttle

_MARKER = "_appliedin_chatgpt_stream"
_ORIGINAL = "_appliedin_original"

# ADK does not look up litellm.acompletion on each call. _ensure_litellm_imported
# copies these two names into google.adk.models.lite_llm once, and LiteLLMClient
# awaits that copy. Importing LiteLlm does not do the copy; the first generate
# does. Replacing the litellm attribute is enough when install() runs first.
_ADK_MODULE = "google.adk.models.lite_llm"
_ADK_NAMES = ("completion", "acompletion")


def install() -> None:
    """Wrap ``litellm.completion`` and ``litellm.acompletion``. Idempotent.

    Safe to call again: a function that already carries the marker is left in
    place, so a second call does not nest another collector. If ADK already
    copied the unwrapped functions into its module globals, those names are
    pointed at the wrappers too.
    """
    import litellm
    import litellm.main as main

    _install_binding(litellm, main, "completion", _wrap_completion)
    _install_binding(litellm, main, "acompletion", _wrap_acompletion)
    _guard_authenticator()
    _rebind_adk(litellm)


# A device code belongs on the owner's terminal, never in a worker log. The
# provider authenticator otherwise falls through to _login_device_code() when
# a cached token is absent or refresh fails (including in a main-thread call).
_INTERACTIVE_LOGIN = ContextVar("appliedin_chatgpt_interactive_login", default=False)
_AUTH_GUARD_MARKER = "_appliedin_noninteractive_auth"
_LOGIN_PROBLEM = "ChatGPT authentication required. Run ./appliedin login-chatgpt."


@contextmanager
def interactive_login():
    """Permit device-code login only for the explicit CLI command."""
    context = _INTERACTIVE_LOGIN.set(True)
    try:
        yield
    finally:
        _INTERACTIVE_LOGIN.reset(context)


def _report_login_required() -> None:
    # This is the existing dashboard's top-level LLM-error banner. It is safe
    # even if Redis is unavailable, and contains no exception or credential data.
    try:
        from core import flags

        flags.note_llm_error("ChatGPT authentication", _LOGIN_PROBLEM)
    except Exception:
        pass


def _noninteractive_access(auth: Any) -> str:
    from litellm.llms.chatgpt.common_utils import GetAccessTokenError

    # The upstream _read_auth_file may log a validation error containing the
    # supplied JSON. A corrupt credential must never appear in daemon logs.
    try:
        record = json.loads(Path(auth.auth_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = {}
    if not isinstance(record, dict):
        record = {}
    token = record.get("access_token")
    if isinstance(token, str) and token and not auth._is_token_expired(record, token):
        return token
    refresh = record.get("refresh_token")
    if isinstance(refresh, str) and refresh:
        # Refresh is noninteractive. A failed refresh must NOT fall through to
        # LiteLLM's human device-code procedure or its cooldown/wait loop.
        try:
            fresh = auth._refresh_tokens(refresh).get("access_token")
            if isinstance(fresh, str) and fresh:
                return fresh
        except Exception:
            pass
    _report_login_required()
    raise GetAccessTokenError(message=_LOGIN_PROBLEM, status_code=401)


def _guard_authenticator() -> None:
    from litellm.llms.chatgpt.authenticator import Authenticator

    original = Authenticator.get_access_token
    if getattr(original, _AUTH_GUARD_MARKER, False):
        return

    def get_access_token(self):
        if _INTERACTIVE_LOGIN.get():
            return original(self)
        return _noninteractive_access(self)

    setattr(get_access_token, _AUTH_GUARD_MARKER, True)
    Authenticator.get_access_token = get_access_token


def _chatgpt_model(args: tuple, kwargs: dict) -> str | None:
    model = kwargs["model"] if "model" in kwargs else (args[0] if args else None)
    return model if isinstance(model, str) and model.startswith("chatgpt/") else None


def _sanitize_auth_failure(exc: Exception, args: tuple, kwargs: dict) -> None:
    model = _chatgpt_model(args, kwargs)
    if model is None:
        return
    status = getattr(exc, "status_code", None)
    # A revoked server token may surface as a 401 or as token_expired wrapped
    # by LiteLLM. Do not carry the original response/body into any diagnostics.
    if status != 401 and "token_expired" not in str(exc).lower():
        return
    from litellm import AuthenticationError

    _report_login_required()
    raise AuthenticationError(
        message=_LOGIN_PROBLEM, llm_provider="chatgpt", model=model,
    ) from None


def _install_binding(public: Any, main: Any, name: str, factory: Any) -> None:
    current = getattr(public, name)
    if getattr(current, _MARKER, False):
        wrapped = current
    else:
        wrapped = factory(current)
        setattr(wrapped, _MARKER, True)
        setattr(wrapped, _ORIGINAL, current)
        setattr(public, name, wrapped)
    # litellm.acompletion calls the completion global inside litellm.main, not
    # the package attribute. Keep that binding on the same wrapper when it is
    # still the function we just wrapped. A monkeypatch of litellm.completion
    # alone must not overwrite the real main.completion.
    if getattr(main, name) is getattr(wrapped, _ORIGINAL, None):
        setattr(main, name, wrapped)


def _rebind_adk(litellm_module: Any) -> None:
    adk = sys.modules.get(_ADK_MODULE)
    if adk is None:
        return
    for name in _ADK_NAMES:
        wrapped = getattr(litellm_module, name)
        original = getattr(wrapped, _ORIGINAL, None)
        if original is not None and getattr(adk, name, None) is original:
            setattr(adk, name, wrapped)


def _chatgpt_nonstream(args: tuple, kwargs: dict) -> bool:
    # Explicit streaming already works; the authenticator guard still applies.
    return _chatgpt_model(args, kwargs) is not None and kwargs.get("stream") is not True


def _messages(args: tuple, kwargs: dict) -> Any:
    if "messages" in kwargs:
        return kwargs["messages"]
    if len(args) > 1:
        return args[1]
    return None


def _assemble(chunks: list, messages: Any) -> Any:
    import litellm

    return litellm.stream_chunk_builder(chunks, messages=messages)


# LiteLLM 1.92's Responses adapter maps HTTP 429 into RateLimitError and
# retries inside its completion decorators. Its failure callbacks have already
# lost the structured reset. HTTPX's supported request/response event hooks
# run on the actual cached adapter client, before status mapping and retry.
# A private unwind signal crosses those Exception-catching decorators without
# being mapped or retried; it becomes a normal local error at our outer wrapper.
# Never install a replacement handler or modify LiteLLM's retry configuration.
_IN_COMPLETION = ContextVar("appliedin_completion_boundary", default=False)
_HOOK_LOCK = threading.Lock()


class _QuotaStop(BaseException):
    def __init__(self, outcome: throttle.QuotaUnavailable | throttle.CooldownUnavailable):
        self.outcome = outcome
        super().__init__(str(outcome))


def _request_gate(request):
    if _IN_COMPLETION.get():
        try:
            if throttle.fail_fast():
                throttle.admit_now()
            else:
                throttle.wait()
        except (throttle.QuotaUnavailable, throttle.CooldownUnavailable) as exc:
            raise _QuotaStop(exc) from None


async def _async_request_gate(request):
    if _IN_COMPLETION.get():
        try:
            if throttle.fail_fast():
                throttle.admit_now()
            else:
                await throttle.wait_async()
        except (throttle.QuotaUnavailable, throttle.CooldownUnavailable) as exc:
            raise _QuotaStop(exc) from None


_RESPONSE_QUOTA = "appliedin.quota_outcome"


def _observe_response_quota(response, payload):
    # One response is one failure identity. A duplicate hook delivery cannot
    # convert its relative reset again, even after the original episode expired.
    with _HOOK_LOCK:
        previous = response.extensions.get(_RESPONSE_QUOTA)
        if previous is not None:
            return throttle.quota_error() or previous
        outcome = throttle.note_quota(payload)
        if outcome is not None:
            response.extensions[_RESPONSE_QUOTA] = outcome
        return outcome


def _observe_sse_frame(response, decoder, frame):
    # Observe the same complete decoded SSE events the pinned Responses
    # iterator would consume, before it transforms/logs response.failed/error.
    for event in decoder.iter_bytes(iter((frame,))):
        try:
            data = json.loads(event.data)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        kind = data.get("type")
        if kind == "response.failed":
            data = data.get("response")
        elif kind != "error":
            continue
        outcome = _observe_response_quota(response, data)
        if outcome is not None:
            return outcome
    return None


def _observe_stream(response, *, asynchronous):
    # HTTPX response hooks can modify each response. Wrap only this response's
    # decoded byte iterator, not any third-party class/module or global retry
    # policy. LiteLLM 1.92's Responses iterator uses OpenAI's SSEDecoder on
    # iter_bytes()/aiter_bytes(); use the same pinned framing/decoder to keep
    # compression, event boundaries and non-quota payloads unchanged.
    from openai._streaming import SSEDecoder

    if asynchronous:
        original = response.aiter_bytes

        async def aiter_bytes(*args, **kwargs):
            decoder = SSEDecoder()
            async for frame in decoder._aiter_chunks(original(*args, **kwargs)):
                outcome = _observe_sse_frame(response, decoder, frame)
                if outcome is not None:
                    await response.aclose()
                    raise _QuotaStop(outcome) from None
                yield frame

        response.aiter_bytes = aiter_bytes
    else:
        original = response.iter_bytes

        def iter_bytes(*args, **kwargs):
            decoder = SSEDecoder()
            for frame in decoder._iter_chunks(original(*args, **kwargs)):
                outcome = _observe_sse_frame(response, decoder, frame)
                if outcome is not None:
                    response.close()
                    raise _QuotaStop(outcome) from None
                yield frame

        response.iter_bytes = iter_bytes


class _QuotaStream:
    """Leave explicit streams lazy; translate the private unwind at iteration."""

    def __init__(self, stream):
        self._stream = stream

    def __getattr__(self, name):
        return getattr(self._stream, name)

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self._stream)
        except _QuotaStop as exc:
            raise exc.outcome from None

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self._stream.__anext__()
        except _QuotaStop as exc:
            raise exc.outcome from None


def _explicit_stream(result, args, kwargs, nested):
    if (not nested and _chatgpt_model(args, kwargs) is not None
            and kwargs.get("stream") is True
            and (hasattr(result, "__next__") or hasattr(result, "__anext__"))):
        return _QuotaStream(result)
    return result


def _response_quota(response):
    if not _IN_COMPLETION.get():
        return
    if response.is_success and "text/event-stream" in response.headers.get("content-type", ""):
        _observe_stream(response, asynchronous=False)
        return
    if response.status_code != 429:
        return
    try:
        response.read()
        outcome = _observe_response_quota(response, response.json())
    except (ValueError, RuntimeError):
        outcome = None
    if outcome is None and throttle.fail_fast():
        # Mail can retry on a later poll. Publish the ordinary shared hold
        # but unwind before the adapter's Retry-After sleep or SDK retry.
        throttle.note_rate_limit()
        outcome = throttle.CooldownUnavailable()
    if outcome is not None:
        response.close()
        raise _QuotaStop(outcome)


async def _async_response_quota(response):
    if not _IN_COMPLETION.get():
        return
    if response.is_success and "text/event-stream" in response.headers.get("content-type", ""):
        _observe_stream(response, asynchronous=True)
        return
    if response.status_code != 429:
        return
    try:
        await response.aread()
        outcome = _observe_response_quota(response, response.json())
    except (ValueError, RuntimeError):
        outcome = None
    if outcome is None and throttle.fail_fast():
        # Mail can retry on a later poll. Publish the ordinary shared hold
        # but unwind before the adapter's Retry-After sleep or SDK retry.
        throttle.note_rate_limit()
        outcome = throttle.CooldownUnavailable()
    if outcome is not None:
        await response.aclose()
        raise _QuotaStop(outcome)


def _register_hooks(handler, *, asynchronous):
    request_hook, response_hook = (
        (_async_request_gate, _async_response_quota) if asynchronous
        else (_request_gate, _response_quota)
    )
    with _HOOK_LOCK:
        hooks = handler.client.event_hooks
        for name, hook in (("request", request_hook), ("response", response_hook)):
            if hook not in hooks[name]:
                hooks[name].append(hook)
        if asynchronous:
            # The adapter's connection-error retry creates a fresh client
            # from this mapping. It must inherit the same dispatch gate.
            handler.event_hooks = hooks


def _prepare_attempt_hooks(args, kwargs, *, asynchronous):
    if _chatgpt_model(args, kwargs) is None:
        return
    from litellm import LlmProviders
    from litellm.llms.custom_httpx import llm_http_handler as adapter
    from litellm.llms.custom_httpx.http_handler import HTTPHandler

    params = {"ssl_verify": kwargs.get("ssl_verify")}
    if asynchronous:
        # The pinned async completion-to-Responses bridge does not forward
        # its explicit client parameter; the adapter selects this cache key.
        handler = adapter.get_async_httpx_client(
            llm_provider=LlmProviders("chatgpt"), params=params,
            shared_session=kwargs.get("shared_session"),
        )
    else:
        handler = kwargs.get("client")
        if not isinstance(handler, HTTPHandler):
            handler = adapter._get_httpx_client(params=params)
    _register_hooks(handler, asynchronous=asynchronous)


def _wrap_completion(original: Any) -> Any:
    def completion(*args: Any, **kwargs: Any) -> Any:
        with throttle.nonwaiting(throttle.fail_fast()):
            nested = _IN_COMPLETION.get()
            token = _IN_COMPLETION.set(True)
            try:
                if not nested:
                    if throttle.fail_fast():
                        throttle.admit_now()
                        # Only mail defers to a later poll instead of an SDK retry.
                        kwargs = {**kwargs, "num_retries": 0, "max_retries": 0}
                    else:
                        throttle.wait()
                    _prepare_attempt_hooks(args, kwargs, asynchronous=False)
                    if throttle.fail_fast():
                        throttle.admit_now()
                if not _chatgpt_nonstream(args, kwargs):
                    return _explicit_stream(original(*args, **kwargs), args, kwargs, nested)
                forwarded = dict(kwargs)
                forwarded["stream"] = True
                stream = original(*args, **forwarded)
                return _assemble(_collect_sync(stream), _messages(args, kwargs))
            except _QuotaStop as exc:
                if nested:
                    raise
                raise exc.outcome from None
            except Exception as exc:
                _sanitize_auth_failure(exc, args, kwargs)
                raise
            finally:
                _IN_COMPLETION.reset(token)

    completion.__name__ = "completion"
    completion.__doc__ = original.__doc__
    return completion


def _wrap_acompletion(original: Any) -> Any:
    async def acompletion(*args: Any, **kwargs: Any) -> Any:
        with throttle.nonwaiting(throttle.fail_fast()):
            nested = _IN_COMPLETION.get()
            token = _IN_COMPLETION.set(True)
            try:
                if not nested:
                    if throttle.fail_fast():
                        throttle.admit_now()
                        # Only mail defers to a later poll instead of an SDK retry.
                        kwargs = {**kwargs, "num_retries": 0, "max_retries": 0}
                    else:
                        await throttle.wait_async()
                    _prepare_attempt_hooks(args, kwargs, asynchronous=True)
                    if throttle.fail_fast():
                        throttle.admit_now()
                if not _chatgpt_nonstream(args, kwargs):
                    return _explicit_stream(await original(*args, **kwargs), args, kwargs, nested)
                forwarded = dict(kwargs)
                forwarded["stream"] = True
                stream = await original(*args, **forwarded)
                return _assemble(await _collect_async(stream), _messages(args, kwargs))
            except _QuotaStop as exc:
                if nested:
                    raise
                raise exc.outcome from None
            except Exception as exc:
                _sanitize_auth_failure(exc, args, kwargs)
                raise
            finally:
                _IN_COMPLETION.reset(token)

    acompletion.__name__ = "acompletion"
    acompletion.__doc__ = original.__doc__
    return acompletion


def _collect_sync(stream: Any) -> list:
    return list(stream)


async def _collect_async(stream: Any) -> list:
    # CustomStreamWrapper (what acompletion returns for stream=True) implements
    # both iterators. The async one is the path ADK already consumes.
    if hasattr(stream, "__anext__"):
        return [chunk async for chunk in stream]
    return list(stream)
