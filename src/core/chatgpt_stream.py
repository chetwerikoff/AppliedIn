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

import hashlib
import json
import sys
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from . import throttle

_MARKER = "_appliedin_chatgpt_stream"
_ORIGINAL = "_appliedin_original"


def _package_version() -> str:
    try:
        return version("appliedin")
    except PackageNotFoundError:
        from . import __version__

        return __version__


# One stable session id per work unit, never a raw pk or other owner value.
_SESSION_ID = ContextVar("appliedin_opencode_go_session", default=None)
_PROCESS_SESSION_ID = uuid.uuid4().hex


def _session_digest(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def job_session_id(pk: str, role: str) -> str:
    """Session for one pk/agent-role unit; hashes away the pk."""
    return _session_digest("job", str(role or ""), str(pk))


def reply_session_id(record: object) -> str:
    """Session for one reply record, derived from a hash of its identity."""
    if isinstance(record, str):
        key = record
    elif isinstance(record, (bytes, bytearray)):
        key = bytes(record).hex()
    elif isinstance(record, dict):
        key = json.dumps(record, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, default=str)
    else:
        key = str(record)
    return _session_digest("reply", key)


def current_session_id() -> str:
    return _SESSION_ID.get() or _PROCESS_SESSION_ID


@contextmanager
def session_scope(*, pk: str | None = None, role: str = "",
                  reply_record: object | None = None):
    """Bind the OpenCode Go conversation id for the current async/thread unit."""
    if pk is not None and reply_record is not None:
        raise ValueError("choose one session target")
    if pk is not None:
        session = job_session_id(pk, role)
    elif reply_record is not None:
        session = reply_session_id(reply_record)
    else:
        session = None
    token = _SESSION_ID.set(session)
    try:
        yield current_session_id()
    finally:
        _SESSION_ID.reset(token)


@contextmanager
def job_session(pk: str, role: str):
    with session_scope(pk=pk, role=role) as session:
        yield session


@contextmanager
def reply_session(record: object):
    with session_scope(reply_record=record) as session:
        yield session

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


def _model_string(args: tuple, kwargs: dict) -> Any:
    if "model" in kwargs:
        return kwargs["model"]
    return args[0] if args else None


def _normalize_base(value: Any) -> str:
    return str(value or "").strip().rstrip("/")


def _go_config() -> tuple[str, str, str]:
    try:
        from .config import get_settings

        settings = get_settings()
    except Exception:  # noqa: BLE001 — never disrupt non-Go callers
        return "", "", ""
    return (
        str(getattr(settings, "opencode_go_model", "") or "").strip(),
        str(getattr(settings, "opencode_go_api_base", "") or "").strip(),
        str(getattr(settings, "opencode_go_reasoning_effort", "") or "").strip(),
    )


def _is_go_model(model: Any, configured: str) -> bool:
    if not isinstance(model, str):
        return False
    name = model.strip()
    return bool(name and ((configured and name == configured)
                          or name.startswith("opencode-go/")))


def _resolved_base(args: tuple, kwargs: dict) -> Any:
    base = kwargs.get("api_base")
    if base is None:
        base = kwargs.get("base_url")
    return base


def _request_provider(args: tuple, kwargs: dict) -> str:
    return throttle.provider_for(model=_model_string(args, kwargs),
                                 api_base=_resolved_base(args, kwargs))


def _is_go_endpoint_request(args: tuple, kwargs: dict) -> bool:
    return _request_provider(args, kwargs) in throttle.ENDPOINT_PROVIDERS


def _configure_go_request(args: tuple, kwargs: dict) -> dict:
    """Apply Go settings/headers only when the resolved request is Go's endpoint."""
    if _chatgpt_model(args, kwargs) is not None:
        return kwargs
    model = _model_string(args, kwargs)
    go_model, go_base, go_effort = _go_config()
    if not go_base:
        return kwargs
    base = _resolved_base(args, kwargs)
    updated = kwargs
    if not base and _is_go_model(model, go_model):
        updated = {**kwargs, "api_base": go_base}
        base = go_base
    if not base or _normalize_base(base) != _normalize_base(go_base):
        return updated
    headers = dict(updated.get("extra_headers") or {})
    commandcode = throttle.is_commandcode_base(base)
    dropped = ("user-agent", "x-opencode-session")
    if commandcode:
        dropped += ("commandcode-session-id",)
    for key in list(headers):
        if str(key).lower() in dropped:
            headers.pop(key, None)
    headers["User-Agent"] = f"appliedin/{_package_version()}"
    headers["x-opencode-session"] = current_session_id()
    if commandcode:
        headers["CommandCode-Session-Id"] = current_session_id()
    updated = {**updated, "extra_headers": headers}
    if go_effort and updated.get("reasoning_effort") is None:
        updated = {**updated, "reasoning_effort": go_effort}
    if not updated.get("api_key"):
        from .config import opencode_go_api_key

        key = opencode_go_api_key()
        if key:
            updated = {**updated, "api_key": key}
    return updated


# Caller settings that belong to the main model's provider.
_PROVIDER_KWARGS = ("api_key", "api_base", "base_url", "api_version",
                    "organization", "headers", "extra_headers", "extra_body",
                    "client", "custom_llm_provider", "reasoning_effort")


def _apply_fallback(args: tuple, kwargs: dict) -> tuple[tuple, dict]:
    """Swap in the fallback model while the main model's provider is held."""
    model = _model_string(args, kwargs)
    if not isinstance(model, str):
        return args, kwargs
    target = throttle.route_model(model, _request_provider(args, kwargs))
    if target == model:
        return args, kwargs
    updated = {key: value for key, value in kwargs.items()
               if key not in _PROVIDER_KWARGS}
    if "model" in updated:
        updated["model"] = target
    else:
        args = (target, *args[1:])
    return args, updated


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
# Hooks live on shared LiteLLM HTTP clients. Only a request that entered the
# wrapper with ChatGPT/Go (or its nested adapter call) may pass through them.
_OBSERVE_QUOTA = ContextVar("appliedin_observe_quota", default=False)
_REQUEST_PROVIDER = ContextVar("appliedin_request_provider", default=None)
_HOOK_LOCK = threading.Lock()


class _QuotaStop(BaseException):
    def __init__(self, outcome: throttle.QuotaUnavailable | throttle.CooldownUnavailable):
        self.outcome = outcome
        super().__init__(str(outcome))


def _request_gate(request):
    if _IN_COMPLETION.get() and _OBSERVE_QUOTA.get():
        provider = _REQUEST_PROVIDER.get()
        try:
            if throttle.fail_fast():
                throttle.admit_now(provider)
            else:
                throttle.wait(provider)
        except (throttle.QuotaUnavailable, throttle.CooldownUnavailable) as exc:
            raise _QuotaStop(exc) from None


async def _async_request_gate(request):
    if _IN_COMPLETION.get() and _OBSERVE_QUOTA.get():
        provider = _REQUEST_PROVIDER.get()
        try:
            if throttle.fail_fast():
                throttle.admit_now(provider)
            else:
                await throttle.wait_async(provider)
        except (throttle.QuotaUnavailable, throttle.CooldownUnavailable) as exc:
            raise _QuotaStop(exc) from None


_RESPONSE_QUOTA = "appliedin.quota_outcome"


def _observe_response_quota(response, payload, provider=None):
    # One response is one failure identity. A duplicate hook delivery cannot
    # convert its relative reset again, even after the original episode expired.
    with _HOOK_LOCK:
        previous = response.extensions.get(_RESPONSE_QUOTA)
        if previous is not None:
            return throttle.quota_error(provider) or previous
        if throttle.is_go_quota(payload):
            outcome = throttle.note_quota(
                payload, headers=getattr(response, "headers", None),
                provider=provider)
        else:
            outcome = throttle.note_quota(payload, provider=provider)
        if outcome is not None:
            response.extensions[_RESPONSE_QUOTA] = outcome
        return outcome


def _observe_sse_frame(response, decoder, frame, provider=None):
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
            error = data.get("error")
            if not (isinstance(error, dict)
                    and error.get("type") in ("usage_limit_reached",
                                              "GoUsageLimitError")):
                continue
        outcome = _observe_response_quota(response, data, provider)
        if outcome is not None:
            return outcome
    return None


def _observe_stream(response, *, asynchronous, provider=None):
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
                outcome = _observe_sse_frame(response, decoder, frame, provider)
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
                outcome = _observe_sse_frame(response, decoder, frame, provider)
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
    observed = (_chatgpt_model(args, kwargs) is not None
                or _is_go_endpoint_request(args, kwargs))
    if (not nested and observed
            and kwargs.get("stream") is True
            and (hasattr(result, "__next__") or hasattr(result, "__anext__"))):
        return _QuotaStream(result)
    return result


def _may_carry_quota(response, provider) -> bool:
    return response.status_code == 429 or (
        provider == throttle.COMMANDCODE_PROVIDER and response.status_code >= 400)


def _response_quota(response):
    if not (_IN_COMPLETION.get() and _OBSERVE_QUOTA.get()):
        return
    provider = _REQUEST_PROVIDER.get()
    if response.is_success and "text/event-stream" in response.headers.get("content-type", ""):
        _observe_stream(response, asynchronous=False, provider=provider)
        return
    if not _may_carry_quota(response, provider):
        return
    try:
        response.read()
        outcome = _observe_response_quota(response, response.json(), provider)
    except (ValueError, RuntimeError):
        outcome = None
    if outcome is None and response.status_code == 429 and throttle.fail_fast():
        # Mail can retry on a later poll. Publish the ordinary shared hold
        # but unwind before the adapter's Retry-After sleep or SDK retry.
        throttle.note_rate_limit(provider)
        outcome = throttle.CooldownUnavailable()
    if outcome is not None:
        response.close()
        raise _QuotaStop(outcome)


async def _async_response_quota(response):
    if not (_IN_COMPLETION.get() and _OBSERVE_QUOTA.get()):
        return
    provider = _REQUEST_PROVIDER.get()
    if response.is_success and "text/event-stream" in response.headers.get("content-type", ""):
        _observe_stream(response, asynchronous=True, provider=provider)
        return
    if not _may_carry_quota(response, provider):
        return
    try:
        await response.aread()
        outcome = _observe_response_quota(response, response.json(), provider)
    except (ValueError, RuntimeError):
        outcome = None
    if outcome is None and response.status_code == 429 and throttle.fail_fast():
        # Mail can retry on a later poll. Publish the ordinary shared hold
        # but unwind before the adapter's Retry-After sleep or SDK retry.
        throttle.note_rate_limit(provider)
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


def _go_provider(args, kwargs) -> str:
    explicit = kwargs.get("custom_llm_provider")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().lower()
    model = _model_string(args, kwargs)
    if isinstance(model, str) and "/" in model:
        return model.split("/", 1)[0].strip().lower()
    return "openai"


def _prepare_attempt_hooks(args, kwargs, *, asynchronous):
    chatgpt = _chatgpt_model(args, kwargs) is not None
    go_request = _is_go_endpoint_request(args, kwargs)
    if not chatgpt and not go_request:
        return
    from litellm import LlmProviders
    from litellm.llms.custom_httpx import llm_http_handler as adapter
    from litellm.llms.custom_httpx.http_handler import HTTPHandler

    params = {"ssl_verify": kwargs.get("ssl_verify")}
    if asynchronous:
        # The pinned async completion-to-Responses bridge does not forward
        # its explicit client parameter; the adapter selects this cache key.
        provider_name = "chatgpt" if chatgpt else _go_provider(args, kwargs)
        try:
            provider = LlmProviders(provider_name)
        except ValueError:
            return
        handler = adapter.get_async_httpx_client(
            llm_provider=provider, params=params,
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
            observe_token = None
            provider_token = None
            main_model = _model_string(args, kwargs)
            main_provider = _request_provider(args, kwargs)
            call_args = args
            try:
                if not nested:
                    call_args, kwargs = _apply_fallback(args, kwargs)
                kwargs = _configure_go_request(call_args, kwargs)
                provider = _request_provider(call_args, kwargs)
                provider_token = _REQUEST_PROVIDER.set(provider)
                observed = (_chatgpt_model(call_args, kwargs) is not None
                            or _is_go_endpoint_request(call_args, kwargs))
                observe_token = _OBSERVE_QUOTA.set(observed)
                if not nested:
                    if throttle.fail_fast():
                        throttle.admit_now(provider)
                        # Only mail defers to a later poll instead of an SDK retry.
                        kwargs = {**kwargs, "num_retries": 0, "max_retries": 0}
                    else:
                        throttle.wait(provider)
                    _prepare_attempt_hooks(call_args, kwargs, asynchronous=False)
                    if throttle.fail_fast():
                        throttle.admit_now(provider)
                if not _chatgpt_nonstream(call_args, kwargs):
                    return _explicit_stream(original(*call_args, **kwargs),
                                            call_args, kwargs, nested)
                forwarded = dict(kwargs)
                forwarded["stream"] = True
                stream = original(*call_args, **forwarded)
                return _assemble(_collect_sync(stream), _messages(call_args, kwargs))
            except _QuotaStop as exc:
                if nested:
                    raise
                exc.outcome.main_model = main_model
                exc.outcome.main_provider = main_provider
                raise exc.outcome from None
            except throttle.QuotaUnavailable as exc:
                if not nested:
                    exc.main_model = main_model
                    exc.main_provider = main_provider
                raise
            except Exception as exc:
                _sanitize_auth_failure(exc, call_args, kwargs)
                raise
            finally:
                if provider_token is not None:
                    _REQUEST_PROVIDER.reset(provider_token)
                if observe_token is not None:
                    _OBSERVE_QUOTA.reset(observe_token)
                _IN_COMPLETION.reset(token)

    completion.__name__ = "completion"
    completion.__doc__ = original.__doc__
    return completion


def _wrap_acompletion(original: Any) -> Any:
    async def acompletion(*args: Any, **kwargs: Any) -> Any:
        with throttle.nonwaiting(throttle.fail_fast()):
            nested = _IN_COMPLETION.get()
            token = _IN_COMPLETION.set(True)
            observe_token = None
            provider_token = None
            main_model = _model_string(args, kwargs)
            main_provider = _request_provider(args, kwargs)
            call_args = args
            try:
                if not nested:
                    call_args, kwargs = _apply_fallback(args, kwargs)
                kwargs = _configure_go_request(call_args, kwargs)
                provider = _request_provider(call_args, kwargs)
                provider_token = _REQUEST_PROVIDER.set(provider)
                observed = (_chatgpt_model(call_args, kwargs) is not None
                            or _is_go_endpoint_request(call_args, kwargs))
                observe_token = _OBSERVE_QUOTA.set(observed)
                if not nested:
                    if throttle.fail_fast():
                        throttle.admit_now(provider)
                        # Only mail defers to a later poll instead of an SDK retry.
                        kwargs = {**kwargs, "num_retries": 0, "max_retries": 0}
                    else:
                        await throttle.wait_async(provider)
                    _prepare_attempt_hooks(call_args, kwargs, asynchronous=True)
                    if throttle.fail_fast():
                        throttle.admit_now(provider)
                if not _chatgpt_nonstream(call_args, kwargs):
                    return _explicit_stream(await original(*call_args, **kwargs),
                                            call_args, kwargs, nested)
                forwarded = dict(kwargs)
                forwarded["stream"] = True
                stream = await original(*call_args, **forwarded)
                return _assemble(await _collect_async(stream), _messages(call_args, kwargs))
            except _QuotaStop as exc:
                if nested:
                    raise
                exc.outcome.main_model = main_model
                exc.outcome.main_provider = main_provider
                raise exc.outcome from None
            except throttle.QuotaUnavailable as exc:
                if not nested:
                    exc.main_model = main_model
                    exc.main_provider = main_provider
                raise
            except Exception as exc:
                _sanitize_auth_failure(exc, call_args, kwargs)
                raise
            finally:
                if provider_token is not None:
                    _REQUEST_PROVIDER.reset(provider_token)
                if observe_token is not None:
                    _OBSERVE_QUOTA.reset(observe_token)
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
