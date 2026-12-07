"""MCP-server mode: exit once idle when the code on disk changed.

An MCP stdio server cannot replace itself in place (os.execv loses the
client's initialized session, every later call fails -32602; see
test_b11_mcp_server_mode_no_restart.py). Claude Code does start a stdio
server again, with a full initialize handshake, on the first call after the
old process has exited. So on drift the server finishes the current reply,
waits until nothing is in flight and no recording or recently used session is
open, and exits with status 0. The next call lands on a fresh process.

These tests drive the scheduler and the idle check with a fake exit function
and an explicit clock; one test runs a real child process to show that the
watcher thread ends it with status 0.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest

from simdrive import server, session


@pytest.fixture
def drift_env(monkeypatch, tmp_path):
    """MCP mode, isolated SIMDRIVE_HOME, no real exit, no live watcher thread."""
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path))
    monkeypatch.delenv("SIMDRIVE_NO_AUTO_RESTART", raising=False)
    monkeypatch.setattr(server, "_MCP_SERVER_MODE", True, raising=False)
    monkeypatch.setattr(server, "_DRIFT_EXIT_PENDING", False, raising=False)
    monkeypatch.setattr(server, "_INFLIGHT", 0, raising=False)
    monkeypatch.setattr(server, "_LAST_CALL_END", 0.0, raising=False)
    monkeypatch.setattr(server, "_SESSION_LAST_CALL", {}, raising=False)
    # Other tests can leave sessions in the shared table; each test here sets its own.
    monkeypatch.setattr(session, "_SESSIONS", {})
    exits: list[int] = []
    monkeypatch.setattr(server, "_EXIT_PROCESS", lambda code: exits.append(code))
    started: list[bool] = []
    monkeypatch.setattr(server, "_start_drift_exit_watcher", lambda: started.append(True))
    execs: list[bool] = []
    monkeypatch.setattr(server, "_schedule_self_restart", lambda: execs.append(True))
    ns = types.SimpleNamespace(exits=exits, started=started, execs=execs, home=tmp_path)
    return ns


def _git_drift(monkeypatch, loaded="aaa111", disk="bbb222"):
    monkeypatch.setattr(server, "_LOADED_GIT_SHA", loaded, raising=False)
    monkeypatch.setattr(server, "_disk_git_sha", lambda: disk)


def _no_drift(monkeypatch):
    monkeypatch.setattr(server, "_LOADED_GIT_SHA", "aaa111", raising=False)
    monkeypatch.setattr(server, "_disk_git_sha", lambda: "aaa111")


# --------------------------- drift detection ---------------------------- #


def test_git_sha_change_is_drift(monkeypatch):
    _git_drift(monkeypatch)
    reason = server._code_drift_reason()
    assert reason and "aaa111" in reason and "bbb222" in reason


def test_same_sha_with_version_metadata_skew_is_not_drift(monkeypatch):
    """Editable installs keep stale dist-info; a version skew alone must not
    make a server exit (it would exit again after every respawn)."""
    _no_drift(monkeypatch)
    monkeypatch.setattr(server, "_disk_version", lambda: "0.0.1")
    assert server._code_drift_reason() is None


def test_non_editable_install_uses_version_upgrade_only(monkeypatch):
    monkeypatch.setattr(server, "_LOADED_GIT_SHA", None, raising=False)
    monkeypatch.setattr(server, "_disk_git_sha", lambda: None)
    monkeypatch.setattr(server, "_LOADED_VERSION", "1.0.0", raising=False)
    monkeypatch.setattr(server, "_disk_version", lambda: "1.1.0")
    assert "1.1.0" in (server._code_drift_reason() or "")
    monkeypatch.setattr(server, "_disk_version", lambda: "0.9.0")
    assert server._code_drift_reason() is None


# ------------------------ scheduling on a reply ------------------------- #


def test_drift_in_mcp_mode_schedules_exit_and_still_returns_the_reply(drift_env, monkeypatch):
    _git_drift(monkeypatch)
    result = server.call_tool("version", {})
    assert "disk_version" in result  # the reply itself is intact
    assert result["_simdrive_action"] == "exiting_when_idle"
    assert "/mcp" not in result["_simdrive_warning"]
    assert drift_env.started == [True]
    assert drift_env.execs == []  # never the in-place re-exec in MCP mode
    server.call_tool("version", {})
    assert drift_env.started == [True]  # scheduled once per process


def test_no_drift_stays(drift_env, monkeypatch):
    _no_drift(monkeypatch)
    monkeypatch.setattr(server, "_disk_version", lambda: server._LOADED_VERSION)
    result = server.call_tool("version", {})
    assert "_simdrive_action" not in result
    assert drift_env.started == []
    assert server._drift_exit_tick(now=10_000.0) is False
    assert drift_env.exits == []


def test_opt_out_env_keeps_warning_only(drift_env, monkeypatch):
    _git_drift(monkeypatch)
    monkeypatch.setenv("SIMDRIVE_NO_AUTO_RESTART", "1")
    result = server.call_tool("version", {})
    assert "_simdrive_action" not in result
    assert "/mcp" in result["_simdrive_warning"]
    assert drift_env.started == []


def test_loop_guard_refuses_a_young_process_repeating_the_same_change(drift_env, monkeypatch):
    _git_drift(monkeypatch)
    now = server.time.time()
    pair = server._drift_pair()
    rows = [{"ts": now - 30 + i, "pair": pair, "pid": 1} for i in range(3)]
    (drift_env.home / "drift-exits.json").write_text(json.dumps(rows))
    monkeypatch.setattr(server, "_LOADED_AT", now - 5, raising=False)  # just respawned
    result = server.call_tool("version", {})
    assert "_simdrive_action" not in result
    assert "/mcp" in result["_simdrive_warning"]
    assert drift_env.started == []


def test_many_long_running_servers_all_exit_for_one_commit(drift_env, monkeypatch):
    _git_drift(monkeypatch)
    now = server.time.time()
    rows = [{"ts": now - 10, "pair": server._drift_pair(), "pid": i} for i in range(5)]
    (drift_env.home / "drift-exits.json").write_text(json.dumps(rows))
    monkeypatch.setattr(server, "_LOADED_AT", now - 3600, raising=False)
    result = server.call_tool("version", {})
    assert result["_simdrive_action"] == "exiting_when_idle"


def test_other_change_does_not_count_toward_the_guard(drift_env, monkeypatch):
    _git_drift(monkeypatch)
    now = server.time.time()
    rows = [{"ts": now - 10, "pair": "x->y", "pid": i} for i in range(5)]
    (drift_env.home / "drift-exits.json").write_text(json.dumps(rows))
    monkeypatch.setattr(server, "_LOADED_AT", now - 5, raising=False)
    assert server.call_tool("version", {})["_simdrive_action"] == "exiting_when_idle"


# ------------------------------ idle check ------------------------------ #


def _pending(monkeypatch, last_end=100.0):
    _git_drift(monkeypatch)
    monkeypatch.setattr(server, "_DRIFT_EXIT_PENDING", True, raising=False)
    monkeypatch.setattr(server, "_LAST_CALL_END", last_end, raising=False)


def test_drift_exits_after_idle_grace(drift_env, monkeypatch):
    _pending(monkeypatch, last_end=100.0)
    assert server._drift_exit_tick(now=100.0 + server._DRIFT_EXIT_GRACE_SEC / 2) is False
    assert drift_env.exits == []
    assert server._drift_exit_tick(now=100.0 + server._DRIFT_EXIT_GRACE_SEC + 0.01) is True
    assert drift_env.exits == [0]
    assert json.loads((drift_env.home / "drift-exits.json").read_text())  # recorded for the loop guard


def test_call_in_flight_waits(drift_env, monkeypatch):
    _pending(monkeypatch)
    monkeypatch.setattr(server, "_INFLIGHT", 1, raising=False)
    assert server._drift_exit_tick(now=10_000.0) is False
    assert "call in flight" in " ".join(server._drift_exit_blockers(now=10_000.0))
    monkeypatch.setattr(server, "_INFLIGHT", 0, raising=False)
    assert server._drift_exit_tick(now=10_000.0) is True


def test_open_recording_waits_then_exits_when_it_closes(drift_env, monkeypatch):
    _pending(monkeypatch)
    fake = types.SimpleNamespace(recorder=types.SimpleNamespace(name="flow-a"))
    monkeypatch.setitem(session._SESSIONS, "sid-rec", fake)
    server._SESSION_LAST_CALL["sid-rec"] = 0.0  # long idle; only the recording holds it
    assert server._drift_exit_tick(now=10_000.0) is False
    assert any("recording" in b for b in server._drift_exit_blockers(now=10_000.0))
    assert drift_env.exits == []
    fake.recorder = None
    assert server._drift_exit_tick(now=10_000.0) is True
    assert drift_env.exits == [0]


def test_recently_used_session_waits_until_idle(drift_env, monkeypatch):
    _pending(monkeypatch)
    monkeypatch.setitem(session._SESSIONS, "sid-1", types.SimpleNamespace(recorder=None))
    server._SESSION_LAST_CALL["sid-1"] = 10_000.0
    assert server._drift_exit_tick(now=10_000.0 + 60) is False
    assert server._drift_exit_tick(now=10_000.0 + server._DRIFT_EXIT_SESSION_IDLE_SEC + 1) is True


def test_session_created_by_session_start_blocks_until_idle(drift_env, monkeypatch):
    """session_start carries no session_id; the session it creates must still
    hold the exit until it has been idle."""
    _pending(monkeypatch)
    server._note_call_start({}, now=10_000.0)
    monkeypatch.setitem(session._SESSIONS, "sid-new", types.SimpleNamespace(recorder=None))
    server._note_call_end(now=10_000.0)
    assert server._drift_exit_tick(now=10_002.0) is False
    assert server._drift_exit_tick(now=10_000.0 + server._DRIFT_EXIT_SESSION_IDLE_SEC + 1) is True


def test_session_with_no_recorded_call_blocks(drift_env, monkeypatch):
    _pending(monkeypatch)
    monkeypatch.setitem(session._SESSIONS, "sid-x", types.SimpleNamespace(recorder=None))
    assert any("sid-x" in b for b in server._drift_exit_blockers(now=10_000.0))


def test_checkout_back_to_loaded_code_cancels_the_exit(drift_env, monkeypatch):
    _pending(monkeypatch)
    _no_drift(monkeypatch)
    assert server._drift_exit_tick(now=10_000.0) is False
    assert server._DRIFT_EXIT_PENDING is False
    assert drift_env.exits == []


def test_call_bookkeeping_tracks_inflight_and_session_use(drift_env, monkeypatch):
    server._note_call_start({"session_id": "sid-9"}, now=50.0)
    assert server._INFLIGHT == 1
    assert server._SESSION_LAST_CALL["sid-9"] == 50.0
    server._note_call_end(now=51.0)
    assert server._INFLIGHT == 0
    assert server._LAST_CALL_END == 51.0


# ------------------------- real process, real exit ----------------------- #


def test_watcher_thread_ends_a_real_process_with_status_zero(tmp_path):
    src = Path(server.__file__).resolve().parents[1]
    code = textwrap.dedent(
        """
        import time
        from simdrive import server
        server._MCP_SERVER_MODE = True
        server._LOADED_GIT_SHA = "aaa111"
        server._disk_git_sha = lambda: "bbb222"
        server._DRIFT_EXIT_POLL_SEC = 0.05
        server._DRIFT_EXIT_GRACE_SEC = 0.1
        result = server.call_tool("version", {})
        print(result.get("_simdrive_action"), flush=True)
        time.sleep(10)
        print("still alive", flush=True)
        """
    )
    env = {**os.environ, "PYTHONPATH": str(src), "SIMDRIVE_HOME": str(tmp_path)}
    env.pop("SIMDRIVE_NO_AUTO_RESTART", None)
    p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr[-800:]
    assert "exiting_when_idle" in p.stdout
    assert "still alive" not in p.stdout


def test_suite_wide_guard_keeps_a_real_watcher_out_of_pytest(monkeypatch, tmp_path):
    """Wheel-install drift in MCP mode, without this file's fixture, must not
    start a watcher that could os._exit(0) the test run (conftest guard)."""
    import threading
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path))
    monkeypatch.delenv("SIMDRIVE_NO_AUTO_RESTART", raising=False)
    monkeypatch.setattr(server, "_MCP_SERVER_MODE", True, raising=False)
    monkeypatch.setattr(server, "_LOADED_GIT_SHA", None, raising=False)
    monkeypatch.setattr(server, "_disk_git_sha", lambda: None)
    monkeypatch.setattr(server, "_LOADED_VERSION", "1.0.0", raising=False)
    monkeypatch.setattr(server, "_disk_version", lambda: "9.9.9")
    result = server.call_tool("version", {})
    assert result["_simdrive_action"] == "exiting_when_idle"
    assert not any(t.name == "simdrive-drift-exit" for t in threading.enumerate())
    with pytest.raises(AssertionError):
        server._EXIT_PROCESS(0)
