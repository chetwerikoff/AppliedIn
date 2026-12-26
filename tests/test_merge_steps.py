"""Offline tests for the scripted merge adoption (Issue #489).

Everything external is a stub in a temporary PATH: `uv`, `systemctl`,
`systemd-run`, the project's Python running the canary, `/stats` and the
notifier. Git and all files live only in temporary repositories/directories.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "orch-merge-steps"
HELPER = ROOT / "scripts" / "appliedin_adopt.py"


@pytest.fixture
def adopt_module():
    spec = importlib.util.spec_from_file_location("appliedin_adopt_under_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_exe(path: Path, prefix: str) -> None:
    script = f"""#!/bin/sh
if [ -n "${{{prefix}_MARKER:-}}" ]; then
  {{
    printf 'CALL\\n'
    for arg in "$@"; do printf 'ARG:%s\\n' "$arg"; done
  }} >> "${{{prefix}_MARKER}}"
fi
if [ -n "${{{prefix}_HOOK:-}}" ]; then
  sh -c "${{{prefix}_HOOK}}" >/dev/null 2>&1 || true
fi
exit "${{{prefix}_EXIT:-0}}"
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def _calls(marker: Path) -> list[list[str]]:
    if not marker.exists():
        return []
    calls: list[list[str]] = []
    current: list[str] | None = None
    for line in marker.read_text(encoding="utf-8").splitlines():
        if line == "CALL":
            if current is not None:
                calls.append(current)
            current = []
        elif line.startswith("ARG:") and current is not None:
            current.append(line[4:])
    if current is not None:
        calls.append(current)
    return calls


@pytest.fixture
def stubs(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    markers: dict[str, Path] = {}
    for name, prefix in (
        ("uv", "MERGE_STEPS_UV"),
        ("systemctl", "MERGE_STEPS_SYSTEMCTL"),
        ("systemd-run", "MERGE_STEPS_SYSTEMD_RUN"),
    ):
        _write_exe(bin_dir / name, prefix)
        marker = tmp_path / f"{name}.marker"
        markers[name] = marker
        monkeypatch.setenv(f"{prefix}_MARKER", str(marker))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    return SimpleNamespace(bin=bin_dir, markers=markers)


def _ensure_idle_sources(repo: Path) -> None:
    operator = repo / ".local" / "operator"
    operator.mkdir(parents=True, exist_ok=True)
    (operator / "claims").mkdir(exist_ok=True)
    log = operator / "linkedin-log.md"
    log.write_text("synthetic old row\n", encoding="utf-8")
    # Older than every fake clock used here, so it reads as unchanged for 15m.
    os.utime(log, (1_600_000_000, 1_600_000_000))


def _install_canary(repo: Path, tmp_path: Path, monkeypatch, *, exit_code=0, hook=None) -> Path:
    prefix = "MERGE_STEPS_PY"
    _write_exe(repo / ".venv" / "bin" / "python", prefix)
    marker = tmp_path / "python.marker"
    monkeypatch.setenv(f"{prefix}_MARKER", str(marker))
    monkeypatch.setenv(f"{prefix}_EXIT", str(exit_code))
    if hook is None:
        monkeypatch.delenv(f"{prefix}_HOOK", raising=False)
    else:
        monkeypatch.setenv(f"{prefix}_HOOK", hook)
    _ensure_idle_sources(repo)
    operator = repo / ".local" / "operator"
    (operator / "intake-canary.py").write_text("# synthetic canary stub\n", encoding="utf-8")
    (operator / "intake-canary-baseline.json").write_text("{}\n", encoding="utf-8")
    return marker


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.invalid")
    return path


def _commit(repo: Path, files: dict[str, str], message: str = "synthetic commit") -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "--", *files)
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _write_fact(repo: Path, sha: str) -> Path:
    path = repo / ".local" / "operator" / "daemon-adopted-sha"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sha + "\n", encoding="utf-8")
    return path


def _run_script(script: Path, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(script), *args],
        cwd=cwd,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0, on_sleep=None):
        self.time = float(start)
        self.sleeps: list[float] = []
        self.on_sleep = on_sleep

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.time += seconds
        if self.on_sleep is not None:
            self.on_sleep(seconds)


def _install_clock(monkeypatch, module, clock: FakeClock) -> None:
    monkeypatch.setattr(module, "_now", clock.now)
    monkeypatch.setattr(module, "_sleep", clock.sleep)


def _install_stats(monkeypatch, module, clock, respond):
    calls: list[float] = []

    def read_stats():
        now = clock.now()
        calls.append(now)
        return respond(len(calls) - 1, now)

    monkeypatch.setattr(module, "_read_stats", read_stats)
    return calls


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat().replace("+00:00", "Z")


def _inactive_unit(monkeypatch) -> None:
    monkeypatch.setenv("MERGE_STEPS_SYSTEMCTL_EXIT", "3")


# --- launcher: pre-merge / cleanup / unknown command -------------------------


