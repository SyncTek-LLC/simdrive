"""Session lifecycle: pick a sim, boot it, optionally launch an app, track state.

Sessions are in-process state — one MCP server, one process, dict of sessions
keyed by session_id. Sims persist across sessions; we don't shut them down.
"""
from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import errors, lease, sim
from .sim import Device, SimError


_SESSIONS: dict[str, "Session"] = {}


@dataclass
class Session:
    session_id: str
    device: Device
    workdir: Path
    target: str = "simulator"  # "simulator" | "device"
    app_bundle_id: Optional[str] = None
    last_screenshot_w: int = 0
    last_screenshot_h: int = 0
    last_screenshot_path: Optional[Path] = None
    last_marks: list = field(default_factory=list)  # list[som.Mark]
    last_action_at: float = field(default_factory=time.time)
    state: str = "active"  # "active" | "degraded"
    recorder: Optional["Recorder"] = None  # set by recorder.py to avoid import cycle
    perf_baselines: dict = field(default_factory=dict)  # label -> snapshot dict (for perf_compare)
    started_at: float = field(default_factory=time.time)  # used by `crashes` to filter .ips by mtime
    wda_client: Optional[object] = None  # WdaClient instance for target="device" sessions
    pixel_per_point_scale: Optional[float] = None  # cached px/pt scale for WDA coord conversion (F-002/F-006)
    # F#2 — populated when session_start launches an app and verify_launch
    # detects it never reached foreground (i.e. crashed during settle). The
    # tool surface lifts these into the session_start response so the agent
    # sees the failure on the first roundtrip instead of after multiple taps.
    launch_verification: Optional[dict] = None
    # Failures to write actions.jsonl / session.json. A record that silently
    # misses rows reads as a complete one, so each failure is kept here and
    # reported to the caller on the next tool response.
    record_errors: list = field(default_factory=list)
    record_errors_reported: int = 0
    # What the app was launched with; `relaunch` reuses these unless told otherwise.
    launch_args: list = field(default_factory=list)
    launch_env: dict = field(default_factory=dict)
    # Harness pool lock decision at session_start (lease.check_harness_lock).
    harness_lock: Optional[dict] = None


def _workroot() -> Path:
    base = os.environ.get("SIMDRIVE_HOME") or str(Path.home() / ".simdrive")
    return Path(base)


def append_action(s: "Session", record: dict) -> bool:
    """Append an action entry to the session's actions.jsonl audit log.

    One JSON object per line. Records every act-tool call (with args, resolved
    target, screenshot paths, timestamp) so a session directory is a complete
    artifact — no need to call record_start to capture a flow.

    A write failure does not fail the tool, but it is not dropped either: it
    is added to ``s.record_errors`` and the next tool response for this session
    carries ``session_record.degraded = true``. Returns False on failure.
    """
    import json as _json
    log_path = s.workdir / "actions.jsonl"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a") as f:
            f.write(_json.dumps(record, default=str) + "\n")
        return True
    except Exception as exc:  # noqa: BLE001
        note_record_error(s, record.get("action"), f"{type(exc).__name__}: {exc}")
        return False


def note_record_error(s: "Session", what, error: str) -> None:
    s.record_errors.append({"at": time.time(), "what": what, "error": error})


def take_record_status(s: "Session") -> Optional[dict]:
    """Errors not yet reported to a caller, as a ``session_record`` block.

    Returns None when every row so far was written.
    """
    new = s.record_errors[s.record_errors_reported:]
    if not new:
        return None
    s.record_errors_reported = len(s.record_errors)
    return {
        "degraded": True,
        "errors": new,
        "total_errors": len(s.record_errors),
        "workdir": str(s.workdir),
    }


def _write_start_record(s: "Session", launch: Optional[dict] = None, **kw) -> None:
    from . import session_record
    rec = session_record.build_start_record(s, **kw)
    if launch:
        rec["launches"].append(launch)
    err = session_record.write(s, rec)
    if err:
        note_record_error(s, "session.json", err)


def validate_launch_inputs(launch_args, launch_env, seed) -> tuple[list, dict, Optional[dict]]:
    """Check the shapes session_start/relaunch accept; raise invalid_argument."""
    if launch_args is not None and (not isinstance(launch_args, list)
                                    or not all(isinstance(a, (str, int, float)) for a in launch_args)):
        raise errors.invalid_argument("launch_args", launch_args, "must be an array of strings")
    if launch_env is not None and (not isinstance(launch_env, dict)
                                   or not all(isinstance(k, str) for k in launch_env)):
        raise errors.invalid_argument("env", launch_env, "must be an object of NAME: value")
    if seed is not None and (not isinstance(seed, dict) or not seed):
        raise errors.invalid_argument("seed", seed, "must be a non-empty object of defaults")
    return ([str(a) for a in (launch_args or [])],
            {k: str(v) for k, v in (launch_env or {}).items()}, seed)


