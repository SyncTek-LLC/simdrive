"""type_text checks focus before sending, pastes secure values, clears the
pasteboard, and reads the landed length back through AX."""
from __future__ import annotations

import pytest
from PIL import Image

from simdrive import act, ax, errors, hid_inject, observe as obs_mod, redact, server, session, sim
from simdrive.observe import Observation
from simdrive.sim import Device


@pytest.fixture
def s(monkeypatch, tmp_path):
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(server, "_entitlement_gate", lambda: None)
    session._SESSIONS.clear()
    sess = session.Session(
        session_id="typ-1",
        device=Device(udid="TYP-UDID", name="iPhone 17 Pro", os_version="26.5", state="Booted"),
        workdir=tmp_path / "wd",
    )
    sess.workdir.mkdir(parents=True)
    sess.last_screenshot_w, sess.last_screenshot_h = 300, 200
    session._SESSIONS[sess.session_id] = sess

    def fake_observe(udid, out_dir, **kw):
        out_dir.mkdir(parents=True, exist_ok=True)
        p = out_dir / "o.png"
        Image.new("RGB", (300, 200)).save(p)
        return Observation(screenshot_path=p, annotated_path=None, screenshot_w=300,
                           screenshot_h=200, window_bounds=None, captured_at=0.0, marks=[])
    monkeypatch.setattr(obs_mod, "observe", fake_observe)
    monkeypatch.setattr(server.time, "sleep", lambda x: None)
    yield sess
    session._SESSIONS.clear()


def _calls(monkeypatch):
    calls = []
    monkeypatch.setattr(act, "type_text", lambda t, udid=None: calls.append(("keys", t)))
    monkeypatch.setattr(act, "paste_text", lambda t, udid=None: calls.append(("paste", t)))
    monkeypatch.setattr(act, "_backend", lambda: "hid")
    return calls


def _focus(monkeypatch, state, value_length=None):
    field = None if state in ("none", "unknown") else {
        "role": "AXTextField", "secure": state == "secure", "identifier": "f",
        "value_length": value_length}
    monkeypatch.setattr(redact, "classify_focus",
                        lambda *a, **k: {"state": state, "reason": None, "field": field})


def _readback(monkeypatch, lengths):
    seq = list(lengths)
    monkeypatch.setattr(ax, "focused_text_field",
                        lambda *a, **k: {"secure": True, "value_length": seq.pop(0) if len(seq) > 1 else seq[0]})


def test_no_focus_errors_before_anything_is_sent(monkeypatch, s):
    calls = _calls(monkeypatch)
    _focus(monkeypatch, "none")
    with pytest.raises(errors.SimdriveError) as e:
        server.tool_type_text({"session_id": s.session_id, "text": "abc"})
    assert e.value.code == "no_keyboard_focus"
    assert calls == []


def test_require_focus_false_sends_anyway(monkeypatch, s):
    calls = _calls(monkeypatch)
    _focus(monkeypatch, "none")
    out = server.tool_type_text({"session_id": s.session_id, "text": "abc",
                                 "require_focus": False})
    assert calls == [("keys", "abc")] and out["dispatch_succeeded"] is True


def test_secure_field_is_pasted_and_length_verified(monkeypatch, s):
    calls = _calls(monkeypatch)
    _focus(monkeypatch, "secure", value_length=None)
    _readback(monkeypatch, [9])
    out = server.tool_type_text({"session_id": s.session_id, "text": "123456789"})
    assert calls == [("paste", "123456789")]
    assert out["injection_method"] == "paste"
    assert out["ok"] is True
    assert out["length_check"] == {"verified": True, "expected": 9, "landed": 9}


def test_short_landing_in_a_secure_field_is_an_error(monkeypatch, s):
    """The measured failure: a 9-character PIN landed as 3."""
    _calls(monkeypatch)
    _focus(monkeypatch, "secure")
    _readback(monkeypatch, [3])
    out = server.tool_type_text({"session_id": s.session_id, "text": "123456789"})
    assert out["ok"] is False
    assert out["error"]["code"] == "typed_length_mismatch"
    assert out["length_check"]["landed"] == 3


def test_length_check_counts_text_already_in_the_field(monkeypatch, s):
    _calls(monkeypatch)
    _focus(monkeypatch, "plain", value_length=4)
    _readback(monkeypatch, [7])
    out = server.tool_type_text({"session_id": s.session_id, "text": "abc"})
    assert out["length_check"] == {"verified": True, "expected": 7, "landed": 7}


def test_plain_field_mismatch_is_reported_but_not_an_error(monkeypatch, s):
    """Autocorrect can change a plain field's length; only report it."""
    _calls(monkeypatch)
    _focus(monkeypatch, "plain", value_length=0)
    _readback(monkeypatch, [2])
    out = server.tool_type_text({"session_id": s.session_id, "text": "abc"})
    assert out["ok"] is True and out["length_check"]["verified"] is False


def test_unclassified_field_is_keyed_and_unverified(monkeypatch, s):
    calls = _calls(monkeypatch)
    _focus(monkeypatch, "unknown")
    out = server.tool_type_text({"session_id": s.session_id, "text": "abc"})
    assert calls == [("keys", "abc")]
    assert out["length_check"]["verified"] is None


def test_secret_flag_pastes_even_into_a_plain_field(monkeypatch, s):
    calls = _calls(monkeypatch)
    _focus(monkeypatch, "plain", value_length=0)
    _readback(monkeypatch, [3])
    server.tool_type_text({"session_id": s.session_id, "text": "abc", "secret": True})
    assert calls == [("paste", "abc")]


# ── act.paste_text ──────────────────────────────────────────────────────────


def test_paste_text_sets_pastes_then_clears(monkeypatch):
    seq = []
    monkeypatch.setattr(sim, "set_pasteboard", lambda u, t: seq.append(("set", t)))
    monkeypatch.setattr(hid_inject, "chord", lambda u, m, k: seq.append(("chord", m, k)))
    monkeypatch.setattr(act.time, "sleep", lambda x: None)
    act.paste_text("s3cret", udid="U")
    assert seq == [("set", "s3cret"), ("chord", "cmd", "v"), ("set", "")]


def test_paste_text_clears_the_pasteboard_when_the_paste_fails(monkeypatch):
    seq = []
    monkeypatch.setattr(sim, "set_pasteboard", lambda u, t: seq.append(("set", t)))

    def boom(*a):
        raise RuntimeError("hid down")
    monkeypatch.setattr(hid_inject, "chord", boom)
    monkeypatch.setattr(act.time, "sleep", lambda x: None)
    with pytest.raises(RuntimeError):
        act.paste_text("s3cret", udid="U")
    assert seq[-1] == ("set", "")