def test_merge_steps_noop_pre_merge_and_cleanup_change_nothing(tmp_path):
    tree = tmp_path / "merge tree"
    tree.mkdir()
    (tree / "file.txt").write_text("unchanged\n", encoding="utf-8")
    before = {entry.name: entry.read_bytes() for entry in tree.iterdir()}

    for command in ("pre-merge", "cleanup"):
        result = _run_script(LAUNCHER, [command, str(tree)], tmp_path)
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""

    after = {entry.name: entry.read_bytes() for entry in tree.iterdir()}
    assert after == before
    assert _run_script(LAUNCHER, ["unknown-command", str(tree)], tmp_path).returncode != 0


# --- launcher: adopt ---------------------------------------------------------


def test_merge_steps_adopt_no_lock_change_skips_uv_and_noop_restart(stubs, tmp_path):
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n", "src/core.py": "v1\n"})
    new = _commit(repo, {"docs/notes.md": "documentation only\n"})
    _write_fact(repo, old)

    result = _run_script(LAUNCHER, ["adopt", old, new], repo)
    assert result.returncode == 0
    assert _calls(stubs.markers["uv"]) == []
    assert _calls(stubs.markers["systemd-run"]) == []
    assert _calls(stubs.markers["systemctl"]) == []


@pytest.mark.parametrize("lock_path", ["uv.lock", "pyproject.toml"])
def test_merge_steps_adopt_lock_change_runs_uv_sync(stubs, tmp_path, lock_path):
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n"})
    new = _commit(repo, {lock_path: "changed\n"})
    _write_fact(repo, old)

    result = _run_script(LAUNCHER, ["adopt", old, new], repo)
    assert result.returncode == 0
    assert _calls(stubs.markers["uv"]) == [["sync", "--locked"]]
    assert _calls(stubs.markers["systemd-run"]) == []


def test_merge_steps_adopt_lock_failure_fails_step_without_unit(stubs, tmp_path, monkeypatch):
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n", "src/core.py": "v1\n"})
    new = _commit(repo, {"uv.lock": "changed\n", "src/core.py": "v2\n"})
    _write_fact(repo, old)
    monkeypatch.setenv("MERGE_STEPS_UV_EXIT", "1")
    _inactive_unit(monkeypatch)

    result = _run_script(LAUNCHER, ["adopt", old, new], repo)
    assert result.returncode != 0
    assert _calls(stubs.markers["uv"]) == [["sync", "--locked"]]
    assert _calls(stubs.markers["systemd-run"]) == []


def test_merge_steps_adopt_detached_unit_returns_without_waiting(stubs, tmp_path, monkeypatch):
    repo = _repo(tmp_path / "operator")
    helper = repo / "scripts" / "appliedin_adopt.py"
    helper.parent.mkdir(parents=True)
    helper.write_text("# operator checkout helper placeholder\n", encoding="utf-8")
    old = _commit(repo, {"README.md": "base\n", "src/core.py": "v1\n"})
    new = _commit(repo, {"src/core.py": "v2\n"})
    _write_fact(repo, old)
    _inactive_unit(monkeypatch)

    result = _run_script(LAUNCHER, ["adopt", old, new], repo)
    assert result.returncode == 0

    started = _calls(stubs.markers["systemd-run"])
    assert len(started) == 1
    args = started[0]
    assert args[0:4] == ["--user", "--unit", "appliedin-adopt", "--collect"]
    assert "--service-type=exec" in args
    assert "--setenv=PATH" in args
    assert "--wait" not in args and "--pipe" not in args
    workdir = args.index("--working-directory")
    assert args[workdir + 1] == str(repo)
    assert args[-1] == str(helper)
    # Only the active check before the start; nothing waits on the unit after.
    assert _calls(stubs.markers["systemctl"]) == [
        ["--user", "is-active", "--quiet", "appliedin-adopt"]
    ]


def test_merge_steps_adopt_temporary_launcher_uses_operator_checkout_path(
    stubs, tmp_path, monkeypatch
):
    repo = _repo(tmp_path / "operator checkout")
    helper = repo / "scripts" / "appliedin_adopt.py"
    helper.parent.mkdir(parents=True)
    helper.write_text("# operator checkout helper\n", encoding="utf-8")
    old = _commit(repo, {"README.md": "base\n", "src/core.py": "v1\n"})
    new = _commit(repo, {"src/core.py": "v2\n"})
    _write_fact(repo, old)
    _inactive_unit(monkeypatch)

    temporary = tmp_path / "temporary checkout"
    temp_launcher = temporary / "scripts" / "orch-merge-steps"
    temp_launcher.parent.mkdir(parents=True)
    shutil.copy2(LAUNCHER, temp_launcher)
    temp_launcher.chmod(0o755)

    result = _run_script(temp_launcher, ["adopt", old, new], repo)
    assert result.returncode == 0
    args = _calls(stubs.markers["systemd-run"])[0]
    assert args[-1] == str(helper)
    assert all(str(temporary) not in arg for arg in args)


def test_merge_steps_adopt_active_unit_starts_nothing(stubs, tmp_path, monkeypatch):
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n", "src/core.py": "v1\n"})
    new = _commit(repo, {"src/core.py": "v2\n"})
    _write_fact(repo, old)
    monkeypatch.setenv("MERGE_STEPS_SYSTEMCTL_EXIT", "0")

    result = _run_script(LAUNCHER, ["adopt", old, new], repo)
    assert result.returncode == 0
    assert _calls(stubs.markers["systemctl"]) == [
        ["--user", "is-active", "--quiet", "appliedin-adopt"]
    ]
    assert _calls(stubs.markers["systemd-run"]) == []