def apply_seed(udid: str, bundle_id: str, seed: dict) -> dict:
    """Write *seed* into the app's defaults before launch; every key must verify."""
    from . import prefs
    try:
        sim.terminate_app(udid, bundle_id)
    except Exception:  # noqa: BLE001 — not running is fine
        pass
    result = prefs.write_defaults(udid, bundle_id, seed)
    if result.get("unverified"):
        raise errors.SimdriveError(
            code="seed_unverified",
            message=(f"defaults seed keys {result['unverified']} could not be confirmed "
                     f"in {bundle_id}'s preferences; the app was not launched."),
            details={"unverified": result["unverified"]},
        )
    return {"keys": sorted(str(k) for k in seed), "verified": sorted(result.get("verified") or [])}


def launch_entry(launch_args: list, launch_env: dict, seed_result: Optional[dict],
                 seed: Optional[dict], pid: Optional[int], verify: Optional[dict],
                 at: float, kind: str) -> dict:
    from . import session_record
    return {
        "kind": kind,
        "at": at,
        "pid": pid,
        "launch_args": list(launch_args),
        "launch_env": session_record.mask_secret_values(dict(launch_env)),
        "defaults_seed": (None if seed is None else
                          {"values": session_record.mask_secret_values(seed), **(seed_result or {})}),
        "verify_launch": verify,
    }


def _verify_summary(app_bundle_id, verify_launch: bool, result: Optional[dict]) -> dict:
    if not app_bundle_id or not verify_launch:
        return {"performed": False}
    if result is None:
        return {"performed": True, "reached_foreground": True}
    return {"performed": True, "reached_foreground": False, **result}


# F#2 — launch-verification settle parameters.
#
# Default total budget: ~3000 ms (10×300 ms). Real iOS apps on fresh sims with
# SwiftUI cold start + first-launch onboarding routinely take 2-4s before
# `launchctl list` shows the bundle. The previous 1500 ms budget produced
# false `launched_then_exited` verdicts on legitimately slow cold-starts.
#
# Configurable via env var ``SIMDRIVE_VERIFY_LAUNCH_BUDGET_MS`` (default 3000,
# clamped to [500, 15000]). Per-poll sleep is fixed at 300 ms; attempts is
# derived as ``ceil(budget_ms / 300)``.
_VERIFY_LAUNCH_SLEEP_S = 0.3
_VERIFY_LAUNCH_BUDGET_DEFAULT_MS = 3000
_VERIFY_LAUNCH_BUDGET_MIN_MS = 500
_VERIFY_LAUNCH_BUDGET_MAX_MS = 15000
# F#2 — crash-report flush race: `ReportCrash` writes .ips asynchronously.
# After we conclude "never reached foreground", give the filesystem one short
# retry before reporting crash_report_path=None.
_CRASH_REPORT_FLUSH_RETRY_S = 0.25


def _verify_launch_attempts() -> int:
    """Read ``SIMDRIVE_VERIFY_LAUNCH_BUDGET_MS`` (clamped) and return the
    number of 300 ms attempts that fit in the budget."""
    raw = os.environ.get("SIMDRIVE_VERIFY_LAUNCH_BUDGET_MS")
    try:
        budget_ms = int(raw) if raw is not None else _VERIFY_LAUNCH_BUDGET_DEFAULT_MS
    except (TypeError, ValueError):
        budget_ms = _VERIFY_LAUNCH_BUDGET_DEFAULT_MS
    budget_ms = max(
        _VERIFY_LAUNCH_BUDGET_MIN_MS,
        min(_VERIFY_LAUNCH_BUDGET_MAX_MS, budget_ms),
    )
    # Per-poll sleep is 300 ms; ceil-divide so the budget is a lower bound.
    attempts = (budget_ms + 299) // 300
    return max(1, int(attempts))


# Back-compat constant (tests / external callers may import it). Reflects the
# default budget, not the env-overridden value.
_VERIFY_LAUNCH_ATTEMPTS = (
    _VERIFY_LAUNCH_BUDGET_DEFAULT_MS + 299
) // 300


