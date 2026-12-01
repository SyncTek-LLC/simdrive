"""Secret redaction (docs/REDACTION_SPEC.md): masked PNGs, redacted typed
values, refused reveal taps, and replay that will not type a placeholder."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from PIL import Image

from simdrive import act, ax, hid_inject, observe as obs_mod, recorder, redact, server, session, som
from simdrive.observe import Observation
from simdrive.sim import Device

CANARY = "Zq7CanaryXv"


def _shot(color=(200, 200, 200), size=(300, 200)):
    seen = {}

    def fn(udid, dest):
        seen["path"] = Path(dest)
        Image.new("RGB", size, color).save(dest)
        return dest
    return fn, seen


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("SIMDRIVE_DISABLE_REDACTION", raising=False)
    monkeypatch.setenv("SIMDRIVE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(server, "_entitlement_gate", lambda: None)
    session._SESSIONS.clear()
    yield
    session._SESSIONS.clear()


def _ax_regions(monkeypatch, regions):
    monkeypatch.setattr(ax, "is_available", lambda: True)
    monkeypatch.setattr(ax, "secure_field_bboxes", lambda *a, **k: regions)


# ── screenshots ─────────────────────────────────────────────────────────────


def test_secure_field_bbox_is_painted_black_before_the_png_is_written(monkeypatch, tmp_path):
    _ax_regions(monkeypatch, [[10, 10, 100, 20]])
    fn, seen = _shot()
    dest = tmp_path / "obs" / "a.png"
    meta = redact.capture_screenshot("U", dest, device_name="iPhone", os_version="26.5",
                                     screenshot_fn=fn)
    im = Image.open(dest)
    # inflated by 4 px on every side
    for xy in [(6, 6), (60, 20), (113, 33)]:
        assert im.getpixel(xy) == (0, 0, 0)
    assert im.getpixel((120, 40)) == (200, 200, 200)
    assert meta["redacted"] is True and meta["classified_by_ax"] is True
    assert meta["redacted_regions"] == [{"x": 6, "y": 6, "w": 108, "h": 28}]
    # the unmasked capture lived outside the session folder and is gone
    assert dest.parent not in seen["path"].parents
    assert not seen["path"].exists()
    assert json.loads(dest.with_suffix(".meta.json").read_text())["redacted"] is True


def test_no_secure_field_leaves_pixels_unchanged(monkeypatch, tmp_path):
    _ax_regions(monkeypatch, [])
    fn, _ = _shot()
    dest = tmp_path / "b.png"
    meta = redact.capture_screenshot("U", dest, device_name="iPhone", screenshot_fn=fn)
    assert meta["redacted"] is False
    assert set(Image.open(dest).getdata()) == {(200, 200, 200)}


def test_without_ax_bullet_runs_found_by_ocr_are_masked_and_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(ax, "is_available", lambda: False)
    bullets = som.Mark(id=1, x=20, y=30, w=80, h=20, text="•••••••s", confidence=0.9)
    label = som.Mark(id=2, x=20, y=100, w=80, h=20, text="Password", confidence=0.9)
    monkeypatch.setattr(som, "detect_marks", lambda p: [bullets, label])
    fn, _ = _shot()
    dest = tmp_path / "c.png"
    meta = redact.capture_screenshot("U", dest, device_name="iPhone", screenshot_fn=fn)
    assert Image.open(dest).getpixel((40, 35)) == (0, 0, 0)
    assert meta["classified_by_ax"] is False
    assert meta["redaction_method"] == redact.METHOD_OCR
    assert "unavailable" in meta["classification_error"]
    # marks under the mask are not handed back to the caller
    assert [m.text for m in meta["_ocr_marks"]] == ["Password"]


def test_allow_ax_false_never_touches_ax(monkeypatch, tmp_path):
    monkeypatch.setattr(ax, "is_available", lambda: pytest.fail("AX touched"))
    monkeypatch.setattr(som, "detect_marks", lambda p: [])
    fn, _ = _shot()
    meta = redact.capture_screenshot("U", tmp_path / "d.png", device_name="iPhone",
                                     allow_ax=False, screenshot_fn=fn)
    assert meta["classification_error"] == "ax_routing_disabled"


def test_fail_closed_when_classification_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(redact, "classify_screen",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    fn, seen = _shot()
    dest = tmp_path / "e.png"
    with pytest.raises(redact.RedactionError):
        redact.capture_screenshot("U", dest, device_name="iPhone", screenshot_fn=fn)
    assert not dest.exists()
    assert not seen["path"].exists()


def test_opt_out_writes_unmasked_and_warns(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("SIMDRIVE_DISABLE_REDACTION", "1")
    _ax_regions(monkeypatch, [[10, 10, 100, 20]])
    fn, _ = _shot()
    dest = tmp_path / "f.png"
    meta = redact.capture_screenshot("U", dest, device_name="iPhone", screenshot_fn=fn)
    assert meta["enabled"] is False
    assert Image.open(dest).getpixel((60, 20)) == (200, 200, 200)
    assert "WARN redaction=DISABLED" in capsys.readouterr().err


def test_observe_reports_redaction_and_masks(monkeypatch, tmp_path):
    _ax_regions(monkeypatch, [[0, 0, 50, 50]])
    fn, _ = _shot()
    monkeypatch.setattr(obs_mod.sim, "screenshot", fn)
    monkeypatch.setattr(som, "detect_marks", lambda p: [])
    obs = obs_mod.observe("U", tmp_path / "o", annotate=False, device_name="iPhone",
                          os_version="26.5", allow_ax=False)
    assert obs.to_dict()["redaction"]["enabled"] is True
    assert obs.redaction["classification_error"] == "ax_routing_disabled"


def test_secure_field_value_is_never_its_label(monkeypatch):
    attrs = {"AXRole": "AXTextField", "AXSubrole": "AXSecureTextField",
             "AXValue": "•••••••••", "AXPlaceholderValue": "Password"}
    monkeypatch.setattr(ax, "_attr", lambda e, n: attrs.get(n))
    assert ax._element_label(object()) == "Password"


# ── typed values ────────────────────────────────────────────────────────────


def _sim_session(tmp_path) -> session.Session:
    s = session.Session(
        session_id="red-1",
        device=Device(udid="RED-UDID", name="iPhone 17 Pro", os_version="26.5", state="Booted"),
        workdir=tmp_path / "wd", app_bundle_id="org.example",
    )
    s.workdir.mkdir(parents=True)
    s.last_screenshot_w, s.last_screenshot_h = 300, 200
    session._SESSIONS[s.session_id] = s
    return s


def _stub_io(monkeypatch, tmp_path, focus_state, identifier="field_password"):
    n = {"i": 0}

    def fake_observe(udid, out_dir, **kw):
        n["i"] += 1
        out_dir.mkdir(parents=True, exist_ok=True)
        p = out_dir / f"o{n['i']}.png"
        Image.new("RGB", (300, 200), (n["i"] * 20 % 255, 0, 0)).save(p)
        return Observation(screenshot_path=p, annotated_path=None, screenshot_w=300,
                           screenshot_h=200, window_bounds=None, captured_at=0.0, marks=[])
    monkeypatch.setattr(obs_mod, "observe", fake_observe)
    for name in ("tap", "type_text", "press_key", "paste_text"):
        monkeypatch.setattr(act, name, lambda *a, **k: None)
    monkeypatch.setattr(ax, "focused_text_field", lambda *a, **k: None)
    monkeypatch.setattr(act, "_backend", lambda: "hid")
    monkeypatch.setattr(hid_inject, "chord", lambda *a, **k: None)
    field = None if focus_state in ("none", "unknown") else {
        "role": "AXTextField", "secure": focus_state == "secure",
        "identifier": identifier, "value_length": None}
    monkeypatch.setattr(redact, "classify_focus",
                        lambda *a, **k: {"state": focus_state, "reason": None, "field": field})


@pytest.mark.parametrize("focus,secret,expect_redacted", [
    ("secure", False, True),
    ("plain", True, True),
    ("unknown", False, True),   # fail closed
    ("plain", False, False),
])
def test_type_text_record_redaction(monkeypatch, tmp_path, focus, secret, expect_redacted):
    s = _sim_session(tmp_path)
    _stub_io(monkeypatch, tmp_path, focus)
    out = server.tool_type_text({"session_id": s.session_id, "text": "hunter2",
                                 "secret": secret})
    log = (s.workdir / "actions.jsonl").read_text()
    assert out["redacted"] is expect_redacted
    assert ("hunter2" in log) is (not expect_redacted)
    if expect_redacted:
        assert "<REDACTED:length=7>" in log


def test_type_text_recording_stores_placeholder_and_secret_key(monkeypatch, tmp_path):
    s = _sim_session(tmp_path)
    _stub_io(monkeypatch, tmp_path, "secure")
    monkeypatch.setattr(recorder, "recordings_root", lambda: tmp_path / "recs")
    server.tool_record_start({"session_id": s.session_id, "name": "pw"})
    server.tool_type_text({"session_id": s.session_id, "text": "hunter2"})
    out = server.tool_record_stop({"session_id": s.session_id})
    rec_dir = tmp_path / "recs"
    texts = "".join(p.read_text(errors="ignore") for p in rec_dir.rglob("*")
                    if p.is_file() and p.suffix in (".yaml", ".yml", ".json", ".jsonl"))
    assert "hunter2" not in texts
    doc = yaml.safe_load(next(rec_dir.rglob("*.yaml")).read_text())
    step = [st for st in doc["steps"] if st["action"] == "type_text"][0]
    assert step["args"]["text"] == "<REDACTED:length=7>"
    assert step["args"]["secret_key"] == "field_password"
    assert doc["redaction"] == {"enabled": True}


def test_set_text_into_secure_field_is_redacted(monkeypatch, tmp_path):
    s = _sim_session(tmp_path)
    monkeypatch.setattr(ax, "set_text", lambda *a, **k: {"ok": True, "value": CANARY, "secure": True})
    out = server.tool_set_text({"session_id": s.session_id, "text": CANARY})
    assert out["value"] == f"<REDACTED:length={len(CANARY)}>"
    assert CANARY not in (s.workdir / "actions.jsonl").read_text()


# ── reveal guard ────────────────────────────────────────────────────────────


def _marks(with_roles=True):
    role = (lambda r: r) if with_roles else (lambda r: None)
    return [
        {"id": 1, "text": "Password", "bbox": [20, 100, 200, 40], "role": role("secure_text_field")},
        {"id": 2, "text": "Show", "bbox": [230, 105, 50, 30], "role": role("button")},
        {"id": 3, "text": "Show more", "bbox": [20, 300, 120, 30], "role": role("button")},
    ]


def test_tap_on_show_beside_secure_field_is_refused(tmp_path):
    s = _sim_session(tmp_path)
    s.last_marks = _marks()
    with pytest.raises(server.errors.SimdriveError) as e:
        server.tool_tap({"session_id": s.session_id, "text": "Show"})
    assert e.value.code == "reveal_refused"


def test_coordinate_tap_on_show_is_refused_too(tmp_path):
    s = _sim_session(tmp_path)
    s.last_marks = _marks()
    with pytest.raises(server.errors.SimdriveError):
        server.tool_tap({"session_id": s.session_id, "x": 250, "y": 120})


def test_allow_reveal_lets_the_tap_through(monkeypatch, tmp_path):
    s = _sim_session(tmp_path)
    s.last_marks = _marks()
    monkeypatch.setattr(act, "tap", lambda *a, **k: (1, 1))
    out = server.tool_tap({"session_id": s.session_id, "text": "Show",
                           "allow_reveal": True, "verify_change": False})
    assert out["ok"] is True


def test_show_with_no_role_information_is_refused():
    marks = _marks(with_roles=False)
    assert redact.reveal_guard(marks[1], marks)


def test_unrelated_show_more_is_allowed():
    marks = _marks()
    assert redact.reveal_guard(marks[2], marks) is None


# ── replay ──────────────────────────────────────────────────────────────────


def test_replay_refuses_to_type_a_placeholder_without_the_secret(monkeypatch):
    monkeypatch.delenv("SIMDRIVE_REPLAY_SECRET_FIELD_PASSWORD", raising=False)
    with pytest.raises(redact.RedactionError, match="SIMDRIVE_REPLAY_SECRET_FIELD_PASSWORD"):
        redact.replay_text({"text": "<REDACTED:length=7>", "secret_key": "field_password"})


def test_replay_fills_the_placeholder_from_env(monkeypatch):
    monkeypatch.setenv("SIMDRIVE_REPLAY_SECRET_DEFAULT", "hunter2")
    assert redact.replay_text({"text": "<REDACTED:length=7>"}) == "hunter2"
    assert redact.replay_text({"text": "plain"}) == "plain"


def test_replay_step_types_the_env_secret_not_the_placeholder(monkeypatch):
    typed = []
    monkeypatch.setattr(act, "type_text", lambda text, udid=None: typed.append(text))
    monkeypatch.setenv("SIMDRIVE_REPLAY_SECRET_PIN", "1234")
    step = {"action": "type_text", "args": {"text": "<REDACTED:length=4>", "secret_key": "pin"}}
    sess = SimpleNamespace(device=SimpleNamespace(udid="U"), target="simulator",
                           last_marks=[], wda_client=None)
    recorder._execute_step(step, sess)
    assert typed == ["1234"]


def test_focused_field_identifier_is_a_plain_str(monkeypatch):
    """PyObjC hands back NSString subclasses; a recording YAML cannot hold one."""
    class NSStr(str):
        pass
    el = object()
    attrs = {"AXRole": "AXTextField", "AXSubrole": "AXSecureTextField",
             "AXFocused": True, "AXIdentifier": NSStr("field_password")}
    monkeypatch.setattr(ax, "_content_group_and_frame", lambda *a, **k: (el, {}))
    monkeypatch.setattr(ax, "_attr", lambda e, n: attrs.get(n))
    monkeypatch.setattr(ax, "_children", lambda e: [])
    f = ax.focused_text_field("iPhone", os_version="26.5")
    assert type(f["identifier"]) is str and f["secure"] is True
