"""Live tests drive only a simulator named by UDID and not held by another worktree.

A live run that targeted "booted" launched Settings and scrolled on a
simulator another agent had claimed in the harness pool. lease.integration_target
decides the target for every live module under tests/integration/.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from simdrive import errors, lease

UDID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def locks(tmp_path, monkeypatch):
    d = tmp_path / "harness-locks"
    d.mkdir()
    monkeypatch.setenv("SIMDRIVE_HARNESS_LOCK_DIR", str(d))
    return d


def _repo(path):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return str(path.resolve())


def _lock(d, worktree, pid=None, **extra):
    rec = {"udid": UDID, "pid": pid if pid is not None else os.getppid(), "worktree": worktree,
           "branch": "other-branch", "claimed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "lease_until": None, "session_id": "s", **extra}
    (d / f"{UDID}.json").write_text(json.dumps(rec))


def _ancestors_without_lock_pid(monkeypatch):
    monkeypatch.setattr(lease, "_ancestors", lambda pid, limit=64: {pid})


def test_no_udid_means_no_target(locks):
    assert lease.integration_target(env={}) is None


def test_booted_is_refused(locks):
    with pytest.raises(errors.SimdriveError) as e:
        lease.integration_target(env={lease.INTEGRATION_UDID_ENV: "booted"})
    assert e.value.code == "integration_target_refused"


def test_unclaimed_udid_is_allowed(locks):
    assert lease.integration_target(env={lease.INTEGRATION_UDID_ENV: UDID}) == UDID


def test_udid_claimed_by_another_worktree_is_refused(locks, tmp_path, monkeypatch):
    _ancestors_without_lock_pid(monkeypatch)
    mine = _repo(tmp_path / "mine")
    _lock(locks, worktree=str(tmp_path / "theirs"))
    with pytest.raises(errors.SimdriveError) as e:
        lease.integration_target(env={lease.INTEGRATION_UDID_ENV: UDID}, cwd=mine)
    assert e.value.code == "integration_target_refused"
    assert "another worktree" in e.value.message


def test_udid_claimed_by_this_worktree_is_allowed(locks, tmp_path, monkeypatch):
    _ancestors_without_lock_pid(monkeypatch)
    mine = _repo(tmp_path / "mine")
    _lock(locks, worktree=mine)
    assert lease.integration_target(env={lease.INTEGRATION_UDID_ENV: UDID}, cwd=mine) == UDID


def test_stale_lock_of_another_worktree_does_not_refuse(locks, tmp_path, monkeypatch):
    _ancestors_without_lock_pid(monkeypatch)
    mine = _repo(tmp_path / "mine")
    _lock(locks, worktree=str(tmp_path / "theirs"), pid=999_999_9)
    assert lease.integration_target(env={lease.INTEGRATION_UDID_ENV: UDID}, cwd=mine) == UDID


def test_unreadable_lock_is_refused(locks):
    (locks / f"{UDID}.json").write_text("{not json")
    with pytest.raises(errors.SimdriveError):
        lease.integration_target(env={lease.INTEGRATION_UDID_ENV: UDID})
