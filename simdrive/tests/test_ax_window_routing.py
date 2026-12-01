"""Window routing must identify ONE device, or refuse.

Why this exists: host AX vends windows from the shared Simulator process, so the
only thing tying an AX call to a device is the window title match. Measured
2026-10-05 with three sims booted, titles in AXWindows order 'iPhone 17 Pro -
iOS 26.1', 'iPhone 17 Pro - iOS 26.2', 'iPhone 17 Pro Max - iOS 26.1':
select_window('iPhone 17 Pro') returned the 26.1 window, so a session on the
26.2 device read and drove a different simulator. perform_action and set_text
route through the same function, so the consequence is a tap on another agent's
device, not only a bad read.

The property under test is that an ambiguous request RAISES rather than picking
one. A wrong window and a right window are indistinguishable downstream: every
element found in it looks like a real element of the app under test.
"""
from __future__ import annotations

import pytest

from simdrive import ax


class FakeWindow:
    def __init__(self, title: str) -> None:
        self.title = title

    def __repr__(self) -> str:  # for readable assertion failures
        return f"FakeWindow({self.title!r})"


THREE_BOOTED = [
    FakeWindow("iPhone 17 Pro – iOS 26.1"),
    FakeWindow("iPhone 17 Pro – iOS 26.2"),
    FakeWindow("iPhone 17 Pro Max – iOS 26.1"),
]


@pytest.fixture
def windows(monkeypatch):
    """Install a settable window list and neutralise the real AX/raise calls."""
    state = {"windows": list(THREE_BOOTED)}
    monkeypatch.setattr(ax, "_require_trusted", lambda: None)
    monkeypatch.setattr(ax, "_app_element", lambda: object())
    monkeypatch.setattr(
        ax, "_attr",
        lambda el, name: (state["windows"] if name == "AXWindows"
                          else getattr(el, "title", None)))
    # raise_window must not be able to rescue an ambiguous match.
    monkeypatch.setattr(ax, "raise_window", lambda *a, **k: False)
    return state


def test_same_model_two_os_versions_resolves_by_os_version(windows):
    """The discriminating case: the session knows its os_version and the title
    carries it, so 26.2 must reach the 26.2 window and not AXWindows order."""
    w = ax.select_window("iPhone 17 Pro", os_version="26.2", auto_raise=False)
    assert w.title == "iPhone 17 Pro – iOS 26.2"


def test_same_model_two_os_versions_without_os_version_refuses(windows):
    """Without an os_version the request cannot name one device. Returning the
    first match is what sent a 26.2 session to the 26.1 device."""
    with pytest.raises(ax.AXError) as e:
        ax.select_window("iPhone 17 Pro", auto_raise=False)
    msg = str(e.value)
    assert "ambiguous" in msg.lower()
    # The error has to be actionable: name the candidates it could not choose between.
    assert "26.1" in msg and "26.2" in msg


def test_pro_does_not_match_pro_max(windows):
    """'iPhone 17 Pro' is a prefix of 'iPhone 17 Pro Max'. A substring match makes
    the Max window a candidate for a Pro request, and at two booted sims that is
    enough to cross-target with no same-model pair present at all."""
    windows["windows"] = [
        FakeWindow("iPhone 17 Pro Max – iOS 26.1"),
        FakeWindow("iPhone 17 Pro – iOS 26.2"),
    ]
    w = ax.select_window("iPhone 17 Pro", os_version="26.2", auto_raise=False)
    assert w.title == "iPhone 17 Pro – iOS 26.2"
    # And the reverse direction must not be answered by the Pro window.
    w2 = ax.select_window("iPhone 17 Pro Max", os_version="26.1", auto_raise=False)
    assert w2.title == "iPhone 17 Pro Max – iOS 26.1"


def test_single_wrong_window_is_not_used_as_a_fallback(windows):
    """`windows[0] if len(windows) == 1` returned the only on-screen window even
    when it was not the requested device — a silent cross-target whenever one sim
    of the wrong model happens to be the one on screen."""
    windows["windows"] = [FakeWindow("iPad Pro 13-inch (M4) – iOS 26.1")]
    with pytest.raises(ax.AXError) as e:
        ax.select_window("iPhone 17 Pro", os_version="26.2", auto_raise=False)
    assert "iPad Pro" in str(e.value)