def test_merge_steps_adopt_failed_systemd_run_fails_step(stubs, tmp_path, monkeypatch):
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n", "src/core.py": "v1\n"})
    new = _commit(repo, {"src/core.py": "v2\n"})
    _write_fact(repo, old)
    _inactive_unit(monkeypatch)
    monkeypatch.setenv("MERGE_STEPS_SYSTEMD_RUN_EXIT", "1")

    result = _run_script(LAUNCHER, ["adopt", old, new], repo)
    assert result.returncode != 0
    started = _calls(stubs.markers["systemd-run"])
    assert len(started) == 1
    assert "--service-type=exec" in started[0]


@pytest.mark.parametrize("fact_kind", ["missing", "bad-commit", "empty", "directory"])
def test_merge_steps_unknown_running_commit_starts_unit(stubs, tmp_path, monkeypatch, fact_kind):
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n"})
    new = _commit(repo, {"docs/notes.md": "documentation only\n"})
    if fact_kind == "directory":
        (repo / ".local" / "operator" / "daemon-adopted-sha").mkdir(parents=True)
    elif fact_kind == "empty":
        _write_fact(repo, "")
    elif fact_kind == "bad-commit":
        _write_fact(repo, "f" * 40)
    _inactive_unit(monkeypatch)

    result = _run_script(LAUNCHER, ["adopt", old, new], repo)
    assert result.returncode == 0
    assert len(_calls(stubs.markers["systemd-run"])) == 1


def test_merge_steps_failed_first_adoption_keeps_later_merges_due(stubs, tmp_path, monkeypatch):
    repo = _repo(tmp_path / "operator")
    base = _commit(repo, {"README.md": "base\n", "src/core.py": "v1\n"})
    intake = _commit(repo, {"src/server.py": "v1\n"})
    docs = _commit(repo, {"docs/notes.md": "documentation only\n"})
    _write_fact(repo, base)
    _inactive_unit(monkeypatch)

    # The first adoption failed before writing the fact; the fact still names
    # `base`, so the intake change remains inside the next range even though
    # the later merge is docs-only.
    result = _run_script(LAUNCHER, ["adopt", intake, docs], repo)
    assert result.returncode == 0
    assert len(_calls(stubs.markers["systemd-run"])) == 1

    unrelated = _commit(repo, {"src/other.py": "new code\n"})
    result = _run_script(LAUNCHER, ["adopt", docs, unrelated], repo)
    assert result.returncode == 0
    assert len(_calls(stubs.markers["systemd-run"])) == 2
    assert (repo / ".local" / "operator" / "daemon-adopted-sha").read_text().strip() == base


# --- unit helper: idle snapshot fixtures -------------------------------------


NOW = 1_800_000_000.0


def _idle_root(tmp_path: Path) -> Path:
    root = tmp_path / "idle-root"
    _ensure_idle_sources(root)
    return root


