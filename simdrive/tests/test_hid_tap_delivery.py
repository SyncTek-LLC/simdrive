"""A tap the helper did not deliver must fail, never count as executed.

The native helper sends HID messages fire-and-forget. A NULL touch message or
an error in the send completion only reached stderr, and the helper still
exited 0, so `hid_inject.tap` returned normally and replay marked the step
"executed" although the app never saw a touch. These tests drive
`hid_inject` against a stand-in helper; no simulator is needed.
"""
from __future__ import annotations

import logging
import stat
from pathlib import Path

import pytest

from simdrive import hid_inject

UDID = "00000000-0000-0000-0000-000000000000"


def _fake_helper(tmp_path: Path, monkeypatch, stderr: str, rc: int) -> Path:
    script = tmp_path / "simdrive-input"
    script.write_text(f"#!/bin/sh\nprintf '%s\\n' '{stderr}' >&2\nexit {rc}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(hid_inject, "_binary_path", lambda: script)
    return script


@pytest.mark.parametrize("stderr", [
    "send error: Error Domain=SimulatorKit Code=1 \"device not ready\"",
    "null message",
])
def test_tap_with_undelivered_message_raises_even_on_rc_0(tmp_path, monkeypatch, stderr):
    _fake_helper(tmp_path, monkeypatch, stderr, rc=0)
    with pytest.raises(RuntimeError, match="not delivered"):
        hid_inject.tap(UDID, 100.0, 200.0)


def test_type_text_with_send_error_raises_even_on_rc_0(tmp_path, monkeypatch):
    _fake_helper(tmp_path, monkeypatch, "send error: Error Domain=x Code=2", rc=0)
    with pytest.raises(RuntimeError, match="not delivered"):
        hid_inject.type_text(UDID, "abc")


def test_tap_with_clean_stderr_and_rc_0_succeeds(tmp_path, monkeypatch):
    _fake_helper(tmp_path, monkeypatch, "", rc=0)
    hid_inject.tap(UDID, 100.0, 200.0)


def test_successful_call_logs_the_helper_stage_lines_at_info(tmp_path, monkeypatch, caplog):
    """The slow tap is intermittent: a green CI run must also show where the
    time went in each helper call, so the stage lines are logged on success."""
    script = tmp_path / "simdrive-input"
    script.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' 'simdrive-input 0.010 stage=load ok' >&2\n"
        "printf '%s\\n' 'simdrive-input 0.020 stage=ctx ok' >&2\n"
        "printf '%s\\n' 'simdrive-input 0.030 stage=set ok n=7' >&2\n"
        "printf '%s\\n' 'unrelated helper text' >&2\n"
        "exit 0\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(hid_inject, "_binary_path", lambda: script)
    with caplog.at_level(logging.INFO, logger="simdrive.hid_inject"):
        hid_inject.tap(UDID, 100.0, 200.0)
    msgs = [r.getMessage() for r in caplog.records
            if r.name == "simdrive.hid_inject" and r.levelno == logging.INFO]
    assert len(msgs) == 1, msgs
    assert "tap" in msgs[0]
    assert "0.010 stage=load ok" in msgs[0]
    assert "0.020 stage=ctx ok" in msgs[0]
    assert "0.030 stage=set ok n=7" in msgs[0]
    assert "unrelated helper text" not in msgs[0]


def test_helper_timeout_raises_with_partial_stderr(tmp_path, monkeypatch):
    """A helper that hangs must fail with what it printed before the kill, so
    a CI log shows the stage where the time went."""
    script = tmp_path / "simdrive-input"
    # exec: the kill must reach sleep itself, or its open pipe blocks the read.
    script.write_text(
        "#!/bin/sh\nprintf '%s\\n' 'simdrive-input 0.001 stage=load ok' >&2\nexec sleep 5\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(hid_inject, "_binary_path", lambda: script)
    with pytest.raises(Exception) as excinfo:
        hid_inject._run([UDID, "tap", "1.00", "2.00"], timeout=0.5)
    assert isinstance(excinfo.value, RuntimeError), repr(excinfo.value)
    assert "timed out after 0.5 s" in str(excinfo.value)
    assert "stage=load ok" in str(excinfo.value)


def test_helper_timeout_logs_the_partial_stage_lines_at_info(tmp_path, monkeypatch, caplog):
    """A killed helper must also leave its stage times in the job log: a
    replay step can swallow the exception text, the log line stays."""
    script = tmp_path / "simdrive-input"
    script.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' 'simdrive-input 0.001 stage=load ok' >&2\n"
        "printf '%s\\n' 'simdrive-input 0.002 stage=ctx ok' >&2\n"
        "exec sleep 5\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(hid_inject, "_binary_path", lambda: script)
    with caplog.at_level(logging.INFO, logger="simdrive.hid_inject"):
        with pytest.raises(RuntimeError, match="timed out"):
            hid_inject._run([UDID, "tap", "1.00", "2.00"], timeout=0.5)
    msgs = [r.getMessage() for r in caplog.records
            if r.name == "simdrive.hid_inject" and r.levelno == logging.INFO]
    assert len(msgs) == 1, msgs
    assert "timed out" in msgs[0]
    assert "0.001 stage=load ok" in msgs[0]
    assert "0.002 stage=ctx ok" in msgs[0]


def test_tap_with_nonzero_rc_raises_with_helper_text(tmp_path, monkeypatch):
    _fake_helper(tmp_path, monkeypatch, "send timeout: 1 of 2 messages not completed", rc=14)
    with pytest.raises(RuntimeError, match="rc=14.*send timeout"):
        hid_inject.tap(UDID, 100.0, 200.0)