def start(
    device_name: Optional[str] = None,
    os_version: Optional[str] = None,
    udid: Optional[str] = None,
    app_bundle_id: Optional[str] = None,
    target: str = "simulator",
    verify_launch: bool = True,
    launch_args: Optional[list] = None,
    launch_env: Optional[dict] = None,
    seed: Optional[dict] = None,
) -> Session:
    """Find or boot a sim/device, start a session.

    target="simulator" (default): existing simulator behavior.
    target="device": resolve a connected real device by udid.

    verify_launch (F#2): when True (default) and ``app_bundle_id`` is
    provided, poll ``diagnostics.app_state`` (sim) or
    ``diagnostics.app_state_device`` (device) up to ~3000 ms after launch.
    Settle budget is env-tunable via ``SIMDRIVE_VERIFY_LAUNCH_BUDGET_MS``
    (default 3000, clamped to [500, 15000]).  Crash declaration requires
    TWO consecutive ``not-running`` polls — single launchctl flakes never
    trip the verdict, and per-poll exceptions are caught and retried.
    The Session is created either way, but its ``state`` will be set to
    ``"launched_then_exited"`` (with a ``crash_report_path`` populated
    from the most recent .ips for the bundle — simulator path only) when
    the app never reaches foreground. On device, when devicectl's process
    list is unavailable, falls back to ``state="active"`` with a
    verification-unavailable warning rather than mis-declaring a crash.
    Pass False to keep the legacy fire-and-forget behaviour.
    """
    launch_args, launch_env, seed = validate_launch_inputs(launch_args, launch_env, seed)
    if target == "device" and (launch_args or launch_env or seed):
        raise errors.invalid_argument(
            "target", target, "launch_args, env and seed are simulator-only")
    if (launch_args or launch_env or seed) and not app_bundle_id:
        raise errors.invalid_argument(
            "app_bundle_id", None, "launch_args, env and seed need app_bundle_id")
    if target == "device":
        return _start_device(
            udid=udid,
            app_bundle_id=app_bundle_id,
            verify_launch=verify_launch,
        )

    if udid:
        d = sim.find_device(udid=udid)
        if not d:
            raise errors.no_device({"udid": udid})
    elif device_name:
        d = sim.find_device(name=device_name, os_version=os_version)
        if not d:
            raise errors.no_device({"device_name": device_name, "os_version": os_version})
    else:
        d = sim.first_booted()
        if not d:
            raise errors.no_device({"any_booted": True})

    # Take the cross-process lease before booting or launching anything, so a
    # second agent cannot relaunch an app another agent is driving.
    sid = secrets.token_urlsafe(8)
    harness_lock = lease.check_harness_lock(d.udid)
    lease.acquire(d.udid, sid, device_name=d.name, os_version=d.os_version)
    try:
        s = _start_simulator(d, sid, app_bundle_id, verify_launch,
                             launch_args, launch_env, seed, harness_lock)
    except BaseException:
        lease.release(d.udid, sid)
        raise
    return s


def _start_simulator(d: Device, sid: str, app_bundle_id, verify_launch: bool,
                     launch_args: list, launch_env: dict, seed, harness_lock) -> Session:
    if not d.is_booted:
        sim.boot(d.udid)
        # Refresh state
        refreshed = sim.find_device(udid=d.udid)
        if refreshed:
            d = refreshed

    seed_result = apply_seed(d.udid, app_bundle_id, seed) if seed else None
    launch_ts = time.time()
    pid = None
    if app_bundle_id:
        try:
            if launch_args or launch_env:
                pid = sim.launch_app(d.udid, app_bundle_id, args=launch_args,
                                     env=launch_env, terminate_running=True)
            else:
                pid = sim.launch_app(d.udid, app_bundle_id)
        except SimError as exc:
            raise SimError(f"sim booted but launch_app({app_bundle_id}) failed: {exc}")

    workdir = _workroot() / "sessions" / sid
    workdir.mkdir(parents=True, exist_ok=True)
    s = Session(
        session_id=sid,
        device=d,
        workdir=workdir,
        app_bundle_id=app_bundle_id,
        target="simulator",
        launch_args=launch_args,
        launch_env=launch_env,
        harness_lock={k: v for k, v in (harness_lock or {}).items() if k != "lock"},
    )

    # F#2 — verify the launched app actually reached foreground. Without
    # this, an app that crashes within ~500 ms of launch (e.g. missing
    # entitlement) yielded state="active" and burned multiple agent
    # roundtrips before the failure was visible.
    if app_bundle_id and verify_launch:
        result = _verify_launch(d.udid, app_bundle_id, launch_ts)
        if result is not None:
            s.state = result["state"]
            s.launch_verification = result  # type: ignore[attr-defined]

    launch = None
    if app_bundle_id:
        launch = launch_entry(launch_args, launch_env, seed_result, seed, pid,
                              _verify_summary(app_bundle_id, verify_launch,
                                              s.launch_verification),
                              launch_ts, "session_start")
    _write_start_record(s, launch=launch, verify_launch=verify_launch,
                        launch_args=launch_args, launch_env=launch_env,
                        seed=launch["defaults_seed"] if launch else None)
    _SESSIONS[sid] = s
    return s