@pytest.mark.parametrize(
    "claim,expected",
    [
        (
            {"state": "filling", "at": NOW - 60, "board": "greenhouse"},
            False,
        ),
        (
            {"state": "filling", "at": NOW - 2000, "reopened_at": NOW - 60},
            False,
        ),
        (
            {"state": "submit-clicked", "at": NOW - 60, "submit_clicked": True},
            False,
        ),
        (
            {"state": "filling", "at": NOW - 2000, "reopened_at": NOW - 2000},
            True,
        ),
        (
            {"state": "submit-clicked", "at": NOW - 2000, "reopened_at": NOW - 2000},
            True,
        ),
        pytest.param(
            {"state": "filling", "at": NOW - 5000, "board": "linkedin"},
            False,
            id="linkedin-filled-83-minutes-ago",
        ),
        pytest.param(
            {"state": "filling", "at": NOW - 11 * 24 * 60 * 60, "board": "linkedin"},
            True,
            id="linkedin-filled-11-days-ago",
        ),
        pytest.param(
            {"state": "filling", "at": NOW - 30 * 60, "ats": "linkedin"},
            False,
            id="linkedin-filled-30-minutes-ago",
        ),
        pytest.param(
            {"state": "filling", "at": NOW - 90 * 60, "site": "linkedin"},
            False,
            id="linkedin-filled-90-minutes-ago",
        ),
        pytest.param(
            {
                "state": "filling",
                "at": NOW - 11 * 24 * 60 * 60,
                "reopened_at": NOW - 30 * 60,
                "board": "linkedin",
            },
            False,
            id="linkedin-reopened-within-2-hours",
        ),
        pytest.param(
            {
                "state": "filling",
                "at": NOW - 11 * 24 * 60 * 60,
                "reopened_at": "not-a-timestamp",
                "board": "linkedin",
            },
            False,
            id="linkedin-unreadable-reopened-at",
        ),
        pytest.param(
            {
                "pk": "example-co#candidate",
                "board": "linkedin",
                "agent_pid": "4242",
                "state": "filling",
                "started_at": NOW - 30 * 60,
                "submit_clicked": False,
            },
            False,
            id="precheck-started-linkedin-30-minutes-ago",
        ),
        pytest.param(
            {
                "pk": "example-co#candidate",
                "board": "linkedin",
                "agent_pid": "4242",
                "state": "filling",
                "started_at": NOW - 11 * 24 * 60 * 60,
                "submit_clicked": False,
            },
            True,
            id="precheck-started-linkedin-11-days-ago",
        ),
        pytest.param(
            {
                "pk": "example-co#candidate",
                "board": "linkedin",
                "agent_pid": "4242",
                "state": "filling",
                "started_at": NOW - 11 * 24 * 60 * 60,
                "submit_clicked": False,
                "previous_submit_clicked_at": NOW - 12 * 24 * 60 * 60,
                "submit_click_attempted_before_reopen": True,
                "reopen_not_sent_confirmed": True,
                "reopen_not_sent_confirmed_at": NOW - 30 * 60,
            },
            False,
            id="precheck-reopened-linkedin-30-minutes-ago",
        ),
        pytest.param(
            {
                "pk": "example-co#candidate",
                "board": "linkedin",
                "agent_pid": "4242",
                "state": "filling",
                "started_at": NOW - 11 * 24 * 60 * 60,
                "submit_clicked": False,
                "previous_submit_clicked_at": NOW - 12 * 24 * 60 * 60,
                "submit_click_attempted_before_reopen": True,
                "reopen_not_sent_confirmed": True,
                "reopen_not_sent_confirmed_at": NOW - 11 * 24 * 60 * 60,
            },
            True,
            id="precheck-reopened-linkedin-old",
        ),
        pytest.param(
            {"state": "closed-by-lead", "at": NOW - 60},
            True,
            id="closed-by-lead-is-settled",
        ),
        pytest.param(
            {"state": "closed-by-lead", "at": NOW - 11 * 24 * 60 * 60},
            True,
            id="closed-by-lead-old-is-settled",
        ),
        pytest.param(
            {"state": "filling", "at": NOW - 5000, "ats": "linkedin"},
            False,
            id="linkedin-ats-filled-83-minutes-ago",
        ),
        pytest.param(
            {"state": "recorded", "at": NOW - 60},
            True,
            id="recorded-is-settled",
        ),
        (
            {"state": "filling", "at": "not-a-timestamp"},
            False,
        ),
        (
            {"state": "filling"},
            False,
        ),
        (
            {"at": NOW - 2000},
            False,
        ),
        (
            {"state": "other", "at": NOW - 2000},
            False,
        ),
    ],
)
def test_merge_steps_idle_snapshot_claim_cases(
    adopt_module, tmp_path, monkeypatch, claim, expected
):
    root = _idle_root(tmp_path)
    claims = root / ".local" / "operator" / "claims"
    payload = dict(claim)
    for field in (
        "at",
        "reopened_at",
        "started_at",
        "reopen_not_sent_confirmed_at",
        "previous_submit_clicked_at",
    ):
        if isinstance(payload.get(field), (int, float)):
            payload[field] = _iso(payload[field])
    (claims / "claim.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(adopt_module, "_read_stats", lambda: {"discovering": False})
    monkeypatch.setattr(adopt_module, "_now", lambda: NOW)

    ok, condition = adopt_module.idle_snapshot(root)
    assert ok is expected
    if not expected:
        assert condition and "http://" not in condition


def test_merge_steps_idle_snapshot_unreadable_claim_is_not_idle(
    adopt_module, tmp_path, monkeypatch
):
    root = _idle_root(tmp_path)
    claims = root / ".local" / "operator" / "claims"
    (claims / "broken.json").mkdir()
    monkeypatch.setattr(adopt_module, "_read_stats", lambda: {"discovering": False})
    monkeypatch.setattr(adopt_module, "_now", lambda: NOW)

    ok, condition = adopt_module.idle_snapshot(root)
    assert ok is False
    assert "claim" in condition


@pytest.mark.parametrize(
    "case,expected",
    [
        ("missing", False),
        ("recent", False),
        ("old", True),
        ("directory", False),
    ],
)
def test_merge_steps_idle_snapshot_linkedin_log_cases(
    adopt_module, tmp_path, monkeypatch, case, expected
):
    root = _idle_root(tmp_path)
    log = root / ".local" / "operator" / "linkedin-log.md"
    if case == "missing":
        log.unlink()
    elif case == "recent":
        log.write_text("synthetic row\n", encoding="utf-8")
        os.utime(log, (NOW - 60, NOW - 60))
    elif case == "old":
        log.write_text("synthetic row\n", encoding="utf-8")
        os.utime(log, (NOW - 2000, NOW - 2000))
    elif case == "directory":
        log.unlink()
        log.mkdir()
    monkeypatch.setattr(adopt_module, "_read_stats", lambda: {"discovering": False})
    monkeypatch.setattr(adopt_module, "_now", lambda: NOW)

    ok, condition = adopt_module.idle_snapshot(root)
    assert ok is expected
    if not expected:
        assert "linkedin-log" in condition


def test_merge_steps_idle_snapshot_missing_sources_are_not_idle(
    adopt_module, tmp_path, monkeypatch
):
    root = tmp_path / "idle-sources"
    operator = root / ".local" / "operator"
    claims = operator / "claims"
    log = operator / "linkedin-log.md"
    monkeypatch.setattr(adopt_module, "_read_stats", lambda: {"discovering": False})
    monkeypatch.setattr(adopt_module, "_now", lambda: NOW)

    # Empty readable claims and an old readable log are idle.
    _ensure_idle_sources(root)
    assert adopt_module.idle_snapshot(root) == (True, None)

    # A missing claims directory is not an empty readable directory.
    claims.rmdir()
    ok, condition = adopt_module.idle_snapshot(root)
    assert ok is False and "claim store" in condition

    # Recreate claims, then remove the log: absence is unreadable, not idle.
    claims.mkdir()
    log.unlink()
    ok, condition = adopt_module.idle_snapshot(root)
    assert ok is False and "linkedin-log" in condition


@pytest.mark.parametrize(
    "stats,expected",
    [
        (None, False),
        ({}, False),
        ({"discovering": True, "scan_active": []}, False),
        ({"discovering": "false"}, False),
        ({"discovering": False, "scan_active": []}, True),
        ({"discovering": False, "scan_active": ["some-company"]}, True),
    ],
)
def test_merge_steps_idle_snapshot_stats_cases(
    adopt_module, tmp_path, monkeypatch, stats, expected
):
    root = _idle_root(tmp_path)
    monkeypatch.setattr(adopt_module, "_read_stats", lambda: stats)
    monkeypatch.setattr(adopt_module, "_now", lambda: NOW)

    ok, condition = adopt_module.idle_snapshot(root)
    assert ok is expected
    if not expected:
        assert "stats" in condition


def test_merge_steps_stats_uses_60_second_timeout(adopt_module, monkeypatch):
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"discovering": false}'

    def fake_urlopen(url, timeout=None):
        captured["url"] = url
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(adopt_module.urllib.request, "urlopen", fake_urlopen)
    assert adopt_module._read_stats() == {"discovering": False}
    assert captured["timeout"] == 60
    assert captured["url"].endswith("/stats")