def test_os_version_mismatch_does_not_fall_back_to_another_version(windows):
    """A session on 26.3 with only 26.1/26.2 booted must fail, not be handed one."""
    with pytest.raises(ax.AXError):
        ax.select_window("iPhone 17 Pro", os_version="26.3", auto_raise=False)


def test_unique_match_still_resolves_without_os_version(windows):
    """The single-sim path, which is the common one, must not regress."""
    windows["windows"] = [FakeWindow("iPhone 17 Pro – iOS 26.2")]
    w = ax.select_window("iPhone 17 Pro", auto_raise=False)
    assert w.title == "iPhone 17 Pro – iOS 26.2"


# ── the forward inside ax.py itself ──────────────────────────────────────────
#
# observe_pixel_elements is the only caller of select_window on the perception
# path. The perception tests in test_ax_perception.py stub select_window with
# **kwargs, so dropping the os_version argument here is invisible to them.


def test_observe_pixel_elements_forwards_os_version_to_select_window(monkeypatch):
    seen = {}

    def fake_select(device_name, auto_raise=False, os_version=None):
        seen.update(device_name=device_name, os_version=os_version)
        return FakeWindow("iPhone 17 Pro – iOS 26.2")

    monkeypatch.setattr(ax, "select_window", fake_select)
    monkeypatch.setattr(ax, "_resolve_content_group", lambda w: None)
    monkeypatch.setattr(ax, "walk_interactive_elements", lambda g: [])
    with pytest.raises(ax.AXError):
        # No elements -> AXError, which is the documented OCR-fallback signal.
        # The assertion below is about what reached select_window on the way.
        ax.observe_pixel_elements("iPhone 17 Pro", 1206, 2622, os_version="26.2")
    assert seen["os_version"] == "26.2"


def test_perform_action_forwards_os_version_to_select_window(monkeypatch):
    """perform_action drives whatever window it resolves, so this forward is the
    difference between acting on the target device and on a peer's."""
    import types

    seen = {}

    def fake_select(device_name, auto_raise=True, os_version=None):
        seen.update(os_version=os_version)
        return FakeWindow("iPhone 17 Pro – iOS 26.2")

    monkeypatch.setattr(ax, "select_window", fake_select)
    monkeypatch.setattr(ax, "_find_by", lambda *a, **k: None)
    monkeypatch.setattr(ax, "_children", lambda e: [])
    monkeypatch.setattr(ax, "_action_names", lambda e: [])
    monkeypatch.setattr(ax, "_resolve_content_group", lambda w: None)
    monkeypatch.setitem(
        __import__("sys").modules, "ApplicationServices",
        types.SimpleNamespace(AXUIElementPerformAction=lambda *a: 0))

    ax.perform_action("iPhone 17 Pro", "Where am I?", os_version="26.2")
    assert seen["os_version"] == "26.2"


def test_set_text_forwards_os_version_to_select_window(monkeypatch):
    import types

    seen = {}

    def fake_select(device_name, auto_raise=True, os_version=None):
        seen.update(os_version=os_version)
        return FakeWindow("iPhone 17 Pro – iOS 26.2")

    monkeypatch.setattr(ax, "select_window", fake_select)
    monkeypatch.setattr(ax, "_find_by", lambda *a, **k: None)
    monkeypatch.setattr(ax, "_find_text_field", lambda w: None)
    monkeypatch.setattr(ax, "_resolve_content_group", lambda w: None)
    monkeypatch.setitem(
        __import__("sys").modules, "ApplicationServices",
        types.SimpleNamespace(AXUIElementSetAttributeValue=lambda *a: 0))

    ax.set_text("iPhone 17 Pro", "12345", os_version="26.2")
    assert seen["os_version"] == "26.2"


# ── unique simctl names: the pool contract ──────────────────────────────────
#
# Two pool sims of the same model on the same runtime have titles that differ
# only in the simctl name. Matching on that exact name is what lets them run
# side by side; a same-name pair is still refused.