def relaunch(s: Session, launch_args: Optional[list] = None,
             launch_env: Optional[dict] = None, seed: Optional[dict] = None,
             verify_launch: bool = True) -> dict:
    """Terminate and relaunch the session's app, optionally with new launch
    arguments, environment or a defaults seed; record it in session.json.

    Arguments or environment left as None reuse the session's last ones.
    """
    if s.target != "simulator":
        raise errors.invalid_argument("session_id", s.session_id, "relaunch is simulator-only")
    if not s.app_bundle_id:
        raise errors.invalid_argument("session_id", s.session_id,
                                      "the session has no app_bundle_id to relaunch")
    new_args, new_env, seed = validate_launch_inputs(launch_args, launch_env, seed)
    args = new_args if launch_args is not None else list(s.launch_args)
    env = new_env if launch_env is not None else dict(s.launch_env)
    seed_result = apply_seed(s.device.udid, s.app_bundle_id, seed) if seed else None
    ts = time.time()
    pid = sim.launch_app(s.device.udid, s.app_bundle_id, args=args, env=env,
                         terminate_running=True)
    result = _verify_launch(s.device.udid, s.app_bundle_id, ts) if verify_launch else None
    s.launch_args, s.launch_env = args, env
    s.state = result["state"] if result else "active"
    s.launch_verification = result
    # The screen is a different one now; drop cached geometry and marks.
    s.last_marks = []
    s.last_screenshot_path = None
    s.last_screenshot_w = s.last_screenshot_h = 0
    entry = launch_entry(args, env, seed_result, seed, pid,
                         _verify_summary(s.app_bundle_id, verify_launch, result), ts, "relaunch")
    from . import session_record
    rec = session_record.read(s)
    if rec is None:
        note_record_error(s, "session.json", f"cannot read {session_record.path_for(s)}")
    else:
        rec.setdefault("launches", []).append(entry)
        err = session_record.write(s, rec)
        if err:
            note_record_error(s, "session.json", err)
    append_action(s, {"action": "relaunch", "args": {k: v for k, v in entry.items()
                                                      if k not in ("at", "kind")},
                      "at": time.time()})
    return {"pid": pid, "state": s.state, "verify_launch": entry["verify_launch"],
            "launch_args": args, "launch_env": entry["launch_env"],
            "defaults_seed": entry["defaults_seed"]}


