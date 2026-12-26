#!/usr/bin/env python3
"""Detached daemon adoption helper for ``scripts/orch-merge-steps``.

The orch merge run calls ``adopt`` inside a step that times out after 30
minutes. The intake canary, the idle window and the post-restart health check
can take much longer, so ``adopt`` starts this module in the transient user
unit ``appliedin-adopt`` and returns. Processes left in the merge unit end
with it; this helper gets its own unit so it can outlive that step.

It works toward the checkout's current HEAD, restarts the daemon only after one
complete idle snapshot, and writes ``.local/operator/daemon-adopted-sha`` only
after a healthy ``/stats`` reading made more than 90 seconds after the restart.
Nothing here prints environment values, employer names or URLs; subprocess
output is captured and never forwarded.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat as stat_module
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

UNIT = "appliedin-adopt"
SERVICE = "appliedin.service"
STATS_URL = "http://127.0.0.1:8788/stats"
STATS_TIMEOUT_SECONDS = 60

FACT_REL = Path(".local/operator/daemon-adopted-sha")
CLAIMS_REL = Path(".local/operator/claims")
LOG_REL = Path(".local/operator/linkedin-log.md")
CANARY_REL = Path(".local/operator/intake-canary.py")
CANARY_BASELINE_REL = Path(".local/operator/intake-canary-baseline.json")
NOTIFY_REL = Path(".local/operator/notify_lead.sh")
PROJECT_PYTHON_REL = Path(".venv/bin/python")

INTAKE_PATHS = ("src/server.py", "src/tools/jd.py")
LOCK_PATHS = ("uv.lock", "pyproject.toml")
RESTART_PATHS = ("src", "web")
STEP3_PATHS = (*INTAKE_PATHS, *LOCK_PATHS)

IDLE_WINDOW_SECONDS = 15 * 60
# A LinkedIn Easy Apply form takes minutes. An old parked claim in `filling`
# must not hold the idle window forever; `linkedin-log.md` still covers an
# agent at work. `closed-by-lead` is a settled state like `recorded`. Board
# claims carry `at`/`reopened_at`; submit_precheck writes
# `started_at`/`reopen_not_sent_confirmed_at`; either format counts as open.
LINKEDIN_FILLING_OPEN_SECONDS = 2 * 60 * 60
LINKEDIN_FILLING_OPEN_FIELDS = (
    "at",
    "reopened_at",
    "started_at",
    "reopen_not_sent_confirmed_at",
)
SETTLED_CLAIM_STATES = ("recorded", "closed-by-lead")
IDLE_RETRY_SECONDS = 60
IDLE_LIMIT_SECONDS = 24 * 60 * 60
HEARTBEAT_WAIT_SECONDS = 90
HEALTH_WINDOW_SECONDS = 5 * 60
HEALTH_RETRY_SECONDS = 5

CLAIM_TIME_FIELDS = (
    "at",
    "reopened_at",
    "submit_clicked_at",
    "reopen_not_sent_confirmed_at",
    "started_at",
)


class UnitFailure(Exception):
    def __init__(self, step: str, commit: str):
        super().__init__(step)
        self.step = step
        self.commit = commit or "unknown"


class GitFailure(Exception):
    pass


def _now() -> float:
    return time.time()


def _sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


def _run(args: list[str], *, cwd: Path, timeout: float | None = None):
    try:
        return subprocess.run(
            args,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return subprocess.CompletedProcess(args, 127, "", "")


def _git(root: Path, *args: str):
    return _run(["git", *args], cwd=root)


def read_head(root: Path) -> str:
    proc = _git(root, "rev-parse", "--verify", "HEAD")
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise GitFailure("cannot read HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise GitFailure("HEAD is not a commit id")
    return sha


def read_fact(root: Path) -> str | None:
    path = root / FACT_REL
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    sha = raw.strip()
    if not sha:
        return None
    proc = _git(root, "cat-file", "-e", f"{sha}^{{commit}}")
    if proc.returncode != 0:
        return None
    return sha


def changed_paths(root: Path, old: str, new: str, paths: tuple[str, ...]) -> list[str]:
    proc = _git(root, "diff", "--name-only", old, new, "--", *paths)
    if proc.returncode != 0:
        raise GitFailure("cannot diff commits")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def restart_due(root: Path, head: str, fact: str | None) -> bool:
    if fact is None:
        return True
    return bool(changed_paths(root, fact, head, RESTART_PATHS))


def intake_changed(root: Path, head: str, fact: str | None) -> bool:
    if fact is None:
        return True
    return bool(changed_paths(root, fact, head, INTAKE_PATHS))


def _read_stats() -> dict | None:
    try:
        with urllib.request.urlopen(STATS_URL, timeout=STATS_TIMEOUT_SECONDS) as response:
            body = response.read()
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _parse_timestamp(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if not math.isfinite(ts):
            return None
        if abs(ts) > 1e11:
            ts /= 1000.0
        return ts
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
        return _parse_timestamp(float(text))
    try:
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        parsed = datetime.fromisoformat(normalized)
    except (ValueError, OverflowError, OSError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _is_linkedin_claim(claim: dict) -> bool:
    for field in ("board", "ats", "channel", "source", "site", "platform", "lane"):
        value = claim.get(field)
        if isinstance(value, str) and "linkedin" in value.strip().lower():
            return True
    for key, value in claim.items():
        if "linkedin" in str(key).lower() and value not in (None, False, "", 0):
            return True
        if isinstance(value, str) and value.strip().lower() == "linkedin":
            return True
    return False


def _check_claims(root: Path, now: float) -> tuple[bool, str | None]:
    claims_dir = root / CLAIMS_REL
    try:
        if not claims_dir.is_dir():
            return False, "claim store unreadable"
        entries = sorted(claims_dir.iterdir(), key=lambda path: path.name)
    except OSError:
        return False, "claim store unreadable"
    for path in entries:
        if path.suffix != ".json":
            continue
        try:
            text = path.read_text(encoding="utf-8")
            claim = json.loads(text)
        except (OSError, UnicodeError, ValueError):
            return False, "claim file unreadable"
        if not isinstance(claim, dict):
            return False, "claim file unreadable"
        state = claim.get("state")
        if state in SETTLED_CLAIM_STATES:
            continue
        if state not in ("filling", "submit-clicked"):
            return False, "claim state unreadable"
        timestamps: list[float] = []
        parsed_times: dict[str, float] = {}
        for field in CLAIM_TIME_FIELDS:
            if field in claim and claim[field] is not None:
                parsed = _parse_timestamp(claim[field])
                if parsed is None:
                    return False, "claim timestamp unreadable"
                timestamps.append(parsed)
                parsed_times[field] = parsed
        if not timestamps:
            return False, "claim timestamp unreadable"
        if state == "filling" and _is_linkedin_claim(claim):
            for field in LINKEDIN_FILLING_OPEN_FIELDS:
                if (
                    field in parsed_times
                    and now - parsed_times[field] < LINKEDIN_FILLING_OPEN_SECONDS
                ):
                    return False, "linkedin claim in filling"
        if any(now - timestamp < IDLE_WINDOW_SECONDS for timestamp in timestamps):
            return False, "claim in filling or submit-clicked changed within 15 minutes"
    return True, None


def _check_log(root: Path, now: float) -> tuple[bool, str | None]:
    path = root / LOG_REL
    try:
        info = path.stat()
    except OSError:
        return False, "linkedin-log.md unreadable"
    if not stat_module.S_ISREG(info.st_mode):
        return False, "linkedin-log.md unreadable"
    try:
        with path.open("rb"):
            pass
    except OSError:
        return False, "linkedin-log.md unreadable"
    if now - info.st_mtime < IDLE_WINDOW_SECONDS:
        return False, "linkedin-log.md changed within 15 minutes"
    return True, None


def idle_snapshot(root: Path) -> tuple[bool, str | None]:
    # `/stats` is read first and the files after it: the live endpoint can take
    # more than 12 seconds, and both conditions are one snapshot.
    stats = _read_stats()
    if not isinstance(stats, dict):
        return False, "/stats unreadable"
    discovering = stats.get("discovering")
    if not isinstance(discovering, bool):
        return False, "/stats discovering unreadable"
    if discovering is not False:
        return False, "/stats discovering"
    now = _now()
    ok, condition = _check_claims(root, now)
    if not ok:
        return False, condition
    ok, condition = _check_log(root, now)
    if not ok:
        return False, condition
    return True, None


def _uv_sync(root: Path) -> bool:
    proc = _run(["uv", "sync", "--locked"], cwd=root)
    return proc.returncode == 0


def _canary(root: Path) -> tuple[bool, str]:
    python_path = root / PROJECT_PYTHON_REL
    canary_path = root / CANARY_REL
    baseline_path = root / CANARY_BASELINE_REL
    if not (python_path.is_file() and canary_path.is_file() and baseline_path.is_file()):
        return False, "intake canary missing file"
    proc = _run(
        [
            str(python_path),
            "-I",
            str(CANARY_REL),
            "--compare",
            str(CANARY_BASELINE_REL),
        ],
        cwd=root,
    )
    if proc.returncode != 0:
        return False, f"intake canary failed (exit {proc.returncode})"
    return True, ""


def _restart_service(root: Path) -> bool:
    proc = _run(["systemctl", "--user", "restart", SERVICE], cwd=root)
    return proc.returncode == 0


def _write_fact(root: Path, commit: str) -> None:
    path = root / FACT_REL
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(commit + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise UnitFailure("write daemon-adopted-sha", commit) from exc


def _notify(root: Path, step: str, commit: str) -> None:
    line = " ".join(f"appliedin-adopt: {step}; commit {commit}".split())
    notify_path = root / NOTIFY_REL
    args = [
        "systemd-run",
        "--user",
        "--unit",
        f"appliedin-adopt-notify-{os.getpid()}",
        "--collect",
        "--setenv=PATH",
        "--working-directory",
        str(root),
        str(notify_path),
        line,
    ]
    # Delivery is best effort: the failure already stays in this unit's journal
    # and the notifier's own unit may retry for hours. Ignore every result.
    _run(args, cwd=root)


def _commit_for_failure(root: Path, fallback: str) -> str:
    try:
        return read_head(root) or fallback or "unknown"
    except GitFailure:
        return fallback or "unknown"


def _idle_limit_failure(root: Path, commit_hint: str, condition: str) -> UnitFailure:
    commit = _commit_for_failure(root, commit_hint)
    return UnitFailure(f"idle window 24h ({condition})", commit)


def _wait_for_idle(
    root: Path,
    deadline: float,
    last_commit: str,
    state: dict[str, str] | None = None,
) -> None:
    last_condition = (state or {}).get("last", "idle conditions not met")
    while True:
        if _now() >= deadline:
            if state is not None:
                state["last"] = last_condition
            raise _idle_limit_failure(root, last_commit, last_condition)
        ok, condition = idle_snapshot(root)
        now = _now()
        if now >= deadline:
            if not ok and condition:
                last_condition = condition
            if state is not None:
                state["last"] = last_condition
            raise _idle_limit_failure(root, last_commit, last_condition)
        if ok:
            return
        last_condition = condition or "idle conditions not met"
        if state is not None:
            state["last"] = last_condition
        _sleep(min(IDLE_RETRY_SECONDS, deadline - now))
        if _now() >= deadline:
            raise _idle_limit_failure(root, last_commit, last_condition)


def _wait_for_health(root: Path, restart_time: float, commit: str) -> None:
    # The previous daemon's heartbeat stays valid for 90 seconds, so an earlier
    # healthy reading is not evidence about the replacement daemon.
    while _now() <= restart_time + HEARTBEAT_WAIT_SECONDS:
        _sleep(restart_time + HEARTBEAT_WAIT_SECONDS + 1.0 - _now())
    while True:
        started = _now()
        elapsed = started - restart_time
        if elapsed <= HEARTBEAT_WAIT_SECONDS:
            _sleep(restart_time + HEARTBEAT_WAIT_SECONDS + 1.0 - started)
            continue
        if elapsed > HEALTH_WINDOW_SECONDS:
            raise UnitFailure("post-restart /stats health", commit)
        stats = _read_stats()
        if isinstance(stats, dict):
            down = stats.get("workers_down")
            if isinstance(down, list) and down == []:
                return
        _sleep(HEALTH_RETRY_SECONDS)


def run_unit(root: Path | None = None) -> int:
    root = Path(root) if root is not None else Path.cwd()
    last_commit = "unknown"
    idle_deadline: float | None = None
    idle_state: dict[str, str] = {"last": "idle conditions not met"}
    try:
        while True:
            try:
                head = read_head(root)
            except GitFailure as exc:
                raise UnitFailure("read git HEAD", last_commit) from exc
            last_commit = head

            if not _uv_sync(root):
                raise UnitFailure("uv sync --locked", head)

            fact = read_fact(root)
            try:
                need_canary = intake_changed(root, head, fact)
            except GitFailure as exc:
                raise UnitFailure("intake diff", head) from exc
            if need_canary:
                ok, step = _canary(root)
                if not ok:
                    raise UnitFailure(step, head)

            if idle_deadline is None:
                idle_deadline = _now() + IDLE_LIMIT_SECONDS
            _wait_for_idle(root, idle_deadline, last_commit, idle_state)

            try:
                new_head = read_head(root)
            except GitFailure as exc:
                raise UnitFailure("read git HEAD", last_commit) from exc
            last_commit = new_head
            try:
                moved = changed_paths(root, head, new_head, STEP3_PATHS)
            except GitFailure as exc:
                raise UnitFailure("step 3 diff", new_head) from exc
            if moved:
                continue
            adopt_commit = new_head

            if not _restart_service(root):
                raise UnitFailure("restart appliedin.service", adopt_commit)
            restart_time = _now()
            _wait_for_health(root, restart_time, adopt_commit)

            _write_fact(root, adopt_commit)
            last_commit = adopt_commit

            try:
                current_head = read_head(root)
            except GitFailure as exc:
                raise UnitFailure("read git HEAD after fact", adopt_commit) from exc
            last_commit = current_head
            try:
                due_again = bool(changed_paths(root, adopt_commit, current_head, RESTART_PATHS))
            except GitFailure as exc:
                raise UnitFailure("post-fact diff", current_head) from exc
            if due_again:
                # A healthy restart and its recorded fact close the pending
                # window; the newer commit gets its own 24-hour idle allowance.
                idle_deadline = None
                idle_state = {"last": "idle conditions not met"}
                continue
            return 0
    except UnitFailure as failure:
        commit = failure.commit
        if commit in ("", "unknown", None):
            commit = _commit_for_failure(root, last_commit)
        _notify(root, failure.step, commit)
        print(
            f"appliedin-adopt: {' '.join(failure.step.split())} failed; commit {commit}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # noqa: BLE001 - any failure must notify and exit nonzero
        commit = _commit_for_failure(root, last_commit)
        step = f"unexpected {type(exc).__name__}"
        _notify(root, step, commit)
        print(f"appliedin-adopt: {step} failed; commit {commit}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    # The unit runs this module directly; it takes no arguments and works in
    # the operator checkout given by its working directory.
    return run_unit(Path.cwd())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
