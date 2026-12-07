"""Daemon-PID shutdown regressions use only faked signals, clock and server."""
import json
import signal
import subprocess
import threading
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import cli
import daemon


def _fake_pidfd(monkeypatch, signals, identity, *, on_open=None, on_signal=None):
    bindings = {}
    closed = []

    def open_pidfd(pid, flags=0):
        assert pid > 1 and flags == 0
        bindings[73] = identity(pid)
        if on_open:
            on_open()
        return 73

    def send(pidfd, sig):
        if on_signal:
            on_signal(sig)
        signals.append((bindings[pidfd], sig))

    monkeypatch.setattr(cli.os, "pidfd_open", open_pidfd, raising=False)
    monkeypatch.setattr(cli.signal, "pidfd_send_signal", send, raising=False)
    monkeypatch.setattr(cli.os, "close", closed.append)
    return closed


class SelfExit(BaseException):
    pass


def test_uvicorn_sigterm_exits_process_even_with_unfinished_executor(monkeypatch):
    # Running the actual Python interpreter's shutdown would join the executor.
    # The supervised Uvicorn signal path must explicitly exit before atexit.
    events = []

    class Config:
        def __init__(self, app, **kwargs):
            events.append(("config", kwargs))

    class Server:
        def __init__(self, config):
            self.config = config

        def handle_exit(self, sig, frame):
            events.append(("signal", sig))

        def run(self):
            self.handle_exit(signal.SIGTERM, None)
            events.append("server-returned")

    monkeypatch.setitem(sys.modules, "uvicorn",
                        SimpleNamespace(Config=Config, Server=Server))
    monkeypatch.setitem(sys.modules, "server",
                        SimpleNamespace(create_app=lambda: object(),
                                        _recover_stuck=lambda settings: events.append("recovered")))
    monkeypatch.setattr("core.config.get_settings", lambda: object())
    monkeypatch.setattr(daemon, "_shutdown_watchdog", lambda *a, **kw: None)

    def exit_process(code):
        events.append(("exit", code))
        raise SelfExit()

    monkeypatch.setattr(daemon.os, "_exit", exit_process)
    stopping = threading.Event()
    with pytest.raises(SelfExit):
        daemon._serve_http(9911, stop_event=stopping)
    assert stopping.is_set()
    assert events[0] == "recovered"
    assert ("signal", signal.SIGTERM) in events
    assert ("exit", 0) in events
    assert events.index("server-returned") < events.index(("exit", 0))


@pytest.mark.parametrize("blocked", [False, True], ids=["idle", "blocked-executor"])
def test_sigterm_deadline_watchdog_bounded_for_idle_and_blocked_work(blocked, monkeypatch):
    waits = []

    class Requested:
        def wait(self, timeout=None):
            waits.append(("requested", timeout))
            return True

    class Finished:
        def wait(self, timeout=None):
            waits.append(("finished", timeout))
            return not blocked

    exits = []

    def fake_exit(code):
        exits.append(code)
        raise SelfExit()

    monkeypatch.setattr(daemon.os, "_exit", fake_exit)
    if blocked:
        with pytest.raises(SelfExit):
            daemon._shutdown_watchdog(Requested(), Finished())
        assert exits == [0]
    else:
        daemon._shutdown_watchdog(Requested(), Finished())
        assert exits == []
    assert waits == [("requested", None), ("finished", daemon._SHUTDOWN_GRACE_S)]
    assert waits[-1][1] < 10.0


def test_stop_sigterm_only_succeeds_when_original_pid_disappears(tmp_path, monkeypatch):
    alive = {"value": True}
    signals = []
    monkeypatch.setattr(cli, "_live_pid", lambda: 412)
    monkeypatch.setattr(cli, "_daemon_identity",
                        lambda pid: "start-tick" if alive["value"] else None)
    monkeypatch.setattr(cli, "_pid_file", lambda: tmp_path / "daemon.pid")
    (tmp_path / "daemon.pid").write_text("412")
    closed = _fake_pidfd(
        monkeypatch, signals, lambda _pid: "start-tick",
        on_signal=lambda sig: alive.update(value=False)
        if sig == signal.SIGTERM else None)
    monkeypatch.setattr(cli.os, "kill",
                        lambda *_a: pytest.fail("PID-bound stop must not call os.kill"))

    result = cli.stop()
    assert result == {"status": "stopped", "pid": 412}
    assert signals == [("start-tick", signal.SIGTERM)]
    assert closed == [73]
    assert not (tmp_path / "daemon.pid").exists()


