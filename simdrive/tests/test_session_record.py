"""session.json and actions.jsonl form a complete, honest session record.

session.json ties a session folder to the device, OS, app build and simdrive
build that produced it. actions.jsonl gets a row for every tool that reads or
changes state. A write failure is reported to the caller instead of leaving a
record that looks complete but is missing rows.
"""
from __future__ import annotations

import hashlib
import json
import plistlib
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

from simdrive import server, session, session_record
from simdrive.observe import Observation
from simdrive.sim import Device

UDID = "REC-UDID-0001"


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(server, "_entitlement_gate", lambda: None)
    session._SESSIONS.clear()
    yield
    session._SESSIONS.clear()


def _fake_app(tmp_path: Path, with_dylib: bool = True) -> Path:
    app = tmp_path / "Palace.app"
    app.mkdir()
    with open(app / "Info.plist", "wb") as f:
        plistlib.dump({"CFBundleExecutable": "Palace"}, f)
    (app / "Palace").write_bytes(b"stub-executable")
    if with_dylib:
        (app / "Palace.debug.dylib").write_bytes(b"the real app code")
    return app


def _start(monkeypatch, tmp_path, app: Path | None, bundle="org.example.app", **kw):
    dev = Device(udid=UDID, name="iPhone 17 Pro (pool-1)", os_version="26.5", state="Booted")
    monkeypatch.setattr(session.sim, "find_device", lambda **k: dev)
    monkeypatch.setattr(session.sim, "launch_app", lambda *a, **k: 4242)
    monkeypatch.setattr(session, "_verify_launch", lambda *a, **k: None)
    monkeypatch.setattr(session.sim, "get_app_container",
                        lambda udid, bid, kind="data": app if app else (_ for _ in ()).throw(
                            session.sim.SimError("not installed")))
    return session.start(udid=UDID, app_bundle_id=bundle, **kw)


def test_session_json_records_device_app_build_and_simdrive_build(monkeypatch, tmp_path):
    app = _fake_app(tmp_path)
    s = _start(monkeypatch, tmp_path, app)
    rec = json.loads((s.workdir / "session.json").read_text())

    assert rec["udid"] == UDID
    assert rec["device"] == "iPhone 17 Pro (pool-1)"
    assert rec["os_version"] == "26.5"
    assert rec["app_bundle_id"] == "org.example.app"
    assert rec["verify_launch"] == {"performed": True, "reached_foreground": True}
    assert rec["started_at"] == pytest.approx(s.started_at)
    assert rec["app_binary"]["executable_sha256"] == hashlib.sha256(b"stub-executable").hexdigest()
    assert rec["app_binary"]["debug_dylib_sha256"] == hashlib.sha256(b"the real app code").hexdigest()
    from simdrive import __version__
    assert rec["simdrive"]["version"] == __version__
    assert rec["launch_args"] == [] and rec["launch_env"] == {}


def test_session_json_without_debug_dylib_hashes_only_the_executable(monkeypatch, tmp_path):
    s = _start(monkeypatch, tmp_path, _fake_app(tmp_path, with_dylib=False))
    rec = session_record.read(s)
    assert rec["app_binary"]["executable_sha256"]
    assert rec["app_binary"]["debug_dylib"] is None
    assert rec["app_binary"]["debug_dylib_sha256"] is None


def test_session_json_records_a_failed_launch_verification(monkeypatch, tmp_path):
    app = _fake_app(tmp_path)
    dev = Device(udid=UDID, name="X", os_version="26.5", state="Booted")
    monkeypatch.setattr(session.sim, "find_device", lambda **k: dev)
    monkeypatch.setattr(session.sim, "launch_app", lambda *a, **k: 1)
    monkeypatch.setattr(session.sim, "get_app_container", lambda *a, **k: app)
    monkeypatch.setattr(session, "_verify_launch", lambda *a, **k: {
        "state": "launched_then_exited", "crash_report_path": "/x.ips",
        "recovery": "r", "last_observed_state": "not-running"})
    s = session.start(udid=UDID, app_bundle_id="org.example.app")
    rec = session_record.read(s)
    assert rec["verify_launch"]["reached_foreground"] is False
    assert rec["verify_launch"]["crash_report_path"] == "/x.ips"
    assert rec["state"] == "launched_then_exited"


def test_app_not_installed_is_recorded_not_raised(monkeypatch, tmp_path):
    s = _start(monkeypatch, tmp_path, None)
    rec = session_record.read(s)
    assert rec["app_binary"]["executable_sha256"] is None
    assert "not installed" in rec["app_binary"]["error"]


def test_simdrive_build_reports_the_loaded_checkouts_sha():
    info = session_record.simdrive_build()
    src = Path(session_record.__file__).parent
    head = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    assert info["git_sha"] == head
    assert isinstance(info["git_dirty"], bool)


