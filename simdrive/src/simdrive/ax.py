"""Host-side macOS Accessibility (AXUIElement) bridge for the iOS Simulator.

Lets simdrive drive accessibility primitives that HID + OCR can't touch:

  - **Custom actions** — fire a ``UIAccessibilityCustomAction`` by name (e.g.
    a reader app's "Read summary", "Next page"), normally only reachable via the
    on-device VoiceOver rotor. iOS surfaces them to the macOS host AX layer as
    encoded action names (``"Name:<label>\\nTarget:..\\nSelector:.."``) on the
    owning element; we enumerate and perform via the macOS AX API.
  - **Announcements** — capture ``UIAccessibility.post(.announcement)`` strings
    (invisible to OCR) via a macOS ``AXObserver`` for
    ``kAXAnnouncementRequestedNotification``.

Host-only: requires macOS Accessibility permission for the running process and
the target simulator's window to be on-screen (host AX vends only on-screen
Simulator windows — a headless ``simctl boot`` device is invisible).

The mechanics here were proven against a booted sim + a fixture and against a
real iOS reader app before being ported into simdrive.
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from collections import deque
from typing import Any

logger = logging.getLogger("simdrive.ax")


class AXError(RuntimeError):
    """Raised when a host-AX operation cannot be completed."""


# ---------------------------------------------------------------------------
# Low-level AX helpers (pyobjc imported lazily — optional dependency)
# ---------------------------------------------------------------------------


def is_available() -> bool:
    """True when host AX can be used: pyobjc present, permission granted, sim up."""
    try:
        from ApplicationServices import AXIsProcessTrusted  # type: ignore[import]

        if not AXIsProcessTrusted():
            return False
        return _sim_pid() is not None
    except Exception:  # noqa: BLE001
        return False


def _require_trusted() -> None:
    from ApplicationServices import AXIsProcessTrusted  # type: ignore[import]

    if not AXIsProcessTrusted():
        raise AXError(
            "macOS Accessibility permission is required. Grant it under System "
            "Settings → Privacy & Security → Accessibility for this process."
        )


def _sim_pid() -> int | None:
    """PID of the running Simulator.app process (hosts every device window)."""
    try:
        out = subprocess.run(
            ["pgrep", "-f", "Simulator.app/Contents/MacOS/Simulator"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except Exception:  # noqa: BLE001
        return None
    pids = [int(p) for p in out.split() if p.strip().isdigit()]
    return pids[0] if pids else None


def _attr(elem: Any, name: str) -> Any:
    from ApplicationServices import AXUIElementCopyAttributeValue  # type: ignore[import]

    try:
        err, value = AXUIElementCopyAttributeValue(elem, name, None)
        return value if err == 0 else None
    except Exception:  # noqa: BLE001 — element may be stale
        return None


def _children(elem: Any) -> list[Any]:
    kids = _attr(elem, "AXChildren")
    if kids is None:
        return []
    try:
        return list(kids)
    except TypeError:
        return [kids]


def _frame(elem: Any) -> dict | None:
    """Return *elem*'s AXFrame as ``{x, y, width, height}`` in macOS screen pts.

    Reads the ``AXFrame`` attribute (a ``CGRect``-bearing ``AXValue``) via
    ``AXValueGetValue`` with ``kAXValueCGRectType``. Returns ``None`` when the
    frame can't be read. pyobjc/ApplicationServices imports stay lazy.
    """
    try:
        from ApplicationServices import (  # type: ignore[import]
            AXUIElementCopyAttributeValue,
            AXValueGetValue,
            kAXValueCGRectType,
        )

        err, val = AXUIElementCopyAttributeValue(elem, "AXFrame", None)
        if err != 0 or val is None:
            return None
        ok, rect = AXValueGetValue(val, kAXValueCGRectType, None)
        if not ok or rect is None:
            return None
        try:
            return {
                "x": float(rect.origin.x),
                "y": float(rect.origin.y),
                "width": float(rect.size.width),
                "height": float(rect.size.height),
            }
        except AttributeError:
            # Some pyobjc versions return a (x, y, w, h) tuple.
            if hasattr(rect, "__iter__"):
                vals = list(rect)
                if len(vals) == 4:
                    return {
                        "x": float(vals[0]),
                        "y": float(vals[1]),
                        "width": float(vals[2]),
                        "height": float(vals[3]),
                    }
    except Exception as exc:  # noqa: BLE001
        logger.debug("_frame failed: %s", exc)
    return None


def _action_names(elem: Any) -> list[str]:
    from ApplicationServices import AXUIElementCopyActionNames  # type: ignore[import]

    try:
        err, names = AXUIElementCopyActionNames(elem, None)
        return list(names) if (err == 0 and names) else []
    except Exception:  # noqa: BLE001
        return []


def _custom_action_label(action_name: Any) -> str | None:
    """Decode an iOS custom-action AX name → its label.

    iOS ``UIAccessibilityCustomAction``s surface as
    ``"Name:<label>\\nTarget:0x0\\nSelector:(null)"``. Returns ``<label>``, or
    ``None`` for built-in actions (``AXPress``, ``AXShowMenu``, …).
    """
    if isinstance(action_name, str) and action_name.startswith("Name:"):
        return action_name.split("\n", 1)[0][len("Name:"):]
    return None


# ---------------------------------------------------------------------------
# App-under-test pid resolution (for announcement attribution)
# ---------------------------------------------------------------------------


def resolve_app_pid(udid: str, bundle_id: str) -> int | None:
    """Host pid of *bundle_id* on *udid* via simctl, or None if not running.

    ``xcrun simctl spawn <udid> launchctl list`` lists processes as
    ``"<pid>\\t<status>\\tUIKitApplication:<bundle>[..]"``; ``<pid>`` is the host
    pid that AX announcement userInfo reports. Never raises.
    """
    if not bundle_id:
        return None
    try:
        out = subprocess.run(
            ["xcrun", "simctl", "spawn", udid or "booted", "launchctl", "list"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except Exception as exc:  # noqa: BLE001
        logger.debug("resolve_app_pid failed: %s", exc)
        return None
    for line in out.splitlines():
        if bundle_id not in line:
            continue
        head = line.split("\t", 1)[0].strip()
        if head.lstrip("-").isdigit() and int(head) > 0:
            return int(head)
    return None


# ---------------------------------------------------------------------------
# Window selection by device (host AX vends every on-screen sim window)
# ---------------------------------------------------------------------------


def _app_element() -> Any:
    pid = _sim_pid()
    if pid is None:
        raise AXError("iOS Simulator is not running (no Simulator.app process).")
    from ApplicationServices import AXUIElementCreateApplication  # type: ignore[import]

    return AXUIElementCreateApplication(pid)


def raise_window(device_name: str, os_version: str | None = None) -> bool:
    """Bring the target device's Simulator window on-screen + frontmost.

    Host AX only vends *on-screen* Simulator windows, and with several sims
    booted another may hold the front. Selecting the device from the Simulator
    "Window" menu (which lists every booted device, even headless ones) raises
    it. Best-effort — returns False if the menu item isn't found.

    *os_version* narrows the menu item the same way it narrows the window match:
    the menu lists one entry per booted device and its title carries the version,
    so a bare model name can raise the wrong one of a same-model pair.
    """
    if not device_name:
        return False
    # Without a version, end the needle at the separator so "iPhone 17 Pro"
    # cannot pick the "iPhone 17 Pro Max" menu item.
    menu_match = (window_title_needle(device_name, os_version) if os_version
                  else f"{device_name} – ")
    # Pass device_name as an osascript argument (argv) rather than interpolating
    # it into the script — sim names are user-settable, so interpolation would be
    # an AppleScript-injection vector.
    script = (
        "on run argv\n"
        "  set deviceName to item 1 of argv\n"
        '  tell application "Simulator" to activate\n'
        '  tell application "System Events" to tell process "Simulator" to '
        'click (first menu item of menu "Window" of menu bar 1 '
        "whose title contains deviceName)\n"
        "end run"
    )
    try:
        res = subprocess.run(
            ["osascript", "-e", script, menu_match],
            capture_output=True, text=True, timeout=5,
        )
        return res.returncode == 0
    except Exception as exc:  # noqa: BLE001 — best-effort
        logger.debug("raise_window(%r) failed: %s", device_name, exc)
        return False


def window_title_needle(device_name: str, os_version: str | None) -> str:
    """The string a Simulator window/menu title must contain for this device.

    Simulator titles look like ``"<simctl device name> – iOS 26.2"``. Appending
    the version stops ``"iPhone 17 Pro"`` from matching ``"iPhone 17 Pro Max"``,
    because the name is then followed by a literal separator rather than by
    more name.
    """
    if not os_version:
        return device_name
    return f"{device_name} – iOS {_os_major_minor(os_version)}"


def _os_major_minor(os_version: str) -> str:
    """``"26.2.1"`` -> ``"26.2"``. Simulator titles carry only major.minor."""
    parts = str(os_version).strip().split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else str(os_version).strip()


_TITLE_SUFFIX = re.compile(r"^(?:iOS|iPadOS|watchOS|tvOS|visionOS|xrOS) ([0-9][0-9.]*)$")


def split_window_title(title: str) -> tuple[str, str | None]:
    """Split ``"<name> – iOS 26.2"`` into ``("<name>", "26.2")``.

    A title without the version suffix is returned whole with version None.
    The split is on the LAST separator so a name that itself contains " – "
    still parses.
    """
    title = str(title or "").strip()
    if " – " in title:
        name, suffix = title.rsplit(" – ", 1)
        m = _TITLE_SUFFIX.match(suffix.strip())
        if m:
            return name.strip(), _os_major_minor(m.group(1))
    return title, None


def _window_candidates(windows: list, device_name: str,
                       os_version: str | None) -> list:
    """Windows whose title names exactly this simulator.

    The simctl device name is the only part of the title that can tell two
    simulators of the same model and OS apart, so the name segment must equal
    *device_name* exactly (``"iPhone 17 Pro"`` never matches ``"iPhone 17 Pro
    Max"`` or ``"iPhone 17 Pro (pool-2)"``). With *os_version*, the title's
    version must match too.
    """
    want_ver = _os_major_minor(os_version) if os_version else None
    out = []
    for w in windows:
        name, ver = split_window_title(str(_attr(w, "AXTitle") or ""))
        if name != device_name:
            continue
        if want_ver is not None and ver is not None and ver != want_ver:
            continue
        out.append(w)
    return out


def select_window(device_name: str, auto_raise: bool = True,
                 os_version: str | None = None) -> Any:
    """Return the AXWindow for the simulator identified by name + OS version.

    The Simulator process hosts one AXWindow per on-screen device; the title is
    e.g. ``"iPhone 16 Pro (pool-3) – iOS 26.0"``. Scoping element/action lookups
    to this window is the ONLY thing binding an AX call to a device, so this
    function resolves exactly one window or raises. When *auto_raise* and the
    window isn't already visible, the target is raised via the Simulator Window
    menu first.

    Matching is on the exact simctl device name, plus the OS version when
    given. Pool simulators must therefore have unique names (for example
    ``xcrun simctl rename <udid> "iPhone 17 Pro (pool-2)"``): two booted sims
    with the same name and OS produce identical window titles, and this raises
    rather than picking by AXWindows order. Measured 2026-10-05: a session on
    iPhone 17 Pro / iOS 26.2 resolved to the iOS 26.1 window of the same model
    and drove another agent's simulator.

    Raises AXError (actionable) when no window matches even after raising —
    typically a sim that isn't actually booted — or when the request matches
    more than one window. There is deliberately no "only one window on screen"
    fallback: that returned the wrong device whenever the one on screen was not
    the one asked for.
    """
    _require_trusted()

    def _candidates() -> list:
        app = _app_element()
        windows = list(_attr(app, "AXWindows") or [])
        if not device_name:
            return windows
        return _window_candidates(windows, device_name, os_version)

    found = _candidates()
    if len(found) == 1:
        return found[0]
    if not found and auto_raise and raise_window(device_name, os_version):
        time.sleep(1.0)
        found = _candidates()
        if len(found) == 1:
            return found[0]

    app = _app_element()
    titles = [str(_attr(w, "AXTitle") or "") for w in (_attr(app, "AXWindows") or [])]
    if len(found) > 1:
        matched = [str(_attr(w, "AXTitle") or "") for w in found]
        raise AXError(
            f"Ambiguous Simulator window for device {device_name!r}"
            + (f" / iOS {os_version}" if os_version else " (no os_version given)")
            + f": {matched}. Host AX can only bind a call to a device through the "
            "window title, so picking one here would drive an arbitrary "
            "simulator. Simulators that are booted together must have unique "
            "names (xcrun simctl rename <udid> '<model> (pool-N)'); also pass "
            "os_version (a session has it as device.os_version)."
        )
    raise AXError(
        f"No on-screen Simulator window for device {device_name!r}"
        + (f" / iOS {os_version}" if os_version else "")
        + f" (visible windows: {titles or 'none'}). Host AX only sees on-screen "
        "windows; ensure the target sim is booted and shown in the Simulator "
        "'Window' menu."
    )


# ---------------------------------------------------------------------------
# iOS content-group resolution (iOS 26 host-AX compatibility)
#
# Ported faithfully from the legacy class-based AXBackend
# (src/specterqa/ios/backends/ax_backend.py: _find_ios_content_group,
# _position_probe_content_group, _init_content_group). On iOS 26 the
# Simulator collapses the app UI into a single AXGroup with subrole
# "iOSContentGroup" that exposes ZERO children via AXChildren /
# AXChildrenInNavigationOrder / AXVisibleChildren — so a plain window
# tree-walk sees nothing inside the app. The fix is a two-stage resolve:
#
#   1. aspect-ratio heuristic: the largest descendant AXGroup whose frame
#      matches an iOS portrait screen (w/h ~0.35–0.75).
#   2. position-probe fallback (iOS 26 compatible): hit-test the window's
#      screen-centre with AXUIElementCopyElementAtPosition, which returns
#      the REAL element under the point even when AXChildren is empty, then
#      walk up to the nearest sensible container.
#
# Scar tissue — AX-tree shape is brittle across iOS sims; do not "improve"
# the heuristic (CLAUDE.md). Adapted class→flat: no instance cache; the
# resolver takes the already-selected window and returns an element whose
# subtree a DFS can search.
# ---------------------------------------------------------------------------


def _find_ios_content_group(window: Any) -> Any | None:
    """Aspect-ratio heuristic: the iOS screen group inside *window*.

    Walks the window's direct children for the largest one whose frame matches
    an iOS portrait aspect ratio (0.35 < w/h < 0.75). Mirrors the legacy
    ``_find_ios_content_group`` but scoped to a single already-selected window
    (the flat module resolves the window up front via :func:`select_window`).

    Returns the content-group AXUIElement, or ``None`` when no child matches.
    """
    best_elem: Any = None
    best_area = 0.0
    for child in _children(window):
        cf = _frame(child)
        if cf is None:
            continue
        w = cf["width"]
        h = cf["height"]
        area = w * h
        if area > best_area and h > 0 and (0.35 < w / h < 0.75):
            best_area = area
            best_elem = child
    return best_elem


def _position_probe_content_group(window: Any) -> Any | None:
    """Fallback: probe the AX element at *window*'s screen centre.

    Uses ``AXUIElementCopyElementAtPosition`` (the same position API the legacy
    backend used for the tab bar) to hit-test the centre of the window's frame.
    On iOS 26 the ``iOSContentGroup`` AXGroup reports zero AXChildren, but a
    position hit-test still resolves the real element drawn under the point —
    so the returned element's own subtree IS walkable. We then walk up the
    parent chain to the nearest AXGroup/AXWindow container (depth-capped) so a
    DFS from it covers the whole presented surface.

    Returns the resolved container element, or ``None`` when unavailable.
    """
    try:
        from ApplicationServices import (  # type: ignore[import]
            AXUIElementCopyElementAtPosition,
        )
    except ImportError:
        logger.debug("position-probe unavailable: ApplicationServices not importable")
        return None

    frame = _frame(window)
    if frame is None or frame["width"] <= 0 or frame["height"] <= 0:
        logger.debug("position-probe: could not read target window frame")
        return None

    centre_x = frame["x"] + frame["width"] / 2.0
    centre_y = frame["y"] + frame["height"] / 2.0

    app = _app_element()
    err, hit = AXUIElementCopyElementAtPosition(app, centre_x, centre_y, None)
    if err != 0 or hit is None:
        logger.debug("position-probe: copyElementAtPosition err=%s", err)
        return None

    # Walk up to the nearest window-level / group container (cap depth to avoid
    # loops on malformed trees), matching the legacy probe's parent-walk.
    candidate = hit
    for _ in range(10):
        role = str(_attr(candidate, "AXRole") or "")
        if role in ("AXWindow", "AXGroup"):
            break
        parent = _attr(candidate, "AXParent")
        if parent is None:
            break
        candidate = parent
    return candidate


def _resolve_content_group(window: Any) -> Any | None:
    """Resolve the iOS content group for *window* (heuristic → position-probe).

    Returns an element whose subtree a DFS can search to reach the app's real
    accessibility content on iOS 26 (where the window walk alone sees an opaque,
    childless ``iOSContentGroup``). ``None`` when neither stage resolves a group.
    """
    try:
        elem = _find_ios_content_group(window)
        # Only trust the heuristic when the matched group is actually walkable.
        # On iOS 26 the aspect-ratio match is frequently the opaque, CHILDLESS
        # ``iOSContentGroup`` itself — returning it would dead-end a DFS, so we
        # fall through to the position-probe (the iOS-26 expansion path) in that
        # case rather than "improving" the brittle heuristic.
        if elem is not None and _children(elem):
            return elem
    except Exception as exc:  # noqa: BLE001
        logger.debug("content-group heuristic failed: %s — trying position-probe", exc)
    return _position_probe_content_group(window)


# ---------------------------------------------------------------------------
# AX-primary perception (INIT-2026-641 Wave 2)
#
# The root defect this closes: OCR-only perception can't tell a button from a
# caption, can't see enabled/disabled state, and reports glyph bounding boxes
# instead of real hit rects. The macOS AX tree exposes all three for the iOS
# app's own elements, proven live against RefSource on a booted iPhone 17 Pro
# Max (INIT-2026-641 spike): `AXButton 'Continue' enabled=False`,
# `AXTextField 'name@example.com' enabled=True`, under an `iOSContentGroup`.
#
# Host AX requires an on-screen Simulator.app window — a headless `simctl
# boot` device is invisible to it, and (per the spike) a window can go from
# populated to `AXWindows: []` mid-session with the process still alive.
# `observe_pixel_elements` is therefore AX-primary with a bounded
# reactivate-retry loop, never a silent no-op: exhausting the retry budget
# raises AXError so the caller (observe.py) falls back to OCR and marks the
# response degraded — it never returns an empty result pretending that's a
# real zero-control screen.
# ---------------------------------------------------------------------------

# AXRole -> the normalized role name a Mark surfaces. Roles not in this map
# still become marks when they carry a non-empty label (e.g. a custom
# element with an unusual role but a real accessibility label); roles with
# neither a mapped name nor a label are layout noise and are dropped by
# `walk_interactive_elements`.
_INTERACTIVE_ROLES: dict[str, str] = {
    "AXButton": "button",
    "AXTextField": "text_field",
    "AXSecureTextField": "secure_text_field",
    "AXTextArea": "text_area",
    "AXTextView": "text_area",
    "AXStaticText": "static_text",
    "AXCheckBox": "checkbox",
    "AXRadioButton": "radio_button",
    "AXSwitch": "switch",
    "AXSlider": "slider",
    "AXLink": "link",
    "AXImage": "image",
    "AXTabGroup": "tab_group",
    "AXTab": "tab",
    "AXMenuItem": "menu_item",
    "AXCell": "cell",
}


def is_secure_element(elem: Any) -> bool:
    """True for a secure text field, whichever way AX reports it.

    iOS content bridged through the Simulator can surface a secure field as
    role ``AXSecureTextField`` or as ``AXTextField`` with that subrole.
    """
    return (str(_attr(elem, "AXRole") or "") == "AXSecureTextField"
            or str(_attr(elem, "AXSubrole") or "") == "AXSecureTextField")


def _element_label(elem: Any) -> str:
    """Best available human-readable label for *elem*.

    Title beats value beats description beats placeholder — matches the
    precedence the spike's probe used when printing the tree (title/value/
    desc/placeholder), and puts a text field's live value ahead of a static
    description so ``AXTextField`` elements surface what's actually typed.
    A secure field's value is never used as its label.
    """
    names = ("AXTitle", "AXValue", "AXDescription", "AXPlaceholderValue")
    if is_secure_element(elem):
        names = ("AXTitle", "AXDescription", "AXPlaceholderValue")
    for name in names:
        v = _attr(elem, name)
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return ""


def walk_interactive_elements(
    root: Any, depth: int = 0, maxdepth: int = 60, _out: list[dict] | None = None,
) -> list[dict]:
    """DFS *root*'s subtree; return role/label/enabled/frame for every
    element worth surfacing as a mark.

    An element is included when its ``AXRole`` maps to a known interactive/
    text role (see ``_INTERACTIVE_ROLES``) OR it carries a non-empty label —
    either way it AND its frame must be readable, else it's dropped (an
    element AX can't place on screen can't become a tappable/verifiable
    mark). Bare layout containers (``AXGroup``/``AXGenericElement`` with no
    label) are skipped so the result doesn't flood with structural noise.

    Frames are returned in macOS SCREEN POINTS (raw ``AXFrame``) — the same
    coordinate space as the content-group frame. Callers convert to
    screenshot pixel space via ``content_group_scale`` / ``ax_frame_to_pixel_bbox``.
    """
    top = _out is None
    out: list[dict] = _out if _out is not None else []
    if depth > maxdepth:
        return out

    role = str(_attr(root, "AXRole") or "")
    normalized_role = _INTERACTIVE_ROLES.get(role)
    if normalized_role is not None and is_secure_element(root):
        normalized_role = "secure_text_field"
    label = _element_label(root)
    if normalized_role is not None or label:
        frame = _frame(root)
        if frame is not None:
            enabled = _attr(root, "AXEnabled")
            out.append({
                "ax_role": role,
                "role": normalized_role or "unknown",
                "label": label,
                "enabled": bool(enabled) if enabled is not None else None,
                "frame": frame,
            })

    for child in _children(root):
        walk_interactive_elements(child, depth + 1, maxdepth, out)

    return out if top else out


def content_group_scale(group_frame: dict, screenshot_w: int, screenshot_h: int) -> float:
    """Pixels-per-point scale factor: ``screenshot_w / content_group.width``.

    Verified live in the INIT-2026-641 spike (3.0592 on an iPhone 17 Pro Max)
    to agree with ``screenshot_h / content_group.height`` on both axes, so a
    single width-derived ratio is sufficient — this mirrors the spike's own
    proven transform rather than reintroducing a second, potentially
    disagreeing, height-derived scale.
    """
    width = group_frame.get("width", 0)
    if not width or width <= 0:
        raise AXError(f"content group frame has non-positive width: {group_frame!r}")
    return screenshot_w / width


def ax_frame_to_pixel_bbox(
    frame: dict, group_frame: dict, scale: float,
) -> tuple[int, int, int, int]:
    """Map an AXFrame (macOS screen points) to a screenshot-pixel bbox.

    Per the spike's corrected transform: coordinates are computed relative to
    the ``iOSContentGroup`` frame, NOT the raw ``AXWindow`` frame — the window
    includes the ~52pt toolbar + bezel, and scaling against it shifts every y
    coordinate. ``px = (ax.pt - group.pt) * scale``.
    """
    x = (frame["x"] - group_frame["x"]) * scale
    y = (frame["y"] - group_frame["y"]) * scale
    w = frame["width"] * scale
    h = frame["height"] * scale
    return int(round(x)), int(round(y)), int(round(w)), int(round(h))


def observe_pixel_elements(
    device_name: str,
    screenshot_w: int,
    screenshot_h: int,
    *,
    auto_raise: bool = False,
    reactivate_retries: int = 1,
    os_version: str | None = None,
) -> dict:
    """AX-primary perception entry point used by ``observe.py``.

    Resolves *device_name*'s on-screen window, resolves its iOS content
    group, walks it for interactive/labeled elements, and converts every
    element's frame into screenshot pixel space.

    Reactivate-retry loop (the spike's live finding: ``AXWindows`` returned
    empty mid-session with the Simulator process still alive, recovered by
    one ``osascript activate``): a failed ``select_window`` OR a resolved
    content group with zero walkable elements is treated as the same
    transient failure shape. Up to *reactivate_retries* times, call
    ``raise_window(device_name)``, pause briefly, and retry the whole
    resolve-and-walk. Only after the budget is exhausted does this raise
    ``AXError`` — the caller (``observe.py``) is expected to fall back to OCR
    and mark its response degraded; this function never silently returns an
    empty element list as if that were a real zero-control screen.

    Returns ``{"elements": [...], "resolution_method": "ax"|"ax_reactivated",
    "reactivated": bool}`` on success.
    """
    reactivated = False
    last_exc: Exception | None = None

    for attempt in range(reactivate_retries + 1):
        try:
            window = select_window(device_name, auto_raise=auto_raise,
                                   os_version=os_version)
            group = _resolve_content_group(window) or window
            elements = walk_interactive_elements(group)
            if elements:
                group_frame = _frame(group)
                if group_frame is None:
                    raise AXError("content group resolved but has no readable AXFrame")
                scale = content_group_scale(group_frame, screenshot_w, screenshot_h)
                pixel_elements = []
                for el in elements:
                    bbox = ax_frame_to_pixel_bbox(el["frame"], group_frame, scale)
                    pixel_elements.append({**el, "bbox": list(bbox)})
                return {
                    "elements": pixel_elements,
                    "resolution_method": "ax_reactivated" if reactivated else "ax",
                    "reactivated": reactivated,
                }
            # Empty subtree — the same failure shape as the spike's live
            # "AXWindows: []" finding: the process is alive but the window
            # isn't presenting content right now. Fall through to retry.
            last_exc = AXError(
                f"content group for {device_name!r} resolved but had zero elements"
            )
        except AXError as exc:
            last_exc = exc

        if attempt < reactivate_retries:
            reactivated = True
            raise_window(device_name, os_version)
            time.sleep(0.5)

    raise last_exc or AXError(f"AX perception failed for {device_name!r}")


def _content_group_and_frame(device_name: str, os_version: str | None) -> tuple[Any, dict]:
    window = select_window(device_name, auto_raise=False, os_version=os_version)
    group = _resolve_content_group(window) or window
    gframe = _frame(group)
    if gframe is None:
        raise AXError("content group has no readable AXFrame")
    return group, gframe


def secure_field_bboxes(device_name: str, screenshot_w: int, screenshot_h: int,
                        *, os_version: str | None = None,
                        maxdepth: int = 60) -> list[list[int]]:
    """Pixel bboxes ``[x, y, w, h]`` of every secure text field on screen.

    Raises AXError when the window cannot be resolved (so the caller knows the
    screen was NOT classified); an empty list means "classified, none found".
    """
    group, gframe = _content_group_and_frame(device_name, os_version)
    scale = content_group_scale(gframe, screenshot_w, screenshot_h)
    out: list[list[int]] = []

    def walk(e: Any, depth: int) -> None:
        if depth > maxdepth:
            return
        if is_secure_element(e):
            f = _frame(e)
            if f is not None:
                out.append(list(ax_frame_to_pixel_bbox(f, gframe, scale)))
        for c in _children(e):
            walk(c, depth + 1)

    walk(group, 0)
    return out


_TEXT_ROLES = {"AXTextField", "AXSecureTextField", "AXTextArea", "AXTextView",
               "AXSearchField", "AXComboBox"}


def focused_text_field(device_name: str, *, os_version: str | None = None,
                       maxdepth: int = 60) -> dict | None:
    """The focused text input on the device, or None when no field has focus.

    Returns ``{"role", "secure", "identifier", "value_length"}``.
    ``value_length`` is the character count AX reports for the field's value
    (a secure field reports one bullet per character), or None when the value
    is absent or is still the placeholder. Raises AXError when the window
    cannot be read, which callers must treat as "unknown", not "no focus".
    """
    group, _ = _content_group_and_frame(device_name, os_version)
    found: list[Any] = []

    def walk(e: Any, depth: int) -> None:
        if found or depth > maxdepth:
            return
        role = str(_attr(e, "AXRole") or "")
        if role in _TEXT_ROLES and bool(_attr(e, "AXFocused")):
            found.append(e)
            return
        for c in _children(e):
            walk(c, depth + 1)

    walk(group, 0)
    if not found:
        return None
    e = found[0]
    value = _attr(e, "AXValue")
    placeholder = _attr(e, "AXPlaceholderValue")
    value_length = None
    if value is not None and str(value) != str(placeholder or "\0"):
        value_length = len(str(value))
    return {
        "role": str(_attr(e, "AXRole") or ""),
        "secure": is_secure_element(e),
        # str(): PyObjC returns NSString subclasses, which YAML cannot write.
        "identifier": (str(_attr(e, "AXIdentifier"))
                       if _attr(e, "AXIdentifier") is not None else None),
        "value_length": value_length,
    }


# ---------------------------------------------------------------------------
# Element + action-carrier resolution
# ---------------------------------------------------------------------------


def _find_by(root: Any, attr: str, value: str, depth: int = 0, maxdepth: int = 60) -> Any:
    if depth > maxdepth:
        return None
    if str(_attr(root, attr) or "") == value:
        return root
    for child in _children(root):
        hit = _find_by(child, attr, value, depth + 1, maxdepth)
        if hit is not None:
            return hit
    return None


def _find_action_carrier(root: Any, action_label: str, depth: int = 0, maxdepth: int = 60) -> Any:
    """DFS for the first element whose decoded custom-action labels include
    *action_label*.

    Fix for real apps: the custom action often sits on a deep child with no
    accessibilityLabel/identifier (e.g. the reader content view), so probing
    only the content-group root returns "no actions" — we must recurse.
    """
    if depth > maxdepth:
        return None
    for name in _action_names(root):
        if _custom_action_label(name) == action_label:
            return root
    for child in _children(root):
        hit = _find_action_carrier(child, action_label, depth + 1, maxdepth)
        if hit is not None:
            return hit
    return None


def _window_has_any_custom_action(root: Any, depth: int = 0, maxdepth: int = 60) -> bool:
    """True if *any* element in the subtree carries at least one custom action.

    Used to distinguish two failure modes when a named action isn't found:
      - The window has custom actions, just not the one requested (the caller
        likely mistyped the label or it's on a different screen).
      - The window has ZERO custom actions anywhere — the strong signal that
        the a11y tree isn't bridged to host-AX at all (e.g. a Readium /
        WKWebView reader, whose web-content accessibility never reaches the
        macOS AXUIElement tree on the simulator).
    """
    if depth > maxdepth:
        return False
    for name in _action_names(root):
        if _custom_action_label(name) is not None:
            return True
    for child in _children(root):
        if _window_has_any_custom_action(child, depth + 1, maxdepth):
            return True
    return False


# b11 FIX 2 — appended to the "not found" error when the target window has
# ZERO custom actions anywhere (the WKWebView/Readium host-AX boundary).
_WKWEBVIEW_HINT = (
    " No custom actions found anywhere in the target window — if this is a "
    "Readium/WKWebView reader, web-content accessibility is NOT bridged to "
    "host-AX on the simulator; use the on-device XCTest backend (runner/) for "
    "web-content a11y."
)


def perform_action(
    device_name: str,
    name: str,
    *,
    identifier: str | None = None,
    label: str | None = None,
    os_version: str | None = None,
) -> dict[str, Any]:
    """Perform the custom action *name* on the target simulator's window.

    Resolution order:
      1. Scope to the device's on-screen window (multi-sim safe).
      2. If *identifier*/*label* given, descend into that element's subtree;
         otherwise search the whole window.
      3. DFS for the first element carrying a custom action whose label == *name*
         and invoke it.

    Returns ``{"ok": True, "action": name}`` or ``{"ok": False, "error": ...}``
    (the latter includes ``available_actions`` when an explicit target was found
    but lacked the action).
    """
    from ApplicationServices import AXUIElementPerformAction  # type: ignore[import]

    window = select_window(device_name, os_version=os_version)

    search_root = window
    if identifier:
        search_root = _find_by(window, "AXIdentifier", identifier) or window
    elif label:
        search_root = (
            _find_by(window, "AXDescription", label)
            or _find_by(window, "AXTitle", label)
            or window
        )

    carrier = _find_action_carrier(search_root, name)
    if carrier is None and search_root is not window:
        # Explicit target didn't carry it — widen to the whole window.
        carrier = _find_action_carrier(window, name)

    if carrier is None:
        # iOS 26: the plain window walk can bottom out at an opaque, childless
        # ``iOSContentGroup`` AXGroup. Resolve the content group via the
        # heuristic/position-probe and DFS its subtree — this is what surfaces
        # the real custom-action carriers (e.g. the reader's "Read summary").
        group = _resolve_content_group(window)
        if group is not None and group is not window:
            carrier = _find_action_carrier(group, name)

    if carrier is None:
        error = f"custom action {name!r} not found in the target window"
        # b11 FIX 2: if the window has NO custom actions at all (not merely a
        # missing named one), hint at the WKWebView/Readium host-AX boundary.
        # Keep it accurate — only when zero actions exist window-wide. iOS 26:
        # also probe the resolved content-group subtree (the window walk alone
        # can't see past an opaque ``iOSContentGroup``) before concluding zero.
        group = _resolve_content_group(window)
        has_actions = _window_has_any_custom_action(window) or (
            group is not None
            and group is not window
            and _window_has_any_custom_action(group)
        )
        if not has_actions:
            error += _WKWEBVIEW_HINT
        return {
            "ok": False,
            "error": error,
        }

    matched = next(
        (a for a in _action_names(carrier) if _custom_action_label(a) == name), None
    )
    if matched is None:  # pragma: no cover — carrier implies a match
        return {"ok": False, "error": f"custom action {name!r} vanished on carrier"}

    err = AXUIElementPerformAction(carrier, matched)
    if err != 0:
        return {"ok": False, "action": name, "error": f"AXUIElementPerformAction err={err}"}
    return {"ok": True, "action": name}


_EDITABLE_ROLES = {"AXTextField", "AXSecureTextField", "AXTextArea"}


def _find_text_field(root, depth=0, maxdepth=60):
    if depth > maxdepth:
        return None
    if str(_attr(root, "AXRole") or "") in _EDITABLE_ROLES:
        return root
    for child in _children(root):
        hit = _find_text_field(child, depth + 1, maxdepth)
        if hit is not None:
            return hit
    return None


def set_text(
    device_name: str,
    text: str,
    *,
    identifier: str | None = None,
    label: str | None = None,
    os_version: str | None = None,
) -> dict[str, Any]:
    """Set a text field's value directly via host AX (`AXValue`).

    The fix for fields HID `type_text` can't reach — notably `UIAlertController`
    prompts (e.g. a "Go to Page" dialog), whose field never receives synthesized
    keystrokes. Setting `AXValue` propagates to the field's binding (verified:
    the app reads the value), so the app receives the input.

    Resolution: scope to the device's window, then the field by *identifier* /
    *label*, else the first editable field (text field / secure field / text
    area) in the window — which is the alert's field when a prompt is up.

    Backend boundary (b11): this works for **UIKit** fields, including
    `UIAlertController` modal-alert text fields. It does **NOT** reliably commit
    a **SwiftUI** `SecureField`/`TextField` whose text is bound to `@State`:
    writing `AXValue` can make the field *display* the text while the `@State`
    binding stays empty, so the app never observes the input. For SwiftUI
    `@State`-bound fields, tap the field and drive it with `type_text` /
    HID keystrokes instead.

    Returns ``{"ok": True, "value": text}`` or ``{"ok": False, "error": ...}``.
    """
    from ApplicationServices import AXUIElementSetAttributeValue  # type: ignore[import]

    window = select_window(device_name, os_version=os_version)
    if identifier:
        field = _find_by(window, "AXIdentifier", identifier)
    elif label:
        field = _find_by(window, "AXDescription", label) or _find_by(window, "AXTitle", label)
    else:
        field = _find_text_field(window)

    if field is None:
        # iOS 26: the plain window walk can bottom out at an opaque, childless
        # ``iOSContentGroup`` AXGroup. Resolve the content group via the
        # heuristic/position-probe and search its subtree for the field.
        group = _resolve_content_group(window)
        if group is not None and group is not window:
            if identifier:
                field = _find_by(group, "AXIdentifier", identifier)
            elif label:
                field = _find_by(group, "AXDescription", label) or _find_by(
                    group, "AXTitle", label
                )
            else:
                field = _find_text_field(group)

    if field is None:
        return {"ok": False, "error": "no editable text field found in the target window"}

    err = AXUIElementSetAttributeValue(field, "AXValue", text)
    if err != 0:
        return {"ok": False, "error": f"AXUIElementSetAttributeValue err={err}"}
    return {"ok": True, "value": text, "secure": is_secure_element(field)}


# ---------------------------------------------------------------------------
# Announcement observer (module singleton — one Simulator process)
# ---------------------------------------------------------------------------


class _AnnouncementObserver:
    """Captures kAXAnnouncementRequestedNotification on the Simulator process.

    One observer covers every device window (the notification carries the
    originating app pid in userInfo). Buffers ``{text, priority, pid, ts}``.
    """

    def __init__(self) -> None:
        self._buf: deque[dict[str, Any]] = deque(maxlen=512)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._observer: Any = None
        self._cb: Any = None  # keep the pyobjc closure alive
        self._started = threading.Event()
        self._stop = False
        self._pid: int | None = None

    def ensure_started(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop = False
        self._started.clear()
        self._thread = threading.Thread(target=self._run, name="ax-announcements", daemon=True)
        self._thread.start()
        self._started.wait(timeout=2.0)

    def _run(self) -> None:
        try:
            import objc  # type: ignore[import]
            from ApplicationServices import (  # type: ignore[import]
                AXObserverAddNotification,
                AXObserverCreateWithInfoCallback,
                AXObserverGetRunLoopSource,
                AXUIElementCreateApplication,
                kAXAnnouncementRequestedNotification,
            )
            from CoreFoundation import (  # type: ignore[import]
                CFRunLoopAddSource,
                CFRunLoopGetCurrent,
                CFRunLoopRunInMode,
                kCFRunLoopDefaultMode,
            )
        except ImportError as exc:
            logger.warning("announcement observer unavailable: %s", exc)
            self._started.set()
            return

        pid = _sim_pid()
        if pid is None:
            self._started.set()
            return
        self._pid = pid

        @objc.callbackFor(AXObserverCreateWithInfoCallback)
        def _cb(observer, element, notification, user_info, refcon):  # noqa: ANN001
            try:
                info = dict(user_info) if user_info else {}
            except Exception:  # noqa: BLE001
                info = {}
            text = info.get("AXAnnouncementKey")
            if text is None:
                return
            rec = {
                "text": str(text),
                "priority": info.get("AXPriorityKey"),
                "pid": info.get("pid"),
                "ts": time.time(),
            }
            with self._lock:
                self._buf.append(rec)

        err, observer = AXObserverCreateWithInfoCallback(pid, _cb, None)
        if err != 0 or observer is None:
            logger.warning("AXObserverCreateWithInfoCallback failed (err=%s)", err)
            self._started.set()
            return
        self._observer = observer
        self._cb = _cb
        AXObserverAddNotification(
            observer, AXUIElementCreateApplication(pid),
            kAXAnnouncementRequestedNotification, None,
        )
        CFRunLoopAddSource(
            CFRunLoopGetCurrent(), AXObserverGetRunLoopSource(observer), kCFRunLoopDefaultMode
        )
        self._started.set()
        while not self._stop:
            CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.25, True)

    def get(
        self,
        since_ts: float | None = None,
        timeout_s: float = 0.0,
        app_pid: int | None = None,
        clear: bool = False,
    ) -> dict[str, Any]:
        """Return captured announcements.

        Filtering is a SOFT preference, not a hard gate: announcements are scoped
        by ``since_ts`` (always) and, when ``app_pid`` is known AND at least one
        buffered announcement matches it, by pid too. If none match the pid we
        return the unscoped (since_ts-only) set rather than an empty result —
        real apps post via async paths whose AX-attributed pid can differ from
        the launch pid, and a hard pid filter silently drops those.
        """
        self.ensure_started()
        deadline = time.time() + max(0.0, timeout_s)
        while True:
            with self._lock:
                window = [
                    a for a in self._buf if since_ts is None or a["ts"] > since_ts
                ]
                if clear:
                    self._buf.clear()
            scoped = [a for a in window if app_pid is not None and a.get("pid") == app_pid]
            items = scoped if scoped else window
            if items or time.time() >= deadline:
                return {
                    "announcements": items,
                    "count": len(items),
                    "app_pid": app_pid,
                    "pid_scoped": bool(scoped),
                }
            time.sleep(0.1)

    def stop(self) -> None:
        self._stop = True
        t = self._thread
        if t is not None:
            t.join(timeout=1.5)
        self._thread = None
        self._observer = None
        self._cb = None
        self._started.clear()


_OBSERVER = _AnnouncementObserver()


def start_announcement_observer() -> None:
    """Begin capturing announcements (idempotent). Call early in a session."""
    _require_trusted()
    _OBSERVER.ensure_started()


def get_announcements(
    since_ts: float | None = None,
    timeout_s: float = 0.0,
    app_pid: int | None = None,
    clear: bool = False,
) -> dict[str, Any]:
    """Return captured VoiceOver announcements (starts the observer if needed)."""
    return _OBSERVER.get(since_ts=since_ts, timeout_s=timeout_s, app_pid=app_pid, clear=clear)


def stop_announcement_observer() -> None:
    _OBSERVER.stop()
