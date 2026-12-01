"""Live: a canary typed into a secure field appears nowhere in the session.

Needs a claimed, booted simulator with TestKitApp installed
(TestKitApp/build.sh <udid>) and host AX permission:

    SIMDRIVE_LIVE_UDID_A=<udid> pytest -m live tests/test_live_redaction_canary.py

The control half types a second value into a plain field and asserts that the
same grep and OCR DO find it, so a pass is not a detector that cannot fire.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.live

UDID = os.environ.get("SIMDRIVE_LIVE_UDID_A")
BUNDLE = "io.synctek.specterqa.testkit"
# Letters OCR does not confuse (no l/1/I/0/O), so a miss is not a misread.
CANARY = "WombatQuest"    # into the secure field
CONTROL = "MangoKiwiTen"  # into a plain field, must be found


def _mark(marks, *, role=None, text=None):
    for m in marks:
        if role and m.get("role") == role:
            return m
        if text and (m.get("text") or "") == text:
            return m
    return None


def _ocr_hits(root: Path, needle: str) -> list[str]:
    from simdrive import som
    hits = []
    for png in root.rglob("*.png"):
        for m in som.detect_marks(png):
            if needle.lower() in (m.text or "").replace(" ", "").lower():
                hits.append(f"{png.name}: {m.text!r}")
    return hits


def _grep_hits(root: Path, needle: str) -> list[str]:
    b = needle.encode()
    return [str(p) for p in root.rglob("*") if p.is_file() and b in p.read_bytes()]


@pytest.mark.skipif(not UDID, reason="needs a claimed, booted sim with TestKitApp")
def test_canary_absent_from_session_folder_and_every_png(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path))
    monkeypatch.delenv("SIMDRIVE_DISABLE_REDACTION", raising=False)
    from simdrive import server, session

    session._SESSIONS.clear()
    out = server.call_tool("session_start", {"udid": UDID, "app_bundle_id": BUNDLE})
    sid = out["session_id"]
    try:
        time.sleep(2)
        server.call_tool("record_start", {"session_id": sid, "name": "canary"})
        obs = server.call_tool("observe", {"session_id": sid})
        pw = _mark(obs["marks"], role="secure_text_field")
        first = _mark(obs["marks"], text="First Name")
        assert pw and first, [(m.get("role"), m.get("text")) for m in obs["marks"]]

        r = server.call_tool("type_text", {"session_id": sid, "text": CANARY,
                                           "tap_first": {"mark": pw["id"]}})
        assert r["redacted"] is True and r["focus"] == "secure", r
        server.call_tool("observe", {"session_id": sid})
        obs = server.call_tool("observe", {"session_id": sid})
        first = _mark(obs["marks"], text="First Name") or first
        server.call_tool("type_text", {"session_id": sid, "text": CONTROL,
                                       "tap_first": {"mark": first["id"]}})
        server.call_tool("observe", {"session_id": sid})
        server.call_tool("record_stop", {"session_id": sid})
    finally:
        server.call_tool("session_end", {"session_id": sid, "terminate_app": True})

    # control: the detectors can see a typed value when it is present
    assert _grep_hits(tmp_path, CONTROL), "grep cannot find the plain-field control"
    assert _ocr_hits(tmp_path, CONTROL), "OCR cannot find the plain-field control"
    # the canary is nowhere
    assert _grep_hits(tmp_path, CANARY) == []
    assert _ocr_hits(tmp_path, CANARY) == []
    metas = list(tmp_path.rglob("*.meta.json"))
    assert any('"redacted": true' in p.read_text() for p in metas), "no PNG was masked"


@pytest.mark.skipif(not UDID, reason="needs a claimed, booted sim with TestKitApp")
def test_secure_typing_is_pasted_verified_and_leaves_no_pasteboard(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path))
    from simdrive import errors, server, session, sim

    session._SESSIONS.clear()
    out = server.call_tool("session_start", {"udid": UDID, "app_bundle_id": BUNDLE})
    sid = out["session_id"]
    try:
        time.sleep(2)
        obs = server.call_tool("observe", {"session_id": sid})
        # fresh launch: nothing focused, so nothing may be sent
        with pytest.raises(errors.SimdriveError) as e:
            server.call_tool("type_text", {"session_id": sid, "text": "x"})
        assert e.value.code == "no_keyboard_focus"

        pw = _mark(obs["marks"], role="secure_text_field")
        r = server.call_tool("type_text", {"session_id": sid, "text": "123456789",
                                           "tap_first": {"mark": pw["id"]}})
        assert r["injection_method"] == "paste", r
        assert r["length_check"] == {"verified": True, "expected": 9, "landed": 9}, r
        assert r["ok"] is True
        assert sim.get_pasteboard(UDID) == ""
    finally:
        server.call_tool("session_end", {"session_id": sid, "terminate_app": True})
