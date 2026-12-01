"""A tap whose point cannot be computed is an error, never a silent success.

Known defect (2026-08-17): every tap reported success with screen coordinate
(0, 0) and nothing happened on screen.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from simdrive import act, errors, server, session
from simdrive.sim import Device
from simdrive.window import WindowBounds


@pytest.fixture(autouse=True)
def _clear():
    act._DEVICE_GEOM_CACHE.clear()
    yield
    act._DEVICE_GEOM_CACHE.clear()


def _hid():
    return patch("simdrive.hid_inject.available", return_value=True)


@pytest.mark.parametrize("x,y", [(-1, 10), (10, -1), (1206, 10), (10, 2622)])
def test_point_off_the_screenshot_raises_before_dispatch(x, y):
    with _hid(), patch("simdrive.hid_inject.tap") as tap:
        with pytest.raises(act.ActError, match="outside"):
            act.tap(x, y, 1206, 2622, udid="U")
    tap.assert_not_called()


def test_unreadable_screen_size_raises(monkeypatch):
    monkeypatch.setenv("SIMDRIVE_INPUT_BACKEND", "")
    with _hid(), patch("simdrive.hid_inject.device_size_points",
                       side_effect=RuntimeError("size query failed")), \
         patch("simdrive.hid_inject.tap") as tap:
        with pytest.raises(act.ActError, match="screen size"):
            act.tap(10, 10, 1206, 2622, udid="U")
    tap.assert_not_called()


def test_zero_screen_size_raises_and_is_not_cached(monkeypatch):
    monkeypatch.setenv("SIMDRIVE_INPUT_BACKEND", "")
    with _hid(), patch("simdrive.hid_inject.device_size_points", return_value=(0.0, 0.0, 3.0)), \
         patch("simdrive.hid_inject.tap") as tap:
        with pytest.raises(act.ActError, match="unusable"):
            act.tap(10, 10, 1206, 2622, udid="U")
    tap.assert_not_called()
    assert "U" not in act._DEVICE_GEOM_CACHE


def test_hid_tap_returns_the_device_point_it_sent(monkeypatch):
    monkeypatch.setenv("SIMDRIVE_INPUT_BACKEND", "")
    with _hid(), patch("simdrive.hid_inject.device_size_points", return_value=(402.0, 874.0, 3.0)), \
         patch("simdrive.hid_inject.tap") as tap:
        out = act.tap(603, 1311, 1206, 2622, udid="U")
    assert out == (201.0, 437.0)
    tap.assert_called_once_with("U", 201.0, 437.0)


def test_cliclick_without_a_window_raises(monkeypatch):
    monkeypatch.setenv("SIMDRIVE_INPUT_BACKEND", "cliclick")
    with patch("simdrive.act.get_bounds", side_effect=RuntimeError("no window")), \
         patch("simdrive.act._run_cliclick") as cli:
        with pytest.raises(act.ActError, match="Simulator window"):
            act.tap(10, 10, 100, 100, udid="U")
    cli.assert_not_called()


def test_cliclick_with_empty_bounds_raises(monkeypatch):
    monkeypatch.setenv("SIMDRIVE_INPUT_BACKEND", "cliclick")
    with patch("simdrive.act.get_bounds", return_value=WindowBounds(0, 0, 0, 0)), \
         patch("simdrive.act._run_cliclick") as cli:
        with pytest.raises(act.ActError):
            act.tap(10, 10, 100, 100, udid="U")
    cli.assert_not_called()


def test_tool_tap_maps_an_uncomputable_point_to_an_error_and_logs_no_tap(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_entitlement_gate", lambda: None)
    session._SESSIONS.clear()
    s = session.Session(session_id="tp-1", workdir=tmp_path,
                        device=Device(udid="U", name="iPhone", os_version="26.5", state="Booted"))
    s.last_screenshot_w, s.last_screenshot_h = 1206, 2622
    session._SESSIONS["tp-1"] = s
    monkeypatch.setattr(act, "tap", lambda *a, **k: (_ for _ in ()).throw(act.ActError("no size")))
    with pytest.raises(errors.SimdriveError) as e:
        server.tool_tap({"session_id": "tp-1", "x": 10, "y": 10})
    assert e.value.code == "tap_point_unavailable"
    assert not (tmp_path / "actions.jsonl").exists()
    session._SESSIONS.clear()