# --- unit helper: failures and the restart gate ------------------------------


def _unit_repo(tmp_path, files_by_commit):
    repo = _repo(tmp_path / "operator")
    commits = []
    for files in files_by_commit:
        commits.append(_commit(repo, files))
    _ensure_idle_sources(repo)
    return repo, commits


def test_merge_steps_unit_clean_adoption_writes_fact_after_healthy_restart(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/core.py": "v1\n"},
            {"src/core.py": "v2\n"},
        ],
    )
    fact = _write_fact(repo, old)
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)
    stats = _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: {"discovering": False, "workers_down": []},
    )

    assert adopt_module.run_unit(repo) == 0
    assert _calls(stubs.markers["uv"]) == [["sync", "--locked"]]
    assert _calls(stubs.markers["systemctl"]) == [["--user", "restart", "appliedin.service"]]
    assert _calls(stubs.markers["systemd-run"]) == []
    assert fact.read_text().strip() == new
    assert stats[0] == clock.time - 91
    assert stats[-1] > stats[0] + 90


def test_merge_steps_old_heartbeat_is_not_accepted_before_90_seconds(
    adopt_module, tmp_path, monkeypatch
):
    clock = FakeClock(start=1000.0)
    _install_clock(monkeypatch, adopt_module, clock)
    calls = _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: {"workers_down": []},
    )

    adopt_module._wait_for_health(tmp_path, 1000.0, "a" * 40)
    assert calls
    assert all(started - 1000.0 > 90 for started in calls)


def test_merge_steps_unit_health_failure_times_out_without_fact(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/core.py": "v1\n"},
            {"src/core.py": "v2\n"},
        ],
    )
    fact = _write_fact(repo, old)
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)
    stats = _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: {"discovering": False} if idx == 0 else {"workers_down": ["daemon"]},
    )

    assert adopt_module.run_unit(repo) == 1
    assert len(stats) > 2
    assert all(started - stats[0] > 90 and started - stats[0] <= 300 for started in stats[1:])
    assert _calls(stubs.markers["systemctl"]) == [["--user", "restart", "appliedin.service"]]
    started = _calls(stubs.markers["systemd-run"])
    assert len(started) == 1
    assert str(repo / ".local" / "operator" / "notify_lead.sh") in started[0]
    assert "health" in started[0][-1] and new in started[0][-1]
    assert fact.read_text().strip() == old


def test_merge_steps_unit_health_retries_until_healthy_before_fact(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/core.py": "v1\n"},
            {"src/core.py": "v2\n"},
        ],
    )
    fact = _write_fact(repo, old)
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)

    def respond(idx, t):
        if idx == 0:
            return {"discovering": False}
        if idx == 1:
            assert fact.read_text().strip() == old
            return {"workers_down": ["daemon"]}
        assert fact.read_text().strip() == old
        return {"workers_down": []}

    stats = _install_stats(monkeypatch, adopt_module, clock, respond)
    assert adopt_module.run_unit(repo) == 0
    assert len(stats) == 3
    assert fact.read_text().strip() == new


