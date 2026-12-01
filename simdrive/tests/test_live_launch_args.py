"""Live: launch_args, env and a defaults seed reach the app, and relaunch
replaces them. Simulator app processes are host processes, so `ps` reads
their real argv and environment.

    SIMDRIVE_LIVE_UDID_A=<udid> pytest -m live tests/test_live_launch_args.py
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

pytestmark = pytest.mark.live
UDID = os.environ.get("SIMDRIVE_LIVE_UDID_A")
BUNDLE = "io.synctek.specterqa.testkit"


def _ps(pid: int, env: bool = False) -> str:
    cmd = ["ps", "eww" if env else "ww", "-o", "command=", "-p", str(pid)]
    return subprocess.run(cmd, capture_output=True, text=True).stdout


@pytest.mark.skipif(not UDID, reason="needs a claimed, booted sim with TestKitApp")
def test_args_env_seed_reach_the_app_and_relaunch_replaces_them(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path))
    from simdrive import prefs, server, session

    session._SESSIONS.clear()
    out = server.call_tool("session_start", {
        "udid": UDID, "app_bundle_id": BUNDLE,
        "launch_args": ["-B15Arg", "first"], "env": {"B15_ENV": "alpha"},
        "seed": {"B15SeedKey": "seeded"}})
    sid = out["session_id"]
    try:
        rec = json.loads(open(out["session_json"]).read())
        pid = rec["launches"][0]["pid"]
        assert "-B15Arg first" in _ps(pid)
        assert "B15_ENV=alpha" in _ps(pid, env=True)
        vals = prefs.read_defaults(UDID, BUNDLE, keys=["B15SeedKey"])["values"]
        assert vals == {"B15SeedKey": "seeded"}

        r = server.call_tool("relaunch", {"session_id": sid, "launch_args": ["-B15Arg", "second"]})
        assert r["state"] == "active", r
        assert r["pid"] != pid
        assert "-B15Arg second" in _ps(r["pid"])
        assert "B15_ENV=alpha" in _ps(r["pid"], env=True)
        assert _ps(pid) == ""  # the first instance is gone
        rec = json.loads(open(out["session_json"]).read())
        assert [l["kind"] for l in rec["launches"]] == ["session_start", "relaunch"]
    finally:
        server.call_tool("session_end", {"session_id": sid, "terminate_app": True})


@pytest.mark.skipif(not UDID, reason="needs a claimed, booted sim with TestKitApp")
def test_live_tap_reports_its_point_and_refuses_an_off_screen_one(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path))
    from simdrive import errors, server, session

    session._SESSIONS.clear()
    sid = server.call_tool("session_start", {"udid": UDID, "app_bundle_id": BUNDLE})["session_id"]
    try:
        obs = server.call_tool("observe", {"session_id": sid})
        w, h = obs["screenshot_size_pixels"]
        r = server.call_tool("tap", {"session_id": sid, "x": w // 2, "y": h // 3,
                                     "verify_change": False})
        assert (r["screen_x"], r["screen_y"]) != (0, 0)
        assert r["coordinate_space"] == "device_points"
        with pytest.raises(errors.SimdriveError) as e:
            server.call_tool("tap", {"session_id": sid, "x": w + 50, "y": 10})
        assert e.value.code == "tap_point_unavailable"
    finally:
        server.call_tool("session_end", {"session_id": sid, "terminate_app": True})
