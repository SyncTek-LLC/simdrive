"""Live: two booted simulators of the same model and OS, told apart by name.

Run with two booted simulators claimed from the pool (never hardcode UDIDs):

    SIMDRIVE_LIVE_UDID_A=<udid> SIMDRIVE_LIVE_UDID_B=<udid> \
        pytest -m live tests/test_live_two_sim_window_routing.py

When the two devices have unique names, each must resolve to its own window.
When they share a name and OS, select_window must refuse.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from simdrive import ax

pytestmark = pytest.mark.live

UDID_A = os.environ.get("SIMDRIVE_LIVE_UDID_A")
UDID_B = os.environ.get("SIMDRIVE_LIVE_UDID_B")


def _device(udid: str) -> tuple[str, str]:
    out = subprocess.run(["xcrun", "simctl", "list", "devices", "-j"],
                         capture_output=True, text=True, check=True).stdout
    for runtime, devs in json.loads(out)["devices"].items():
        for d in devs:
            if d["udid"] == udid:
                assert d["state"] == "Booted", f"{udid} is not booted"
                ver = runtime.rsplit("iOS-", 1)[-1].replace("-", ".")
                return d["name"], ver
    raise AssertionError(f"{udid} not found")


@pytest.mark.skipif(not (UDID_A and UDID_B), reason="needs two claimed, booted sims")
def test_two_booted_sims_route_by_unique_name_or_refuse():
    if not ax.is_available():
        pytest.skip("host AX unavailable")
    (name_a, ver_a), (name_b, ver_b) = _device(UDID_A), _device(UDID_B)
    if (name_a, ver_a) == (name_b, ver_b):
        with pytest.raises(ax.AXError, match="unique names"):
            ax.select_window(name_a, os_version=ver_a, auto_raise=False)
        return
    for name, ver in ((name_a, ver_a), (name_b, ver_b)):
        w = ax.select_window(name, os_version=ver, auto_raise=True)
        assert ax.split_window_title(str(ax._attr(w, "AXTitle"))) == (name, ver)
