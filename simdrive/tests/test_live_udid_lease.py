"""Live: two simdrive processes cannot both drive one simulator, and the real
harness pool lock is honoured.

    SIMDRIVE_LIVE_UDID_A=<udid claimed by this agent session> \
        pytest -m live tests/test_live_udid_lease.py

The harness half reads the real harness lock folder. It picks a simulator that
a DIFFERENT live session has claimed and checks that session_start refuses it
before booting or launching anything; it skips when there is none.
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

pytestmark = pytest.mark.live
UDID = os.environ.get("SIMDRIVE_LIVE_UDID_A")
# conftest points HOME at a temp folder; the harness locks live in the real one.
import pwd  # noqa: E402
REAL_HARNESS = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/share/harness/sim-locks"


@pytest.fixture
def real_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path))
    monkeypatch.setenv("SIMDRIVE_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("SIMDRIVE_HARNESS_LOCK_DIR", str(REAL_HARNESS))
    return tmp_path


@pytest.mark.skipif(not UDID, reason="needs a sim claimed by this session")
def test_second_process_is_refused_while_the_first_holds_the_sim(real_dirs):
    from simdrive import errors, server, session

    ready = real_dirs / "ready"
    code = textwrap.dedent(f"""
        import json, pathlib, time
        from simdrive import server
        out = server.call_tool("session_start", {{"udid": {UDID!r}}})
        pathlib.Path({str(ready)!r}).write_text(json.dumps(out))
        time.sleep(60)
    """)
    env = {**os.environ, "PYTHONPATH": str(Path(server.__file__).parents[1])}
    child = subprocess.Popen([sys.executable, "-c", code], env=env)
    try:
        for _ in range(300):
            if ready.exists():
                break
            time.sleep(0.1)
        child_out = json.loads(ready.read_text())
        assert child_out["harness_lock"]["status"] == "owner"
        session._SESSIONS.clear()
        with pytest.raises(errors.SimdriveError) as e:
            server.call_tool("session_start", {"udid": UDID})
        assert e.value.code == "udid_leased"
        assert e.value.details["holder"]["pid"] == child.pid
    finally:
        child.kill()
        child.wait()
    # the holder is gone: the stale lease is taken over
    out = server.call_tool("session_start", {"udid": UDID})
    server.call_tool("session_end", {"session_id": out["session_id"], "terminate_app": False})


def _foreign_claim() -> str | None:
    from simdrive import lease
    mine = os.environ.get("HARNESS_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    for p in sorted(REAL_HARNESS.glob("*.json")):
        rec = json.loads(p.read_text())
        if rec.get("session_id") and rec["session_id"] != mine and lease._harness_lock_live(rec):
            return rec["udid"]
    return None


@pytest.mark.skipif(not UDID, reason="live run only")
def test_a_sim_claimed_by_another_session_is_refused_before_any_action(real_dirs, monkeypatch):
    from simdrive import errors, server, session, sim
    foreign = _foreign_claim()
    if not foreign:
        pytest.skip("no simulator is claimed by another live session")
    touched = []
    monkeypatch.setattr(sim, "boot", lambda *a, **k: touched.append("boot"))
    monkeypatch.setattr(sim, "launch_app", lambda *a, **k: touched.append("launch"))
    session._SESSIONS.clear()
    with pytest.raises(errors.SimdriveError) as e:
        server.call_tool("session_start", {"udid": foreign, "app_bundle_id": "org.none"})
    assert e.value.code == "udid_held_by_harness"
    assert touched == []
