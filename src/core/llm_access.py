"""Whether the configured models have a credential they can actually use.

Orchestration used to refuse to start unless ``OPENAI_API_KEY`` was set. That
is the right gate for the shipped default (``openai/gpt-5-mini``, and the bare
``gpt-5-mini`` browser model, which LiteLLM also routes to OpenAI), and the
wrong one once a stage is pointed at ``chatgpt/``: that provider authenticates
with a ChatGPT subscription token, not the API key. Demanding the key then
blocks a setup that does not need one.

Other providers are left alone. LiteLLM already reports a missing key when the
call is made, and a list of env vars maintained here would drift from it.

The provider is read off the model string. Do not ask LiteLLM to classify a
``chatgpt/`` model: resolving that provider runs the device-code login.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from uuid import uuid4

from core.config import Settings, get_settings, opencode_go_api_key

# agent_model("") is the applier's field mapper, a real completion() call.
# chrome_model is deliberately absent: it is the Claude CLI's model, not a
# LiteLLM provider string, and a bare name would be misread as OpenAI.
_AGENTS = ("", "scorer", "tailor", "critic", "relevance", "writer")

_OPENAI_PROBLEM = "OPENAI_API_KEY is not set."
_CHATGPT_PROBLEM = (
    "ChatGPT subscription is not signed in. Run ./appliedin login-chatgpt."
)
_GO_PROBLEM = "OPENCODE_API_KEY is not set for OpenCode Go."


def _is_go_model(model: str, settings: Settings) -> bool:
    classify = getattr(settings, "is_opencode_go_model", None)
    if callable(classify):
        return bool(classify(model))
    name = (model or "").strip()
    configured = str(getattr(settings, "opencode_go_model", "") or "").strip()
    return bool(name and ((configured and name == configured)
                          or name.startswith("opencode-go/")))


def configured_models(settings: Settings) -> list[str]:
    """Every distinct model string the app will send to LiteLLM.

    ``browser_model`` is included even though the Chrome apply engine drives
    Claude rather than this string: it is still the model ``apply()`` is given
    (``agent/run.py``, ``agent/graph.py``), and the shipped value is the bare
    name ``gpt-5-mini``. LiteLLM treats an unprefixed model as OpenAI, so a
    subscription-only setup has to point this one at ``chatgpt/`` too or the
    check keeps asking for an API key.
    """
    names = [settings.agent_model(agent) for agent in _AGENTS]
    names.append(settings.litellm_model)
    names.append(settings.browser_model)
    go_model = str(getattr(settings, "opencode_go_model", "") or "").strip()
    if go_model:
        names.append(go_model)
    names.append(str(getattr(settings, "fallback_model", "") or ""))
    # A blanket override for the ADK agents. The per-stage settings still apply
    # everywhere else, so both have to be covered.
    adk = os.environ.get("APPLIEDIN_ADK_MODEL", "").strip()
    if adk:
        names.append(adk)
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        name = (name or "").strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _provider(model: str) -> str:
    """The LiteLLM provider. No slash means OpenAI, matching ``get_llm_provider``
    for the shipped bare ``gpt-5-mini``."""
    provider, sep, _rest = model.partition("/")
    if not sep:
        return "openai"
    return provider.lower()


def chatgpt_token_path() -> Path:
    """Same path LiteLLM's ChatGPT authenticator reads.

    ``CHATGPT_AUTH_FILE`` is a file name inside ``CHATGPT_TOKEN_DIR``, not a
    full path of its own. Defaults: ``~/.config/litellm/chatgpt/auth.json``.
    """
    directory = os.environ.get("CHATGPT_TOKEN_DIR") or os.path.expanduser(
        "~/.config/litellm/chatgpt")
    name = os.environ.get("CHATGPT_AUTH_FILE") or "auth.json"
    return Path(os.path.join(directory, name))


def missing_access(settings: Settings) -> list[str]:
    """Human-readable gaps, one per missing credential, in model order.

    A dozen stages on the same provider are one problem: the owner fixes a
    credential, not a list of model names.
    """
    problems: list[str] = []
    seen: set[str] = set()
    for model in configured_models(settings):
        provider = _provider(model)
        if _is_go_model(model, settings):
            problem = "" if opencode_go_api_key() else _GO_PROBLEM
        elif provider == "chatgpt":
            problem = "" if chatgpt_token_path().is_file() else _CHATGPT_PROBLEM
        elif provider == "openai":
            problem = "" if os.environ.get("OPENAI_API_KEY", "").strip() else _OPENAI_PROBLEM
        else:
            continue
        if problem and problem not in seen:
            seen.add(problem)
            problems.append(problem)
    return problems


def _cached_auth() -> dict:
    """Read the local cache without ever exposing its contents to diagnostics."""
    try:
        with chatgpt_token_path().open(encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _move_cache_aside() -> None:
    """Preserve the private credential file while removing it from LiteLLM's path."""
    path = chatgpt_token_path()
    if path.exists() or path.is_symlink():
        path.replace(path.with_name(f"{path.name}.recovery-{uuid4().hex}"))


