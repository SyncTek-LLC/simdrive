"""Cross-process UDID lease: one simdrive session per simulator per host.

Each MCP server is its own process, so the in-process session table cannot
see a session another agent started on the same simulator. A lease is a file
``<lock dir>/<UDID>.lock`` holding the owner's pid, the pid's start time and
the session id. ``session_start`` takes the lease before it boots or launches
anything and fails while another live process holds it. A lease whose pid is
gone, or whose pid now belongs to a different process (start time differs),
is stale and is taken over.

The harness simulator pool keeps its own lock per UDID. When one is present
and live, only the session that claimed it (same ``CLAUDE_CODE_SESSION_ID`` /
``HARNESS_SESSION_ID``, or a process descended from the claiming pid) may
start a session on that simulator.
"""
from __future__ import annotations

import calendar
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

from . import errors

_HARNESS_MAX_AGE_S = 14400  # the harness allocator's own ceiling for a live pid


def lock_dir() -> Path:
    env = os.environ.get("SIMDRIVE_LOCK_DIR")
    if env:
        return Path(env)
    base = os.environ.get("SIMDRIVE_HOME") or str(Path.home() / ".simdrive")
    return Path(base) / "locks"


def harness_lock_dir() -> Path:
    env = os.environ.get("SIMDRIVE_HARNESS_LOCK_DIR") or os.environ.get("SIM_ALLOCATOR_LOCK_DIR")
    return Path(env) if env else Path.home() / ".local/share/harness/sim-locks"


def _path(udid: str) -> Path:
    return lock_dir() / f"{udid}.lock"


def _pid_start(pid: int) -> Optional[str]:
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=3).stdout.strip()
        return out or None
    except Exception:  # noqa: BLE001
        return None


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def holder_is_live(rec: Optional[dict]) -> bool:
    """A lease is live when its pid runs and is still the same process."""
    if not rec or not _pid_alive(rec.get("pid")):
        return False
    started = rec.get("pid_started")
    return not started or _pid_start(int(rec["pid"])) == started


def read(udid: str) -> Optional[dict]:
    try:
        return json.loads(_path(udid).read_text())
    except Exception:  # noqa: BLE001 — absent or unreadable
        return None


def acquire(udid: str, session_id: str, *, device_name: Optional[str] = None,
            os_version: Optional[str] = None) -> dict:
    """Take the lease for *udid* or raise ``udid_leased``.

    A lease already held by this process is replaced: in-process conflicts are
    decided by session_start's own session table (``replace_existing``).
    """
    d = lock_dir()
    d.mkdir(parents=True, exist_ok=True)
    me = os.getpid()
    rec = {
        "udid": udid, "pid": me, "pid_started": _pid_start(me),
        "session_id": session_id, "device_name": device_name,
        "os_version": os_version, "acquired_at": time.time(),
        "agent_session": os.environ.get("CLAUDE_CODE_SESSION_ID")
        or os.environ.get("HARNESS_SESSION_ID"),
    }
    p = _path(udid)
    for _ in range(3):
        try:
            fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            cur = read(udid)
            if cur and cur.get("pid") != me and holder_is_live(cur):
                raise errors.SimdriveError(
                    code="udid_leased",
                    message=(f"Simulator {udid} is in use by another simdrive process "
                             f"(pid {cur.get('pid')}, session {cur.get('session_id')}). "
                             "Use another simulator, or end that session first."),
                    details={"udid": udid, "holder": cur},
                )
            # stale, ours, or unreadable: remove and retry the exclusive create
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(fd, "w") as f:
            json.dump(rec, f)
        return rec
    raise errors.SimdriveError(code="udid_leased",
                               message=f"Could not take the lease for {udid} (contended).",
                               details={"udid": udid})


def release(udid: str, session_id: str) -> bool:
    """Remove the lease if this process and session hold it."""
    cur = read(udid)
    if not cur or cur.get("pid") != os.getpid() or cur.get("session_id") != session_id:
        return False
    try:
        _path(udid).unlink()
        return True
    except FileNotFoundError:
        return False


def live_holders(exclude_pid: Optional[int] = None) -> list[dict]:
    """Live leases held by other processes."""
    me = os.getpid() if exclude_pid is None else exclude_pid
    out = []
    d = lock_dir()
    if not d.is_dir():
        return out
    for p in d.glob("*.lock"):
        try:
            rec = json.loads(p.read_text())
        except Exception:  # noqa: BLE001
            continue
        if rec.get("pid") != me and holder_is_live(rec):
            out.append(rec)
    return out


# ── harness pool lock ───────────────────────────────────────────────────────


