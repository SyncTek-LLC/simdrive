"""Cross-process UDID lease and the harness pool lock.

Each agent's MCP server is a separate process; the in-process session table
cannot see another agent's session on the same simulator. These tests use a
real second process as the other holder.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from simdrive import errors, lease, server, session, session_record
from simdrive.sim import Device

UDID = "LEASE-UDID-1"


@pytest.fixture
def child_holder(tmp_path):
    """Start a real process that takes the lease for UDID and sleeps."""
    procs = []

    def start(udid=UDID, name="iPhone 17 Pro", ver="26.5"):
        ready = tmp_path / f"ready-{udid}"
        code = textwrap.dedent(f"""
            import time, pathlib
            from simdrive import lease
            lease.acquire({udid!r}, "child-session", device_name={name!r}, os_version={ver!r})
            pathlib.Path({str(ready)!r}).write_text("ok")
            time.sleep(60)
        """)
        env = {**os.environ, "PYTHONPATH": str(Path(lease.__file__).parents[1])}
        p = subprocess.Popen([sys.executable, "-c", code], env=env)
        procs.append(p)
        for _ in range(100):
            if ready.exists():
                return p
            time.sleep(0.05)
        raise AssertionError("child never took the lease")

    yield start
    for p in procs:
        p.kill()
        p.wait()


def test_a_live_holder_in_another_process_blocks_acquire(child_holder):
    child_holder()
    with pytest.raises(errors.SimdriveError) as e:
        lease.acquire(UDID, "mine")
    assert e.value.code == "udid_leased"
    assert e.value.details["holder"]["session_id"] == "child-session"


def test_a_dead_holder_is_stale_and_taken_over(child_holder):
    p = child_holder()
    p.kill()
    p.wait()
    rec = lease.acquire(UDID, "mine")
    assert rec["pid"] == os.getpid() and lease.read(UDID)["session_id"] == "mine"


def test_a_reused_pid_is_stale():
    """Same pid number, different process start time: the holder is gone."""
    lease.lock_dir().mkdir(parents=True, exist_ok=True)
    (lease.lock_dir() / f"{UDID}.lock").write_text(json.dumps(
        {"pid": os.getppid(), "pid_started": "Thu Jan  1 00:00:00 1970",
         "session_id": "old"}))
    assert lease.acquire(UDID, "mine")["session_id"] == "mine"


def test_an_unreadable_lease_is_taken_over():
    lease.lock_dir().mkdir(parents=True, exist_ok=True)
    (lease.lock_dir() / f"{UDID}.lock").write_text("{not json")
    assert lease.acquire(UDID, "mine")["session_id"] == "mine"


def test_release_only_removes_this_sessions_lease():
    lease.acquire(UDID, "mine")
    assert lease.release(UDID, "other") is False
    assert lease.read(UDID) is not None
    assert lease.release(UDID, "mine") is True
    assert lease.read(UDID) is None


def test_live_holders_lists_other_live_processes_only(child_holder):
    child_holder()
    lease.acquire("LEASE-UDID-OWN", "mine")
    holders = lease.live_holders()
    assert [h["udid"] for h in holders] == [UDID]


# ── session_start / session_end ─────────────────────────────────────────────


@pytest.fixture
def fake_sim(monkeypatch, tmp_path):
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(server, "_entitlement_gate", lambda: None)
    dev = Device(udid=UDID, name="iPhone 17 Pro", os_version="26.5", state="Booted")
    monkeypatch.setattr(session.sim, "find_device", lambda **k: dev)
    monkeypatch.setattr(session.sim, "launch_app", lambda *a, **k: 1)
    monkeypatch.setattr(session.sim, "terminate_app", lambda *a, **k: None)
    monkeypatch.setattr(session, "_verify_launch", lambda *a, **k: None)
    monkeypatch.setattr(session_record, "app_binary_hashes", lambda *a, **k: {})
    session._SESSIONS.clear()
    yield dev
    session._SESSIONS.clear()


def test_session_start_fails_while_another_process_holds_the_udid(fake_sim, child_holder, monkeypatch):
    launched = []
    monkeypatch.setattr(session.sim, "launch_app", lambda *a, **k: launched.append(a) or 1)
    child_holder()
    with pytest.raises(errors.SimdriveError) as e:
        server.tool_session_start({"udid": UDID, "app_bundle_id": "org.x"})
    assert e.value.code == "udid_leased"
    assert launched == []  # nothing relaunched under the other agent


def test_session_start_takes_and_session_end_releases_the_lease(fake_sim):
    out = server.tool_session_start({"udid": UDID, "app_bundle_id": "org.x"})
    rec = lease.read(UDID)
    assert rec["session_id"] == out["session_id"] and rec["pid"] == os.getpid()
    assert rec["device_name"] == "iPhone 17 Pro"
    server.tool_session_end({"session_id": out["session_id"]})
    assert lease.read(UDID) is None


def test_a_failed_start_releases_the_lease(fake_sim, monkeypatch):
    def boom(*a, **k):
        raise session.sim.SimError("launch failed")
    monkeypatch.setattr(session.sim, "launch_app", boom)
    with pytest.raises(session.sim.SimError):
        server.tool_session_start({"udid": UDID, "app_bundle_id": "org.x"})
    assert lease.read(UDID) is None


def test_replace_existing_in_the_same_process_still_works(fake_sim):
    a = server.tool_session_start({"udid": UDID})
    b = server.tool_session_start({"udid": UDID, "replace_existing": True})
    assert lease.read(UDID)["session_id"] == b["session_id"] != a["session_id"]


# ── AX routing reads the leases ─────────────────────────────────────────────


def _s(name="iPhone 17 Pro", ver="26.5", udid="MINE"):
    return session.Session(session_id="r", workdir=Path("/tmp"),
                           device=Device(udid=udid, name=name, os_version=ver, state="Booted"))


def test_ax_routing_off_when_another_process_drives_a_same_named_sim(child_holder):
    child_holder(udid="OTHER", name="iPhone 17 Pro", ver="26.5")
    s = _s()
    session._SESSIONS.clear()
    session._SESSIONS["r"] = s
    try:
        assert server._ax_routing_allowed(s) is False
    finally:
        session._SESSIONS.clear()


def test_ax_routing_on_when_the_other_process_drives_a_differently_named_sim(child_holder):
    child_holder(udid="OTHER", name="iPhone 17 Pro (pool-2)", ver="26.5")
    s = _s()
    session._SESSIONS.clear()
    session._SESSIONS["r"] = s
    try:
        assert server._ax_routing_allowed(s) is True
    finally:
        session._SESSIONS.clear()


def test_a_holder_without_a_device_name_disables_ax():
    from simdrive import ax_routing
    assert ax_routing.allowed(_s(), [], [{"udid": "X", "device_name": None}]) is False


# ── harness pool lock ───────────────────────────────────────────────────────


def _hlock(udid=UDID, **fields):
    d = lease.harness_lock_dir()
    d.mkdir(parents=True, exist_ok=True)
    rec = {"udid": udid, "pid": os.getppid(), "worktree": "/w", "branch": "b",
           "claimed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "lease_until": None, "session_id": "owner-session", **fields}
    (d / f"{udid}.json").write_text(json.dumps(rec))


def _no_lineage(monkeypatch):
    monkeypatch.setattr(lease, "_ancestors", lambda pid: {pid})


def test_live_harness_lock_of_another_session_refuses(monkeypatch):
    _no_lineage(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    monkeypatch.delenv("HARNESS_SESSION_ID", raising=False)
    _hlock()
    with pytest.raises(errors.SimdriveError) as e:
        lease.check_harness_lock(UDID)
    assert e.value.code == "udid_held_by_harness"


def test_harness_lock_of_this_session_is_honoured_as_owner(monkeypatch):
    _no_lineage(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "owner-session")
    monkeypatch.delenv("HARNESS_SESSION_ID", raising=False)
    _hlock()
    assert lease.check_harness_lock(UDID)["status"] == "owner"


def test_harness_lock_held_by_an_ancestor_pid_is_owner(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    _hlock(pid=os.getppid())
    assert lease.check_harness_lock(UDID)["via"] == "pid_lineage"


def test_stale_harness_lock_is_ignored(monkeypatch):
    _no_lineage(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    _hlock(pid=999999, lease_until="2000-01-01T00:00:00Z")
    assert lease.check_harness_lock(UDID)["status"] == "stale"


def test_dead_pid_with_an_unexpired_harness_lease_is_live(monkeypatch):
    _no_lineage(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    _hlock(pid=999999, lease_until="2999-01-01T00:00:00Z")
    with pytest.raises(errors.SimdriveError):
        lease.check_harness_lock(UDID)


def test_unknown_identity_is_allowed_but_reported(monkeypatch):
    _no_lineage(monkeypatch)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("HARNESS_SESSION_ID", raising=False)
    _hlock()
    assert lease.check_harness_lock(UDID)["status"] == "unverified"


def test_no_harness_lock(monkeypatch):
    assert lease.check_harness_lock("NOPE")["status"] == "none"


def test_session_start_refuses_a_sim_claimed_by_another_harness_session(fake_sim, monkeypatch):
    _no_lineage(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    _hlock()
    with pytest.raises(errors.SimdriveError) as e:
        server.tool_session_start({"udid": UDID, "app_bundle_id": "org.x"})
    assert e.value.code == "udid_held_by_harness"
    assert lease.read(UDID) is None


def test_session_start_reports_harness_ownership(fake_sim, monkeypatch):
    _no_lineage(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "owner-session")
    _hlock()
    out = server.tool_session_start({"udid": UDID})
    assert out["harness_lock"]["status"] == "owner"
    assert session_record.read(session.get(out["session_id"]))["lease"]["harness_lock"]["status"] == "owner"
