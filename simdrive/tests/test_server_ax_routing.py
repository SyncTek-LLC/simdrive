"""Hermetic tests for INIT-2026-641 Wave 2 — server.py's AX routing guard.

`_ax_routing_allowed` is the actual routing decision `observe.observe()`'s
`allow_ax` argument encodes: computed from live `session.all_sessions()`
state, not a flag a caller sets. `tool_observe` must thread `device_name`
and this decision through to `observe.observe()` on every simulator call.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from PIL import Image

from simdrive import server, session
from simdrive.observe import Observation
from simdrive.sim import Device


def _sim_session(tmp_path, sid, device_name="iPhone 17 Pro Max"):
    s = session.Session(
        session_id=sid,
        device=Device(udid=f"UDID-{sid}", name=device_name, os_version="26.3", state="Booted"),
        workdir=tmp_path / f"wd-{sid}",
        target="simulator",
    )
    s.workdir.mkdir(parents=True, exist_ok=True)
    session._SESSIONS[sid] = s
    return s


def _png(path: Path, w=1320, h=2868) -> Path:
    Image.new("RGB", (w, h), (5, 5, 5)).save(path)
    return path


def _fake_observation(png_path: Path) -> Observation:
    return Observation(
        screenshot_path=png_path,
        annotated_path=None,
        screenshot_w=1320,
        screenshot_h=2868,
        window_bounds=None,
        captured_at=0.0,
        marks=[],
    )


def setup_function(_fn):
    # `_ax_routing_allowed` reads the live global session count — the whole
    # point of the guard being state-derived, not a flag. That means these
    # tests need a CLEAN session table, not just their own ids removed:
    # anything another test file left behind (the codebase-wide convention —
    # see test_replay_outcome_verification.py's `_make_sim_session` — is
    # `_SESSIONS.clear()`, not selective pop) would otherwise silently trip
    # the multi-sim guard here.
    session._SESSIONS.clear()


def teardown_function(_fn):
    session._SESSIONS.clear()


def test_ax_routing_allowed_with_single_simulator_session(tmp_path):
    s = _sim_session(tmp_path, "ax-routing-solo")
    assert server._ax_routing_allowed(s) is True


def test_ax_routing_disallowed_with_multiple_concurrent_simulator_sessions(tmp_path):
    s1 = _sim_session(tmp_path, "ax-routing-multi-1")
    _s2 = _sim_session(tmp_path, "ax-routing-multi-2")
    assert server._ax_routing_allowed(s1) is False


def test_ax_routing_ignores_device_target_sessions_in_the_count(tmp_path):
    """A concurrent target=device session doesn't contend for a Simulator
    window — it must not trip the multi-sim guard."""
    s = _sim_session(tmp_path, "ax-routing-sim-1")
    dev = session.Session(
        session_id="ax-routing-dev-1",
        device=Device(udid="UDID-DEV", name="Real iPhone", os_version="26.3", state="active"),
        workdir=tmp_path / "wd-dev",
        target="device",
    )
    session._SESSIONS["ax-routing-dev-1"] = dev
    assert server._ax_routing_allowed(s) is True


def test_tool_observe_threads_device_name_and_routing_decision(tmp_path):
    pngfile = _png(tmp_path / "src.png")
    s = _sim_session(tmp_path, "ax-routing-thread")
    captured = {}

    def fake_observe(udid, out_dir, **kwargs):
        captured.update(kwargs)
        return _fake_observation(pngfile)

    with patch("simdrive.observe.observe", side_effect=fake_observe):
        server.tool_observe({"session_id": s.session_id})

    assert captured["device_name"] == "iPhone 17 Pro Max"
    assert captured["allow_ax"] is True


def test_tool_observe_disables_ax_when_multiple_sim_sessions_active(tmp_path):
    pngfile = _png(tmp_path / "src2.png")
    s1 = _sim_session(tmp_path, "ax-routing-thread-multi-1")
    _s2 = _sim_session(tmp_path, "ax-routing-thread-multi-2")
    captured = {}

    def fake_observe(udid, out_dir, **kwargs):
        captured.update(kwargs)
        return _fake_observation(pngfile)

    with patch("simdrive.observe.observe", side_effect=fake_observe):
        server.tool_observe({"session_id": s1.session_id})

    assert captured["allow_ax"] is False


def test_tool_observe_caller_can_force_ocr_with_allow_ax_false(tmp_path):
    """A caller must be able to opt out of AX perception.

    AX-primary observe collapses some content-dense screens to a handful of
    container marks (a Palace catalog grid returns 5 marks against OCR's 41,
    and the tab items are not individually addressable), so an agent needs a
    way to ask for the OCR view. `observe.observe()` has always taken
    `allow_ax`; the MCP tool did not expose it, leaving no escape hatch on
    the surface agents actually drive.
    """
    pngfile = _png(tmp_path / "src-force-ocr.png")
    s = _sim_session(tmp_path, "ax-routing-force-ocr")
    captured = {}

    def fake_observe(udid, out_dir, **kwargs):
        captured.update(kwargs)
        return _fake_observation(pngfile)

    with patch("simdrive.observe.observe", side_effect=fake_observe):
        server.tool_observe({"session_id": s.session_id, "allow_ax": False})

    assert captured["allow_ax"] is False


def test_tool_observe_allow_ax_true_cannot_override_the_routing_guard(tmp_path):
    """`allow_ax` may only NARROW to OCR, never widen.

    The multi-sim guard is a correctness constraint (AX reads whichever
    Simulator window is frontmost), not a preference. A caller passing
    allow_ax=True while two sim sessions are live must still get OCR.
    """
    pngfile = _png(tmp_path / "src-no-widen.png")
    s1 = _sim_session(tmp_path, "ax-routing-no-widen-1")
    _s2 = _sim_session(tmp_path, "ax-routing-no-widen-2")
    captured = {}

    def fake_observe(udid, out_dir, **kwargs):
        captured.update(kwargs)
        return _fake_observation(pngfile)

    with patch("simdrive.observe.observe", side_effect=fake_observe):
        server.tool_observe({"session_id": s1.session_id, "allow_ax": True})

    assert captured["allow_ax"] is False


def test_tool_observe_defaults_to_ax_when_allow_ax_omitted(tmp_path):
    """Omitting the new parameter must not change existing behaviour."""
    pngfile = _png(tmp_path / "src-default.png")
    s = _sim_session(tmp_path, "ax-routing-default")
    captured = {}

    def fake_observe(udid, out_dir, **kwargs):
        captured.update(kwargs)
        return _fake_observation(pngfile)

    with patch("simdrive.observe.observe", side_effect=fake_observe):
        server.tool_observe({"session_id": s.session_id})

    assert captured["allow_ax"] is True


# ── os_version must reach select_window from every AX entry point ─────────────
#
# Host AX binds a call to a device only through the window title, and two booted
# sims of the same model have titles differing only in the iOS version. If any
# layer drops `os_version`, `select_window` is back to choosing by AXWindows
# order (measured 2026-10-05: a session on iPhone 17 Pro / iOS 26.2 read and
# drove the iOS 26.1 device). The stubs in test_ax_module/test_ax_perception
# accept **kwargs, so they cannot catch a dropped forward — these can.


def test_tool_observe_threads_the_sessions_os_version(tmp_path):
    """`device_name` alone does not identify a device when two sims share a model."""
    pngfile = _png(tmp_path / "src-osver.png")
    s = _sim_session(tmp_path, "ax-routing-osver")
    captured = {}

    def fake_observe(udid, out_dir, **kwargs):
        captured.update(kwargs)
        return _fake_observation(pngfile)

    with patch("simdrive.observe.observe", side_effect=fake_observe):
        server.tool_observe({"session_id": s.session_id})

    assert captured["os_version"] == "26.3"


def test_tool_perform_accessibility_action_threads_os_version(tmp_path):
    """perform_action drives the window it resolves, so a dropped os_version here
    is a tap on another agent's simulator, not merely a bad read."""
    s = _sim_session(tmp_path, "ax-routing-osver-action")
    captured = {}

    def fake_perform(device_name, name, **kwargs):
        captured.update({"device_name": device_name, **kwargs})
        return {"ok": True, "action": name}

    with patch("simdrive.ax.perform_action", side_effect=fake_perform), \
         patch("simdrive.ax.start_announcement_observer"):
        server.tool_perform_accessibility_action(
            {"session_id": s.session_id, "name": "Where am I?"})

    assert captured["os_version"] == "26.3"
    assert captured["device_name"] == "iPhone 17 Pro Max"