def test_merge_steps_unit_uv_failure_blocks_restart_and_notifies(
    adopt_module, stubs, tmp_path, monkeypatch, capsys
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/core.py": "v1\n"},
            {"src/core.py": "v2\n"},
        ],
    )
    fact = _write_fact(repo, old)
    monkeypatch.setenv("MERGE_STEPS_UV_EXIT", "1")

    assert adopt_module.run_unit(repo) == 1
    assert _calls(stubs.markers["uv"]) == [["sync", "--locked"]]
    assert _calls(stubs.markers["systemctl"]) == []
    started = _calls(stubs.markers["systemd-run"])
    assert len(started) == 1
    args = started[0]
    assert "--setenv=PATH" in args
    assert args[args.index("--unit") + 1] != "appliedin-adopt"
    assert str(repo / ".local" / "operator" / "notify_lead.sh") in args
    assert "uv sync --locked" in args[-1] and new in args[-1]
    assert "\n" not in args[-1]
    assert fact.read_text().strip() == old
    output = capsys.readouterr()
    assert "http://" not in output.out + output.err


@pytest.mark.parametrize("exit_code", [1, 2])
def test_merge_steps_unit_canary_failure_blocks_restart(
    adopt_module, stubs, tmp_path, monkeypatch, exit_code
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/server.py": "v1\n"},
            {"src/server.py": "v2\n"},
        ],
    )
    fact = _write_fact(repo, old)
    marker = _install_canary(repo, tmp_path, monkeypatch, exit_code=exit_code)

    assert adopt_module.run_unit(repo) == 1
    assert _calls(stubs.markers["uv"]) == [["sync", "--locked"]]
    canary_calls = _calls(marker)
    assert len(canary_calls) == 1
    assert canary_calls[0] == [
        "-I",
        ".local/operator/intake-canary.py",
        "--compare",
        ".local/operator/intake-canary-baseline.json",
    ]
    assert _calls(stubs.markers["systemctl"]) == []
    started = _calls(stubs.markers["systemd-run"])
    assert len(started) == 1
    assert "canary" in started[0][-1] and new in started[0][-1]
    assert fact.read_text().strip() == old


@pytest.mark.parametrize("missing", ["python", "canary", "baseline"])
def test_merge_steps_unit_missing_canary_file_blocks_restart(
    adopt_module, stubs, tmp_path, monkeypatch, missing
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/server.py": "v1\n"},
            {"src/server.py": "v2\n"},
        ],
    )
    fact = _write_fact(repo, old)
    marker = _install_canary(repo, tmp_path, monkeypatch)
    operator = repo / ".local" / "operator"
    if missing == "python":
        (repo / ".venv" / "bin" / "python").unlink()
    elif missing == "canary":
        (operator / "intake-canary.py").unlink()
    else:
        (operator / "intake-canary-baseline.json").unlink()

    assert adopt_module.run_unit(repo) == 1
    assert _calls(marker) == []
    assert _calls(stubs.markers["systemctl"]) == []
    started = _calls(stubs.markers["systemd-run"])
    assert len(started) == 1
    assert "canary" in started[0][-1] and new in started[0][-1]
    assert fact.read_text().strip() == old


def test_merge_steps_unit_skips_canary_for_non_intake_change(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/core.py": "v1\n"},
            {"src/core.py": "v2\n"},
        ],
    )
    fact = _write_fact(repo, old)
    marker = _install_canary(repo, tmp_path, monkeypatch)
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)
    _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: {"discovering": False, "workers_down": []},
    )

    assert adopt_module.run_unit(repo) == 0
    assert _calls(marker) == []
    assert fact.read_text().strip() == new


@pytest.mark.parametrize("fact_kind", ["missing", "bad-commit", "empty", "invalid-encoding"])
def test_merge_steps_unit_unknown_running_commit_runs_canary(
    adopt_module, stubs, tmp_path, monkeypatch, fact_kind
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/core.py": "v1\n"},
            {"src/core.py": "v2\n"},
        ],
    )
    fact = repo / ".local" / "operator" / "daemon-adopted-sha"
    if fact_kind == "empty":
        _write_fact(repo, "")
    elif fact_kind == "bad-commit":
        _write_fact(repo, "e" * 40)
    elif fact_kind == "invalid-encoding":
        fact.parent.mkdir(parents=True, exist_ok=True)
        fact.write_bytes(b"\xff\xfe\x00")
    marker = _install_canary(repo, tmp_path, monkeypatch)
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)
    _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: {"discovering": False, "workers_down": []},
    )

    assert adopt_module.run_unit(repo) == 0
    assert len(_calls(marker)) == 1
    assert fact.read_text().strip() == new


def test_merge_steps_failed_first_adoption_intake_still_runs_canary(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo, (old, intake, docs) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/server.py": "v1\n"},
            {"src/server.py": "v2\n"},
            {"docs/notes.md": "documentation only\n"},
        ],
    )
    _write_fact(repo, old)
    marker = _install_canary(repo, tmp_path, monkeypatch)
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)
    _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, data: {"discovering": False, "workers_down": []},
    )

    # HEAD is the docs-only merge, but the fact still names `old`, so the
    # intake change from the failed adoption is still in range.
    assert _git(repo, "rev-parse", "HEAD") == docs
    assert adopt_module.run_unit(repo) == 0
    assert len(_calls(marker)) == 1