def _verify_cached_token(token: str, account_id: str | None) -> bool:
    """One lightweight authenticated Codex API request; never infer health from JWT expiry.

    A network/endpoint failure is not evidence of revocation and must not
    discard credentials. No response body or authentication header is logged.
    """
    import httpx
    from litellm.llms.chatgpt.authenticator import Authenticator
    from litellm.llms.chatgpt.common_utils import get_chatgpt_default_headers

    authenticator = Authenticator()
    headers = get_chatgpt_default_headers(
        token, account_id or authenticator.get_account_id())
    headers["accept"] = "application/json"
    response = httpx.get(
        authenticator.get_api_base().rstrip("/") + "/models",
        headers=headers, params={"client_version": "1.0.0"},
        timeout=15, follow_redirects=False,
    )
    # The backend sometimes supplies token_expired in a structured response
    # instead of using an HTTP 401. Never print either response.
    if response.status_code == 401 or "token_expired" in response.text.lower():
        return False
    response.raise_for_status()
    return True


def _fetch_access_token() -> str:
    from litellm.llms.chatgpt.authenticator import Authenticator

    # A daemon refresh can repopulate auth.json after _move_cache_aside().
    # get_access_token() would then trust that still-revoked cached token and
    # skip the owner's required device flow. Use an isolated, empty auth path
    # so neither the cache nor a daemon-era cooldown can short-circuit login.
    path = chatgpt_token_path()
    staged = path.with_name(f"{path.name}.login-{uuid4().hex}")
    try:
        # LiteLLM 1.92.0 has a no-argument constructor; its auth-file path
        # is a mutable instance attribute read by the device-code methods.
        auth = Authenticator()
        auth.auth_file = str(staged)
        token = auth._login_device_code()["access_token"]
        # LiteLLM's credential writer may fail without raising. Do not claim
        # success unless the new token was persisted before installing it.
        if not token or not staged.is_file():
            raise RuntimeError("ChatGPT device login did not save credentials")
        staged.replace(path)
        return token
    finally:
        # An interrupted/failed login may leave a temporary cooldown record.
        staged.unlink(missing_ok=True)


def _login(*, force: bool = False) -> int:
    try:
        data = _cached_auth()
        token = data.get("access_token")
        if force:
            _move_cache_aside()
        elif isinstance(token, str) and token:
            account_id = data.get("account_id")
            if _verify_cached_token(
                token, account_id if isinstance(account_id, str) else None,
            ):
                print("ChatGPT login succeeded.")
                return 0
            # The server rejected a still-cached token. Keep a private backup
            # but make the interactive Authenticator ignore the dead record.
            _move_cache_aside()
        elif (data.get("device_code_requested_at") is not None
              and not data.get("access_token") and not data.get("refresh_token")):
            # An older daemon may have left only a device-code cooldown stub.
            # Otherwise LiteLLM waits five minutes without displaying a code.
            _move_cache_aside()

        token = _fetch_access_token()
    except Exception:
        # HTTP exceptions may carry request headers or server response data.
        # Never stringify them, and never print the cached token or its path.
        print("ChatGPT login failed. Check connectivity and retry ./appliedin login-chatgpt.")
        return 1
    if not token:
        print("ChatGPT login failed.")
        return 1
    print("ChatGPT login succeeded.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["check"]:
        problems = missing_access(get_settings())
        for problem in problems:
            print(problem)
        return 1 if problems else 0
    if args == ["login"]:
        return _login()
    if args == ["login", "--force"]:
        return _login(force=True)
    print("usage: python -m core.llm_access check|login [--force]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