def test_session_json_write_failure_is_reported_on_session_start(monkeypatch, tmp_path):
    app = _fake_app(tmp_path)
    monkeypatch.setattr(session_record, "write", lambda s, rec: "OSError: disk full")
    dev = Device(udid=UDID, name="X", os_version="26.5", state="Booted")
    monkeypatch.setattr(session.sim, "find_device", lambda **k: dev)
    monkeypatch.setattr(session.sim, "launch_app", lambda *a, **k: 1)
    monkeypatch.setattr(session, "_verify_launch", lambda *a, **k: None)
    monkeypatch.setattr(session.sim, "get_app_container", lambda *a, **k: app)
    out = server.call_tool("session_start", {"udid": UDID, "app_bundle_id": "org.example.app"})
    assert out["session_record"]["degraded"] is True
    assert out["session_record"]["errors"][0]["what"] == "session.json"


# ── actions.jsonl ────────────────────────────────────────────────────────────


def _bare_session(tmp_path) -> session.Session:
    s = session.Session(
        session_id="rec-1",
        device=Device(udid=UDID, name="iPhone 17 Pro", os_version="26.5", state="Booted"),
        workdir=tmp_path / "wd", app_bundle_id="org.example.app",
    )
    s.workdir.mkdir(parents=True)
    session._SESSIONS[s.session_id] = s
    return s


def _rows(s) -> list[dict]:
    p = s.workdir / "actions.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def _png(path: Path) -> Path:
    Image.new("RGB", (100, 200), (9, 9, 9)).save(path)
    return path


def test_append_action_failure_is_returned_and_reported_once(tmp_path):
    s = _bare_session(tmp_path)
    (s.workdir / "actions.jsonl").mkdir()  # a directory where the log file goes
    assert session.append_action(s, {"action": "tap"}) is False
    status = session.take_record_status(s)
    assert status["degraded"] is True and status["errors"][0]["what"] == "tap"
    assert session.take_record_status(s) is None  # not repeated on the next call


def test_degraded_record_reaches_the_tool_response(monkeypatch, tmp_path):
    s = _bare_session(tmp_path)
    (s.workdir / "actions.jsonl").mkdir()
    monkeypatch.setattr(server.sim, "get_log_tail", lambda *a, **k: "a\nb")
    out = server.call_tool("logs", {"session_id": s.session_id})
    assert out["ok"] is True
    assert out["session_record"]["degraded"] is True


def test_clean_record_adds_no_session_record_key(monkeypatch, tmp_path):
    s = _bare_session(tmp_path)
    monkeypatch.setattr(server.sim, "get_log_tail", lambda *a, **k: "a\nb")
    out = server.call_tool("logs", {"session_id": s.session_id})
    assert "session_record" not in out


def test_observe_logs_defaults_dismiss_and_end_each_write_a_row(monkeypatch, tmp_path):
    s = _bare_session(tmp_path)
    png = _png(tmp_path / "o.png")
    obs = Observation(screenshot_path=png, annotated_path=None, screenshot_w=100,
                      screenshot_h=200, window_bounds=None, captured_at=0.0, marks=[])
    monkeypatch.setattr(server.observe, "observe", lambda *a, **k: obs)
    monkeypatch.setattr(server.sim, "get_log_tail", lambda *a, **k: "l1\nl2\nl3")
    monkeypatch.setattr(server.prefs, "read_defaults",
                        lambda *a, **k: {"values": {"Flag": 1, "AuthToken": "abc"}})
    monkeypatch.setattr(server.prefs, "write_defaults", lambda *a, **k: {"written": 2})
    monkeypatch.setattr(server.act, "swipe", lambda *a, **k: None)
    monkeypatch.setattr(session.sim, "terminate_app", lambda *a, **k: None)

    server.tool_observe({"session_id": s.session_id})
    server.tool_logs({"session_id": s.session_id, "lines": 3})
    server.tool_app_defaults({"session_id": s.session_id})
    server.tool_set_app_defaults({"session_id": s.session_id,
                                  "values": {"Flag": True, "UserPassword": "hunter22"}})
    server.tool_dismiss_sheet({"session_id": s.session_id})
    server.tool_session_end({"session_id": s.session_id})

    rows = _rows(s)
    assert [r["action"] for r in rows] == [
        "observe", "logs", "app_defaults", "set_app_defaults", "dismiss_sheet", "session_end"]
    assert rows[0]["screenshot_path"] == str(png)
    assert rows[1]["returned_lines"] == 3
    assert rows[2]["returned_keys"] == ["AuthToken", "Flag"]
    assert "abc" not in json.dumps(rows[2])  # read values are not copied into the log
    assert rows[3]["args"]["values"] == {"Flag": True, "UserPassword": "<REDACTED:length=8>"}
    assert rows[4]["args"]["direction"] == "down"
    assert "hunter22" not in (s.workdir / "actions.jsonl").read_text()


def test_session_end_stamps_session_json(monkeypatch, tmp_path):
    s = _bare_session(tmp_path)
    session_record.write(s, {"schema": session_record.SCHEMA})
    monkeypatch.setattr(session.sim, "terminate_app", lambda *a, **k: None)
    out = server.tool_session_end({"session_id": s.session_id})
    assert "session_record" not in out
    assert isinstance(session_record.read(s)["ended_at"], float)


def test_session_end_reports_a_degraded_record(monkeypatch, tmp_path):
    s = _bare_session(tmp_path)
    monkeypatch.setattr(session.sim, "terminate_app", lambda *a, **k: None)
    # no session.json was ever written, so the end stamp cannot be applied
    out = server.tool_session_end({"session_id": s.session_id})
    assert out["session_record"]["degraded"] is True