def _verify_launch(udid: str, bundle_id: str, launch_ts: float) -> Optional[dict]:
    """Poll app_state to confirm the launched app reached foreground.

    Returns None on success (caller leaves state="active" alone). Returns
    a dict ``{"state": "launched_then_exited", "crash_report_path": ...,
    "recovery": "..."}`` when the app never reached foreground within
    the settle budget — the caller stamps these onto the Session and the
    tool surface so the agent sees the failure on the first roundtrip.

    Crash declaration rules (review feedback, PR #144):
      * `app_state` is a presence-based heuristic over `launchctl list`. A
        single transient `not-running` (launchctl flake, race with the
        forking guest process) is NOT enough to declare a crash.
      * Require TWO CONSECUTIVE `not-running` polls before concluding
        ``launched_then_exited``. Any `foreground` resets the streak.
      * Per-poll exceptions are caught and retried — never propagate the
        first `app_state` failure.

    Imports are local so this stays cheap for callers that pass
    ``verify_launch=False``.
    """
    from . import diagnostics as _diag

    attempts = _verify_launch_attempts()
    last_state = "unknown"
    consecutive_not_running = 0
    crashed = False
    for attempt in range(attempts):
        try:
            info = _diag.app_state(udid, bundle_id)
            last_state = info.get("state", "not-running")
        except Exception:
            # Soft-fail on the underlying helper — DO NOT propagate.
            # Treat as "unknown" so it neither confirms foreground nor
            # advances the not-running streak; the next poll decides.
            last_state = "unknown"

        if last_state == "foreground":
            return None
        if last_state == "not-running":
            consecutive_not_running += 1
            if consecutive_not_running >= 2:
                crashed = True
                break
        else:
            # Any non-foreground, non-not-running result (e.g. "unknown" from
            # a transient exception) does NOT advance the crash streak.
            consecutive_not_running = 0

        # Don't sleep after the final poll — we're about to return.
        if attempt < attempts - 1:
            time.sleep(_VERIFY_LAUNCH_SLEEP_S)

    if not crashed:
        # Budget exhausted without two consecutive not-running polls. The app
        # is slow but apparently alive (or app_state is flaky). Don't declare
        # a crash — leave the session active so the agent can proceed.
        return None

    # Two consecutive not-running polls = real crash. Look for a crash report
    # newer than launch. ReportCrash writes asynchronously, so on a fresh
    # miss retry once after a short flush window.
    crash_path = _find_crash_report(_diag, launch_ts, bundle_id)
    if crash_path is None:
        time.sleep(_CRASH_REPORT_FLUSH_RETRY_S)
        crash_path = _find_crash_report(_diag, launch_ts, bundle_id)

    budget_ms = int(attempts * _VERIFY_LAUNCH_SLEEP_S * 1000)
    recovery = (
        f"App crashed within {budget_ms}ms of launch. "
        "See crash_report_path for stack."
    )
    return {
        "state": "launched_then_exited",
        "crash_report_path": crash_path,
        "recovery": recovery,
        "last_observed_state": last_state,
    }


def _find_crash_report(
    diag_mod, launch_ts: float, bundle_id: str,
) -> Optional[str]:
    """Best-effort lookup of the most recent crash .ips for ``bundle_id`` since
    ``launch_ts``. Returns the path string or None. Never raises."""
    try:
        crashes = diag_mod.list_crashes(
            since_ts=launch_ts,
            bundle_id=bundle_id,
            max_results=1,
        )
    except Exception:
        return None
    if crashes:
        return crashes[0].get("path")
    return None


def _start_device(
    udid: Optional[str],
    app_bundle_id: Optional[str],
    verify_launch: bool = True,
) -> Session:
    """Start a real-device WDA session.

    Reads the WDA registry entry written by ``simdrive bootstrap-device`` to
    discover the host:port where WebDriverAgent is serving, then creates a
    Session pointing at that endpoint.  Never calls ``devicectl list`` — the
    registry is the single source of truth for device connectivity once WDA has
    been bootstrapped.

    ``verify_launch`` (F#2, review feedback PR #144): when True and a bundle
    is provided, poll ``diagnostics.app_state_device`` after the launch using
    the same 2-consecutive-not-running rule as the simulator path. If WDA /
    devicectl can't answer (e.g. process list unavailable), gracefully fall
    back to ``state="active"`` with a verification-unavailable warning rather
    than misreport a crash.
    """
    from .wda import registry as wda_registry
    from .wda.client import WdaClient
    from .wda.errors import wda_not_bootstrapped

    if not udid:
        raise errors.no_device({"target": "device", "any_booted": True})

    entry = wda_registry.load(udid)
    if entry is None:
        raise wda_not_bootstrapped(udid)

    host = entry.get("host") or entry.get("ip") or "localhost"
    port = int(entry.get("port", 8100))
    hardware_udid = entry.get("hardware_udid") or udid
    device_name = entry.get("device_name", "Real Device")

    wda = WdaClient(host=host, port=port)

    # Confirm WDA is reachable before we open a session — surfaces tunnel
    # issues with a clear wda_unreachable error instead of a confusing
    # session-open failure downstream.
    wda.status()

    # Build a Device stub that is compatible with the Session dataclass.
    # os_version is not stored in the registry; use a sentinel so the shape
    # is correct (primitives only read device.udid).
    d = Device(
        udid=udid,           # coredevice UUID — matches the registry filename
        name=device_name,
        os_version=entry.get("os_version", ""),
        state="active",
    )

    launch_ts = time.time()
    if app_bundle_id:
        try:
            from . import device as _device_mod
            _device_mod.launch_app(hardware_udid, app_bundle_id)
        except Exception as exc:
            raise errors.device_launch_failed(
                udid=udid,
                bundle_id=app_bundle_id,
                reason=str(exc),
            )

    # Open a default WDA session so the input verbs (tap/swipe/type_text/
    # press_key) work immediately. Without this, every input call returns
    # wda_session_not_open. When app_bundle_id is provided the session is
    # scoped to that app; otherwise WDA returns a session that targets the
    # current foreground app / home screen.
    wda.open_session(app_bundle_id)

    sid = secrets.token_urlsafe(8)
    workdir = _workroot() / "sessions" / sid
    workdir.mkdir(parents=True, exist_ok=True)
    s = Session(
        session_id=sid,
        device=d,
        workdir=workdir,
        app_bundle_id=app_bundle_id,
        target="device",
        wda_client=wda,
    )

    # F#2 — device launch verification using app_state_device (devicectl
    # process list). If the helper can't answer (no DDI / older Xcode), we
    # surface a warning rather than mis-declaring a crash.
    if app_bundle_id and verify_launch:
        result = _verify_launch_device(
            hardware_udid, app_bundle_id, launch_ts,
        )
        if result is not None:
            s.state = result["state"]
            s.launch_verification = result  # type: ignore[attr-defined]

    _write_start_record(s, verify_launch=verify_launch)
    _SESSIONS[sid] = s
    return s


