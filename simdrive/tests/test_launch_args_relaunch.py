"""session_start launch_args / env / seed and the relaunch tool, and their
record in session.json."""
from __future__ import annotations

import json
import types

import pytest

from simdrive import errors, prefs, server, session, session_record, sim
from simdrive.sim import Device

UDID = "LAUNCH-UDID"
BUNDLE = "org.example.app"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(server, "_entitlement_gate", lambda: None)
    dev = Device(udid=UDID, name="iPhone 17 Pro", os_version="26.5", state="Booted")
    monkeypatch.setattr(session.sim, "find_device", lambda **k: dev)
    monkeypatch.setattr(session, "_verify_launch", lambda *a, **k: None)
    monkeypatch.setattr(session_record, "app_binary_hashes", lambda *a, **k: {})
    session._SESSIONS.clear()
    yield
    session._SESSIONS.clear()


@pytest.fixture
def simctl(monkeypatch):
    calls = []

    def fake(*args, timeout=30.0, capture=True, env=None):
        calls.append({"args": list(args), "env": env})
        return types.SimpleNamespace(returncode=0, stdout=f"{BUNDLE}: 777", stderr="")
    monkeypatch.setattr(sim, "_simctl", fake)
    return calls


def _launches(calls):
    return [c for c in calls if c["args"][0] == "launch"]


def test_launch_args_and_env_reach_simctl(simctl):
    server.tool_session_start({"udid": UDID, "app_bundle_id": BUNDLE,
                               "launch_args": ["-UITestMode", "YES"],
                               "env": {"FEATURE_X": "1"}})
    (call,) = _launches(simctl)
    assert call["args"] == ["launch", "--terminate-running-process", UDID, BUNDLE,
                            "-UITestMode", "YES"]
    assert call["env"]["SIMCTL_CHILD_FEATURE_X"] == "1"


def test_plain_launch_is_unchanged(simctl):
    server.tool_session_start({"udid": UDID, "app_bundle_id": BUNDLE})
    (call,) = _launches(simctl)
    assert call["args"] == ["launch", UDID, BUNDLE] and call["env"] is None


def test_session_json_records_args_env_and_seed(monkeypatch, simctl):
    order = []
    monkeypatch.setattr(prefs, "write_defaults", lambda u, b, v: (
        order.append("seed"), {"verified": list(v), "unverified": []})[1])
    orig = sim.launch_app
    monkeypatch.setattr(sim, "launch_app", lambda *a, **k: (order.append("launch"), orig(*a, **k))[1])
    out = server.tool_session_start({
        "udid": UDID, "app_bundle_id": BUNDLE, "launch_args": ["-a"],
        "env": {"API_TOKEN": "tok123", "MODE": "qa"},
        "seed": {"Onboarded": True}})
    assert order == ["seed", "launch"]  # seed lands before the app reads it
    rec = json.loads(open(out["session_json"]).read())
    assert rec["launch_args"] == ["-a"]
    assert rec["launch_env"] == {"API_TOKEN": "<REDACTED:length=6>", "MODE": "qa"}
    assert rec["defaults_seed"]["values"] == {"Onboarded": True}
    assert rec["launches"][0]["pid"] == 777
    assert rec["launches"][0]["kind"] == "session_start"
    assert "tok123" not in json.dumps(rec)


def test_unverified_seed_stops_the_launch(monkeypatch, simctl):
    monkeypatch.setattr(prefs, "write_defaults",
                        lambda *a: {"verified": [], "unverified": ["Onboarded"]})
    with pytest.raises(errors.SimdriveError) as e:
        server.tool_session_start({"udid": UDID, "app_bundle_id": BUNDLE,
                                   "seed": {"Onboarded": True}})
    assert e.value.code == "seed_unverified"
    assert _launches(simctl) == []


@pytest.mark.parametrize("bad", [
    {"launch_args": "-a"},
    {"env": ["A=1"]},
    {"seed": {}},
])
def test_bad_shapes_are_rejected(simctl, bad):
    with pytest.raises(errors.SimdriveError):
        server.tool_session_start({"udid": UDID, "app_bundle_id": BUNDLE, **bad})


def test_launch_options_need_a_bundle(simctl):
    with pytest.raises(errors.SimdriveError):
        server.tool_session_start({"udid": UDID, "launch_args": ["-a"]})


def test_relaunch_reuses_args_then_replaces_them_and_records_both(simctl):
    out = server.tool_session_start({"udid": UDID, "app_bundle_id": BUNDLE,
                                     "launch_args": ["-first"], "env": {"A": "1"}})
    sid = out["session_id"]
    s = session.get(sid)
    s.last_marks = [{"id": 1}]
    r1 = server.tool_relaunch({"session_id": sid})
    r2 = server.tool_relaunch({"session_id": sid, "launch_args": ["-second"]})
    launches = _launches(simctl)
    assert launches[1]["args"][-1] == "-first"         # reused
    assert launches[2]["args"][-1] == "-second"        # replaced
    assert launches[2]["env"]["SIMCTL_CHILD_A"] == "1"  # env kept
    assert all("--terminate-running-process" in c["args"] for c in launches[1:])
    assert r1["ok"] and r2["launch_args"] == ["-second"]
    assert s.last_marks == []  # stale marks dropped after relaunch
    rec = session_record.read(s)
    assert [l["kind"] for l in rec["launches"]] == ["session_start", "relaunch", "relaunch"]
    rows = [json.loads(l) for l in (s.workdir / "actions.jsonl").read_text().splitlines()]
    assert [r["action"] for r in rows] == ["relaunch", "relaunch"]


def test_relaunch_reports_a_crash(monkeypatch, simctl):
    out = server.tool_session_start({"udid": UDID, "app_bundle_id": BUNDLE})
    monkeypatch.setattr(session, "_verify_launch", lambda *a, **k: {
        "state": "launched_then_exited", "crash_report_path": None, "recovery": "r",
        "last_observed_state": "not-running"})
    r = server.tool_relaunch({"session_id": out["session_id"]})
    assert r["state"] == "launched_then_exited"
    assert r["verify_launch"]["reached_foreground"] is False


def test_relaunch_without_bundle_is_rejected(simctl):
    out = server.tool_session_start({"udid": UDID})
    with pytest.raises(errors.SimdriveError):
        server.tool_relaunch({"session_id": out["session_id"]})