def test_pidfd_pins_original_process_across_pid_reuse_at_signal_time(tmp_path, monkeypatch):
    state = {"identity": "original"}
    signals = []
    monkeypatch.setattr(cli, "_live_pid", lambda: 420)
    monkeypatch.setattr(cli, "_daemon_identity", lambda _pid: state["identity"])
    monkeypatch.setattr(cli, "_pid_file", lambda: tmp_path / "daemon.pid")
    (tmp_path / "daemon.pid").write_text("420")

    def reuse_between_check_and_send(sig):
        if sig == signal.SIGTERM:
            state["identity"] = "reused"

    closed = _fake_pidfd(
        monkeypatch, signals, lambda _pid: state["identity"],
        on_signal=reuse_between_check_and_send)
    monkeypatch.setattr(cli.os, "kill",
                        lambda *_a: pytest.fail("PID-bound stop must not call os.kill"))

    result = cli.stop()
    assert result == {"status": "stopped", "pid": 420}
    # The descriptor was opened for the original process; reuse before the
    # syscall cannot redirect SIGTERM to the new process with the same number.
    assert signals == [("original", signal.SIGTERM)]
    assert closed == [73]


def test_pid_change_after_pidfd_open_is_refused_before_signal(tmp_path, monkeypatch):
    state = {"identity": "original"}
    signals = []
    monkeypatch.setattr(cli, "_live_pid", lambda: 423)
    monkeypatch.setattr(cli, "_daemon_identity", lambda _pid: state["identity"])
    monkeypatch.setattr(cli, "_pid_file", lambda: tmp_path / "daemon.pid")
    (tmp_path / "daemon.pid").write_text("423")

    def reuse_after_open():
        state["identity"] = "reused"

    closed = _fake_pidfd(
        monkeypatch, signals, lambda _pid: state["identity"], on_open=reuse_after_open)
    result = cli.stop()
    assert result == {"status": "refused", "error": "daemon PID changed before SIGTERM"}
    assert signals == []
    assert closed == [73]


def test_stop_fails_closed_when_pidfd_signaling_is_unavailable(monkeypatch):
    monkeypatch.setattr(cli, "_live_pid", lambda: 424)
    monkeypatch.setattr(cli, "_daemon_identity", lambda _pid: "start-tick")
    monkeypatch.delattr(cli.os, "pidfd_open", raising=False)
    monkeypatch.delattr(cli.signal, "pidfd_send_signal", raising=False)
    monkeypatch.setattr(cli.os, "kill",
                        lambda *_a: pytest.fail("unsafe PID-only fallback is forbidden"))

    assert cli.stop() == {
        "status": "stop failed", "error": "PID-bound signaling is unavailable"}


def test_blocked_daemon_escalates_only_same_pid_after_ten_second_failure(tmp_path, monkeypatch):
    elapsed = {"value": 0.0}
    signals = []
    monkeypatch.setattr(cli, "_live_pid", lambda: 418)
    monkeypatch.setattr(cli, "_daemon_identity", lambda pid: "start-tick")
    monkeypatch.setattr(cli, "_pid_file", lambda: tmp_path / "daemon.pid")
    monkeypatch.setattr(cli.time, "monotonic", lambda: elapsed["value"])
    monkeypatch.setattr(cli.time, "sleep",
                        lambda seconds: elapsed.update(value=elapsed["value"] + seconds))
    closed = _fake_pidfd(monkeypatch, signals, lambda _pid: "start-tick")
    monkeypatch.setattr(cli.os, "kill",
                        lambda *_a: pytest.fail("PID-bound stop must not call os.kill"))
    result = cli.stop()
    assert result["status"] == "timeout" and result["forced_pid_only"]
    assert elapsed["value"] >= 10.0
    assert signals == [("start-tick", signal.SIGTERM), ("start-tick", signal.SIGKILL)]
    assert closed == [73]