def test_merge_steps_busy_window_waits_until_claim_is_old(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/core.py": "v1\n"},
            {"src/core.py": "v2\n"},
        ],
    )
    fact = _write_fact(repo, old)
    clock = FakeClock(start=1_700_000_000.0)
    _install_clock(monkeypatch, adopt_module, clock)
    claims = repo / ".local" / "operator" / "claims"
    claims.mkdir(exist_ok=True)
    (claims / "one.json").write_text(
        json.dumps(
            {
                "state": "filling",
                "board": "greenhouse",
                "at": _iso(clock.now()),
            }
        ),
        encoding="utf-8",
    )
    _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: {"discovering": False, "workers_down": []},
    )

    assert adopt_module.run_unit(repo) == 0
    assert _calls(stubs.markers["systemctl"]) == [["--user", "restart", "appliedin.service"]]
    assert fact.read_text().strip() == new
    # 15 failed minute-spaced readings while the claim is young, then the
    # restart and the 90-second-old heartbeat wait before the fact is written.
    assert clock.time == pytest.approx(1_700_000_000.0 + 900 + 91)


def test_merge_steps_lock_change_during_the_wait_reruns_uv(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n", "src/core.py": "v1\n", "uv.lock": "a\n"})
    start = _commit(repo, {"src/core.py": "v2\n"})
    later = _commit(repo, {"uv.lock": "b\n"})
    _git(repo, "reset", "--hard", "-q", start)
    fact = _write_fact(repo, old)
    _ensure_idle_sources(repo)
    clock = FakeClock()
    changed = {"done": False}

    def on_sleep(seconds):
        if not changed["done"]:
            changed["done"] = True
            _git(repo, "reset", "--hard", "-q", later)

    clock.on_sleep = on_sleep
    _install_clock(monkeypatch, adopt_module, clock)
    _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: (
            {"discovering": True} if idx == 0 else {"discovering": False, "workers_down": []}
        ),
    )

    assert adopt_module.run_unit(repo) == 0
    assert _calls(stubs.markers["uv"]) == [["sync", "--locked"], ["sync", "--locked"]]
    assert _calls(stubs.markers["systemctl"]) == [["--user", "restart", "appliedin.service"]]
    assert fact.read_text().strip() == later


def test_merge_steps_merge_during_the_wait_intake_makes_canary_run_again(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n", "src/server.py": "v1\n"})
    start = _commit(repo, {"src/server.py": "v2\n"})
    later = _commit(repo, {"src/server.py": "v3\n"})
    _git(repo, "reset", "--hard", "-q", start)
    fact = _write_fact(repo, old)
    canary_marker = _install_canary(repo, tmp_path, monkeypatch)
    clock = FakeClock()
    changed = {"done": False}

    def on_sleep(seconds):
        if not changed["done"]:
            changed["done"] = True
            _git(repo, "reset", "--hard", "-q", later)

    clock.on_sleep = on_sleep
    _install_clock(monkeypatch, adopt_module, clock)
    _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: (
            {"discovering": True} if idx == 0 else {"discovering": False, "workers_down": []}
        ),
    )

    assert adopt_module.run_unit(repo) == 0
    assert len(_calls(stubs.markers["uv"])) == 2
    assert len(_calls(canary_marker)) == 2
    assert _calls(stubs.markers["systemctl"]) == [["--user", "restart", "appliedin.service"]]
    assert fact.read_text().strip() == later


def test_merge_steps_merge_during_canary_repeats_canary(adopt_module, stubs, tmp_path, monkeypatch):
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n", "src/server.py": "v1\n"})
    start = _commit(repo, {"src/server.py": "v2\n"})
    later = _commit(repo, {"src/server.py": "v3\n"})
    _git(repo, "reset", "--hard", "-q", start)
    fact = _write_fact(repo, old)
    hook = f"git -C {shlex.quote(str(repo))} reset --hard -q {later}"
    canary_marker = _install_canary(repo, tmp_path, monkeypatch, hook=hook)
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)
    _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: {"discovering": False, "workers_down": []},
    )

    assert adopt_module.run_unit(repo) == 0
    assert len(_calls(stubs.markers["uv"])) == 2
    assert len(_calls(canary_marker)) == 2
    assert _calls(stubs.markers["systemctl"]) == [["--user", "restart", "appliedin.service"]]
    assert fact.read_text().strip() == later


def test_merge_steps_merge_during_restart_is_handled_next(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n", "src/core.py": "v1\n"})
    start = _commit(repo, {"src/core.py": "v2\n"})
    later = _commit(repo, {"src/tools/jd.py": "v2\n"})
    _git(repo, "reset", "--hard", "-q", start)
    fact = _write_fact(repo, old)
    canary_marker = _install_canary(repo, tmp_path, monkeypatch)
    hook = f"git -C {shlex.quote(str(repo))} reset --hard -q {later}"
    monkeypatch.setenv("MERGE_STEPS_SYSTEMCTL_HOOK", hook)
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)
    _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: {"discovering": False, "workers_down": []},
    )
    writes: list[str] = []
    original_write = adopt_module._write_fact

    def record_write(root, commit):
        writes.append(commit)
        original_write(root, commit)

    monkeypatch.setattr(adopt_module, "_write_fact", record_write)

    assert adopt_module.run_unit(repo) == 0
    assert len(_calls(stubs.markers["uv"])) == 2
    assert len(_calls(canary_marker)) == 1
    assert len(_calls(stubs.markers["systemctl"])) == 2
    assert writes == [start, later]
    assert fact.read_text().strip() == later