def _verify_launch_device(
    hardware_udid: str, bundle_id: str, launch_ts: float,
) -> Optional[dict]:
    """Device counterpart to ``_verify_launch``.

    Polls ``diagnostics.app_state_device`` (which scans devicectl's
    process list). The success state for the device path is ``"running"``
    rather than ``"foreground"`` — devicectl can't distinguish fg/bg.

    Same 2-consecutive-not-running rule as the simulator path. If every
    poll raises (e.g. DDI not mounted), returns a verification-unavailable
    result with ``state="active"`` — we do NOT mis-declare a crash when
    we simply can't see the process list.
    """
    from . import diagnostics as _diag

    attempts = _verify_launch_attempts()
    last_state = "unknown"
    consecutive_not_running = 0
    crashed = False
    exception_streak = 0
    for attempt in range(attempts):
        try:
            info = _diag.app_state_device(hardware_udid, bundle_id)
            last_state = info.get("state", "not-running")
            exception_streak = 0
        except Exception:
            last_state = "unknown"
            exception_streak += 1

        # Device helper returns "running" for foreground/background indistinct.
        if last_state == "running":
            return None
        if last_state == "not-running":
            consecutive_not_running += 1
            if consecutive_not_running >= 2:
                crashed = True
                break
        else:
            consecutive_not_running = 0

        if attempt < attempts - 1:
            time.sleep(_VERIFY_LAUNCH_SLEEP_S)

    # If every poll raised we have no real signal — fall back to active with
    # a warning rather than claim a crash we never observed.
    if exception_streak >= attempts:
        return {
            "state": "active",
            "crash_report_path": None,
            "recovery": (
                "Launch verification unavailable on this device "
                "(devicectl process list could not be queried). "
                "Session is active but the launch was not verified."
            ),
            "last_observed_state": last_state,
            "verification_available": False,
        }

    if not crashed:
        return None

    budget_ms = int(attempts * _VERIFY_LAUNCH_SLEEP_S * 1000)
    recovery = (
        f"App appears to have exited within {budget_ms}ms of launch on the "
        "real device. Pull a sysdiagnose / crash log via Xcode → Devices."
    )
    return {
        "state": "launched_then_exited",
        "crash_report_path": None,  # devicectl doesn't surface .ips on-device
        "recovery": recovery,
        "last_observed_state": last_state,
    }


def get(session_id: str) -> Session:
    s = _SESSIONS.get(session_id)
    if not s:
        raise errors.no_session(session_id)
    return s


def end(session_id: str, terminate_app: bool = True) -> Optional[Session]:
    """End a session; returns it (or None when unknown) so the caller can
    report its record status."""
    s = _SESSIONS.pop(session_id, None)
    if not s:
        return None
    if s.target == "simulator":
        lease.release(s.device.udid, s.session_id)
    append_action(s, {"action": "session_end", "args": {"terminate_app": terminate_app},
                      "at": time.time()})
    from . import session_record
    err = session_record.update(s, ended_at=time.time())
    if err:
        note_record_error(s, "session.json", err)
    if terminate_app and s.app_bundle_id:
        try:
            sim.terminate_app(s.device.udid, s.app_bundle_id)
        except Exception:
            pass
    return s


def all_sessions() -> list[Session]:
    return list(_SESSIONS.values())