def test_tool_set_text_threads_os_version(tmp_path):
    """set_text writes AXValue into whichever window was resolved — the same
    cross-device hazard, with a credential-shaped payload."""
    s = _sim_session(tmp_path, "ax-routing-osver-settext")
    captured = {}

    def fake_set_text(device_name, text, **kwargs):
        captured.update({"device_name": device_name, "text": text, **kwargs})
        return {"ok": True, "value": text}

    with patch("simdrive.ax.set_text", side_effect=fake_set_text):
        server.tool_set_text({"session_id": s.session_id, "text": "12345"})

    assert captured["os_version"] == "26.3"


def test_observe_forwards_os_version_into_the_ax_snapshot(tmp_path):
    """The middle layer: observe() takes os_version and must hand it to
    observe_pixel_elements, which is what actually calls select_window."""
    from simdrive import observe as observe_mod

    captured = {}

    def fake_pixels(device_name, w, h, **kwargs):
        captured.update({"device_name": device_name, **kwargs})
        return {"elements": [], "resolution_method": "ax", "reactivated": False}

    def fake_screenshot(udid, dest_path):
        # observe() picks the destination and then reads it back, so the stub has
        # to actually produce the file rather than return some other path.
        return _png(Path(dest_path))

    with patch("simdrive.sim.screenshot", side_effect=fake_screenshot), \
         patch("simdrive.ax.is_available", return_value=True), \
         patch("simdrive.ax.observe_pixel_elements", side_effect=fake_pixels):
        observe_mod.observe(
            "UDID-X", tmp_path / "obs", target="simulator",
            device_name="iPhone 17 Pro", os_version="26.2", allow_ax=True)

    assert captured.get("os_version") == "26.2"


