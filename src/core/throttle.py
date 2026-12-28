"""Slow down when an API provider says to, per provider.

A tokens-per-minute limit is shared by every caller of one provider, so retrying
inside one call does not help: four evaluate lanes each retrying independently
hit the same ceiling four times over. All callers routed to that provider wait
together, while a separate provider (for example OpenCode Go alongside the
ChatGPT subscription) keeps running.

A quota hold belongs to the provider that returned it too. The brake hangs off
litellm's own callbacks, which covers completion() calls and the ADK's alike.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from .logging import get_logger

log = get_logger(__name__)

# How long everyone waits after the first rate limit, and the ceiling that
# doubling stops at. Four seconds is long enough for a per-minute budget to free
# up meaningfully; a minute is long enough that something is wrong if we reach it.
_BASE_COOLDOWN_S = 4.0
_MAX_COOLDOWN_S = 60.0

# Stop doubling once limits stop arriving: a burst should not leave the pipeline
# crawling for the rest of the run.
_DECAY_AFTER_S = 120.0

_lock = threading.Lock()
_WILDCARD = "*"
CHATGPT_PROVIDER = "chatgpt"
GO_PROVIDER = "opencode-go"
COMMANDCODE_PROVIDER = "commandcode"
# The one configured gateway endpoint owns one of these keys, by its host.
ENDPOINT_PROVIDERS = (GO_PROVIDER, COMMANDCODE_PROVIDER)
# Only these providers' responses create quota holds.
_QUOTA_PROVIDERS = (CHATGPT_PROVIDER, *ENDPOINT_PROVIDERS)

# Per-provider state keyed by the route returned from ``provider_for``. The
# no-provider legacy path uses ``_WILDCARD`` and blocks every route, which keeps
# existing direct callers/tests working without reintroducing a global hold for
# real provider-routed calls.
_quota_until: dict[str, float] = {}
_resume_at: dict[str, float] = {}
_cooldown: dict[str, float] = {}
_last_limits: dict[str, float] = {}
_last_limit = 0.0       # legacy wildcard decay clock


# Unlike short congestion, exhaustion must release workers, not park them.
_QUOTA_KIND = "usage_limit_reached"
_GO_QUOTA_ERROR = "GoUsageLimitError"
_NONWAITING = ContextVar("appliedin_nonwaiting_model", default=False)


class QuotaUnavailable(RuntimeError):
    """Sanitized local outcome; never retains a provider response or message."""

    kind = _QUOTA_KIND

    def __init__(self, deadline: float, provider: str | None = None):
        self.deadline = datetime.fromtimestamp(deadline, timezone.utc)
        self.limited_until = self.deadline.isoformat()
        self.provider = provider
        super().__init__(f"{self.kind}: model unavailable until {self.limited_until}")


class CooldownUnavailable(RuntimeError):
    """Sanitized short-cooldown refusal for nonwaiting model callers."""

    def __init__(self):
        super().__init__("rate_limit: model temporarily unavailable; retry later")


def _normalize_state_locked() -> None:
    """Accept a scalar reset of the legacy module attrs as an empty state."""
    global _quota_until, _resume_at, _cooldown, _last_limits
    if not (isinstance(_quota_until, dict) and isinstance(_resume_at, dict)
            and isinstance(_cooldown, dict) and isinstance(_last_limits, dict)):
        _quota_until = {}
        _resume_at = {}
        _cooldown = {}
        _last_limits = {}


def _key(provider: str | None) -> str:
    value = str(provider or "").strip()
    return value or _WILDCARD


def _read_keys(provider: str | None) -> set[str]:
    if provider is None or not str(provider).strip():
        return (set(_quota_until) | set(_resume_at) | set(_cooldown)
                | {_WILDCARD})
    key = _key(provider)
    return {key} if key == _WILDCARD else {key, _WILDCARD}


def _provider_config(settings=None) -> tuple[str, str]:
    if settings is None:
        try:
            from .config import get_settings

            settings = get_settings()
        except Exception:  # noqa: BLE001 — provider routing must not depend on config
            return "", ""
    return (
        str(getattr(settings, "opencode_go_model", "") or "").strip(),
        str(getattr(settings, "opencode_go_api_base", "") or "").strip(),
    )


def _go_model_name(name: str, configured: str) -> bool:
    return bool(name and ((configured and name == configured)
                          or name.startswith("opencode-go/")))


def _normalize_base(value: object) -> str:
    return str(value or "").strip().rstrip("/")


def is_commandcode_base(base: object) -> bool:
    try:
        host = urlsplit(str(base or "").strip()).hostname
    except ValueError:
        return False
    return (host or "").lower() == "api.commandcode.ai"


def provider_for(model: object = None, api_base: object = None,
                 settings=None) -> str:
    """One canonical provider key for a resolved model route / endpoint.

    ChatGPT's route owns its own key; the configured OpenCode Go endpoint (or
    its configured/``opencode-go/`` model route) owns the Go key, or the
    Command Code key when the configured host is Command Code's; every other
    provider uses its route prefix (bare model names are OpenAI, matching
    LiteLLM).
    """
    name = str(model or "").strip()
    if name.lower().startswith("chatgpt/"):
        return CHATGPT_PROVIDER
    go_model, go_base = _provider_config(settings)
    base = _normalize_base(api_base)
    expected_go_base = _normalize_base(go_base)
    endpoint = COMMANDCODE_PROVIDER if is_commandcode_base(go_base) else GO_PROVIDER
    # LiteLLM's logging callbacks record the complete endpoint URL (for
    # example ".../v1/chat/completions") as litellm_params.api_base, while
    # caller-facing routing passes the configured base.
    if base and expected_go_base and (
            base == expected_go_base
            or base.startswith(expected_go_base + "/")):
        return endpoint
    if (not base and go_base and _go_model_name(name, go_model)):
        return endpoint
    if name:
        prefix, sep, _rest = name.partition("/")
        if sep and prefix.strip():
            return prefix.strip().lower()
        return "openai"
    return "unknown"


def holding(provider: str | None = None) -> bool:
    """Read either active brake deadline for a provider without sleeping."""
    with _lock:
        _normalize_state_locked()
        now_epoch = time.time()
        now_mono = time.monotonic()
        for key in _read_keys(provider):
            if (_quota_until.get(key, 0.0) > now_epoch
                    or _resume_at.get(key, 0.0) > now_mono):
                return True
        return False


def fail_fast() -> bool:
    return _NONWAITING.get() or threading.current_thread().name == "imap-replies"


@contextmanager
def nonwaiting(enabled: bool = True):
    """Carry mail admission policy through nested adapter calls."""
    token = _NONWAITING.set(enabled or fail_fast())
    try:
        yield
    finally:
        _NONWAITING.reset(token)


def _active_quota_locked(provider: str | None, now: float):
    active = [(_quota_until.get(key, 0.0), key)
              for key in _read_keys(provider)
              if _quota_until.get(key, 0.0) > now]
    if not active:
        return None
    deadline, key = max(active)
    return QuotaUnavailable(deadline, None if key == _WILDCARD else key)


def admit_now(provider: str | None = None) -> None:
    """Refuse either active hold atomically, preserving the typed quota outcome."""
    with _lock:
        _normalize_state_locked()
        quota = _active_quota_locked(provider, time.time())
        if quota is not None:
            raise quota
        now_mono = time.monotonic()
        if any(_resume_at.get(key, 0.0) > now_mono
               for key in _read_keys(provider)):
            raise CooldownUnavailable()


def quota_error(provider: str | None = None) -> QuotaUnavailable | None:
    with _lock:
        _normalize_state_locked()
        return _active_quota_locked(provider, time.time())


# Fallback model (APPLIEDIN_FALLBACK_MODEL). Which main models are currently
# switched is process memory, kept only to log each switch and return once.
_switched: dict[str, str] = {}
_same_provider_reported: set[str] = set()


def _fallback_route(model: str, settings=None,
                    provider: str | None = None) -> tuple[str, str] | None:
    """``(fallback model, its provider)`` when one can ever replace ``model``.

    ``provider`` is the main request's resolved provider, for a call whose
    explicit endpoint says more than its model name.
    """
    if settings is None:
        try:
            from .config import get_settings

            settings = get_settings()
        except Exception:  # noqa: BLE001 — routing must not depend on config
            return None
    fallback = str(getattr(settings, "fallback_model", "") or "").strip()
    main = provider or provider_for(model=model, settings=settings)
    if not fallback or main not in _QUOTA_PROVIDERS:
        return None
    other = provider_for(model=fallback, settings=settings)
    if other == main:
        with _lock:
            first = model not in _same_provider_reported
            _same_provider_reported.add(model)
        if first:
            log.warning("fallback model %s is on the same provider as %s; not used",
                        fallback, model)
        return None
    return fallback, other


def blocking_quota(model: str, settings=None,
                   provider: str | None = None) -> QuotaUnavailable | None:
    """The hold that stops work for ``model``; None while it or its fallback is usable.

    With both providers held this is the one that resets first.
    """
    provider = provider or provider_for(model=model, settings=settings)
    quota = quota_error(provider)
    if quota is None:
        return None
    route = _fallback_route(model, settings, provider)
    if route is None:
        return quota
    other = quota_error(route[1])
    if other is None:
        return None
    return min(quota, other, key=lambda hold: hold.deadline)


def fallback_for(model: str, settings=None,
                 provider: str | None = None) -> str | None:
    """The fallback to use right now in place of a held ``model``, else None."""
    provider = provider or provider_for(model=model, settings=settings)
    if quota_error(provider) is None:
        return None
    route = _fallback_route(model, settings, provider)
    if route is None or quota_error(route[1]) is not None:
        return None
    return route[0]


def route_model(model: str, provider: str | None = None) -> str:
    """The model one outer completion call uses; logs each switch and return."""
    target = fallback_for(model, provider=provider)
    if target is not None:
        with _lock:
            first = model not in _switched
            _switched[model] = target
        if first:
            log.warning("model quota held: switching %s -> %s", model, target)
        return target
    # With both providers held the call defers on the main model. That is not
    # a return: the main hold has to be over.
    if model in _switched and quota_error(provider or provider_for(model=model)) is None:
        with _lock:
            previous = _switched.pop(model, None)
        if previous:
            log.warning("model quota over: returning %s -> %s", previous, model)
    return model


def _positive_number(value):
    # In particular, bool is not a duration and NaN/Infinity are not deadlines.
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if math.isfinite(value) and value > 0 else None
    except (OverflowError, ValueError):
        return None


def _header_value(headers, name: str):
    if not headers:
        return None
    try:
        if hasattr(headers, "items"):
            for key, value in headers.items():
                if str(key).lower() == name:
                    return value
    except Exception:  # noqa: BLE001 — malformed headers cannot authorize a hold
        return None
    return None


def _retry_after_deadline(headers, now: float) -> float | None:
    raw = _header_value(headers, "retry-after")
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        seconds = _positive_number(raw)
        return now + seconds if seconds is not None else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        seconds = _positive_number(float(text))
    except (TypeError, ValueError, OverflowError):
        seconds = None
    if seconds is not None:
        return now + seconds
    # RFC HTTP-dates are valid Retry-After values too.
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        deadline = parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None
    return deadline if math.isfinite(deadline) and deadline > now else None


_GO_RESET_TOKEN = re.compile(
    r"\s*(\d+)\s*(days?|hours?|hrs?|minutes?|mins?|seconds?|secs?)\b", re.I)
_GO_RESET_PREFIX = re.compile(r"\bResets\s+in\s+", re.I)


def _go_message_deadline(error: dict, now: float) -> float | None:
    """Parse the documented Go message only when no header/fields carry reset."""
    message = error.get("message")
    if not isinstance(message, str):
        return None
    found = _GO_RESET_PREFIX.search(message)
    if not found:
        return None
    rest = message[found.end():]
    position = 0
    seconds = 0
    matched = False
    while True:
        token = _GO_RESET_TOKEN.match(rest, position)
        if not token:
            break
        amount = int(token.group(1))
        unit = token.group(2).lower()
        if unit.startswith("day"):
            factor = 86400
        elif unit.startswith("h"):
            factor = 3600
        elif unit.startswith("m"):
            factor = 60
        else:
            factor = 1
        seconds += amount * factor
        matched = True
        position = token.end()
    if not matched or seconds <= 0:
        return None
    try:
        value = float(seconds)
    except (OverflowError, ValueError):
        return None
    return now + value if math.isfinite(value) else None


def _go_deadline(error: dict, headers, now: float) -> float | None:
    if "resets_at" in error:
        return _positive_number(error["resets_at"])
    if "resets_in" in error:
        seconds = _positive_number(error.get("resets_in"))
        return now + seconds if seconds is not None else None
    deadline = _retry_after_deadline(headers, now)
    if deadline is not None:
        return deadline
    return _go_message_deadline(error, now)


_COMMANDCODE_RESET = re.compile(
    r"\bresets\s+at\s+(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d))",
    re.I)


def _commandcode_deadline(error: dict) -> float | None:
    """The stated reset of a Command Code usage limit; short limits have none."""
    message = error.get("message")
    if (error.get("type") != "rate_limit_error" or error.get("code") != "RATE_LIMITED"
            or not isinstance(message, str) or "usage limit" not in message.lower()):
        return None
    found = _COMMANDCODE_RESET.search(message)
    if not found:
        return None
    try:
        return datetime.fromisoformat(
            found.group(1).upper().replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError):
        return None


def is_go_quota(payload) -> bool:
    """Recognize the OpenCode Go structured usage-limit error type."""
    if not isinstance(payload, dict):
        return False
    error = payload.get("error", payload)
    return isinstance(error, dict) and error.get("type") == _GO_QUOTA_ERROR


def _record_quota(key: str, deadline: float, now: float) -> QuotaUnavailable | None:
    if deadline is None or deadline <= now:
        return None
    provider = None if key == _WILDCARD else key
    try:
        QuotaUnavailable(deadline, provider)
    except (OverflowError, OSError, ValueError):
        return None
    previous = _quota_until.get(key, 0.0)
    first = previous <= now
    merged = deadline if first else max(previous, deadline)
    _quota_until[key] = merged
    outcome = QuotaUnavailable(merged, provider)
    if first:
        suffix = f" ({key})" if provider else ""
        log.warning("model quota exhausted: %s until %s%s",
                    outcome.kind, outcome.limited_until, suffix)
    return outcome


def note_quota(payload, headers=None, provider: str | None = None) -> QuotaUnavailable | None:
    """Observe a structured provider failure once, at its original boundary.

    The HTTP response hook is the sole observer for a dispatch. It stops that
    failure before LiteLLM can remap or redeliver it to a logging callback.
    """
    if not isinstance(payload, dict):
        return None
    error = payload.get("error", payload)
    if not isinstance(error, dict):
        return None
    kind = error.get("type")
    key = _key(provider)
    stated = (_commandcode_deadline(error)
              if key == COMMANDCODE_PROVIDER else None)
    if stated is None and kind not in (_QUOTA_KIND, _GO_QUOTA_ERROR):
        return None
    with _lock:
        _normalize_state_locked()
        now = time.time()
        if stated is not None:
            deadline = stated
        elif kind == _GO_QUOTA_ERROR:
            deadline = _go_deadline(error, headers, now)
        elif "resets_at" in error:
            deadline = _positive_number(error["resets_at"])
        else:
            seconds = _positive_number(error.get("resets_in"))
            deadline = now + seconds if seconds is not None else None
        return _record_quota(key, deadline, now)


def _remaining(provider: str | None = None) -> float:
    with _lock:
        _normalize_state_locked()
        quota = _active_quota_locked(provider, time.time())
        if quota is not None:
            raise quota
        now_mono = time.monotonic()
        return max((_resume_at.get(key, 0.0) - now_mono
                    for key in _read_keys(provider)), default=0.0)


def wait(provider: str | None = None) -> None:
    """Wait only for short congestion; known quota is a retryable refusal."""
    if fail_fast():
        admit_now(provider)
        return
    while True:
        remaining = _remaining(provider)
        if remaining <= 0:
            return
        time.sleep(min(remaining, 1.0))


async def wait_async(provider: str | None = None) -> None:
    if fail_fast():
        admit_now(provider)
        return
    while True:
        remaining = _remaining(provider)
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 1.0))


def note_rate_limit(provider: str | None = None) -> float:
    """Record a rate limit on one provider. Returns its new cooldown."""
    global _last_limit

    key = _key(provider)
    with _lock:
        _normalize_state_locked()
        now = time.monotonic()
        if (_quota_until.get(key, 0.0) > time.time()
                or (key != _WILDCARD
                    and _quota_until.get(_WILDCARD, 0.0) > time.time())):
            return _cooldown.get(key, 0.0)
        if key == _WILDCARD:
            last = _last_limit
        else:
            last = _last_limits.get(key, 0.0)
        current = _cooldown.get(key, 0.0)
        if last and now - last > _DECAY_AFTER_S:
            current = 0.0     # the burst passed; start over rather than punish
        current = min(current * 2 if current else _BASE_COOLDOWN_S,
                      _MAX_COOLDOWN_S)
        _cooldown[key] = current
        if key == _WILDCARD:
            _last_limit = now
        else:
            _last_limits[key] = now
        _resume_at[key] = max(_resume_at.get(key, 0.0), now + current)
    scope = "every" if key == _WILDCARD else key
    log.warning("rate limited — holding %s model calls for %.0fs", scope, current)
    return current


def _configured_providers() -> set[str]:
    try:
        from .config import get_settings

        settings = get_settings()
    except Exception:  # noqa: BLE001 — a dashboard read must never fail on config
        return set()
    models: list[str] = []
    getter = getattr(settings, "agent_model", None)
    if callable(getter):
        for agent in ("", "scorer", "tailor", "critic", "relevance", "writer"):
            try:
                models.append(str(getter(agent) or ""))
            except Exception:  # noqa: BLE001
                continue
    for attr in ("litellm_model", "orchestrator_model", "browser_model",
                 "opencode_go_model", "fallback_model"):
        try:
            value = getattr(settings, attr, "")
        except Exception:  # noqa: BLE001
            continue
        if isinstance(value, str):
            models.append(value)
    adk = os.environ.get("APPLIEDIN_ADK_MODEL", "")
    if adk:
        models.append(adk)
    return {provider_for(model=name, settings=settings)
            for name in models if name.strip()}


def _provider_entry(key: str, snapshots: tuple[dict[str, float], ...],
                    now: float, now_mono: float) -> dict:
    quota_until, resume_at, cooldown = snapshots
    quota = quota_until.get(key, 0.0)
    short_left = max(0.0, resume_at.get(key, 0.0) - now_mono)
    if quota > now:
        kind, deadline = _QUOTA_KIND, quota
    elif short_left > 0:
        kind, deadline = "rate_limit", now + short_left
    else:
        kind, deadline = None, None
    return {
        "cooling_down": deadline is not None,
        "seconds_left": max(0.0, round(deadline - now, 1)) if deadline else 0.0,
        "current_penalty": round(cooldown.get(key, 0.0), 1),
        "kind": kind,
        "limited_until": (datetime.fromtimestamp(deadline, timezone.utc).isoformat()
                          if deadline is not None else None),
    }


def state() -> dict:
    """For the dashboard: whether configured stages are backing off, and by how much."""
    with _lock:
        _normalize_state_locked()
        now = time.time()
        now_mono = time.monotonic()
        snapshots = (dict(_quota_until), dict(_resume_at), dict(_cooldown))
    quota_until, resume_at, cooldown = snapshots
    configured = _configured_providers()
    recorded = (set(quota_until) | set(resume_at) | set(cooldown))
    provider_keys = {key for key in recorded if key != _WILDCARD} | configured
    providers = {key: _provider_entry(key, snapshots, now, now_mono)
                 for key in sorted(provider_keys)}
    if configured:
        relevant = (recorded & configured)
        if _WILDCARD in recorded:
            relevant.add(_WILDCARD)
    else:
        relevant = recorded
    quota_hits = [quota_until.get(key, 0.0) for key in relevant
                  if quota_until.get(key, 0.0) > now]
    short_hits = [resume_at.get(key, 0.0) for key in relevant
                  if resume_at.get(key, 0.0) > now_mono]
    if quota_hits:
        kind, deadline = _QUOTA_KIND, max(quota_hits)
    elif short_hits:
        kind = "rate_limit"
        deadline = now + max(short_hits) - now_mono
    else:
        kind, deadline = None, None
    penalty = max((cooldown.get(key, 0.0) for key in relevant), default=0.0)
    return {"cooling_down": deadline is not None,
            "seconds_left": max(0.0, round(deadline - now, 1)) if deadline else 0.0,
            "current_penalty": round(penalty, 1),
            "kind": kind,
            "limited_until": (datetime.fromtimestamp(deadline, timezone.utc).isoformat()
                              if deadline is not None else None),
            "providers": providers}


def install() -> None:
    """Attach the brake to litellm, so every caller inherits it."""
    try:
        import litellm
        from litellm.integrations.custom_logger import CustomLogger
    except Exception:  # noqa: BLE001 — never block startup on the LLM library
        return

    def _call_provider(kwargs: dict, model=None) -> str:
        # Callbacks receive litellm's logging record, not the caller kwargs:
        # the route prefix is stripped from "model" and api_base lives under
        # "litellm_params". Restore the route prefix from custom_llm_provider so
        # the provider key matches the request gates instead of falling back to
        # "openai" for ChatGPT and Go alike.
        kwargs = kwargs or {}
        params = kwargs.get("litellm_params")
        params = params if isinstance(params, dict) else {}
        api_base = (kwargs.get("api_base") or kwargs.get("base_url")
                    or params.get("api_base") or params.get("base_url"))
        route = kwargs.get("model") or model
        explicit = kwargs.get("custom_llm_provider")
        if not (isinstance(explicit, str) and explicit.strip()):
            explicit = params.get("custom_llm_provider")
        if isinstance(explicit, str) and explicit.strip():
            prefix = explicit.strip().lower()
            text = str(route or "").strip()
            if not text:
                route = prefix
            elif not text.lower().startswith(prefix + "/"):
                route = f"{prefix}/{text}"
        return provider_for(model=route, api_base=api_base)

    class _Brake(CustomLogger):
        def log_pre_api_call(self, model, messages, kwargs):  # noqa: ANN001, ANN201, ARG002
            # A logging hook is not a reliable veto. The completion and
            # HTTP request boundaries own the refusal.
            if fail_fast():
                return
            try:
                wait(_call_provider(kwargs, model))
            except QuotaUnavailable:
                pass

        async def async_log_pre_api_call(self, model, messages, kwargs):  # noqa: ANN001, ANN201, ARG002
            if fail_fast():
                return
            try:
                await wait_async(_call_provider(kwargs, model))
            except QuotaUnavailable:
                pass

        def log_failure_event(self, kwargs, response_obj, start_time, end_time):  # noqa: ANN001, ANN201, ARG002
            if _is_rate_limit(kwargs):
                note_rate_limit(_call_provider(kwargs))

        async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):  # noqa: ANN001, ANN201, ARG002
            if _is_rate_limit(kwargs):
                note_rate_limit(_call_provider(kwargs))

    if not any(type(cb).__name__ == "_Brake" for cb in (litellm.callbacks or [])):
        litellm.callbacks = [*(litellm.callbacks or []), _Brake()]


def _is_rate_limit(kwargs: dict) -> bool:
    exc = (kwargs or {}).get("exception")
    name = type(exc).__name__ if exc else ""
    return "ratelimit" in name.lower() or "rate limit" in str(exc).lower()
