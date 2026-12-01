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


def allowed(s, live_sessions: Iterable, other_holders: Iterable[dict] = ()) -> bool:
    """True when *s*'s window title cannot collide with another live session.

    *live_sessions* are in-process sessions. *other_holders* are leases held by
    other processes, as dicts with ``udid``, ``device_name`` and ``os_version``.
    A holder with no recorded name cannot be ruled out, so it disables AX.
    """
    if getattr(s, "target", "simulator") != "simulator":
        return True
    mine = _title_key(s.device.name, s.device.os_version)
    for other in live_sessions:
        if other is s or getattr(other, "target", "simulator") != "simulator":
            continue
        if other.device.udid == s.device.udid:
            continue
        if _title_key(other.device.name, other.device.os_version) == mine:
            return False
    for h in other_holders:
        if h.get("udid") == s.device.udid:
            continue
        if not h.get("device_name"):
            return False
        if _title_key(h.get("device_name"), h.get("os_version")) == mine:
            return False
    return True
