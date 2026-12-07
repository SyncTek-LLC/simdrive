"""The one simulator a live integration module may drive.

Never "booted": that lands on whatever simulator another agent has open. Name
it with SIMDRIVE_INTEGRATION_UDID; a UDID whose live harness pool lock names
another worktree is refused (simdrive.lease.integration_target). With no UDID
the module is skipped and says how to run it.
"""
from __future__ import annotations

import pytest

from simdrive import errors, lease

SKIP_REASON = (f"set {lease.INTEGRATION_UDID_ENV}=<UDID of a simulator this worktree has "
               "claimed> to run live simulator tests; they never target 'booted'")


def target_udid() -> str | None:
    """UDID to drive, None when none was named; a refused UDID fails collection."""
    try:
        return lease.integration_target()
    except errors.SimdriveError as exc:
        pytest.fail(f"refusing live simulator target: {exc.message}", pytrace=False)
    return None