def test_merge_steps_late_idle_resets_after_healthy_restart_fact(
    adopt_module, stubs, tmp_path, monkeypatch
):
    monkeypatch.setattr(adopt_module, "IDLE_LIMIT_SECONDS", 300)
    repo = _repo(tmp_path / "operator")
    old = _commit(repo, {"README.md": "base\n", "src/core.py": "v1\n"})
    start = _commit(repo, {"src/core.py": "v2\n"})
    later = _commit(repo, {"src/tools/jd.py": "v2\n"})
    _git(repo, "reset", "--hard", "-q", start)
    fact = _write_fact(repo, old)
    canary_marker = _install_canary(repo, tmp_path, monkeypatch)
    hook = f"git -C {shlex.quote(str(repo))} reset --hard -q {later}"
    monkeypatch.setenv("MERGE_STEPS_SYSTEMCTL_HOOK", hook)
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)
    _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: (
            {"discovering": True} if idx < 4 else {"discovering": False, "workers_down": []}
        ),
    )
    writes: list[str] = []
    original_write = adopt_module._write_fact

    def record_write(root, commit):
        writes.append(commit)
        original_write(root, commit)

    monkeypatch.setattr(adopt_module, "_write_fact", record_write)

    assert adopt_module.run_unit(repo) == 0
    # The first idle wait opened at t=240 of a 300s allowance and the 91s
    # health wait crossed it; recording `start` closed that window, so the
    # newer commit still gets a full timeout and a fresh idle reading.
    assert clock.time == pytest.approx(1_700_000_000.0 + 240 + 91 + 91)
    assert len(_calls(stubs.markers["uv"])) == 2
    assert len(_calls(canary_marker)) == 1
    assert len(_calls(stubs.markers["systemctl"])) == 2
    assert writes == [start, later]
    assert fact.read_text().strip() == later


def test_merge_steps_unit_restart_failure_notifies_without_fact(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/core.py": "v1\n"},
            {"src/core.py": "v2\n"},
        ],
    )
    fact = _write_fact(repo, old)
    monkeypatch.setenv("MERGE_STEPS_SYSTEMCTL_EXIT", "1")
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)
    stats = _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: {"discovering": False, "workers_down": []},
    )

    assert adopt_module.run_unit(repo) == 1
    assert len(stats) == 1
    started = _calls(stubs.markers["systemd-run"])
    assert len(started) == 1
    assert "restart" in started[0][-1] and new in started[0][-1]
    assert fact.read_text().strip() == old


def test_merge_steps_unit_idle_24h_limit_notifies_last_condition(
    adopt_module, stubs, tmp_path, monkeypatch
):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/core.py": "v1\n"},
            {"src/core.py": "v2\n"},
        ],
    )
    fact = _write_fact(repo, old)
    clock = FakeClock()
    _install_clock(monkeypatch, adopt_module, clock)
    stats = _install_stats(
        monkeypatch,
        adopt_module,
        clock,
        lambda idx, t: {"discovering": True},
    )

    assert adopt_module.run_unit(repo) == 1
    assert clock.time == pytest.approx(1_700_000_000.0 + 24 * 60 * 60)
    assert len(stats) == 1440
    assert _calls(stubs.markers["systemctl"]) == []
    started = _calls(stubs.markers["systemd-run"])
    assert len(started) == 1
    assert "discovering" in started[0][-1] and new in started[0][-1]
    assert fact.read_text().strip() == old


def test_merge_steps_idle_limit_names_last_failing_condition(adopt_module, tmp_path, monkeypatch):
    clock = FakeClock(start=0.0)
    _install_clock(monkeypatch, adopt_module, clock)
    sequence = iter(
        [
            (False, "/stats discovering"),
            (False, "linkedin-log.md changed within 15 minutes"),
            (False, "linkedin-log.md changed within 15 minutes"),
        ]
    )
    monkeypatch.setattr(
        adopt_module,
        "idle_snapshot",
        lambda root: next(sequence, (False, "linkedin-log.md changed within 15 minutes")),
    )

    with pytest.raises(adopt_module.UnitFailure) as error:
        adopt_module._wait_for_idle(tmp_path, 120.0, "a" * 40)
    assert "linkedin-log.md" in error.value.step
    assert error.value.commit == "a" * 40
    assert clock.time == pytest.approx(120.0)


def test_merge_steps_notifier_failure_keeps_exit_code(adopt_module, stubs, tmp_path, monkeypatch):
    repo, (old, new) = _unit_repo(
        tmp_path,
        [
            {"README.md": "base\n", "src/core.py": "v1\n"},
            {"src/core.py": "v2\n"},
        ],
    )
    _write_fact(repo, old)
    monkeypatch.setenv("MERGE_STEPS_UV_EXIT", "1")
    monkeypatch.setenv("MERGE_STEPS_SYSTEMD_RUN_EXIT", "1")
    started = time.monotonic()

    assert adopt_module.run_unit(repo) == 1
    assert time.monotonic() - started < 5
    assert len(_calls(stubs.markers["systemd-run"])) == 1