def test_reused_pid_cannot_receive_fallback_sigkill(tmp_path, monkeypatch):
    state = {"tick": "original", "now": 0}
    signals = []
    monkeypatch.setattr(cli, "_live_pid", lambda: 425)
    monkeypatch.setattr(cli, "_daemon_identity", lambda pid: state["tick"])
    monkeypatch.setattr(cli, "_pid_file", lambda: tmp_path / "daemon.pid")
    closed = _fake_pidfd(monkeypatch, signals, lambda _pid: state["tick"])
    monkeypatch.setattr(cli.os, "kill",
                        lambda *_a: pytest.fail("PID-bound stop must not call os.kill"))
    monkeypatch.setattr(cli.time, "monotonic", lambda: state["now"])

    def advance(seconds):
        state["now"] += seconds
        state["tick"] = "reused"
    monkeypatch.setattr(cli.time, "sleep", advance)
    result = cli.stop()
    assert result["status"] == "stopped"
    assert signals == [("original", signal.SIGTERM)]
    assert closed == [73]


def test_unrelated_port_listener_cannot_be_stopped(monkeypatch):
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **kw: subprocess.CompletedProcess(a, 0, "777\n", ""))
    monkeypatch.setattr(cli, "_daemon_identity", lambda pid: None)
    assert cli._port_pid() is None


