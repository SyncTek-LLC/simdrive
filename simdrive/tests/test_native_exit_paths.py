"""Exit paths of the native HID helper, without a simulator.

The helper sends HID messages fire-and-forget and decides its exit code in
``finishSends``: 0 when every send completed, 13 when a message was never
built or its send failed, 14 when sends are still pending after the drain.
These tests compile the helper source with ``-DSIMDRIVE_INPUT_SELFTEST``
(a stand-in HID client; the shipped binary has none of it) and run each path.
"""
from __future__ import annotations

import platform
import shutil
import subprocess
import time
from pathlib import Path

import pytest

NATIVE = Path(__file__).resolve().parent.parent / "native"

pytestmark = pytest.mark.skipif(
    platform.system() != "Darwin" or shutil.which("xcrun") is None,
    reason="needs macOS with the Xcode command line tools",
)


@pytest.fixture(scope="module")
def selftest_bin(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("helper") / "simdrive-input-selftest"
    res = subprocess.run(
        [
            "xcrun", "clang", "-fobjc-arc", "-O2", "-Wall", "-Wno-deprecated-declarations",
            "-DSIMDRIVE_INPUT_SELFTEST", f"-I{NATIVE / 'src'}",
            "-framework", "Foundation", "-framework", "CoreGraphics",
            "-F/Library/Developer/PrivateFrameworks", "-framework", "CoreSimulator",
            "-Wl,-rpath,/Library/Developer/PrivateFrameworks",
            str(NATIVE / "src" / "simdrive_input.m"), "-o", str(out),
        ],
        capture_output=True, text=True, timeout=180, check=False,
    )
    assert res.returncode == 0, res.stderr
    return out


def _run(binary: Path, mode: str) -> tuple[subprocess.CompletedProcess, float]:
    t0 = time.monotonic()
    res = subprocess.run(
        [str(binary), "--selftest", mode], capture_output=True, text=True, timeout=30, check=False
    )
    return res, time.monotonic() - t0


def test_all_sends_completed_exits_0(selftest_bin):
    res, _ = _run(selftest_bin, "ok")
    assert res.returncode == 0, res.stderr
    assert "stage=drain ok" in res.stderr
    assert "stage=exit ok" in res.stderr


def test_send_error_exits_13(selftest_bin):
    res, _ = _run(selftest_bin, "error")
    assert res.returncode == 13, res.stderr
    assert "send error:" in res.stderr
    assert "stage=exit fail" in res.stderr


def test_null_message_exits_13(selftest_bin):
    res, _ = _run(selftest_bin, "null")
    assert res.returncode == 13, res.stderr
    assert "null message" in res.stderr


def test_sends_never_completed_exit_14_within_the_drain_deadline(selftest_bin):
    res, elapsed = _run(selftest_bin, "never")
    assert res.returncode == 14, res.stderr
    assert "send timeout: 2 message(s) not completed within 2000 ms" in res.stderr
    assert "stage=drain fail" in res.stderr
    assert elapsed < 4.0, f"drain took {elapsed:.2f} s; its deadline is 2 s"


def test_drain_waits_past_the_signal_left_by_the_touch_down(selftest_bin):
    """The touch-down completes first and leaves a signal on the semaphore; a
    single wait would wake on it with the touch-up still pending (exit 14)."""
    res, elapsed = _run(selftest_bin, "slowup")
    assert res.returncode == 0, res.stderr
    assert "stage=drain ok" in res.stderr
    assert elapsed >= 0.3, f"returned after {elapsed:.2f} s, before the touch-up completed"
