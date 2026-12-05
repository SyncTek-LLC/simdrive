"""Decide whether host AX can be bound to one simulator for a session.

Host AX reaches a device only through its Simulator window title, which is
"<simctl name> – iOS <major.minor>". `ax.select_window` matches that title
exactly, so AX is safe whenever no other live simulator session uses a device
with the same name and OS. Pool simulators must have unique names.
"""
from __future__ import annotations

from typing import Iterable


def _title_key(name: str | None, os_version: str | None) -> tuple[str, str]:
    from .ax import _os_major_minor
    return (str(name or ""), _os_major_minor(os_version) if os_version else "")


def blocker(s, live_sessions: Iterable, other_holders: Iterable[dict] = (),
            booted: "set[str] | None" = None) -> "dict | None":
    """The session or lease that makes *s*'s window title ambiguous, or None.

    *live_sessions* are in-process sessions. *other_holders* are leases held by
    other processes, as dicts with ``udid``, ``device_name`` and ``os_version``.
    A holder with no recorded name cannot be ruled out, so it blocks.

    *booted* is the set of booted simulator UDIDs, or None when it could not be
    read. A session or lease on a simulator that is not booted has no window to
    collide with and is ignored: a session left open on a simulator shut down
    two days earlier used to force OCR for every other session.
    """
    if getattr(s, "target", "simulator") != "simulator":
        return None
    mine = _title_key(s.device.name, s.device.os_version)

    def down(udid) -> bool:
        return booted is not None and udid not in booted

    for other in live_sessions:
        if other is s or getattr(other, "target", "simulator") != "simulator":
            continue
        if other.device.udid == s.device.udid or down(other.device.udid):
            continue
        if _title_key(other.device.name, other.device.os_version) == mine:
            return {"kind": "session", "session_id": getattr(other, "session_id", None),
                    "udid": other.device.udid, "device_name": other.device.name,
                    "reason": "another live session uses a simulator with the same name and OS"}
    for h in other_holders:
        if h.get("udid") == s.device.udid or down(h.get("udid")):
            continue
        if not h.get("device_name"):
            return {"kind": "lease", "session_id": h.get("session_id"), "udid": h.get("udid"),
                    "pid": h.get("pid"), "device_name": None,
                    "reason": "another process holds a lease with no recorded device name"}
        if _title_key(h.get("device_name"), h.get("os_version")) == mine:
            return {"kind": "lease", "session_id": h.get("session_id"), "udid": h.get("udid"),
                    "pid": h.get("pid"), "device_name": h.get("device_name"),
                    "reason": "another process's session uses a simulator with the same name and OS"}
    return None


def allowed(s, live_sessions: Iterable, other_holders: Iterable[dict] = (),
            booted: "set[str] | None" = None) -> bool:
    """True when *s*'s window title cannot collide with another live session."""
    return blocker(s, live_sessions, other_holders, booted) is None