def _utc(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        return float(calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")))
    except Exception:  # noqa: BLE001
        return None


def _harness_lock_live(rec: dict) -> bool:
    """Mirror of the harness allocator's is_stale(): live pid younger than the
    age ceiling, or an unexpired lease_until."""
    claimed = _utc(rec.get("claimed_at"))
    if _pid_alive(rec.get("pid")):
        return not (claimed and time.time() - claimed > _HARNESS_MAX_AGE_S)
    until = _utc(rec.get("lease_until"))
    return bool(until and until > time.time())


def _ancestors(pid: int, limit: int = 64) -> set[int]:
    seen: set[int] = set()
    cur = pid
    for _ in range(limit):
        if cur <= 1 or cur in seen:
            break
        seen.add(cur)
        try:
            out = subprocess.run(["ps", "-o", "ppid=", "-p", str(cur)],
                                 capture_output=True, text=True, timeout=3).stdout.strip()
            cur = int(out)
        except Exception:  # noqa: BLE001
            break
    return seen


def check_harness_lock(udid: str) -> dict:
    """Decide whether the harness pool lets this process drive *udid*.

    Returns ``{"status": "none"|"stale"|"owner"|"unverified", ...}`` or raises
    ``udid_held_by_harness`` when a live lock names a different session.
    """
    p = harness_lock_dir() / f"{udid}.json"
    try:
        rec = json.loads(p.read_text())
    except FileNotFoundError:
        return {"status": "none"}
    except Exception as exc:  # noqa: BLE001
        return {"status": "unverified", "reason": f"unreadable harness lock: {exc}"}
    if not _harness_lock_live(rec):
        return {"status": "stale", "lock": rec}
    try:
        if int(rec.get("pid") or 0) in _ancestors(os.getpid()):
            return {"status": "owner", "via": "pid_lineage", "lock": rec}
    except (TypeError, ValueError):
        pass
    mine = os.environ.get("HARNESS_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    owner = rec.get("session_id")
    if mine and owner and mine == owner:
        return {"status": "owner", "via": "session_id", "lock": rec}
    if mine and owner:
        raise errors.SimdriveError(
            code="udid_held_by_harness",
            message=(f"Simulator {udid} is claimed in the harness pool by another session "
                     f"({rec.get('worktree')}, branch {rec.get('branch')}). Claim a free "
                     "one with `harness sim claim` and use its UDID."),
            details={"udid": udid, "harness_lock": rec},
        )
    return {"status": "unverified",
            "reason": "no session id on this process or on the lock", "lock": rec}


# ── live test targets ───────────────────────────────────────────────────────

INTEGRATION_UDID_ENV = "SIMDRIVE_INTEGRATION_UDID"


def _toplevel(cwd: Optional[str]) -> Optional[str]:
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd or os.getcwd(),
                             capture_output=True, text=True, timeout=5)
        return os.path.realpath(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
    except Exception:  # noqa: BLE001
        return None


def integration_target(env: Optional[dict] = None, cwd: Optional[str] = None) -> Optional[str]:
    """The simulator a live test run may drive, or None when none was named.

    Live tests drive a real simulator, so they never pick one themselves: a
    "booted" target lands on whatever another agent has open. The UDID comes
    from ``SIMDRIVE_INTEGRATION_UDID``; "booted" is refused, and so is a UDID
    whose live harness pool lock names another worktree (unless this process
    descends from the claiming pid). Raises ``integration_target_refused``.
    """
    env = os.environ if env is None else env
    udid = (env.get(INTEGRATION_UDID_ENV) or "").strip()
    if not udid:
        return None

    def refuse(why: str, **details) -> None:
        raise errors.SimdriveError(code="integration_target_refused",
                                   message=f"{INTEGRATION_UDID_ENV}={udid}: {why}",
                                   details={"udid": udid, **details})

    if udid.lower() == "booted":
        refuse("name one simulator by UDID; 'booted' can be a simulator another agent holds.")
    p = harness_lock_dir() / f"{udid}.json"
    try:
        rec = json.loads(p.read_text())
    except FileNotFoundError:
        return udid
    except Exception as exc:  # noqa: BLE001
        refuse(f"the harness lock {p} is unreadable ({exc}); not driving it.")
    if not _harness_lock_live(rec):
        return udid
    mine = _toplevel(cwd)
    theirs = rec.get("worktree")
    if mine and theirs and os.path.realpath(theirs) == mine:
        return udid
    try:
        if int(rec.get("pid") or 0) in _ancestors(os.getpid()):
            return udid
    except (TypeError, ValueError):
        pass
    refuse(f"claimed in the harness pool by another worktree ({theirs}, branch "
           f"{rec.get('branch')}). Claim a free simulator from this worktree "
           "(`harness sim claim`) and use its UDID.", harness_lock=rec)
    return None  # unreachable