def test_same_model_same_os_resolves_by_unique_name(windows):
    windows["windows"] = [
        FakeWindow("iPhone 17 Pro (pool-1) – iOS 26.2"),
        FakeWindow("iPhone 17 Pro (pool-2) – iOS 26.2"),
    ]
    w = ax.select_window("iPhone 17 Pro (pool-2)", os_version="26.2", auto_raise=False)
    assert w.title == "iPhone 17 Pro (pool-2) – iOS 26.2"
    w1 = ax.select_window("iPhone 17 Pro (pool-1)", os_version="26.2", auto_raise=False)
    assert w1.title == "iPhone 17 Pro (pool-1) – iOS 26.2"


def test_bare_model_name_does_not_match_a_renamed_pool_sim(windows):
    """'iPhone 17 Pro' is a prefix of 'iPhone 17 Pro (pool-1)'; a substring match
    would hand a session on the bare-named device its peer's window."""
    windows["windows"] = [
        FakeWindow("iPhone 17 Pro (pool-1) – iOS 26.2"),
        FakeWindow("iPhone 17 Pro – iOS 26.2"),
    ]
    w = ax.select_window("iPhone 17 Pro", os_version="26.2", auto_raise=False)
    assert w.title == "iPhone 17 Pro – iOS 26.2"


def test_same_name_same_os_refuses_and_names_the_unique_name_rule(windows):
    windows["windows"] = [
        FakeWindow("iPhone 17 Pro – iOS 26.2"),
        FakeWindow("iPhone 17 Pro – iOS 26.2"),
    ]
    with pytest.raises(ax.AXError) as e:
        ax.select_window("iPhone 17 Pro", os_version="26.2", auto_raise=False)
    assert "unique names" in str(e.value)


def test_os_version_patch_level_is_ignored(windows):
    """simctl reports 26.2.1; the title carries 26.2."""
    windows["windows"] = [FakeWindow("iPhone 17 Pro – iOS 26.2")]
    w = ax.select_window("iPhone 17 Pro", os_version="26.2.1", auto_raise=False)
    assert w.title == "iPhone 17 Pro – iOS 26.2"


@pytest.mark.parametrize("title,expected", [
    ("iPhone 17 Pro – iOS 26.2", ("iPhone 17 Pro", "26.2")),
    ("iPad Air 11-inch (M3) – iPadOS 26.4.1", ("iPad Air 11-inch (M3)", "26.4")),
    ("Odd – Name – iOS 18.0", ("Odd – Name", "18.0")),
    ("No version here", ("No version here", None)),
    ("Name – not a version", ("Name – not a version", None)),
])
def test_split_window_title(title, expected):
    assert ax.split_window_title(title) == expected


def test_raise_window_reports_failure_when_menu_item_is_missing(monkeypatch):
    """raise_window returned True whatever osascript said, so a caller slept and
    retried as if the window had been raised."""
    import types
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=1, stdout="", stderr="no item")

    monkeypatch.setattr(ax.subprocess, "run", fake_run)
    assert ax.raise_window("iPhone 17 Pro", "26.2") is False
    assert calls[0][-1] == "iPhone 17 Pro – iOS 26.2"


def test_raise_window_without_version_ends_needle_at_separator(monkeypatch):
    import types
    calls = []
    monkeypatch.setattr(ax.subprocess, "run", lambda cmd, **kw: (
        calls.append(cmd), types.SimpleNamespace(returncode=0))[1])
    assert ax.raise_window("iPhone 17 Pro") is True
    assert calls[0][-1] == "iPhone 17 Pro – "


def test_observe_retry_raises_the_window_with_os_version(monkeypatch):
    """The reactivate retry must raise the same device it is reading."""
    raised = []
    monkeypatch.setattr(ax, "select_window",
                        lambda *a, **k: (_ for _ in ()).throw(ax.AXError("none")))
    monkeypatch.setattr(ax, "raise_window", lambda name, ver=None: raised.append(ver) or True)
    monkeypatch.setattr(ax.time, "sleep", lambda s: None)
    with pytest.raises(ax.AXError):
        ax.observe_pixel_elements("iPhone 17 Pro", 100, 100, os_version="26.2",
                                  reactivate_retries=1)
    assert raised == ["26.2"]