def test_ax_routing_allowed_for_two_sim_sessions_with_unique_names(tmp_path):
    """Window matching is on the exact simctl name, so differently named pool
    sims can both use AX. Disabling AX for every multi-sim host threw away the
    routing that the unique-name contract makes safe."""
    s1 = _sim_session(tmp_path, "ax-routing-uniq-1", device_name="iPhone 17 Pro (pool-1)")
    _sim_session(tmp_path, "ax-routing-uniq-2", device_name="iPhone 17 Pro (pool-2)")
    assert server._ax_routing_allowed(s1) is True


def test_ax_routing_allowed_for_same_name_on_a_different_os(tmp_path):
    s1 = _sim_session(tmp_path, "ax-routing-os-1", device_name="iPhone 17 Pro")
    s2 = _sim_session(tmp_path, "ax-routing-os-2", device_name="iPhone 17 Pro")
    s2.device = Device(udid=s2.device.udid, name="iPhone 17 Pro", os_version="26.1",
                       state="Booted")
    assert server._ax_routing_allowed(s1) is True


def test_replay_routing_uses_the_same_rule(tmp_path):
    from simdrive import recorder
    s1 = _sim_session(tmp_path, "ax-routing-replay-1", device_name="A")
    _sim_session(tmp_path, "ax-routing-replay-2", device_name="B")
    assert recorder._ax_routing_allowed_for_replay(s1) is True
    _sim_session(tmp_path, "ax-routing-replay-3", device_name="A")
    assert recorder._ax_routing_allowed_for_replay(s1) is False


