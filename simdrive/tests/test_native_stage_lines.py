"""Stage lines of the shipped HID helper inside the device lookup.

On hosted macOS runners a tap timed out after 5 s with only
``stage=load ok`` on stderr: the time went in the device lookup, which is
three calls (service context, device set, UDID match). The helper must print
one line per call so a CI log names the slow one. An unknown UDID runs every
call of the lookup and needs no booted simulator.
"""
from __future__ import annotations

import platform
import re
import subprocess
from pathlib import Path

import pytest

from simdrive import hid_inject

CORESIM = Path("/Library/Developer/PrivateFrameworks/CoreSimulator.framework")
UNKNOWN_UDID = "00000000-0000-0000-0000-000000000000"

pytestmark = pytest.mark.skipif(
    platform.system() != "Darwin" or not CORESIM.exists(),
    reason="needs macOS with CoreSimulator (Xcode)",
)


def _stderr_for_unknown_udid() -> str:
    binary = hid_inject._binary_path()
    assert binary is not None, "shipped simdrive-input binary missing"
    res = subprocess.run(
        [str(binary), UNKNOWN_UDID, "size"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert res.returncode == 6, res.stderr
    return res.stderr


def test_device_lookup_prints_a_stage_line_per_call():
    err = _stderr_for_unknown_udid()
    assert re.search(r"stage=ctx ok\n", err), err
    assert re.search(r"stage=set ok n=\d+\n", err), err
    assert re.search(r"stage=device fail\n", err), err


def test_lookup_stage_lines_come_in_call_order():
    err = _stderr_for_unknown_udid()
    order = re.findall(r"stage=(load|ctx|set|device) ", err)
    assert order == ["load", "ctx", "set", "device"], err
