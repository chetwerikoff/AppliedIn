"""Slow down when the API says to, across every caller at once.

A tokens-per-minute limit is shared by the whole process, so retrying inside one
call does not help: four evaluate lanes each retrying independently hit the same
ceiling four times over, and a relevance screen reading three hundred postings
walks into it again the moment the retries finish. What is needed is not a longer
retry, it is everybody waiting.

So the brake is global. A rate limit anywhere pauses every caller for a moment,
and that moment doubles while limits keep arriving and decays once they stop. It
hangs off litellm's own callbacks, which means it covers our completion() calls
and the ADK's alike without any call site knowing it is there.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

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
_resume_at = 0.0        # monotonic time when short cooldown ends
_cooldown = 0.0         # current penalty, doubles per rate limit
_last_limit = 0.0       # when we last saw one


# Unlike short congestion, exhaustion must release workers, not park them.
_quota_until = 0.0  # UTC epoch seconds; only validated provider evidence sets this
_QUOTA_KIND = "usage_limit_reached"
_NONWAITING = ContextVar("appliedin_nonwaiting_model", default=False)


class QuotaUnavailable(RuntimeError):
    """Sanitized local outcome; never retains a provider response or message."""

    kind = _QUOTA_KIND

    def __init__(self, deadline: float):
        self.deadline = datetime.fromtimestamp(deadline, timezone.utc)
        self.limited_until = self.deadline.isoformat()
        super().__init__(f"{self.kind}: model unavailable until {self.limited_until}")


class CooldownUnavailable(RuntimeError):
    """Sanitized short-cooldown refusal for nonwaiting model callers."""

    def __init__(self):
        super().__init__("rate_limit: model temporarily unavailable; retry later")


def holding() -> bool:
    """Read either active brake deadline without sleeping or changing state."""
    with _lock:
        return _quota_until > time.time() or _resume_at > time.monotonic()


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


def admit_now() -> None:
    """Refuse either active hold atomically, preserving the typed quota outcome."""
    with _lock:
        if _quota_until > time.time():
            raise QuotaUnavailable(_quota_until)
        if _resume_at > time.monotonic():
            raise CooldownUnavailable()


def quota_error() -> QuotaUnavailable | None:
    with _lock:
        if _quota_until > time.time():
            return QuotaUnavailable(_quota_until)
    return None


def _positive_number(value):
    # In particular, bool is not a duration and NaN/Infinity are not deadlines.
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if math.isfinite(value) and value > 0 else None
    except (OverflowError, ValueError):
        return None


def note_quota(payload) -> QuotaUnavailable | None:
    """Observe a structured provider failure once, at its original boundary.

    The HTTP response hook is the sole observer for a dispatch. It stops that
    failure before LiteLLM can remap or redeliver it to a logging callback.
    """
    global _quota_until
    if not isinstance(payload, dict):
        return None
    error = payload.get("error", payload)
    if not isinstance(error, dict) or error.get("type") != _QUOTA_KIND:
        return None
    with _lock:
        now = time.time()
        if "resets_at" in error:
            deadline = _positive_number(error["resets_at"])
        else:
            seconds = _positive_number(error.get("resets_in"))
            deadline = now + seconds if seconds is not None else None
        if deadline is None or deadline <= now:
            return None
        try:
            outcome = QuotaUnavailable(deadline)
        except (OverflowError, OSError, ValueError):
            return None
        first = _quota_until <= now
        _quota_until = max(_quota_until, deadline) if not first else deadline
        outcome = QuotaUnavailable(_quota_until)
        if first:
            log.warning("model quota exhausted: %s until %s",
                        outcome.kind, outcome.limited_until)
        return outcome


def _remaining() -> float:
    with _lock:
        if _quota_until > time.time():
            raise QuotaUnavailable(_quota_until)
        return _resume_at - time.monotonic()


def wait() -> None:
    """Wait only for short congestion; known quota is a retryable refusal."""
    if fail_fast():
        admit_now()
        return
    while True:
        remaining = _remaining()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 1.0))


async def wait_async() -> None:
    if fail_fast():
        admit_now()
        return
    while True:
        remaining = _remaining()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 1.0))


def note_rate_limit() -> float:
    """Record a rate limit and put everyone on hold. Returns the new cooldown."""
    global _resume_at, _cooldown, _last_limit

    with _lock:
        now = time.monotonic()
        if _quota_until > time.time():
            return _cooldown
        if _last_limit and now - _last_limit > _DECAY_AFTER_S:
            _cooldown = 0.0     # the burst passed; start over rather than punish
        _cooldown = min(_cooldown * 2 if _cooldown else _BASE_COOLDOWN_S,
                        _MAX_COOLDOWN_S)
        _last_limit = now
        _resume_at = max(_resume_at, now + _cooldown)
        current = _cooldown
    log.warning("rate limited — holding every model call for %.0fs", current)
    return current


def state() -> dict:
    """For the dashboard: whether we are backing off, and by how much."""
    with _lock:
        now = time.time()
        short_left = max(0.0, _resume_at - time.monotonic())
        if _quota_until > now:
            kind, deadline = _QUOTA_KIND, _quota_until
        elif short_left > 0:
            kind, deadline = "rate_limit", now + short_left
        else:
            kind, deadline = None, None
        return {"cooling_down": deadline is not None,
                "seconds_left": max(0.0, round(deadline - now, 1)) if deadline else 0.0,
                "current_penalty": round(_cooldown, 1),
                "kind": kind,
                "limited_until": (datetime.fromtimestamp(deadline, timezone.utc).isoformat()
                                  if deadline is not None else None)}


def install() -> None:
    """Attach the brake to litellm, so every caller inherits it."""
    try:
        import litellm
        from litellm.integrations.custom_logger import CustomLogger
    except Exception:  # noqa: BLE001 — never block startup on the LLM library
        return

    class _Brake(CustomLogger):
        def log_pre_api_call(self, model, messages, kwargs):  # noqa: ANN001, ANN201, ARG002
            # A logging hook is not a reliable veto. The completion and
            # HTTP request boundaries own the refusal.
            if fail_fast():
                return
            try:
                wait()
            except QuotaUnavailable:
                pass

        async def async_log_pre_api_call(self, model, messages, kwargs):  # noqa: ANN001, ANN201, ARG002
            if fail_fast():
                return
            try:
                await wait_async()
            except QuotaUnavailable:
                pass

        def log_failure_event(self, kwargs, response_obj, start_time, end_time):  # noqa: ANN001, ANN201, ARG002
            if _is_rate_limit(kwargs):
                note_rate_limit()

        async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):  # noqa: ANN001, ANN201, ARG002
            if _is_rate_limit(kwargs):
                note_rate_limit()

    if not any(type(cb).__name__ == "_Brake" for cb in (litellm.callbacks or [])):
        litellm.callbacks = [*(litellm.callbacks or []), _Brake()]


def _is_rate_limit(kwargs: dict) -> bool:
    exc = (kwargs or {}).get("exception")
    name = type(exc).__name__ if exc else ""
    return "ratelimit" in name.lower() or "rate limit" in str(exc).lower()