# ── stale sessions: a session or lease on a shut-down simulator ──────────────
# A session left open on a simulator shut down two days earlier forced OCR for
# every other session; AX was unavailable with no word about why. Sessions and
# leases count only while their simulator is booted, and a blocked observe
# names what blocked it.

import json
import os

from simdrive import lease


def _booted(monkeypatch, *udids):
    monkeypatch.setattr(server, "_booted_udids", lambda: set(udids), raising=False)


def test_a_session_on_a_shut_down_simulator_does_not_block_ax(tmp_path, monkeypatch):
    s = _sim_session(tmp_path, "live")
    _sim_session(tmp_path, "stale")           # same name and OS, simulator shut down
    _booted(monkeypatch, "UDID-live")
    assert server._ax_routing_allowed(s) is True
    assert s.ax_blocker is None


def test_a_live_same_named_session_blocks_and_is_named(tmp_path, monkeypatch):
    s = _sim_session(tmp_path, "live")
    _sim_session(tmp_path, "other")
    _booted(monkeypatch, "UDID-live", "UDID-other")
    assert server._ax_routing_allowed(s) is False
    assert s.ax_blocker["session_id"] == "other"
    assert s.ax_blocker["udid"] == "UDID-other"


def _foreign_lease(udid, name="iPhone 17 Pro Max"):
    d = lease.lock_dir()
    d.mkdir(parents=True, exist_ok=True)
    # The parent of this test process stands in for another simdrive server.
    (d / f"{udid}.lock").write_text(json.dumps({
        "udid": udid, "pid": os.getppid(), "session_id": "foreign-1",
        "device_name": name, "os_version": "26.3"}))


def test_another_process_lease_on_a_shut_down_simulator_is_ignored(tmp_path, monkeypatch):
    s = _sim_session(tmp_path, "live")
    _foreign_lease("UDID-foreign")
    _booted(monkeypatch, "UDID-live")
    assert server._ax_routing_allowed(s) is True


def test_another_process_lease_on_a_booted_simulator_blocks_and_is_named(tmp_path, monkeypatch):
    s = _sim_session(tmp_path, "live")
    _foreign_lease("UDID-foreign")
    _booted(monkeypatch, "UDID-live", "UDID-foreign")
    assert server._ax_routing_allowed(s) is False
    assert s.ax_blocker["kind"] == "lease"
    assert s.ax_blocker["session_id"] == "foreign-1"
    assert s.ax_blocker["pid"] == os.getppid()


def test_unknown_booted_state_keeps_the_old_rule(tmp_path, monkeypatch):
    """When simctl cannot be read, no session is ruled out."""
    s = _sim_session(tmp_path, "live")
    _sim_session(tmp_path, "stale")
    monkeypatch.setattr(server, "_booted_udids", lambda: None, raising=False)
    assert server._ax_routing_allowed(s) is False


def test_observe_reports_the_blocking_session(tmp_path, monkeypatch):
    pngfile = _png(tmp_path / "blocked.png")
    s = _sim_session(tmp_path, "live")
    _sim_session(tmp_path, "other")
    _booted(monkeypatch, "UDID-live", "UDID-other")
    with patch("simdrive.observe.observe", side_effect=lambda u, o, **k: _fake_observation(pngfile)):
        out = server.tool_observe({"session_id": s.session_id})
    assert out["ax_blocked_by"]["session_id"] == "other"


def test_observe_with_only_a_stale_session_reports_no_blocker(tmp_path, monkeypatch):
    pngfile = _png(tmp_path / "clear.png")
    s = _sim_session(tmp_path, "live")
    _sim_session(tmp_path, "stale")
    _booted(monkeypatch, "UDID-live")
    captured = {}
    def fake(u, o, **k):
        captured.update(k)
        return _fake_observation(pngfile)
    with patch("simdrive.observe.observe", side_effect=fake):
        out = server.tool_observe({"session_id": s.session_id})
    assert captured["allow_ax"] is True
    assert "ax_blocked_by" not in out