def test_proc_identity_rejects_wrong_module_checkout_port_and_reused_pid(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    proc = tmp_path / "proc"
    target = proc / "91"
    target.mkdir(parents=True)
    (target / "cmdline").write_bytes(b"/fake/python\0-m\0daemon\0")
    (target / "cwd").symlink_to(root, target_is_directory=True)
    (target / "environ").write_bytes(b"APPLIEDIN_WEB_PORT=8787\0")
    fields = ["S"] + ["0"] * 18 + ["567"] + ["0"]
    (target / "stat").write_text("91 (python) " + " ".join(fields))
    real_path = Path
    monkeypatch.setattr(cli, "Path",
                        lambda value: proc if str(value) == "/proc" else real_path(value))
    monkeypatch.setattr(cli, "_repo_root", lambda: root)
    monkeypatch.delenv("APPLIEDIN_WEB_PORT", raising=False)
    # A missing port variable means the configured port; pin it so the test
    # does not depend on the per-worktree port.
    monkeypatch.setattr(cli, "CONFIGURED_PORT", 8787)
    assert cli._daemon_identity(91) == "567"
    (target / "cmdline").write_bytes(b"/fake/python\0-m\0server\0")
    assert cli._daemon_identity(91) is None
    (target / "cmdline").write_bytes(b"/fake/python\0-m\0daemon\0")
    (target / "environ").write_bytes(b"APPLIEDIN_WEB_PORT=8788\0")
    assert cli._daemon_identity(91) is None
    (target / "environ").write_bytes(b"APPLIEDIN_WEB_PORT=8787\0")
    (target / "stat").write_text("91 (python) " + " ".join(fields[:19] + ["890", "0"]))
    assert cli._daemon_identity(91) == "890"


def test_two_same_instance_daemons_cannot_enter_recovery_concurrently(tmp_path, monkeypatch):
    # The second owner is refused before touching the store/recovery/worker
    # boundary. A dead owner releases its kernel lock without queue mutations.
    monkeypatch.setattr("core.config.get_settings",
                        lambda: SimpleNamespace(mode="local", local_dir=str(tmp_path / "synthetic")))
    with daemon._instance_owner():
        with pytest.raises(SystemExit, match="already running"):
            with daemon._instance_owner():
                pytest.fail("duplicate daemon reached startup work")
    with daemon._instance_owner():
        pass


@pytest.mark.parametrize("loop_name", [
    "_discovery_loop", "_worker_loop", "_heartbeat_loop",
])
def test_stopped_worker_loops_do_not_begin_next_cycle(loop_name, monkeypatch):
    stop_event = threading.Event()
    stop_event.set()
    # The already-stopped event must prevent all queued work/discovery/beat;
    # no real store, network or browser may be called.
    if loop_name == "_discovery_loop":
        from core import flags
        monkeypatch.setattr(flags, "get_flag", lambda *a: None)
    elif loop_name == "_worker_loop":
        monkeypatch.setattr(daemon, "make_stores", lambda: SimpleNamespace())
    else:
        from core import flags
        monkeypatch.setattr(flags, "beat_workers", lambda *a: pytest.fail("heartbeat after stop"))
    getattr(daemon, loop_name)(stop_event)


def test_cloud_mode_does_not_acquire_a_local_daemon_lock(tmp_path, monkeypatch):
    monkeypatch.setattr("core.config.get_settings",
                        lambda: SimpleNamespace(mode="cloud", local_dir=str(tmp_path / "synthetic")))
    with daemon._instance_owner():
        pass
    assert not (tmp_path / "synthetic").exists()


@pytest.mark.parametrize("discovery_on", [False, True])
def test_startup_recovers_explicit_work_without_starting_apply_worker(monkeypatch, discovery_on):
    import fakeredis
    from core import flags
    from core.apply_queue import ApplyQueue
    from core.models import JobRecord, Status
    from core.storage.local import RedisQueue, RedisTracking
    from tools import submit_hold

    redis = fakeredis.FakeRedis(decode_responses=True)
    tracking = RedisTracking(redis)
    queue = RedisQueue(redis)
    q = ApplyQueue(redis)
    stores = SimpleNamespace(tracking=tracking, queue=queue, apply_queue="synthetic")
    monkeypatch.setattr(flags, "_redis", lambda: redis)
    flags.beat_workers(["evaluate", "apply"])
    for ident, status in [("pending", Status.TAILORED), ("flat", Status.TAILORED),
                          ("held", Status.SUBMITTING), ("tailoring", Status.TAILORING),
                          ("deferred", Status.FOUND)]:
        job = JobRecord(company="example-co", job_id=ident, title="Synthetic role",
                        jd_url="https://example.invalid/" + ident,
                        jd_text=f"Synthetic job description for {ident}.")
        assert tracking.put_new(job, status=status)
    tracking.set_status("example-co#flat", Status.TAILORED, apply_requested_at="synthetic")
    tracking.set_status("example-co#deferred", Status.FOUND,
                        scorer_retry_at="2099-01-01T00:00:00+00:00")
    submit_hold.mark("example-co#held", tracking=tracking)
    q.put("example-co#pending", "example-co")
    queue.enqueue(stores.apply_queue, {"pk": "example-co#flat"})
    redis.sadd("applyq:inflight", "example-co")
    redis.sadd("applyq:inflight:pks", "example-co#held")
    assert q.start_flush("example-co")
    created, started, order = [], [], []
    from tools import seen
    monkeypatch.setattr(seen, "compact", lambda: order.append("compact"))

    class FakeThread:
        def __init__(self, *, target, args, daemon, name):
            created.append(name)
            self.name, self.target, self.args = name, target, args

        def start(self):
            assert order and order[0] == "compact"
            started.append(self.name)
            order.append(self.name)

    captured = []
    monkeypatch.setattr(daemon.threading, "Thread", FakeThread)
    monkeypatch.setattr(daemon, "make_stores", lambda: stores)
    monkeypatch.setattr("core.config.get_settings", lambda: SimpleNamespace(
        mode="local", agent_model=lambda agent: "gemini/test"))
    for name in ("_start_imap_poller", "_start_funding_poller",
                 "_start_outreach_followups", "_start_outreach_pixel"):
        monkeypatch.setattr(daemon, name, lambda *args: None)
    monkeypatch.setattr(daemon, "_serve_http",
                        lambda port, stop, workers: captured.extend(workers))
    monkeypatch.setenv("APPLIEDIN_DISCOVERY", "on" if discovery_on else "off")
    daemon._main_owned()
    expected = {"evaluate", "heartbeat"} | ({"discovery"} if discovery_on else set())
    assert set(created) == set(started) == expected
    assert order == ["compact", *started]
    assert len(created) == len(expected)
    assert not q.in_flight() and not q.flushing() and not q.depth()["running"]
    assert {item["pk"] for item in q.pending()} == {
        "example-co#pending", "example-co#flat"}
    # The reporting projection omits dispatch metadata; inspect the persisted items.
    stored = {item["pk"]: item for item in map(
        json.loads, redis.lrange("applyq:co:example-co", 0, -1))}
    assert stored["example-co#flat"]["requested"] is True
    assert stored["example-co#pending"]["requested"] is False
    assert tracking.get("example-co#held")["gate_reason"] == "submit_uncertain"
    assert tracking.get("example-co#tailoring")["status"] == "found"
    from agent.run import _reader_eligible
    assert not _reader_eligible(tracking.get("example-co#deferred"))

    heartbeat = next(t for t in captured if t.name == "heartbeat")
    monkeypatch.setattr(daemon.threading, "enumerate", lambda: captured)
    monkeypatch.setattr(daemon.time, "sleep", lambda seconds: heartbeat.args[0].set())
    heartbeat.target(*heartbeat.args)
    assert flags.workers_down() == []
    assert set(flags.worker_heartbeat()["workers"]) == expected - {"heartbeat"}
