"""simdrive — MCP-native iOS simulator driver, MCP server.

Exposes the MCP tool surface to any compatible host (Claude, Cline, etc.):

  Lifecycle:  session_start, session_end, session_status
  Observe:    observe
  Act:        tap, swipe, type_text, press_key, tap_and_wait_keyboard
  Record:     record_start, record_stop, replay
  Utility:    logs

Run:
    simdrive
    # or
    python -m simdrive.server

Add to .mcp.json:
    {
      "mcpServers": {
        "simdrive": { "command": "simdrive" }
      }
    }

## Agent workflow patterns (these chain well)

  Find-and-tap a labelled element:
    1. observe()                          -> get marks
    2. tap({stable_id: <mark.stable_id>}) -> tap by stable id, NOT mark id

  Fill a text field:
    1. tap_and_wait_keyboard({stable_id: <field>})  # atomic; saves 2 hops
    2. type_text({text: "..."})

  Reset a search field before retyping:
    type_text({tap_first: {stable_id: <field>}, clear_first: true,
               text: "new query"})

  Scroll then verify the result settled:
    swipe({x1: 200, y1: 700, x2: 200, y2: 200, settle_ms: 300})
    observe()

  Token-efficient observe on a dense screen:
    observe({compact: true, confidence_floor: "high", mark_limit: 20})

  Pick a real device to attach to:
    list_devices({compact: true}) -> {udid, name, state, hid_supported}
    session_start({target: "device", udid: <pick one with hid_supported=true>})

## Magic the agent gets for free

- observe coordinates are screenshot pixels; the tap/swipe handlers
  convert to logical points internally on device sessions (F-006).
- Recording: if a record_start() session is active, every tap / swipe /
  type_text / press_key is automatically appended to the recording —
  the agent doesn't have to wire anything.
- Session.last_marks stores the UNFILTERED mark set even when observe()
  is called with confidence_floor / mark_limit. The resolver (tap by
  text / stable_id) sees every detected element regardless of the
  token-efficient view returned to the agent.
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Optional

from . import (
    __version__, act, ax, diagnostics, errors, motion, observe, perf, prefs,
    lease, recorder, redact, robustness, session, session_record, sim, som,
)
from .cloud.middleware.quotas import check_local_quota
from .license.gate import gate as _entitlement_gate
from .observability.logger import get_logger


# ── MCP session holder ──────────────────────────────────────
# Populated by _serve_async when the MCP server starts so that async tool
# handlers (e.g. tool_run_journey) can retrieve the active ServerSession.
_MCP_SERVER: Optional[object] = None


def _get_current_mcp_session():
    """Return the active MCP ServerSession or None.

    Safe to call from any tool handler. Returns None when there is no live
    MCP context (e.g. unit tests or CLI calls).
    """
    if _MCP_SERVER is None:
        return None
    try:
        return _MCP_SERVER.request_context.session  # type: ignore[union-attr]
    except (LookupError, AttributeError):
        return None

_log = get_logger(__name__)


# ── Empirically-tuned settle delays ─────────────────────────────────────────
# These are not arbitrary — each was chosen by observing real simulators on
# Apple Silicon macOS and tightening until intermittent failures stopped.
# Reducing them risks races; raising them slows every typing/focus operation.
# If a future predicate-based wait (see simdrive._wait.wait_until) is available
# for any of these, prefer that over the bare sleep.
_KEYBOARD_SETTLE_SEC = 0.6   # tap-to-focus -> keyboard slides up (sim + device)
_FOCUS_SETTLE_SEC = 0.5      # tap-to-focus -> field becomes first responder
_ALERT_DISMISS_INTERVAL_SEC = 0.2  # throttle between observe+tap cycles in dismissal loop


def _now() -> float:
    return time.time()


# ── WDA device-input helper ─────────────────────────────────────────────────


def _wda_client_for(udid: str):
    """Return a WdaClient for the given device UDID.

    Loads the per-UDID registry from ~/.simdrive/wda/<udid>.json (written by
    `simdrive bootstrap-device`). Raises SimdriveError with a clear recovery
    message if the registry is missing (i.e., WDA has not been bootstrapped).
    """
    from .wda import registry as wda_registry
    from .wda.client import WdaClient

    entry = wda_registry.load(udid)
    if entry is None:
        raise errors.SimdriveError(
            code="wda_not_bootstrapped",
            message=(
                f"No WDA registry found for device {udid}. "
                "Recovery: run `simdrive bootstrap-device {udid}` to install and "
                "start WebDriverAgent on the device before using input tools with target=device."
            ),
            details={"udid": udid},
        )
    host = entry.get("host", "localhost")
    port = int(entry.get("port", 8100))
    return WdaClient(host=host, port=port)


# Module-level scale cache keyed by UDID. Pixel/point ratio is a stable physical
# property of the device hardware — it does not change across sessions for the
# same UDID. Caching at the module level avoids a WDA round-trip on the first
# input call of each new session for a device we've talked to before.
_SCALE_CACHE_BY_UDID: dict[str, float] = {}


def _session_scale(s, wda=None, strict: bool = False) -> float:
    """Return the pixel-per-logical-point scale for a device session (F-006).

    WDA input endpoints (tap, swipe) expect logical points — the same coordinate
    space as XCUIScreen.main (e.g. 440x956 pts on iPhone 17 Pro Max). Screenshots
    from the device pipeline are in pixels (1320x2868 on the same device — 3.0x).
    Every device-branch input tool MUST divide pixel coords by this scale before
    calling wda.tap / wda.swipe.

    Two-level cache:
      1. Session.pixel_per_point_scale — populated on first call within a session.
      2. _SCALE_CACHE_BY_UDID — populated on first successful compute for any
         session on that UDID, persists across session recreation.
    A new session for a known UDID picks up the module-level cache on first
    call and never round-trips WDA for the scale.

    Args:
        s: The Session object.
        wda: Optional already-resolved WdaClient. When supplied, skips the
            s.wda_client / _wda_client_for() resolution so callers that have
            already obtained a client don't trigger a second _wda_client_for()
            call. When None, resolves via s.wda_client or _wda_client_for().

    Edge-case policy:
      - Simulator sessions: fast-path returns 1.0 (sim screenshots are already
        in logical points / pixel-equal-to-point).
      - HTTP error fetching WDA window size: falls back to 1.0 with a warning;
        better to attempt a likely-wrong tap than to fail-shut the input tool.
        Fallback values are NOT promoted to the module-level cache.
      - Invalid window size (0x0): same — fall back without polluting the
        per-UDID cache.
      - Width-derived scale is preferred; if width and height scales differ by
        more than 5%, log a warning (unexpected orientation) and use width.
    """
    # Fast-path: simulators don't need px->pt conversion.
    if s.target != "device":
        return 1.0

    # strict=True (tap): a guessed 1.0 puts a hi-DPI tap at a third of its
    # target, so a scale that could not be measured is an error, not a guess.
    def _fallback(reason: str) -> float:
        if strict:
            raise errors.SimdriveError(
                code="tap_point_unavailable",
                message=f"Cannot convert the tap to device points: {reason}.",
                details={"udid": s.device.udid},
            )
        s.pixel_per_point_scale = 1.0
        s._scale_is_fallback = True  # type: ignore[attr-defined]
        return 1.0

    # Return cached value if already computed for this session.
    if s.pixel_per_point_scale is not None and not (
            strict and getattr(s, "_scale_is_fallback", False)):
        return s.pixel_per_point_scale

    # Module-level cache: same UDID across sessions. Populate the session
    # cache from it so subsequent calls in this session also short-circuit.
    udid = s.device.udid
    cached = _SCALE_CACHE_BY_UDID.get(udid)
    if cached is not None:
        s.pixel_per_point_scale = cached
        return cached

    # Ensure screenshot dims are populated so we have the pixel size.
    sw, sh = _ensure_screenshot_dims(s)

    # Use the caller-supplied client (avoids a second _wda_client_for() call
    # when the caller already resolved it) or fall back to session / registry.
    if wda is None:
        wda = s.wda_client or _wda_client_for(udid)
    try:
        w_pts, h_pts = wda.window_size_points()
    except Exception as exc:
        _log.warning(
            "Failed to fetch WDA window size for scale computation "
            "(udid=%r): %s. Falling back to scale=1.0.",
            udid, exc,
        )
        # Do NOT populate the module cache with a fallback — it would mask
        # transient WDA failures forever for this UDID.
        return _fallback(f"WDA window size unavailable ({exc})")

    if w_pts <= 0 or h_pts <= 0:
        _log.warning(
            "WDA returned invalid window size (%dx%d) for udid=%r. "
            "Falling back to scale=1.0.",
            w_pts, h_pts, udid,
        )
        return _fallback(f"WDA reported window size {w_pts}x{h_pts}")

    scale_w = sw / w_pts
    scale_h = sh / h_pts
    if abs(scale_w - scale_h) > 0.05:
        _log.warning(
            "Width scale (%.3f) and height scale (%.3f) differ for udid=%r "
            "-- device may be in an unexpected orientation. Using width-derived scale.",
            scale_w, scale_h, udid,
        )
    s.pixel_per_point_scale = scale_w
    s._scale_is_fallback = False  # type: ignore[attr-defined]
    _SCALE_CACHE_BY_UDID[udid] = scale_w
    return scale_w


# v0.3.0a3 — module-load timestamp + cached disk-version probe.
# The whole point: catch the case where `pip install --upgrade simdrive`
# refreshes the wheel on disk but the running MCP server is still serving
# the old in-memory code. Every tool response gets a `_simdrive_warning`
# side-channel field when drift is detected.
_LOADED_AT: float = time.time()
_LOADED_VERSION: str = __version__
_DISK_VERSION_CACHE: dict[str, float | str | None] = {"version": None, "checked_at": 0.0}
_DISK_VERSION_TTL_SEC = 5.0


def _disk_version() -> str | None:
    """Read simdrive's on-disk package version, cached for 5s.

    Returns None when importlib.metadata can't find the package (dev installs
    without metadata) — that's not drift, just unknown.
    """
    now = time.time()
    last_at = float(_DISK_VERSION_CACHE.get("checked_at") or 0.0)
    if now - last_at < _DISK_VERSION_TTL_SEC and _DISK_VERSION_CACHE.get("version") is not None:
        return _DISK_VERSION_CACHE["version"]  # type: ignore[return-value]
    try:
        import importlib.metadata as _md
        v = _md.version("simdrive")
    except Exception:
        v = None
    _DISK_VERSION_CACHE["version"] = v
    _DISK_VERSION_CACHE["checked_at"] = now
    return v


# INIT-2026-641, Wave 0 item 3.3 — editable-install git drift detection.
#
# _disk_version() above compares two reads of importlib.metadata.version()
# against each other. For a NORMAL install that's the right check: the
# version string on disk really does change on every `pip install
# --upgrade`. For an EDITABLE install (`pip install -e .`, which is how
# every agent on this machine runs simdrive), both reads hit the SAME
# static .dist-info version string baked in at `pip install -e .` time. It
# does not change just because commits land on the working tree. Measured
# live: a checkout 8 commits behind origin/main, with no version bump,
# reported `drift: false` the entire time while it drove every iOS repo.
#
# The fix reads git ground truth instead. PEP 610's direct_url.json (which
# pip writes for every editable install) names the source tree; from there
# `git rev-parse HEAD`, `git status --porcelain`, and commits-behind
# `origin/main` tell the real story.
#
# Three states, never two:
#   - behind by N          -> git_commits_behind: <int >= 0>, git_state_error: None
#   - current, verified    -> git_commits_behind: 0,          git_state_error: None
#   - could not determine  -> git_commits_behind: None,       git_state_error: <reason>
# The third state must never be reported as the second (0) or surface as
# git_sha_drift: False. A detector that reports confidence it has not
# earned is the exact defect this exists to eliminate.


def _run_git_best_effort(args: list[str], cwd: str, timeout: float = 3.0) -> tuple[bool, str]:
    """Run a git command, never raising. Returns (ok, stdout-or-error-text)."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as exc:  # pragma: no cover - defensive, e.g. git binary missing
        return False, f"git {' '.join(args)} raised {exc!r}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return False, detail or f"git {' '.join(args)} exited {proc.returncode}"
    return True, proc.stdout.strip()


def _editable_install_git_state() -> dict | None:
    """Best-effort git-based drift state for an editable simdrive install.

    Returns ``None`` when this doesn't apply at all: no distribution found,
    no direct_url.json (not a PEP 610 install), or a normal non-editable
    install (whose version string IS a reliable drift signal already, via
    ``_disk_version()``). ``None`` here means "not applicable," never
    "could not determine" -- that distinction matters, see module docs above.

    When it IS an editable install, always returns a dict (never None) with:
      - "editable": True
      - "source_dir": the source tree direct_url.json points at
      - "git_sha_disk": current HEAD sha, or None if undeterminable
      - "working_tree_dirty": bool, or None if undeterminable
      - "git_commits_behind": commits behind local knowledge of
        origin/main (0 means current, verified), or None if undeterminable
      - "git_state_error": None when every field above was determined;
        otherwise a human-readable reason (no origin remote, no
        origin/main ref, not a git checkout, rev-list failed, timeout).

    Never raises into the caller (tool_version).
    """
    try:
        import importlib.metadata as _md
        dist = _md.distribution("simdrive")
    except Exception:
        return None

    try:
        raw = dist.read_text("direct_url.json")
    except Exception:
        raw = None
    if not raw:
        return None

    try:
        info = json.loads(raw)
    except Exception as exc:
        return {
            "editable": False,
            "source_dir": None,
            "git_sha_disk": None,
            "working_tree_dirty": None,
            "git_commits_behind": None,
            "git_state_error": f"direct_url.json unparsable: {exc!r}",
        }

    if not info.get("dir_info", {}).get("editable"):
        return None

    url = str(info.get("url") or "")
    if not url.startswith("file://"):
        return {
            "editable": True,
            "source_dir": None,
            "git_sha_disk": None,
            "working_tree_dirty": None,
            "git_commits_behind": None,
            "git_state_error": f"editable install url is not a local file path: {url!r}",
        }

    source_dir = urllib.parse.unquote(urllib.parse.urlparse(url).path)

    state: dict = {
        "editable": True,
        "source_dir": source_dir,
        "git_sha_disk": None,
        "working_tree_dirty": None,
        "git_commits_behind": None,
        "git_state_error": None,
    }

    if not os.path.isdir(source_dir):
        state["git_state_error"] = f"editable source directory does not exist: {source_dir!r}"
        return state

    ok, out = _run_git_best_effort(["rev-parse", "HEAD"], cwd=source_dir)
    if not ok:
        state["git_state_error"] = f"not a git checkout (git rev-parse HEAD failed: {out})"
        return state
    state["git_sha_disk"] = out

    ok, out = _run_git_best_effort(["status", "--porcelain"], cwd=source_dir)
    if not ok:
        state["git_state_error"] = f"git status failed: {out}"
        return state
    state["working_tree_dirty"] = bool(out)

    ok, out = _run_git_best_effort(["remote", "get-url", "origin"], cwd=source_dir)
    if not ok:
        state["git_state_error"] = f"no origin remote configured: {out}"
        return state

    ok, out = _run_git_best_effort(["rev-parse", "--verify", "origin/main"], cwd=source_dir)
    if not ok:
        state["git_state_error"] = f"no origin/main ref known locally (fetch needed?): {out}"
        return state

    ok, out = _run_git_best_effort(
        ["rev-list", "--count", f"{state['git_sha_disk']}..origin/main"], cwd=source_dir,
    )
    if not ok:
        state["git_state_error"] = f"git rev-list failed: {out}"
        return state
    try:
        state["git_commits_behind"] = int(out)
    except ValueError:
        state["git_state_error"] = f"git rev-list returned non-integer output: {out!r}"

    return state


# Captured once at import time, mirroring _LOADED_VERSION/_LOADED_AT: the git
# sha this process actually loaded its code from, for an editable install.
# None for a non-editable install or when undeterminable at import time.
_LOADED_GIT_STATE: dict | None = _editable_install_git_state()
_LOADED_GIT_SHA: str | None = (
    _LOADED_GIT_STATE.get("git_sha_disk") if _LOADED_GIT_STATE else None
)


# F#1 — MCP server self-restart on version drift.
#
# Background: when `pip install --upgrade simdrive` refreshes the wheel on
# disk, the running MCP server is still serving the previously loaded
# in-memory code. Pre-fix, drift was warned-only and users had to restart
# Claude Code (the MCP host) by hand. That's heavy friction during a beta
# sprint.
#
# The fix: after the current tool call returns its result, schedule a
# background thread that re-execs the simdrive CLI via os.execv inside the
# same process. The next tool call lands on the freshly loaded code.
#
# Opt-out: set SIMDRIVE_NO_AUTO_RESTART=1 (or any truthy value) to fall
# back to warn-only legacy behaviour.

_RESTART_LATCH = threading.Lock()       # guards the latch; thread-safe check+set
_RESTART_SCHEDULED: bool = False        # latch — only schedule one re-exec per process
_RESTART_DELAY_SEC: float = 0.1         # give the current tool call time to ship its response
_RESTART_LOOP_GUARD_MAX: int = 3        # halt auto-restart after this many consecutive restarts
_RESTART_COUNT_ENV: str = "SIMDRIVE_RESTART_COUNT"  # carried across execv to detect loops

# b11 FIX 1 — auto-restart is UNSAFE while we are serving as an MCP stdio
# server. os.execv keeps the same PID and fds, but the MCP client on the
# other end of the stdio pipe holds an *initialized session*; replacing the
# process tears down that session mid-stream, so every subsequent JSON-RPC
# request the client sends fails `MCP error -32602: Invalid request
# parameters` until the user reconnects (/mcp). That's strictly worse than the
# drift it was trying to cure. We therefore gate auto-restart on this flag:
# it is flipped True only inside `_serve_async` (the one and only code path
# that owns the stdio transport). Direct/sync callers (CLI smokes, pytest,
# `call_tool` from a non-stdio embedder) leave it False, so the safe
# self-restart behaviour is preserved for them.
_MCP_SERVER_MODE: bool = False


def _in_mcp_server_mode() -> bool:
    """True when this process is actively serving the MCP stdio transport.

    Set by ``_serve_async`` before it hands stdin/stdout to the MCP server.
    When True, auto-restart (os.execv) MUST be suppressed: re-execing the
    process desyncs the client's initialized stdio session and yields an
    unrecoverable ``-32602`` on every subsequent tool call.
    """
    return _MCP_SERVER_MODE


def _is_upgrade(disk: str | None, loaded: str | None) -> bool:
    """Return True only when ``disk`` parses strictly greater than ``loaded``.

    Used to gate auto-restart on UPGRADES only. Downgrades and unparseable
    versions still emit the warning (see _check_version_drift) but never
    trigger an automatic re-exec — avoids oscillation when a wheel reports
    inconsistent versions or a developer pins an older copy on disk.
    """
    if not disk or not loaded:
        return False
    try:
        from packaging.version import parse as _parse  # type: ignore
        return _parse(disk) > _parse(loaded)
    except Exception:
        # If packaging is missing or parsing fails, refuse to auto-restart —
        # conservative fallback rather than risk an oscillation loop.
        return False


def _check_version_drift() -> str | None:
    """Return a warning string when loaded != disk; else None.

    Mounted on every call_tool response so an agent stuck on a stale server
    sees the issue on the very next tool call after `pip install --upgrade`.

    The warning text is context-aware:
      - In MCP-SERVER MODE → never auto-restart (it desyncs the stdio
        transport, -32602); tell the operator to reconnect /mcp.
      - On UPGRADE with auto-restart enabled → "auto-restarting" language.
      - On UPGRADE with auto-restart disabled → "restart manually" language.
      - On DOWNGRADE → never auto-restart; warning notes the version skew.
    """
    disk = _disk_version()
    if disk is None:
        return None
    if disk == _LOADED_VERSION:
        return None
    if _is_upgrade(disk, _LOADED_VERSION):
        # b11 FIX 1: while serving as an MCP stdio server, auto-restart is
        # disabled unconditionally — re-execing the process desyncs the
        # client's stdio session and makes every later tool call fail
        # -32602 with no recovery short of a client /mcp reconnect.
        if _in_mcp_server_mode():
            return (
                f"simdrive version drift: loaded {_LOADED_VERSION}, disk {disk}. "
                "Auto-restart is disabled in MCP-server mode because it desyncs "
                "the stdio transport (MCP error -32602: Invalid request parameters). "
                f"Reconnect your MCP client (/mcp) or restart the session to load {disk}. "
                "Set SIMDRIVE_NO_AUTO_RESTART=1 to make this the default everywhere."
            )
        if _auto_restart_disabled():
            return (
                f"Loaded simdrive {_LOADED_VERSION} but disk version is {disk}. "
                f"Restart manually to pick up version {disk} (auto-restart is disabled). "
                "SIMDRIVE_NO_AUTO_RESTART suppresses the version-drift auto-restart; "
                "set it for MCP-driver sessions."
            )
        return (
            f"Loaded simdrive {_LOADED_VERSION} but disk version is {disk}. "
            f"Auto-restarting to pick up disk version {disk}. "
            "Set SIMDRIVE_NO_AUTO_RESTART=1 to disable and restart manually "
            "(recommended for MCP-driver sessions, where auto-restart desyncs "
            "the stdio transport)."
        )
    # Disk version is older than (or not strictly newer than) loaded — likely a
    # downgrade or unparseable. Warn but never auto-restart.
    return (
        f"Loaded simdrive {_LOADED_VERSION} but disk version is {disk}. "
        "Disk has an older (or unparseable) version; not auto-restarting. "
        "Restart manually if this is intentional."
    )


def _auto_restart_disabled() -> bool:
    """Check the SIMDRIVE_NO_AUTO_RESTART env opt-out.

    Truthy values: "1", "true", "yes", "on" (case-insensitive). Anything
    else — including unset — means auto-restart is ENABLED.
    """
    val = os.environ.get("SIMDRIVE_NO_AUTO_RESTART", "")
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _try_claim_restart() -> bool:
    """Atomically claim the right to schedule a restart.

    Returns True for exactly one caller per process; False for every other
    concurrent caller. Replaces the previous read-then-set pattern, which
    raced between concurrent ``call_tool_async`` dispatches and could
    schedule two timers.
    """
    global _RESTART_SCHEDULED
    with _RESTART_LATCH:
        if _RESTART_SCHEDULED:
            return False
        _RESTART_SCHEDULED = True
        return True


def _release_restart_claim() -> None:
    """Reset the claim — used when scheduling fails so we can retry next call."""
    global _RESTART_SCHEDULED
    with _RESTART_LATCH:
        _RESTART_SCHEDULED = False


def _restart_count() -> int:
    """Return the cumulative auto-restart count carried across exec() boundaries."""
    try:
        return max(0, int(os.environ.get(_RESTART_COUNT_ENV, "0") or "0"))
    except Exception:
        return 0


def _restart_loop_guard_tripped() -> bool:
    """True when we've auto-restarted too many times in this process tree."""
    return _restart_count() >= _RESTART_LOOP_GUARD_MAX


def _resolve_exec_target() -> tuple[str, list[str]]:
    """Pick the right binary to re-exec so the running entrypoint is preserved.

    Production launches via the ``simdrive`` console_script (declared in
    pyproject.toml: ``simdrive = "simdrive.server:serve"``). Re-execing the
    raw Python interpreter with ``-m simdrive.server`` works but changes
    argv[0] and breaks any host that pinned the wrapper path.

    Resolution order:
      1. If ``sys.argv[0]`` ends in ``simdrive`` (the installed wrapper),
         re-exec it directly via ``execv`` so argv[0] is preserved verbatim.
      2. Else fall back to ``execvp("simdrive", ...)`` — PATH lookup finds
         the wheel-installed wrapper without depending on argv[0].
      3. Final fallback: re-exec the current interpreter with
         ``-m simdrive.server`` (covers ``python -m simdrive.server``
         dev invocations).

    Returns a (executable, argv) tuple where ``executable`` may be a path
    (use ``os.execv``) or a bare program name (use ``os.execvp``). The
    caller distinguishes by checking for a path separator.
    """
    argv0 = sys.argv[0] or ""
    argv0_name = Path(argv0).name if argv0 else ""
    if argv0_name == "simdrive" and argv0 and (os.path.isabs(argv0) or os.sep in argv0):
        # Case 1: explicit path to the console_script — execv preserves argv[0].
        return argv0, [argv0, *sys.argv[1:]]
    # Case 2: try PATH lookup for the wrapper. Most reliable when the wrapper
    # was launched via `simdrive` without a full path.
    if argv0_name == "simdrive" or not argv0:
        return "simdrive", ["simdrive", *sys.argv[1:]]
    # Case 3: dev invocation via `python -m simdrive.server`.
    return sys.executable, [sys.executable, "-m", "simdrive.server", *sys.argv[1:]]


def _do_self_restart() -> None:
    """Replace the current process with a fresh simdrive CLI invocation.

    Uses ``os.execv`` / ``os.execvp`` to keep the same PID, file descriptors
    (stdin/stdout/stderr are inherited — critical for MCP's stdio transport),
    and parent process relationship. The MCP host sees a momentary blip and
    the next tool call is served by the new code.

    Bumps ``SIMDRIVE_RESTART_COUNT`` in the inherited environment before
    exec so the loop guard can detect runaway restart loops across process
    generations.
    """
    try:
        _log.warning("simdrive: auto-restarting on version drift (os.execv)")
    except Exception:
        pass
    # Increment the restart counter in our own env so the child inherits it.
    try:
        os.environ[_RESTART_COUNT_ENV] = str(_restart_count() + 1)
    except Exception:
        pass
    target, new_argv = _resolve_exec_target()
    try:
        if os.path.isabs(target) or os.sep in target:
            os.execv(target, new_argv)
        else:
            os.execvp(target, new_argv)
    except Exception as exc:  # pragma: no cover — exec replaces the process on success
        try:
            _log.error("simdrive: exec failed during self-restart: %s", exc)
        except Exception:
            pass


def _schedule_self_restart() -> None:
    """Schedule a self-restart on a background timer thread.

    The 100ms delay gives the current tool dispatch enough headroom to push
    its response back over the MCP transport before the process is replaced.
    Idempotent — multiple drifted calls in flight only ever queue one
    re-exec via the ``_RESTART_LATCH`` (claimed by ``_try_claim_restart``).
    """
    timer = threading.Timer(_RESTART_DELAY_SEC, _do_self_restart)
    timer.daemon = True
    timer.start()


def _maybe_handle_drift(result: dict) -> None:
    """Annotate ``result`` with the drift warning + action and schedule re-exec.

    Called by both call_tool and call_tool_async after the handler returns.
    No-op when there's no drift, when the result isn't a dict, or when the
    handler already set its own ``_simdrive_warning`` field.

    Auto-restart is gated by FOUR conditions, all must hold:
      0. We are NOT serving as an MCP stdio server (b11 FIX 1) — re-execing
         the process desyncs the client's stdio session (-32602).
      1. Disk version is strictly newer than loaded version (upgrade only).
      2. ``SIMDRIVE_NO_AUTO_RESTART`` is not set to a truthy value.
      3. We have not already restarted ≥ ``_RESTART_LOOP_GUARD_MAX`` times
         (carried across execv via ``SIMDRIVE_RESTART_COUNT``).

    Uses the thread-safe latch (``_try_claim_restart``) so concurrent async
    dispatches can never schedule two re-execs.
    """
    if not isinstance(result, dict):
        return
    if _in_mcp_server_mode():
        _maybe_schedule_drift_exit(result)
        return
    warning = _check_version_drift()
    if not warning:
        return
    if "_simdrive_warning" not in result:
        result["_simdrive_warning"] = warning
    # b11 FIX 1 — never auto-restart while owning the MCP stdio transport.
    # The drift warning above already carries the actionable "reconnect /mcp"
    # guidance; we surface it and stop, with NO `_simdrive_action` and NO
    # scheduled re-exec, so the stdio session the client holds stays intact.
    if _in_mcp_server_mode():
        return
    if _auto_restart_disabled():
        return
    disk = _disk_version()
    if not _is_upgrade(disk, _LOADED_VERSION):
        # Downgrade or unparseable — never auto-restart.
        return
    if _restart_loop_guard_tripped():
        # We've already restarted too many times this process tree — refuse
        # to schedule another and surface a clear warning instead.
        result["_simdrive_warning"] = (
            f"{warning} Auto-restart loop guard tripped after "
            f"{_restart_count()} restarts — refusing further restarts. "
            "Restart the MCP host manually."
        )
        return
    # Upgrade + auto-restart enabled + under loop guard => mark the response
    # and try to claim the restart slot. The action is "restarting" (future
    # tense) because the actual exec happens after the response flushes.
    result["_simdrive_action"] = "restarting"
    if _try_claim_restart():
        try:
            _schedule_self_restart()
        except Exception as exc:
            # If scheduling fails, release the claim so a subsequent call
            # can retry.
            _release_restart_claim()
            try:
                _log.error("simdrive: failed to schedule self-restart: %s", exc)
            except Exception:
                pass


# MCP-server mode: exit once idle when the code on disk changed.
#
# os.execv in place is unsafe in MCP mode (b11 FIX 1 above). Exiting is safe:
# Claude Code starts a stdio server again, with a full initialize handshake,
# on the first call after the old process has gone. So on drift the server
# returns the current reply, waits until no call is in flight, no recording is
# open and no session was used recently (session state lives only in this
# process), and then exits with status 0. Opt out with SIMDRIVE_NO_AUTO_RESTART.
#
# Drift signal: for an editable install, the git sha checked out in the source
# tree against the sha loaded at import (committed code only, so a half-saved
# edit never triggers it). The version in dist-info is not used there: an
# editable install keeps the dist-info of its last `pip install`, so a version
# skew would make every respawned server exit again. For a wheel install, a
# strict version upgrade.

_DRIFT_EXIT_GRACE_SEC: float = 1.0          # after the last reply, let it flush
_DRIFT_EXIT_POLL_SEC: float = 0.5
_DRIFT_EXIT_SESSION_IDLE_SEC: float = float(os.environ.get("SIMDRIVE_DRIFT_EXIT_SESSION_IDLE_SEC", "600") or "600")
_DRIFT_EXIT_WINDOW_SEC: float = 900.0       # loop guard window
_DRIFT_EXIT_MAX: int = 3                    # exits for one loaded->disk pair by young processes
_DRIFT_EXIT_YOUNG_SEC: float = 120.0
_DISK_GIT_SHA_TTL_SEC: float = 2.0

_CALL_LOCK = threading.Lock()
_INFLIGHT: int = 0
_LAST_CALL_END: float = 0.0
_SESSION_LAST_CALL: dict[str, float] = {}
_DRIFT_EXIT_PENDING: bool = False
_DISK_GIT_SHA_CACHE: dict = {"sha": None, "checked_at": 0.0}
_EXIT_PROCESS = os._exit


def _disk_git_sha() -> str | None:
    """HEAD of the editable source tree, cached for a few seconds; None when
    this is not an editable git install."""
    state = _LOADED_GIT_STATE or {}
    source_dir = state.get("source_dir")
    if not source_dir:
        return None
    now = time.monotonic()
    if _DISK_GIT_SHA_CACHE["sha"] and now - _DISK_GIT_SHA_CACHE["checked_at"] < _DISK_GIT_SHA_TTL_SEC:
        return _DISK_GIT_SHA_CACHE["sha"]
    ok, out = _run_git_best_effort(["rev-parse", "HEAD"], cwd=source_dir)
    sha = out if ok and out else None
    _DISK_GIT_SHA_CACHE.update(sha=sha, checked_at=now)
    return sha


def _code_drift_reason() -> str | None:
    """Why the code on disk differs from the loaded code, or None."""
    if _LOADED_GIT_SHA:
        disk_sha = _disk_git_sha()
        if disk_sha and disk_sha != _LOADED_GIT_SHA:
            return f"loaded git sha {_LOADED_GIT_SHA[:12]}, disk {disk_sha[:12]}"
        return None
    disk = _disk_version()
    if _is_upgrade(disk, _LOADED_VERSION):
        return f"loaded version {_LOADED_VERSION}, disk {disk}"
    return None


def _drift_exits_file() -> Path:
    base = os.environ.get("SIMDRIVE_HOME") or str(Path.home() / ".simdrive")
    return Path(base) / "drift-exits.json"


def _drift_pair() -> str:
    return f"{_LOADED_GIT_SHA or _LOADED_VERSION}->{_disk_git_sha() or _disk_version()}"


def _locked_exits(update=None) -> list[dict]:
    """Read (and with ``update``, rewrite) the exit records under a file lock."""
    import fcntl
    f = _drift_exits_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.seek(0)
            try:
                rows = [r for r in json.loads(fh.read() or "[]") if isinstance(r, dict)]
            except Exception:
                rows = []
            now = time.time()
            rows = [r for r in rows if now - float(r.get("ts", 0)) < _DRIFT_EXIT_WINDOW_SEC]
            if update is not None:
                rows.append(update)
                fh.seek(0)
                fh.truncate()
                fh.write(json.dumps(rows))
            return rows
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _drift_exit_loop_guard_tripped() -> bool:
    """A loop is a FRESH process exiting again for the same loaded->disk pair.

    Long-running servers exiting for one commit are not a loop, however many
    there are, so only a process younger than the window's young limit counts
    the records of its own pair.
    """
    if time.time() - _LOADED_AT > _DRIFT_EXIT_YOUNG_SEC:
        return False
    try:
        pair = _drift_pair()
        return sum(r.get("pair") == pair for r in _locked_exits()) >= _DRIFT_EXIT_MAX
    except Exception:
        return False


def _record_drift_exit(now: float) -> None:
    try:
        _locked_exits({"ts": now, "pair": _drift_pair(), "pid": os.getpid()})
    except Exception:
        pass


def _note_call_start(arguments: dict | None, now: float | None = None) -> None:
    global _INFLIGHT
    now = time.monotonic() if now is None else now
    with _CALL_LOCK:
        _INFLIGHT += 1
        sid = (arguments or {}).get("session_id")
        if isinstance(sid, str) and sid:
            _SESSION_LAST_CALL[sid] = now


def _note_call_end(now: float | None = None) -> None:
    global _INFLIGHT, _LAST_CALL_END
    now = time.monotonic() if now is None else now
    with _CALL_LOCK:
        _INFLIGHT = max(0, _INFLIGHT - 1)
        _LAST_CALL_END = now
        # session_start carries no session_id: stamp the sessions it created.
        for sid in list(session._SESSIONS):
            _SESSION_LAST_CALL.setdefault(sid, now)


def _drift_exit_blockers(now: float | None = None) -> list[str]:
    """What keeps a drifted server from exiting right now (empty = may exit)."""
    now = time.monotonic() if now is None else now
    blockers: list[str] = []
    with _CALL_LOCK:
        if _INFLIGHT > 0:
            blockers.append(f"{_INFLIGHT} call in flight")
        last_end = _LAST_CALL_END
        last_use = dict(_SESSION_LAST_CALL)
    if now - last_end < _DRIFT_EXIT_GRACE_SEC:
        blockers.append("last reply still flushing")
    for sid, s in list(session._SESSIONS.items()):
        rec = getattr(s, "recorder", None)
        if rec is not None:
            blockers.append(f"recording {getattr(rec, 'name', '?')!s} open in session {sid}")
        elif sid not in last_use:
            blockers.append(f"session {sid} has no recorded call yet")
        elif now - last_use[sid] < _DRIFT_EXIT_SESSION_IDLE_SEC:
            blockers.append(f"session {sid} used {int(now - last_use[sid])}s ago")
    return blockers


def _drift_exit_tick(now: float | None = None) -> bool:
    """Exit (status 0) if an exit is pending and nothing blocks it."""
    global _DRIFT_EXIT_PENDING
    if not _DRIFT_EXIT_PENDING or _drift_exit_blockers(now):
        return False
    if not _code_drift_reason():  # the checkout went back to the loaded code
        _DRIFT_EXIT_PENDING = False
        return False
    try:
        _log.warning("simdrive: code changed on disk; exiting while idle so the client starts the new code")
    except Exception:
        pass
    _record_drift_exit(time.time())
    try:
        sys.stdout.flush()
    except Exception:
        pass
    _EXIT_PROCESS(0)
    return True


def _drift_exit_watch() -> None:
    while _DRIFT_EXIT_PENDING:
        time.sleep(_DRIFT_EXIT_POLL_SEC)
        try:
            if _drift_exit_tick():
                return
        except Exception:
            pass


def _start_drift_exit_watcher() -> None:
    threading.Thread(target=_drift_exit_watch, name="simdrive-drift-exit", daemon=True).start()


def _maybe_schedule_drift_exit(result: dict) -> None:
    """MCP mode: annotate the reply and arm the exit-when-idle watcher."""
    global _DRIFT_EXIT_PENDING
    reason = _code_drift_reason()
    if not reason:
        return
    reconnect = f"simdrive code changed on disk ({reason}). Reconnect your MCP client (/mcp) to load it."
    if _auto_restart_disabled():
        result.setdefault("_simdrive_warning", reconnect + " (SIMDRIVE_NO_AUTO_RESTART is set.)")
        return
    if _drift_exit_loop_guard_tripped():
        result.setdefault("_simdrive_warning", reconnect + (
            f" Not exiting: fresh servers already exited {_DRIFT_EXIT_MAX} times for this "
            "change (loop guard)."))
        return
    result["_simdrive_warning"] = (
        f"simdrive code changed on disk ({reason}). This server exits once idle "
        "(no call in flight, no recording open, no session used in the last "
        f"{int(_DRIFT_EXIT_SESSION_IDLE_SEC)}s); the next call starts it again on the new code. "
        "Open sessions end with it: call session_start again after the restart."
    )
    result["_simdrive_action"] = "exiting_when_idle"
    with _RESTART_LATCH:
        if _DRIFT_EXIT_PENDING:
            return
        _DRIFT_EXIT_PENDING = True
    _start_drift_exit_watcher()


# --------------------------- Tool implementations --------------------------- #


def tool_session_start(arguments: dict) -> dict:
    _entitlement_gate()
    device_name = arguments.get("device") or arguments.get("device_name")
    os_version = arguments.get("os_version")
    # Accept both "udid" (schema name) and "device_udid" (common alias used by live callers).
    udid = arguments.get("udid") or arguments.get("device_udid")
    app_bundle_id = arguments.get("app_bundle_id")
    target = arguments.get("target", "simulator")
    replace_existing = bool(arguments.get("replace_existing", False))
    # F#2 — verify the launched app reached foreground before returning
    # state="active". Default True; pass False to keep the legacy
    # fire-and-forget behaviour.
    verify_launch = bool(arguments.get("verify_launch", True))
    if target not in ("simulator", "device"):
        raise errors.invalid_argument("target", target,
                                       "must be 'simulator' or 'device'")

    # Conflict detection: reject duplicate sessions for the same UDID unless
    # replace_existing=True explicitly opts in to replacing the old session.
    if udid:
        for existing in session.all_sessions():
            if existing.device.udid == udid:
                if replace_existing:
                    _log.info(
                        "replace_existing=True: ending existing session %s for udid=%s",
                        existing.session_id, udid,
                    )
                    session.end(existing.session_id, terminate_app=False)
                    break
                else:
                    raise errors.SimdriveError(
                        code="session_already_active",
                        message=(
                            f"A session is already active for device {udid!r} "
                            f"(session_id={existing.session_id!r}). "
                            "Pass replace_existing=True to end it automatically, "
                            "or call session_end first."
                        ),
                        details={
                            "udid": udid,
                            "existing_session_id": existing.session_id,
                        },
                    )

    s = session.start(
        device_name=device_name, os_version=os_version, udid=udid,
        app_bundle_id=app_bundle_id, target=target,
        verify_launch=verify_launch,
        launch_args=arguments.get("launch_args"),
        launch_env=arguments.get("env"),
        seed=arguments.get("seed"),
    )
    out = {
        "session_id": s.session_id,
        "udid": s.device.udid,
        "device": s.device.name,
        "os_version": s.device.os_version,
        "app_bundle_id": s.app_bundle_id,
        "state": s.state,
        "target": s.target,
        # F#2 — keys are ALWAYS present (None on success) so MCP clients
        # can assume the schema and dot-access without conditional logic.
        "crash_report_path": None,
        "recovery": None,
    }
    # F#2 — surface launch-verification failure (or unavailability) on the
    # session_start response so the agent sees the crash on the first
    # roundtrip instead of after multiple blind tap/type calls.
    if getattr(s, "launch_verification", None):
        lv = s.launch_verification
        out["crash_report_path"] = lv.get("crash_report_path")
        out["recovery"] = lv.get("recovery")
    if getattr(s, "workdir", None) is not None:
        out["session_json"] = str(session_record.path_for(s))
    if isinstance(s, session.Session) and s.harness_lock:
        out["harness_lock"] = s.harness_lock
    if isinstance(s, session.Session):
        status = session.take_record_status(s)
        if status:
            out["session_record"] = status
    return out


def tool_session_end(arguments: dict) -> dict:
    _entitlement_gate()
    sid = arguments["session_id"]
    ended = session.end(sid, terminate_app=bool(arguments.get("terminate_app", True)))
    # Tear down the host-AX announcement observer once the last session ends.
    # The observer attaches an AXObserver run-loop source to the Simulator
    # process, which engages the simulator's accessibility globally — apps then
    # report UIAccessibility.isVoiceOverRunning == true and silently take their
    # VoiceOver code path (e.g. an accessibility toolbar instead of the normal
    # UI). Because stop_announcement_observer() was never called, that state
    # leaked across every later session for the MCP server's lifetime. The
    # observer restarts lazily on the next get_announcements /
    # perform_accessibility_action call, so AX features are unaffected.
    try:
        remaining = session.all_sessions()
    except Exception:  # noqa: BLE001 — teardown must never break session_end
        remaining = []
    if not remaining:
        ax.stop_announcement_observer()
    out: dict = {"ended": sid}
    if ended is not None:
        status = session.take_record_status(ended)
        if status:
            out["session_record"] = status
    return out


def tool_relaunch(arguments: dict) -> dict:
    """Terminate and relaunch the session's app (simulator only)."""
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    result = session.relaunch(
        s,
        launch_args=arguments.get("launch_args"),
        launch_env=arguments.get("env"),
        seed=arguments.get("seed"),
        verify_launch=bool(arguments.get("verify_launch", True)),
    )
    s.last_action_at = _now()
    return {"ok": True, "session_id": s.session_id, **result}


def tool_session_status(arguments: dict) -> dict:
    _entitlement_gate()
    from . import act as _act
    sid = arguments.get("session_id")
    if sid:
        s = session.get(sid)
        sessions = [s]
    else:
        sessions = session.all_sessions()
    backend = _act._backend()
    return {
        "sessions": [
            {
                "session_id": s.session_id,
                "udid": s.device.udid,
                "device": s.device.name,
                "os_version": s.device.os_version,
                "state": s.state,
                "app_bundle_id": s.app_bundle_id,
                "last_action_at": s.last_action_at,
                "recording": s.recorder.name if s.recorder else None,
                "last_marks": len(s.last_marks or []),
            }
            for s in sessions
        ],
        "version": __version__,
        "mode": "background" if backend == "hid" else "foreground",
        "mode_note": (
            "Running in background mode — your foreground app keeps focus."
            if backend == "hid"
            else "Simulator will be brought to front on each action."
        ),
    }


def _ax_routing_allowed(s) -> bool:
    """Whether host AX may be used for session *s*.

    Host AX binds a call to a device only through the Simulator window title,
    and `ax.select_window` matches that title on the exact simctl device name
    (plus OS version). Another live simulator session on a device with the
    SAME name and OS would make the title ambiguous, so AX is skipped for that
    case and observe uses OCR. Differently named simulators can share the
    host safely, which is why pool simulators must have unique names.

    Sessions in other simdrive processes are seen through their UDID leases
    (lease.py), which carry the device name and OS.

    Computed from live session state at call time, not from a flag. A
    headless `simctl boot` device is not detected here; `ax.is_available()`
    catches it downstream and `observe.observe()` falls back to OCR.
    """
    from . import ax_routing
    blocker = ax_routing.blocker(s, session.all_sessions(), lease.live_holders(), _booted_udids())
    # Kept on the session so observe can say which session blocked AX.
    s.ax_blocker = blocker
    return blocker is None


def _booted_udids():
    """UDIDs of booted simulators, or None when simctl cannot be read (then no
    session is ruled out for being on a shut-down simulator)."""
    try:
        from . import sim
        return {d.udid for d in sim.list_devices() if d.is_booted()}
    except Exception:  # noqa: BLE001
        return None


def tool_observe(arguments: dict) -> dict:
    _entitlement_gate()
    sid = arguments["session_id"]
    s = session.get(sid)

    if s.target == "device":
        # Route through WDA /screenshot (no session required) instead of
        # idevicescreenshot — CoreDevice UUIDs are not recognized by
        # idevicescreenshot, causing "No device found" errors.
        # Matches the target=device routing pattern used by tool_tap/tool_swipe/etc.
        from PIL import Image
        import io

        # Prefer the session-stored WdaClient (which already holds the open WDA
        # session_id) over a fresh client. A fresh client has _session_id=None,
        # which is fine for screenshot_any() but wastes a new httpx.Client object (F-005).
        wda = s.wda_client or _wda_client_for(s.device.udid)
        png_bytes = wda.screenshot_any()

        obs_dir = s.workdir / "observations"
        obs_dir.mkdir(parents=True, exist_ok=True)
        ts = int(_now() * 1000)
        screenshot_path = obs_dir / f"observe-{ts}.png"
        screenshot_path.write_bytes(png_bytes)

        with Image.open(io.BytesIO(png_bytes)) as im:
            w, h = im.size

        s.last_screenshot_w = w
        s.last_screenshot_h = h
        s.last_screenshot_path = screenshot_path
        s.last_action_at = _now()

        marks: list = []
        annotated_path = None
        if bool(arguments.get("annotate", True)):
            from .wda.som_device import annotate_device_screenshot
            wda_annotate = s.wda_client or wda
            point_scale: float = float(s.pixel_per_point_scale or 1.0)
            marks, annotated_path = annotate_device_screenshot(
                screenshot_path, (w, h), wda_annotate, point_scale=point_scale,
            )
            # Persist UNFILTERED marks to the session so resolver tools (tap by
            # text/stable_id, etc.) still see the full set even when an observe
            # caller filters for token efficiency.
            if marks:
                s.last_marks = marks

        # Token-efficiency knobs (parity with simulator path). The device path
        # builds the Observation dict manually, so we apply the same filters
        # inline rather than constructing a synthetic Observation just to call
        # to_dict(). Marks here are list[dict] from annotate_device_screenshot.
        compact = bool(arguments.get("compact", False))
        confidence_floor = arguments.get("confidence_floor")
        mark_limit = arguments.get("mark_limit")
        capture_observability_flag = bool(arguments.get("capture_observability", False))

        emitted_marks = marks
        if confidence_floor is not None:
            _floor_rank = {"low": 0, "med": 1, "medium": 1, "high": 2}.get(confidence_floor)
            if _floor_rank is None:
                raise errors.invalid_argument(
                    "confidence_floor", confidence_floor,
                    "must be one of low/med/medium/high",
                )
            _band_rank = {"low": 0, "med": 1, "medium": 1, "high": 2}
            emitted_marks = [
                m for m in emitted_marks
                if _band_rank.get(m.get("confidence_band"), 0) >= _floor_rank
            ]
        if mark_limit is not None:
            if int(mark_limit) < 0:
                raise errors.invalid_argument(
                    "mark_limit", mark_limit, "must be >= 0",
                )
            # Sort by band rank desc, then area desc; restore reading order in slice.
            _band_rank = {"low": 0, "med": 1, "medium": 1, "high": 2}
            emitted_marks = sorted(
                emitted_marks,
                key=lambda m: (
                    _band_rank.get(m.get("confidence_band"), 0),
                    int(m.get("w", 0)) * int(m.get("h", 0)),
                ),
                reverse=True,
            )[:int(mark_limit)]
            emitted_marks = sorted(emitted_marks, key=lambda m: int(m.get("id", 0)))
        if compact:
            _compact_keys = ("id", "stable_id", "text", "center", "bbox", "confidence_band")
            emitted_marks = [
                {k: m.get(k) for k in _compact_keys if k in m} for m in emitted_marks
            ]

        result = {
            "screenshot_path": str(screenshot_path),
            "annotated_path": str(annotated_path) if annotated_path else None,
            "screenshot_size_pixels": [w, h],
            "window_bounds_macos": None,
            "captured_at": _now(),
            "marks": emitted_marks,
            "recent_logs": None,
            "target": "device",
        }
        if capture_observability_flag:
            # One entry per emitted mark with confidence-band derivation.
            result["_observability"] = [
                {
                    "mark_id": m.get("id"),
                    "raw_confidence": m.get("raw_confidence"),
                    "clamped_confidence": m.get("clamped_confidence"),
                    "confidence_band": m.get("confidence_band"),
                    "dictionary_check": m.get("dictionary_check"),
                }
                for m in (marks if not compact else marks)
                if m.get("id") in {em.get("id") for em in emitted_marks}
            ]
        # screenshot_b64 is opt-in: a 101k-char inline payload overflows the
        # MCP token budget for typical screens. Callers that need raw bytes
        # read screenshot_path from disk.
        if bool(arguments.get("include_screenshot_b64", False)):
            result["screenshot_b64"] = base64.b64encode(png_bytes).decode("ascii")
        session.append_action(s, {
            "action": "observe",
            "args": {k: v for k, v in arguments.items() if k != "session_id"},
            "screenshot_path": str(screenshot_path),
            "annotated_path": str(annotated_path) if annotated_path else None,
            "marks": len(emitted_marks),
            "backend": "wda",
            "at": _now(),
        })
        return result

    obs = observe.observe(
        s.device.udid,
        s.workdir / "observations",
        annotate=bool(arguments.get("annotate", True)),
        capture_logs=bool(arguments.get("capture_logs", False)),
        log_lines=int(arguments.get("log_lines", 50)),
        log_predicate=arguments.get("log_predicate"),
        target=s.target,
        compact=bool(arguments.get("compact", False)),
        confidence_floor=arguments.get("confidence_floor"),
        mark_limit=arguments.get("mark_limit"),
        capture_observability=bool(arguments.get("capture_observability", False)),
        device_name=s.device.name,
        os_version=s.device.os_version,
        # The caller may narrow to OCR, never widen: `_ax_routing_allowed` is
        # a correctness constraint (AX reads whichever Simulator window is
        # frontmost), so a caller-supplied True cannot override it.
        allow_ax=_ax_routing_allowed(s) and bool(arguments.get("allow_ax", True)),
    )
    s.last_screenshot_w = obs.screenshot_w
    s.last_screenshot_h = obs.screenshot_h
    s.last_screenshot_path = obs.screenshot_path
    # Only overwrite the mark cache when this observe actually produced marks.
    # observe(annotate=False) returns marks=[] and used to wipe the cache, breaking
    # subsequent tap text=/mark=/stable_id= calls with "no marks available."
    # a12 — normalise to list[dict] so sim and device paths share a single shape
    # (device path already returns list[dict] from annotate_device_screenshot).
    if obs.marks:
        s.last_marks = [m.to_dict() for m in obs.marks]
    s.last_action_at = _now()
    session.append_action(s, {
        "action": "observe",
        "args": {k: v for k, v in arguments.items() if k != "session_id"},
        "screenshot_path": str(obs.screenshot_path),
        "annotated_path": str(obs.annotated_path) if obs.annotated_path else None,
        "marks": len(obs.marks),
        "resolution_method": obs.resolution_method,
        "degraded": obs.degraded,
        "degraded_reason": obs.degraded_reason,
        "at": _now(),
    })
    out = obs.to_dict()
    # When AX was skipped for another session, name it: a silent OCR fallback
    # left agents guessing which of several open sessions was the cause.
    if getattr(s, "ax_blocker", None):
        out["ax_blocked_by"] = s.ax_blocker
    return out


_SSIM_SAMPLE_EDGE = 256


def _compute_ssim(pre_path: Optional[str], post_path: Optional[str]) -> float:
    """Compute SSIM similarity between two screenshot files.

    Returns a float in [0.0, 1.0] where 1.0 means identical.  Falls back to 1.0
    (no change detected) when the two images genuinely cannot be compared — a
    missing path, an unreadable file, or mismatched dimensions — so callers get
    a safe default rather than a spurious "screen changed" signal.

    Decoding goes through Pillow, which is already a hard dependency of this
    package and is imported elsewhere in this module. The previous hand-rolled
    stdlib PNG reader kept only the FIRST IDAT chunk of the file, so every
    screenshot large enough to span several chunks (a simulator frame carries
    ~62) failed to decompress and fell into the 1.0 default. That made
    `screen_changed` false for every tap and type in the product, including
    ones that navigated to an entirely different screen, and the failure was
    indistinguishable from a genuine no-change result.

    Frames are compared on a downscaled greyscale copy: a full simulator frame
    is ~3.2M pixels, and the question this answers — did the screen change? —
    survives the reduction at a fraction of the cost.
    """
    if not pre_path or not post_path:
        return 1.0
    try:
        from PIL import Image

        with Image.open(pre_path) as im_pre, Image.open(post_path) as im_post:
            if im_pre.size != im_post.size:
                return 1.0  # can't compare → assume no change
            g1 = im_pre.convert("L")
            g2 = im_post.convert("L")
            if max(g1.size) > _SSIM_SAMPLE_EDGE:
                sample = (_SSIM_SAMPLE_EDGE, _SSIM_SAMPLE_EDGE)
                g1 = g1.resize(sample)
                g2 = g2.resize(sample)
            # tobytes() on an "L" image is one byte per pixel, and unlike
            # getdata() it is not deprecated in Pillow 14.
            p1 = list(g1.tobytes())
            p2 = list(g2.tobytes())

        if not p1 or not p2 or len(p1) != len(p2):
            return 1.0  # can't compare → assume no change

        n = len(p1)
        mean1 = sum(p1) / n
        mean2 = sum(p2) / n
        num = sum((a - mean1) * (b - mean2) for a, b in zip(p1, p2)) / n
        var1 = sum((a - mean1) ** 2 for a in p1) / n
        var2 = sum((b - mean2) ** 2 for b in p2) / n
        c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
        ssim = (2 * mean1 * mean2 + c1) * (2 * num + c2) / (
            (mean1 ** 2 + mean2 ** 2 + c1) * (var1 + var2 + c2)
        )
        return float(max(0.0, min(1.0, ssim)))
    except Exception:
        return 1.0  # safe fallback


def _ensure_screenshot_dims(s) -> tuple[int, int]:
    if s.last_screenshot_w == 0 or s.last_screenshot_h == 0:
        # Auto-observe so the agent can call act tools without first calling observe.
        # a12 — route through tool_observe so device sessions use the device code path
        # (WDA screenshot + annotate_device_screenshot with pixel scaling) rather than
        # the sim path (Vision OCR, unscaled coords).  This prevents F-008: coord-space
        # flip where _ensure_screenshot_dims on a device session would store sim-path
        # marks (points, 440-wide) in last_marks, conflicting with device-path marks
        # (pixels, 1320-wide) stored by the previous tool_observe call.
        if s.target == "device":
            try:
                tool_observe({"session_id": s.session_id, "annotate": True})
            except Exception:
                # a13: WDA may be unavailable in test environments. Fall back to
                # observe.observe(target=device) which can be monkeypatched.
                obs = observe.observe(s.device.udid, s.workdir / "observations",
                                      target="device")
                s.last_screenshot_w = obs.screenshot_w
                s.last_screenshot_h = obs.screenshot_h
                s.last_screenshot_path = obs.screenshot_path
                s.last_marks = [m.to_dict() for m in obs.marks] if obs.marks else []
        else:
            obs = observe.observe(s.device.udid, s.workdir / "observations")
            s.last_screenshot_w = obs.screenshot_w
            s.last_screenshot_h = obs.screenshot_h
            s.last_screenshot_path = obs.screenshot_path
            # a12 — normalise to list[dict]
            s.last_marks = [m.to_dict() for m in obs.marks] if obs.marks else []
    return s.last_screenshot_w, s.last_screenshot_h


def _mark_attr(m: "som.Mark | dict", key: str):
    """Uniform attribute/key access for a mark that may be a Mark dataclass or a dict.

    a12 — Session.last_marks is always list[dict] after this release.  This helper
    is the single extraction point; it handles both shapes so callers don't need
    isinstance checks scattered throughout the resolver.
    """
    if isinstance(m, dict):
        return m.get(key)
    return getattr(m, key, None)


def _mark_center(m: "som.Mark | dict") -> tuple[int, int]:
    """Return (cx, cy) pixel centre from a Mark dataclass or dict mark."""
    if isinstance(m, dict):
        c = m.get("center")
        if c and len(c) >= 2:
            return int(c[0]), int(c[1])
        # Fallback: compute from bbox if center key is missing.
        bbox = m.get("bbox") or [0, 0, 0, 0]
        return int(bbox[0] + bbox[2] // 2), int(bbox[1] + bbox[3] // 2)
    # Mark dataclass
    return m.center


# INIT-2026-641 item 4.3/4.4 (D2) — verified composite actions. `post_state`
# on tap/type_text is a cheap sanity check, not a full observe replacement,
# so its marks are always compact and capped at a small fixed count. Reuses
# the same (confidence_band rank desc, area desc) sort observe._apply_filters
# uses for mark_limit, generalized to accept a12 dict marks (Session.last_marks)
# as well as Mark dataclasses, since the two composite-action code paths below
# have marks in both shapes depending on whether a recorder is attached.
_POST_STATE_MARK_LIMIT = 20
_POST_STATE_BAND_RANK = {"low": 0, "medium": 1, "high": 2}
_COMPACT_MARK_KEYS = ("id", "stable_id", "text", "center", "bbox", "confidence_band", "english_like", "source")


def _mark_area(m: "som.Mark | dict") -> int:
    if isinstance(m, dict):
        bbox = m.get("bbox") or [0, 0, 0, 0]
        return int(bbox[2]) * int(bbox[3])
    return int(m.w) * int(m.h)


def _compact_capped_marks(marks: list, limit: int = _POST_STATE_MARK_LIMIT) -> list[dict]:
    """Project `marks` (Mark dataclasses or a12 dict marks) to the compact
    dict shape, capped to `limit` by (confidence_band rank desc, area desc),
    with reading order (ascending id) restored within the capped slice —
    the exact semantics of observe._apply_filters's mark_limit handling.
    """
    if not marks:
        return []
    ranked = sorted(
        marks,
        key=lambda m: (
            _POST_STATE_BAND_RANK.get(_mark_attr(m, "confidence_band") or "low", 0),
            _mark_area(m),
        ),
        reverse=True,
    )[:limit]
    ranked.sort(key=lambda m: _mark_attr(m, "id") or 0)
    out: list[dict] = []
    for m in ranked:
        if isinstance(m, dict):
            out.append({k: m.get(k) for k in _COMPACT_MARK_KEYS if k in m})
        else:
            out.append(m.to_compact_dict())
    return out


def _position_hint(cx: int, cy: int, screen_w: int, screen_h: int) -> str:
    """F#6 — coarse 9-cell grid label for a bbox center.

    Used by the ``ambiguous_text_target`` payload so the agent can tell
    duplicate-label candidates apart (e.g. "Sign In" at ``top-center`` vs.
    ``bottom-center``). The grid splits the screen into thirds on each axis.
    Returns ``"unknown"`` when screen dims are missing (no observe yet).
    """
    if screen_w <= 0 or screen_h <= 0:
        return "unknown"
    col_third = screen_w / 3.0
    row_third = screen_h / 3.0
    col_idx = min(2, max(0, int(cx // col_third)))
    row_idx = min(2, max(0, int(cy // row_third)))
    rows = ("top", "middle", "bottom")
    cols = ("left", "center", "right")
    return f"{rows[row_idx]}-{cols[col_idx]}"


def _build_text_candidate(m: "som.Mark | dict", screen_w: int, screen_h: int) -> dict:
    """F#6 — disambiguation payload for one ambiguous text-match candidate."""
    cx, cy = _mark_center(m)
    bbox = _mark_attr(m, "bbox")
    if bbox is not None and not isinstance(bbox, list):
        bbox = list(bbox)
    return {
        "stable_id": _mark_attr(m, "stable_id"),
        "mark": _mark_attr(m, "id"),
        "bbox": bbox,
        "confidence": _mark_attr(m, "confidence"),
        "text": _mark_attr(m, "text"),
        "position_hint": _position_hint(cx, cy, screen_w, screen_h),
    }


def _resolve_target_xy(s, args: dict) -> tuple[int, int, str, "som.Mark | dict | None"]:
    """Translate {x,y} | {mark} | {text} | {stable_id} into pixel coords + debug 'how' + matched mark.

    The 4th element is the matched mark (dict or Mark dataclass) for mark/stable_id/text
    resolutions, or None for raw {x, y} resolutions.  Callers read stable_id/text from it
    to record alongside pixel coords for replay.

    a12 — Session.last_marks is normalised to list[dict] end-to-end (sim and device paths).
    All attribute access on matched marks uses _mark_attr() so dicts and dataclasses both work.
    """
    if "x" in args and "y" in args:
        return int(args["x"]), int(args["y"]), "coords", None

    if "mark" in args:
        mark_id = int(args["mark"])
        m = som.find_by_mark_id(s.last_marks or [], mark_id)
        if not m:
            available = [{"id": _mark_attr(mk, "id"), "text": _mark_attr(mk, "text")}
                         for mk in (s.last_marks or [])]
            raise errors.target_not_found("mark", mark_id, available)
        cx, cy = _mark_center(m)
        return cx, cy, f"mark:{mark_id}({_mark_attr(m, 'text')!r})", m

    if "stable_id" in args:
        sid_q = str(args["stable_id"])
        m = som.find_by_stable_id(s.last_marks or [], sid_q)
        if not m:
            available = [{"stable_id": _mark_attr(mk, "stable_id"), "text": _mark_attr(mk, "text")}
                         for mk in (s.last_marks or [])]
            raise errors.target_not_found("stable_id", sid_q, available)
        cx, cy = _mark_center(m)
        return cx, cy, f"stable_id:{sid_q}({_mark_attr(m, 'text')!r})", m

    if "stable_id_loose" in args:
        sid_q = str(args["stable_id_loose"])
        m = som.find_by_stable_id_loose(s.last_marks or [], sid_q)
        if not m:
            available = [{"stable_id_loose": _mark_attr(mk, "stable_id_loose"),
                          "text": _mark_attr(mk, "text")}
                         for mk in (s.last_marks or [])]
            raise errors.target_not_found("stable_id_loose", sid_q, available)
        cx, cy = _mark_center(m)
        return cx, cy, f"stable_id_loose:{sid_q}({_mark_attr(m, 'text')!r})", m

    if "text" in args:
        query = str(args["text"])
        marks = s.last_marks or []
        candidates, tier = som.find_text_candidates(marks, query)
        if not candidates:
            available = [_mark_attr(mk, "text") for mk in marks]
            err = errors.target_not_found("text", query, available)
            # F#5 — include fuzzy suggestion so agents know the closest real mark.
            import difflib
            available_texts = [t for t in available if t]
            matches = difflib.get_close_matches(query, available_texts, n=1, cutoff=0.5)
            if matches:
                err.details["suggestion"] = matches[0]
            raise err
        # F#6 — >1 marks tied at the winning tier ⇒ refuse to silent-pick.
        # The agent must re-target by stable_id / mark / xy. Single-match (even
        # when other tiers also have matches) still resolves unambiguously.
        if len(candidates) > 1:
            screen_w = getattr(s, "last_screenshot_w", 0) or 0
            screen_h = getattr(s, "last_screenshot_h", 0) or 0
            payload = [_build_text_candidate(c, screen_w, screen_h) for c in candidates[:5]]
            raise errors.ambiguous_text_target(query, payload, tier)
        m = candidates[0]
        cx, cy = _mark_center(m)
        return cx, cy, f"text:{query!r}->mark:{_mark_attr(m, 'id')}", m

    raise errors.missing_target()


def _record_act_step(s, action: str, args: dict, pre_path: Path) -> int | None:
    """Capture post-screenshot and record a step.

    a13: For device sessions, uses the WDA screenshot path (already routed via
    tool_observe or _ensure_screenshot_dims). Passes marks_count from last_marks
    so the recorder can store it for replay drift detection.
    """
    if s.recorder is None:
        return None
    # Capture post-screenshot for the recording.
    # Pass s.target so device sessions use the WDA/devicectl screenshot path,
    # not simctl (which rejects real device UDIDs with "Invalid device").
    # INIT-2026-641 item 4.3/C: annotate=False — nothing downstream of this
    # call ever reads an annotated PNG (add_step only stores the raw
    # screenshot path), so drawing one wasted ~1.8s server-side on every
    # single recorded action for an image nobody opens.
    post_obs = observe.observe(
        s.device.udid, s.workdir / "observations", target=s.target, annotate=False,
    )
    s.last_screenshot_w = post_obs.screenshot_w
    s.last_screenshot_h = post_obs.screenshot_h
    s.last_screenshot_path = post_obs.screenshot_path
    # marks_count: embed in args AND pass to add_step for replay drift detection (a13).
    # Stored in both locations so test engineering fixtures (args.marks_count) and the
    # recorder's step-level field (step.marks_count) are both populated.
    # Deliberately read BEFORE the s.last_marks refresh below: this is the
    # pre-action mark count (per the docstring above), the recorded baseline
    # replay compares a live post-action count against for drift detection.
    marks_count = len(s.last_marks) if s.last_marks else None
    if marks_count is not None:
        args = {**args, "marks_count": marks_count}
    step_id = s.recorder.add_step(
        action, args, pre_path, post_obs.screenshot_path, marks_count=marks_count,
    )
    # INIT-2026-641 item 4.3 (D2 correctness gap) — refresh s.last_marks from
    # THIS post-action observation, which today runs unconditionally whenever
    # a recorder is attached and was discarding its marks entirely. Ordered
    # after marks_count above so that field keeps its pre-action-baseline
    # meaning; a follow-up tap(mark:/stable_id:) with no intervening
    # tool_observe now resolves against the post-action screen instead of a
    # stale pre-action mark cache.
    if post_obs.marks:
        s.last_marks = [m.to_dict() for m in post_obs.marks]
    return step_id


def _refuse_reveal_tap(s, arguments: dict, x: int, y: int, matched_mark) -> None:
    """Refuse a tap on a Show/Reveal control beside a secure field.

    Revealing the field puts the secret on screen as plain text, where
    secure-field masking no longer applies. ``allow_reveal=true`` opts in.
    """
    if bool(arguments.get("allow_reveal", False)):
        return
    target = matched_mark if matched_mark is not None else redact.mark_at(s.last_marks, x, y)
    reason = redact.reveal_guard(target, s.last_marks or [])
    if reason:
        raise errors.SimdriveError(
            code="reveal_refused",
            message=(f"Refusing to tap {_mark_attr(target, 'text')!r}: {reason}. "
                     "Pass allow_reveal=true to tap it anyway."),
            details={"target_text": _mark_attr(target, "text"), "reason": reason},
        )


def _typed_text_for_record(s, arguments: dict, text: str, focus: dict) -> tuple[str, dict]:
    """(text to store in actions.jsonl / recordings, redaction info)."""
    do, reason = redact.should_redact_text(bool(arguments.get("secret", False)), focus)
    if not do:
        return text, {"redacted": False}
    field = (focus or {}).get("field") or {}
    return redact.placeholder(text), {
        "redacted": True, "reason": reason,
        "secret_key": arguments.get("secret_key") or field.get("identifier"),
    }


def _check_landed_length(s, focus: dict, before_len: int, typed: int) -> dict:
    """Read the focused field's length back through AX after typing.

    ``verified`` is None when AX cannot answer (unclassified field) and False
    when the count stays off after a short settle.
    """
    if focus.get("state") not in ("secure", "plain"):
        return {"verified": None, "reason": "field not classified"}
    expected = before_len + typed
    landed = None
    for attempt in range(4):
        try:
            f = ax.focused_text_field(s.device.name, os_version=s.device.os_version)
        except ax.AXError as exc:
            return {"verified": None, "reason": str(exc), "expected": expected}
        landed = (f or {}).get("value_length") or 0
        if landed == expected:
            break
        time.sleep(0.25)
    return {"verified": landed == expected, "expected": expected, "landed": landed}


def tool_tap(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    sw, sh = _ensure_screenshot_dims(s)
    x, y, resolved_via, matched_mark = _resolve_target_xy(s, arguments)
    _refuse_reveal_tap(s, arguments, x, y, matched_mark)
    pre_path = s.last_screenshot_path

    if s.target == "device":
        # a13: For device recording sessions, capture pre-tap screenshot BEFORE
        # the tap so we have a "before" state even if the tap fails. This matches
        # the sim path behavior and ensures the recorder always captures the action.
        device_tap_args: dict = {"x": x, "y": y, "screenshot_w": sw, "screenshot_h": sh}
        if matched_mark is not None:
            device_tap_args["stable_id"] = _mark_attr(matched_mark, "stable_id")
            device_tap_args["stable_id_loose"] = _mark_attr(matched_mark, "stable_id_loose")
            device_tap_args["text"] = _mark_attr(matched_mark, "text")

        # Prefer the session-stored WdaClient so we reuse the open WDA session_id
        # established by session_start. A fresh client from _wda_client_for has
        # _session_id=None, causing wda_session_not_open on every tap (F-005).
        try:
            wda = s.wda_client or _wda_client_for(s.device.udid)
            # Pass the already-resolved wda to _session_scale to avoid a second
            # _wda_client_for() call (F-006: single resolution per tap call).
            scale = _session_scale(s, wda=wda, strict=True)
            if not (0 <= x < sw and 0 <= y < sh):
                raise errors.SimdriveError(
                    code="tap_point_unavailable",
                    message=f"tap point ({x}, {y}) is outside the {sw}x{sh} screenshot.",
                    details={"x": x, "y": y, "screenshot_size_pixels": [sw, sh]},
                )
            pt_x, pt_y = round(float(x) / scale, 2), round(float(y) / scale, 2)
            wda.tap(pt_x, pt_y)
            s.last_action_at = _now()
        except Exception:
            # WDA tap failed — still record the step if active recording session.
            # Re-raise after recording so the agent sees the failure.
            if s.recorder is not None and pre_path:
                _record_act_step(s, "tap", device_tap_args, pre_path)
            raise

        session.append_action(s, {
            "action": "tap",
            "args": dict(arguments),
            "resolved": {"pixel_x": x, "pixel_y": y, "via": resolved_via},
            "backend": "wda",
            "at": _now(),
        })
        resp: dict = {
            "ok": True,
            "pixel_x": x,
            "pixel_y": y,
            "screen_x": pt_x,
            "screen_y": pt_y,
            "coordinate_space": "device_points",
            "screenshot_size_pixels": [sw, sh],
            "resolved_via": resolved_via,
        }
        if matched_mark is not None:
            resp["tapped_mark"] = {
                "stable_id": _mark_attr(matched_mark, "stable_id"),
                "stable_id_loose": _mark_attr(matched_mark, "stable_id_loose"),
                "text": _mark_attr(matched_mark, "text"),
            }
        # Settle BEFORE recording: the post-screenshot should show the state the
        # caller actually waited for, and settle_ms is persisted so replay can
        # pace itself the same way instead of racing back-to-back.
        settle_ms = int(arguments.get("settle_ms", 0))
        if settle_ms > 0:
            time.sleep(settle_ms / 1000.0)
            device_tap_args["settle_ms"] = settle_ms
        if pre_path:
            step_id = _record_act_step(s, "tap", device_tap_args, pre_path)
            if step_id is not None:
                resp["step_id"] = step_id
        return resp

    # F#8 / INIT-2026-641 item 4.3 (D2): capture the pre-tap screenshot path
    # for verify_change before the tap occurs. Defaults to True — a tap that
    # returns ok:true with no verification of what actually happened is worse
    # than useless, an agent trusts it. Schema-declared (see tap's
    # inputSchema) so the default is a real, discoverable opt-out.
    verify_change = bool(arguments.get("verify_change", True))
    verify_pre_path = s.last_screenshot_path if verify_change else None

    try:
        sx, sy = act.tap(x, y, sw, sh, udid=s.device.udid)
    except act.ActError as exc:
        raise errors.SimdriveError(
            code="tap_point_unavailable",
            message=f"Tap not sent: {exc}",
            details={"x": x, "y": y, "screenshot_size_pixels": [sw, sh],
                     "resolved_via": resolved_via},
        ) from exc
    s.last_action_at = _now()
    args = {"x": x, "y": y, "screenshot_w": sw, "screenshot_h": sh}
    # Persist stable_id + stable_id_loose + text alongside pixel coords so replay
    # can re-resolve against the live screen (a 1px layout shift no longer silently
    # mistaps; loose covers the >3px shifts that escape the tight 20px bucket).
    if matched_mark is not None:
        args["stable_id"] = _mark_attr(matched_mark, "stable_id")
        args["stable_id_loose"] = _mark_attr(matched_mark, "stable_id_loose")
        args["text"] = _mark_attr(matched_mark, "text")
    # Settle BEFORE recording: the post-screenshot should show the state the
    # caller actually waited for (a pre-settle capture is mid-animation), and
    # settle_ms is persisted so replay paces itself the same way rather than
    # dispatching the next action into an unsettled screen.
    settle_ms = int(arguments.get("settle_ms", 0))
    if settle_ms > 0:
        time.sleep(settle_ms / 1000.0)
        args["settle_ms"] = settle_ms
    step_id = None
    if pre_path:
        step_id = _record_act_step(s, "tap", args, pre_path)
    session.append_action(s, {
        "action": "tap",
        "args": dict(arguments),
        "resolved": {"pixel_x": x, "pixel_y": y, "via": resolved_via},
        "at": _now(),
    })
    response = {
        "ok": True,
        "pixel_x": x,
        "pixel_y": y,
        "screen_x": sx,
        "screen_y": sy,
        "coordinate_space": ("device_points" if act._backend() == "hid"
                             else "mac_screen_points"),
        "screenshot_size_pixels": [sw, sh],
        "resolved_via": resolved_via,
    }
    if matched_mark is not None:
        response["tapped_mark"] = {
            "stable_id": _mark_attr(matched_mark, "stable_id"),
            "stable_id_loose": _mark_attr(matched_mark, "stable_id_loose"),
            "text": _mark_attr(matched_mark, "text"),
        }
    if step_id is not None:
        response["step_id"] = step_id
    # F#8 / INIT-2026-641 item 4.3 (D2): verify_change — compare pre/post
    # screenshots via SSIM and return a fresh, compact marks array under a
    # nested `post_state`, following tool_tap_and_wait_keyboard's existing
    # precedent exactly (do not flatten: `tap`'s own ok/screenshot_size_pixels
    # keys would collide with observe's own ok/screenshot_path/marks keys).
    # The settle already happened above, so this reads the settled screen.
    if verify_change:
        post_path = s.last_screenshot_path
        post_marks_source: list = []
        if post_path == verify_pre_path or post_path is None:
            # No recorder attached, so nothing has captured a post-tap frame and
            # last_screenshot_path is still the PRE frame — comparing it with
            # itself scores 1.0 and reports "nothing changed" for every tap,
            # including taps that did change the screen. Capture one.
            # A failed capture must not fail the tap: verify_change is a
            # diagnostic, so fall back to the (uninformative) old comparison.
            # annotate=False (item C/lazy annotation): post_state never
            # surfaces an annotated_path, so drawing one here is pure waste.
            try:
                post_obs = observe.observe(s.device.udid, s.workdir / "observations",
                                           target=s.target, annotate=False)
                post_path = post_obs.screenshot_path
                s.last_screenshot_path = post_path
                s.last_screenshot_w = post_obs.screenshot_w
                s.last_screenshot_h = post_obs.screenshot_h
                # D2 correctness gap: this OCR pass was previously discarded
                # entirely. Refresh s.last_marks from it so a follow-up
                # tap(mark:/stable_id:) resolves against the post-tap screen
                # instead of the stale pre-tap cache.
                if post_obs.marks:
                    s.last_marks = [m.to_dict() for m in post_obs.marks]
                post_marks_source = post_obs.marks
            except Exception as exc:
                _log.debug("tap.verify_change_capture_failed", extra={"error": str(exc)})
        else:
            # A recorder is attached: _record_act_step already ran a fresh
            # post-tap observation above and refreshed s.last_marks from it —
            # reuse that OCR pass rather than observing a second time.
            post_marks_source = s.last_marks or []
        ssim_val = _compute_ssim(verify_pre_path, post_path)
        ssim_delta = round(1.0 - ssim_val, 4)
        response["post_state"] = {
            "marks": _compact_capped_marks(post_marks_source),
            "screen_changed": ssim_delta > 0.05,
            "ssim_delta": float(ssim_delta),
            "screenshot_path": str(post_path) if post_path else None,
        }
    return response


def tool_tap_and_wait_keyboard(arguments: dict) -> dict:
    """Atomic composite: tap a target, wait for the keyboard, then observe.

    Use this when you need to focus a text field and confirm the keyboard
    appeared *before* sending keystrokes. Saves the agent ~2 round-trips
    versus chaining tool_tap -> wait -> tool_observe manually.

    Behavior:
      1. Calls tool_tap with the same target resolution as tool_tap.
      2. Sleeps for _KEYBOARD_SETTLE_SEC so the keyboard has time to slide up.
      3. Calls tool_observe to refresh the mark cache and surface the
         keyboard's marks to the agent.

    Returns the tap response (pixel_x/y, resolved_via, tapped_mark, step_id)
    augmented with a `post_state` key containing the post-tap observation
    (marks, screenshot_path, ...). Agents can inspect `post_state.marks` to
    check the keyboard appeared (look for text='delete' or similar keyboard
    marks) before issuing type_text.

    Accepts every argument tool_tap accepts. Settle duration is the same
    documented _KEYBOARD_SETTLE_SEC server constant used by type_text's
    own internal tap+settle path, so behavior is consistent across tools.

    INIT-2026-641 item 4.5 (D2): now a thin wrapper over tool_tap, which
    itself defaults verify_change=True and returns an equivalent, cheaper
    (compact, capped) post_state (item 4.3). Plain `tap` calls now carry
    that post_state too — this tool still exists specifically for the
    keyboard-timing case and its full-annotate response contract, so its
    compact post_state is popped and replaced with the full observation
    below, exactly as before the collapse.
    """
    _entitlement_gate()
    # Route the keyboard settle through tap's own settle_ms handling instead
    # of a bare time.sleep() after tap returns, so _record_act_step's
    # post-tap screenshot (captured inside tool_tap, when a recorder is
    # attached) reflects the settled, keyboard-visible state rather than a
    # pre-settle frame. Always apply at least the keyboard settle even if the
    # caller passed their own (shorter) settle_ms — the two constants may
    # differ, and a caller who never passes settle_ms must not silently lose
    # the keyboard-specific wait.
    keyboard_settle_ms = int(_KEYBOARD_SETTLE_SEC * 1000)
    tap_args = dict(arguments)
    tap_args["settle_ms"] = max(int(arguments.get("settle_ms", 0)), keyboard_settle_ms)
    tap_response = tool_tap(tap_args)
    # Upgrade the just-recorded step's action so replays preserve the
    # tap-and-wait-for-keyboard semantic. Without this, the recorder
    # serializes the underlying tool_tap call as a bare 'tap' and the
    # replay taps-then-immediately-acts (F-B3-010, b3 dogfood).
    s = session.get(arguments["session_id"])
    step_id = tap_response.get("step_id")
    if step_id is not None and s.recorder is not None:
        s.recorder.upgrade_step_action(step_id, "tap_and_wait_keyboard")
    observe_response = tool_observe({
        "session_id": arguments["session_id"],
        # Default to annotate=True so the agent can spot the keyboard marks.
        "annotate": bool(arguments.get("annotate", True)),
    })
    # Pop tap's new compact post_state before merging so it never leaks
    # through: this tool's contract is the FULL annotated observation under
    # post_state, not tap's cheap, capped sanity check.
    tap_response.pop("post_state", None)
    return {**tap_response, "post_state": observe_response}


def tool_swipe(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    duration_ms = int(arguments.get("duration_ms", 300))
    sw, sh = _ensure_screenshot_dims(s)

    # swipe accepts either explicit endpoints {x1,y1,x2,y2} or {from: target, to: target}
    if "x1" in arguments and "y1" in arguments and "x2" in arguments and "y2" in arguments:
        x1, y1 = int(arguments["x1"]), int(arguments["y1"])
        x2, y2 = int(arguments["x2"]), int(arguments["y2"])
        resolved_via = "coords"
    elif "from" in arguments and "to" in arguments:
        x1, y1, _, _ = _resolve_target_xy(s, arguments["from"])
        x2, y2, _, _ = _resolve_target_xy(s, arguments["to"])
        resolved_via = "from/to"
    else:
        raise errors.invalid_argument("swipe", arguments,
                                       "requires {x1,y1,x2,y2} or {from: target, to: target}")

    # Home-indicator guard rail: any swipe ending in the bottom strip is
    # interpreted by iOS as the home-indicator gesture and exits the app.
    warnings: list[str] = []
    home_zone_top = sh - max(80, int(sh * 0.04))
    if y2 >= home_zone_top:
        warnings.append(
            f"swipe end y={y2} is in the home-indicator zone (y >= {home_zone_top}); "
            "iOS will likely interpret this as the home gesture and exit the app. "
            "Suggested: cap y2 at {home_zone_top - 1}."
        )

    pre_path = s.last_screenshot_path
    if s.target == "device":
        # Prefer the session-stored WdaClient so we reuse the open WDA session_id
        # established by session_start. A fresh client from _wda_client_for has
        # _session_id=None, causing wda_session_not_open on every swipe (F-005).
        wda = s.wda_client or _wda_client_for(s.device.udid)
        scale = _session_scale(s)  # convert pixel coords to WDA logical points (F-006)
        wda.swipe(
            float(x1) / scale, float(y1) / scale,
            float(x2) / scale, float(y2) / scale,
            duration_ms,
        )
    else:
        act.swipe(x1, y1, x2, y2, sw, sh, duration_ms, udid=s.device.udid)
    s.last_action_at = _now()
    args = {
        "x1": x1, "y1": y1, "x2": x2, "y2": y2,
        "screenshot_w": sw, "screenshot_h": sh, "duration_ms": duration_ms,
    }
    # Settle before recording, for the same reason as tap: a scroll captured
    # mid-deceleration is not the state the caller waited for, and replay needs
    # the pacing to land on the same frame.
    settle_ms = int(arguments.get("settle_ms", 0))
    if settle_ms > 0:
        time.sleep(settle_ms / 1000.0)
        args["settle_ms"] = settle_ms
    step_id = None
    if pre_path:
        step_id = _record_act_step(s, "swipe", args, pre_path)
    session.append_action(s, {
        "action": "swipe",
        "args": dict(arguments),
        "resolved": {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "via": resolved_via},
        "warnings": warnings,
        "at": _now(),
    })
    response: dict = {"ok": True, "resolved_via": resolved_via}
    if warnings:
        response["warnings"] = warnings
    if step_id is not None:
        response["step_id"] = step_id
    return response


def tool_type_text(arguments: dict) -> dict:
    _entitlement_gate()
    from . import hid_inject
    s = session.get(arguments["session_id"])
    text = str(arguments["text"])
    tap_target = arguments.get("tap_first")  # optional target dict to focus a field first
    clear_first = bool(arguments.get("clear_first", False))
    focused_mark = None  # Mark of the tap_first target if resolved via mark/stable_id/text

    if s.target == "device":
        # Prefer the session-stored WdaClient so we reuse the open WDA session_id
        # established by session_start. A fresh client from _wda_client_for has
        # _session_id=None, causing wda_session_not_open on type_text (F-005).
        wda = s.wda_client or _wda_client_for(s.device.udid)
        if tap_target:
            sw, sh = _ensure_screenshot_dims(s)
            tx, ty, _, focused_mark = _resolve_target_xy(s, tap_target)
            scale = _session_scale(s)  # px->pt for tap-to-focus; type_text has no coords (F-006)
            wda.tap(float(tx) / scale, float(ty) / scale)
            time.sleep(_KEYBOARD_SETTLE_SEC)
        if clear_first:
            wda.clear_field()
        # Pass target="device" so observe uses the WDA/devicectl screenshot path.
        # Without this, observe falls back to sim.screenshot() which calls
        # `simctl io <udid> screenshot` — rejected by real devices as "Invalid device".
        pre_obs = observe.observe(s.device.udid, s.workdir / "observations", target="device") if s.recorder else None
        pre_path = pre_obs.screenshot_path if pre_obs else s.last_screenshot_path
        wda.type_text(text)
        s.last_action_at = _now()
        # No host AX on a real device: the field cannot be classified, so the
        # typed value is stored redacted (fail closed).
        rec_text, redaction = _typed_text_for_record(
            s, arguments, text, {"state": "unknown", "reason": "target=device"})
        step_id = None
        if pre_path:
            # F#11: persist focus context (tap_first + clear_first) alongside text so
            # replay can faithfully reproduce a tap-then-type sequence on a multi-field
            # form. Pre-fix this dropped tap_first entirely, leaving replay to rely on
            # whatever field happened to be first responder.
            rec_args: dict = {"text": rec_text}
            if redaction["redacted"]:
                rec_args["redaction"] = {"reason": redaction["reason"]}
                if redaction.get("secret_key"):
                    rec_args["secret_key"] = redaction["secret_key"]
            if tap_target is not None:
                rec_args["tap_first"] = tap_target
            if clear_first:
                rec_args["clear_first"] = True
            step_id = _record_act_step(s, "type_text", rec_args, pre_path)
        session.append_action(s, {
            "action": "type_text",
            "args": {"text": rec_text, "tap_first": tap_target, "clear_first": clear_first},
            "redaction": redaction,
            "backend": "wda",
            "at": _now(),
        })
        # a12 — device post-type observe must go through device code path so marks
        # remain in pixel space (list[dict] from annotate_device_screenshot).
        # Calling observe.observe() here would use Vision OCR and store Mark
        # dataclasses in points, causing F-008 coord-space flip.
        tool_observe({"session_id": s.session_id, "annotate": True})
        focused_field = _mark_attr(focused_mark, "stable_id") if focused_mark is not None else None
        resp: dict = {
            "ok": True,
            "chars": len(text),
            "injection_method": "wda",
            "dispatch_succeeded": True,
            "keyboard_visible": False,
            "focused_field": focused_field,
            "redacted": redaction["redacted"],
        }
        if step_id is not None:
            resp["step_id"] = step_id
        return resp

    if tap_target:
        sw, sh = _ensure_screenshot_dims(s)
        tx, ty, _, focused_mark = _resolve_target_xy(s, tap_target)
        act.tap(tx, ty, sw, sh, udid=s.device.udid)
        time.sleep(_KEYBOARD_SETTLE_SEC)

    # v0.3.0a3 — clear_first sends Cmd-A then delete BEFORE typing the new text.
    # Replaces the five-press_key idiom for resetting search fields. Done after
    # the focus tap so the field is the active first responder.
    if clear_first:
        if s.device.udid:
            try:
                hid_inject.chord(s.device.udid, "cmd", "a")
            except (OSError, subprocess.SubprocessError, RuntimeError) as e:
                raise errors.HIDUnavailableError(
                    f"clear_first cmd-a chord failed: {e}"
                ) from e
            try:
                act.press_key("delete", udid=s.device.udid)
            except (OSError, subprocess.SubprocessError, RuntimeError) as e:
                raise errors.KeyboardNotReadyError(
                    f"clear_first delete keypress failed: {e}"
                ) from e

    # Safety guard: the simulator path must never be reached on a device session.
    # If this assertion fires, a new code path is routing device sessions here.
    assert s.target == "simulator", (
        f"[F-009] simctl type_text path reached on target={s.target!r} "
        f"(session {s.session_id!r}). Route device type_text through wda.type_text()."
    )
    # INIT-2026-641 item 4.4 (D2): pre-type screenshot capture is now
    # unconditional (previously gated behind `if s.recorder`), so type_text
    # can offer the same verify_change guarantee tap has (item 4.3) even with
    # no recorder attached — the harder case, since nothing else in this path
    # captures a pre-action frame otherwise. New construction, not a default
    # flip: this observe did not run at all before in the no-recorder case.
    # A failed capture must not fail the actual typing: verify_change is a
    # diagnostic. annotate=False (item C): this frame is only ever compared
    # via SSIM, never shown to the agent as an annotated image.
    try:
        pre_obs = observe.observe(s.device.udid, s.workdir / "observations", annotate=False)
        pre_path = pre_obs.screenshot_path
    except Exception as exc:
        _log.debug("type_text.pre_observe_failed", extra={"error": str(exc)})
        pre_path = s.last_screenshot_path
    focus = redact.classify_focus(s.device.udid, s.device.name, s.device.os_version,
                                  allow_ax=_ax_routing_allowed(s))
    if focus["state"] == "none" and bool(arguments.get("require_focus", True)):
        # AX positively reports no focused text input: keystrokes would go
        # nowhere, and dispatch_succeeded=true would hide that.
        raise errors.SimdriveError(
            code="no_keyboard_focus",
            message=("No text field has keyboard focus, so nothing was typed. Tap the "
                     "field first (tap_first or tap_and_wait_keyboard). Pass "
                     "require_focus=false if the input is not an accessible text field."),
            details={"tap_first": tap_target},
        )
    rec_text, redaction = _typed_text_for_record(s, arguments, text, focus)
    before_len = ((focus.get("field") or {}).get("value_length") or 0)
    use_paste = focus["state"] == "secure" or bool(arguments.get("secret", False))
    if use_paste:
        act.paste_text(text, udid=s.device.udid)
        backend_used = "paste"
    else:
        act.type_text(text, udid=s.device.udid)
        backend_used = act._backend()  # capture which backend actually dispatched
    dispatch_succeeded = True  # only reached if the dispatch above didn't raise
    length_check = _check_landed_length(s, focus, before_len, len(text))
    s.last_action_at = _now()
    step_id = None
    if pre_path:
        # F#11: persist focus context (tap_first + clear_first) alongside text so
        # replay can faithfully reproduce a tap-then-type sequence on a multi-field
        # form. Pre-fix this dropped tap_first entirely, leaving replay to rely on
        # whatever field happened to be first responder.
        rec_args: dict = {"text": rec_text}
        if redaction["redacted"]:
            rec_args["redaction"] = {"reason": redaction["reason"]}
            if redaction.get("secret_key"):
                rec_args["secret_key"] = redaction["secret_key"]
        if tap_target is not None:
            rec_args["tap_first"] = tap_target
        if clear_first:
            rec_args["clear_first"] = True
        step_id = _record_act_step(s, "type_text", rec_args, pre_path)
    session.append_action(s, {
        "action": "type_text",
        "args": {"text": rec_text, "tap_first": tap_target, "clear_first": clear_first},
        "redaction": redaction,
        "focus": focus.get("state"),
        "at": _now(),
    })

    # Post-type observe so the caller can verify the field accepted focus without
    # having to chain an extra observe() call. Heuristic: keyboard chrome shows
    # well-known key labels OR a row of 1-2 char marks in the bottom 45% of the screen.
    # a12 — normalise to list[dict] so last_marks remains dict-shaped after this observe.
    # annotate=False (INIT-2026-641 item C): this call already ran unconditionally
    # purely to derive keyboard_visible; nothing here ever surfaced an
    # annotated_path, so drawing one wasted ~1.8s on every type_text call.
    post_obs = observe.observe(s.device.udid, s.workdir / "observations", annotate=False)
    s.last_screenshot_w = post_obs.screenshot_w
    s.last_screenshot_h = post_obs.screenshot_h
    s.last_screenshot_path = post_obs.screenshot_path
    if post_obs.marks:
        s.last_marks = [m.to_dict() for m in post_obs.marks]

    keyboard_chrome_words = {"return", "search", "go", "next", "done", "shift", "delete", "space"}
    keyboard_visible = False
    bottom_threshold = post_obs.screenshot_h * 0.55
    short_marks_in_bottom = 0
    # a12 — marks are now list[dict]; use dict key access instead of attribute access.
    for mk in post_obs.marks:
        t = (mk.text or "").strip().lower()
        if t in keyboard_chrome_words:
            keyboard_visible = True
            break
        if 1 <= len(t) <= 2 and mk.y > bottom_threshold:
            short_marks_in_bottom += 1
    # Two or more short-text marks in the bottom half → likely keyboard key row.
    if not keyboard_visible and short_marks_in_bottom >= 2:
        keyboard_visible = True

    focused_field = _mark_attr(focused_mark, "stable_id") if focused_mark is not None else None

    response = {
        "ok": True,
        "chars": len(text),
        # v0.3.0a3 — `injection_method` and `dispatch_succeeded` are the
        # reliable signals under HID. The legacy `keyboard_visible` /
        # `focused_field` heuristics stay because they're still useful on the
        # cliclick path (where the soft keyboard IS drawn) — but under HID the
        # keystrokes always land even though the soft keyboard isn't visible,
        # so don't trust the heuristic alone.
        "injection_method": backend_used,
        "dispatch_succeeded": dispatch_succeeded,
        "keyboard_visible": keyboard_visible,
        "focused_field": focused_field,
        "redacted": redaction["redacted"],
        "focus": focus.get("state"),
        "length_check": length_check,
    }
    if length_check.get("verified") is False and focus["state"] == "secure":
        # A secure field has no autocorrect, so a short count means dropped input.
        response["ok"] = False
        response["error"] = {
            "code": "typed_length_mismatch",
            "message": (f"Expected {length_check['expected']} characters in the secure "
                        f"field, AX reports {length_check['landed']}."),
        }
    # b4 — disambiguate the false-negative case b3 dogfood surfaced
    # (F-B3-011). When dispatch_succeeded but the post-type observe failed to
    # find keyboard chrome, the keyboard most likely auto-collapsed on commit
    # (instant-search fields, single-line accept-on-Return inputs). Surface a
    # structured reason so agents can disambiguate "dispatch failed silently"
    # from "dispatch succeeded; the keyboard just isn't there anymore" — the
    # latter does NOT require a retry.
    if dispatch_succeeded and not keyboard_visible:
        response["keyboard_visible_reason"] = (
            "dispatched_but_keyboard_not_detected_post_type — keystrokes landed "
            "(dispatch_succeeded=true); the absent keyboard chrome usually means "
            "the field auto-committed and dismissed (e.g. instant-search). "
            "Treat dispatch_succeeded as ground truth; do NOT retry on this signal."
        )
    if step_id is not None:
        response["step_id"] = step_id
    # INIT-2026-641 item 4.4 (D2): verify_change, same contract as tap's
    # (item 4.3) — default true, schema-declared, nested post_state. Reuses
    # the post-type observe above (already unconditional and already
    # refreshing s.last_marks) rather than running a second OCR pass.
    verify_change = bool(arguments.get("verify_change", True))
    if verify_change:
        ssim_val = _compute_ssim(pre_path, post_obs.screenshot_path)
        ssim_delta = round(1.0 - ssim_val, 4)
        response["post_state"] = {
            "marks": _compact_capped_marks(post_obs.marks),
            "screen_changed": ssim_delta > 0.05,
            "ssim_delta": float(ssim_delta),
            "screenshot_path": str(post_obs.screenshot_path),
        }
    return response


def tool_press_key(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    key = str(arguments["key"])
    pre_obs = observe.observe(s.device.udid, s.workdir / "observations") if s.recorder else None
    pre_path = pre_obs.screenshot_path if pre_obs else s.last_screenshot_path
    if s.target == "device":
        # Prefer the session-stored WdaClient so we reuse the open WDA session_id
        # established by session_start. A fresh client from _wda_client_for has
        # _session_id=None, causing wda_session_not_open on press_key (F-005).
        # press_key has no coordinates, so no px->pt conversion is needed.
        wda = s.wda_client or _wda_client_for(s.device.udid)
        wda.press_key(key)
    else:
        act.press_key(key, udid=s.device.udid)
    s.last_action_at = _now()
    step_id = None
    if pre_path:
        step_id = _record_act_step(s, "press_key", {"key": key}, pre_path)
    session.append_action(s, {"action": "press_key", "args": {"key": key}, "at": _now()})
    response = {"ok": True, "key": key}
    if step_id is not None:
        response["step_id"] = step_id
    return response


def tool_record_start(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    name = str(arguments["name"])
    tags = arguments.get("tags") or []
    if not isinstance(tags, list):
        raise errors.invalid_argument("tags", tags, "must be a list of strings")
    rec = recorder.start(s, name, tags=[str(t) for t in tags])
    return {"ok": True, "name": rec.name, "path": str(rec.root), "tags": list(rec.tags)}


def tool_record_stop(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    if s.recorder is None:
        return {"ok": False, "error": "not recording"}
    name = s.recorder.name
    step_count = len(s.recorder.steps)
    yaml_path = recorder.stop(s)
    return {"ok": True, "name": name, "steps": step_count, "yaml_path": str(yaml_path)}


def tool_replay(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    name = str(arguments["name"])
    on_drift = str(arguments.get("on_drift", "halt"))
    threshold = float(arguments.get("drift_threshold", 0.85))
    mask_regions = arguments.get("mask_regions")
    halt_on_state_mismatch = bool(arguments.get("halt_on_state_mismatch", True))
    retry_noop_taps = arguments.get("retry_noop_taps")
    if retry_noop_taps is not None:
        retry_noop_taps = bool(retry_noop_taps)
    return recorder.replay(name, s, on_drift=on_drift, drift_threshold=threshold,
                           mask_regions=mask_regions,
                           halt_on_state_mismatch=halt_on_state_mismatch,
                           retry_noop_taps=retry_noop_taps)


def tool_list_devices(arguments: dict) -> dict:
    """Enumerate real devices reachable via Apple devicectl + libimobiledevice.

    Args (all optional):
        compact: bool — when true, each device entry is just {udid, name, state,
            hid_supported}. Drops model / transport / last_seen / unavailable_reason
            and the top-level libimobiledevice_ready / missing_tools / hid_note
            fields. Lower token cost when the agent only needs to pick a device.
    """
    _entitlement_gate()
    from . import device
    from .wda import registry as wda_registry
    compact = bool(arguments.get("compact", False))
    ok, missing = device.libimobiledevice_available()
    devs = []
    err: dict | None = None
    try:
        for d in device.list_devices():
            # hid_supported: True when a WDA registry entry exists for this UDID
            # (i.e. `simdrive bootstrap-device` has been run and WDA is ready).
            # tap/swipe/type_text/press_key all route through WDA on real devices.
            reg = wda_registry.load(d.udid)
            if compact:
                devs.append({
                    "udid": d.udid,
                    "name": d.name,
                    "state": d.state,
                    "hid_supported": reg is not None,
                })
            else:
                devs.append({
                    "udid": d.udid,
                    "name": d.name,
                    "model": d.model,
                    "transport": d.transport,
                    "state": d.state,
                    "hid_supported": reg is not None,
                    "last_seen": d.last_seen,
                    "unavailable_reason": d.unavailable_reason,
                })
    except device.DeviceError as exc:
        err = {"code": "discovery_failed", "message": str(exc)}
    if compact:
        # Slim top-level payload too: skip the hid_note string + diagnostics.
        return {
            "ok": err is None,
            "devices": devs,
            "error": err,
        }
    return {
        "ok": err is None,
        "devices": devs,
        "libimobiledevice_ready": ok,
        "missing_tools": missing,
        "hid_note": (
            "Real-device tap/swipe/type require a bootstrapped WebDriverAgent "
            "(run `simdrive bootstrap-device` once per device). "
            "Devices showing hid_supported=true are ready to drive."
        ),
        "error": err,
    }


def tool_logs(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    lines = int(arguments.get("lines", 200))
    predicate = arguments.get("predicate")
    predicate_kind = str(arguments.get("predicate_kind", "nspredicate"))
    if predicate_kind not in ("nspredicate", "regex", "substring"):
        raise errors.invalid_argument(
            "predicate_kind", predicate_kind,
            "must be 'nspredicate', 'regex', or 'substring'",
        )
    # Default to 'info': `log show` drops .info records without --info, which is
    # the level most apps narrate at. 'default' is kept for noise-sensitive
    # callers; 'debug' is the firehose.
    level = str(arguments.get("level", "info"))
    if level not in sim.LOG_LEVELS:
        raise errors.invalid_argument(
            "level", level,
            f"must be one of {sorted(sim.LOG_LEVELS)}",
        )
    last = str(arguments.get("last", "30s"))
    try:
        sim._parse_log_window(last)
    except sim.SimError as exc:
        raise errors.invalid_argument("last", last, str(exc))
    if s.target == "device":
        from . import device
        try:
            # Device path: idevicesyslog does not speak NSPredicate.
            # When predicate_kind='nspredicate' on device, get_log_tail downgrades
            # to 'substring' and logs a one-time WARNING about the limitation.
            text = device.get_log_tail(
                s.device.udid,
                lines=lines,
                predicate=predicate,
                predicate_kind=predicate_kind,
            )
        except device.DeviceError as exc:
            # F-003: surface missing idevicesyslog as a structured error rather
            # than an unhandled exception, so the MCP caller gets a clean code.
            msg = str(exc)
            if "device_logs_unavailable" in msg:
                return {
                    "ok": False,
                    "error": {
                        "code": "device_logs_unavailable",
                        "message": (
                            "idevicesyslog not installed. "
                            "Recovery: brew install libimobiledevice"
                        ),
                    },
                }
            raise
    else:
        # Simulator path: NSPredicate is passed natively to `log show --predicate`.
        # regex/substring kinds are applied Python-side after capture.
        import re as _re
        raw_predicate = predicate
        post_filter_kind: str | None = None
        if predicate_kind in ("regex", "substring") and predicate:
            # Pass no predicate to log show; filter in Python after capture.
            raw_predicate = None
            post_filter_kind = predicate_kind
        text = sim.get_log_tail(
            s.device.udid, lines=lines, predicate=raw_predicate,
            level=level, last=last,
        )
        if post_filter_kind and predicate:
            raw_lines = [ln for ln in text.splitlines() if ln]
            if post_filter_kind == "regex":
                try:
                    pat = _re.compile(predicate)
                    raw_lines = [ln for ln in raw_lines if pat.search(ln)]
                except _re.error as exc:
                    return {
                        "ok": False,
                        "error": {
                            "code": "invalid_regex",
                            "message": f"Invalid regex predicate {predicate!r}: {exc}",
                        },
                    }
            else:
                raw_lines = [ln for ln in raw_lines if predicate in ln]
            text = "\n".join(raw_lines[-lines:])
    # Echo level/last so the agent can tell what noise floor and window produced
    # this payload — "the app logged nothing" and "we only looked at the last
    # 30 seconds of default-level records" are very different facts.
    session.append_action(s, {
        "action": "logs",
        "args": {"lines": lines, "predicate": predicate,
                 "predicate_kind": predicate_kind, "level": level, "last": last},
        "returned_lines": len(text.splitlines()),
        "at": _now(),
    })
    return {
        "ok": True,
        "lines": len(text.splitlines()),
        "logs": text,
        "level": level,
        "last": last,
    }


# --------------------- App preferences (NSUserDefaults) ----------------- #


def _resolve_prefs_bundle_id(s, arguments: dict) -> str:
    """Bundle id for a preferences call: explicit argument, else the session's app."""
    bid = arguments.get("bundle_id") or arguments.get("app_bundle_id") or s.app_bundle_id
    if not bid:
        raise errors.invalid_argument(
            "bundle_id", None,
            "no bundle_id on the session (session_start was called without "
            "app_bundle_id) and none provided in arguments",
        )
    return str(bid)


def _require_simulator(s, tool_name: str) -> None:
    if s.target == "device":
        raise errors.SimdriveError(
            code="not_supported_on_device",
            message=(
                f"{tool_name} is simulator-only — it reads the app container via "
                "`simctl get_app_container`, which has no real-device equivalent."
            ),
            details={"tool": tool_name, "target": s.target},
        )


def tool_app_defaults(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    _require_simulator(s, "app_defaults")
    bundle_id = _resolve_prefs_bundle_id(s, arguments)
    raw_keys = arguments.get("keys")
    if raw_keys is not None and not isinstance(raw_keys, list):
        raise errors.invalid_argument("keys", raw_keys, "must be an array of key names")
    keys = [str(k) for k in raw_keys] if raw_keys else None
    result = prefs.read_defaults(s.device.udid, bundle_id, keys=keys)
    s.last_action_at = _now()
    values = result.get("values") if isinstance(result, dict) else None
    session.append_action(s, {
        "action": "app_defaults",
        "args": {"bundle_id": bundle_id, "keys": keys},
        # Keys only: values read back can hold tokens.
        "returned_keys": sorted(values) if isinstance(values, dict) else None,
        "at": _now(),
    })
    return {"ok": True, "bundle_id": bundle_id, **result}


def tool_set_app_defaults(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    _require_simulator(s, "set_app_defaults")
    bundle_id = _resolve_prefs_bundle_id(s, arguments)
    values = arguments.get("values")
    if not isinstance(values, dict) or not values:
        raise errors.invalid_argument(
            "values", values, "must be a non-empty object of {key: value} pairs",
        )
    try:
        result = prefs.write_defaults(s.device.udid, bundle_id, values)
    except sim.SimError as exc:
        raise errors.invalid_argument("values", values, str(exc))
    s.last_action_at = _now()
    session.append_action(s, {
        "action": "set_app_defaults",
        "args": {"bundle_id": bundle_id, "values": session_record.mask_secret_values(values)},
        "at": _now(),
    })
    return {"ok": True, "bundle_id": bundle_id, **result}


# --------------------- Motion capture (animation evidence) -------------- #

# Below this measured frame rate a flicker verdict is not supportable: the
# screenshot-sampling fallback runs at ~1 fps, and you cannot resolve a
# several-Hz oscillation from a handful of samples. Refusing beats guessing.
_FLICKER_MIN_FPS = 4.0
_MOTION_DEFAULT_DURATION_MS = 2000
_LIVENESS_MAX_SECONDS = 60


def _parse_rect(raw, name: str):
    """Coerce an [x, y, w, h] / {x, y, w, h} rectangle, or None."""
    if raw is None:
        return None
    if isinstance(raw, dict):
        try:
            return (int(raw["x"]), int(raw["y"]), int(raw["w"]), int(raw["h"]))
        except (KeyError, TypeError, ValueError):
            raise errors.invalid_argument(name, raw, "must have integer x, y, w, h")
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            return tuple(int(v) for v in raw)  # type: ignore[return-value]
        except (TypeError, ValueError):
            raise errors.invalid_argument(name, raw, "must be four integers [x, y, w, h]")
    raise errors.invalid_argument(
        name, raw, "must be [x, y, w, h] or {x, y, w, h} in screenshot pixel coordinates",
    )


def _run_motion_capture(s, arguments: dict, duration_ms: int, roi=None) -> dict:
    """Shared capture path for capture_motion / detect_flicker / liveness_probe."""
    sw, sh = _ensure_screenshot_dims(s)
    fps = int(arguments.get("fps", 30))
    if fps < 1 or fps > 60:
        raise errors.invalid_argument("fps", fps, "must be between 1 and 60")
    masks = arguments.get("mask_regions")
    mask_rects = [_parse_rect(m, "mask_regions") for m in masks] if masks else None
    try:
        return motion.capture_motion(
            s.device.udid,
            s.workdir / "motion",
            duration_ms=duration_ms,
            fps=fps,
            roi=roi,
            mask_regions=mask_rects,
            source=str(arguments.get("source", "auto")),
            reference_size=(sw, sh),
        )
    except motion.MotionError as exc:
        raise errors.SimdriveError(
            code="motion_capture_failed", message=str(exc),
            details={"udid": s.device.udid, "duration_ms": duration_ms},
        )


def tool_capture_motion(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    _require_simulator(s, "capture_motion")
    duration_ms = int(arguments.get("duration_ms", _MOTION_DEFAULT_DURATION_MS))
    if duration_ms < 1 or duration_ms > motion._MAX_DURATION_MS:
        raise errors.invalid_argument(
            "duration_ms", duration_ms,
            f"must be between 1 and {motion._MAX_DURATION_MS}",
        )
    roi = _parse_rect(arguments.get("roi"), "roi")
    result = _run_motion_capture(s, arguments, duration_ms, roi=roi)
    s.last_action_at = _now()
    return {"ok": True, **result}


def tool_detect_flicker(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    _require_simulator(s, "detect_flicker")
    roi = _parse_rect(arguments.get("roi"), "roi")
    if roi is None:
        raise errors.invalid_argument(
            "roi", None,
            "detect_flicker requires an roi — a whole-screen delta is dominated by "
            "the status-bar clock and cannot isolate one oscillating control",
        )
    duration_ms = int(arguments.get("duration_ms", _MOTION_DEFAULT_DURATION_MS))
    if duration_ms < 1 or duration_ms > motion._MAX_DURATION_MS:
        raise errors.invalid_argument(
            "duration_ms", duration_ms,
            f"must be between 1 and {motion._MAX_DURATION_MS}",
        )
    analysis = _run_motion_capture(s, arguments, duration_ms, roi=roi)
    measured_fps = float(analysis.get("effective_fps") or 0.0)
    if measured_fps < _FLICKER_MIN_FPS:
        return {
            "ok": False,
            "error": {
                "code": "insufficient_frame_rate",
                "message": (
                    f"captured at {measured_fps} fps via '{analysis.get('source')}', below the "
                    f"{_FLICKER_MIN_FPS} fps needed to resolve a flicker. A verdict from this "
                    "sampling would not be trustworthy. Recovery: install ffmpeg "
                    "(`brew install ffmpeg`) so capture uses simctl recordVideo."
                ),
                "details": {
                    "effective_fps": measured_fps,
                    "source": analysis.get("source"),
                    "frames": analysis.get("frames"),
                },
            },
        }
    verdict = motion.flicker_verdict(analysis, duration_ms=duration_ms)
    s.last_action_at = _now()
    return {
        "ok": True,
        **verdict,
        "roi": list(roi),
        "frames": analysis["frames"],
        "effective_fps": measured_fps,
        "delta_series": analysis["delta_series"],
        "state_sequence": analysis["state_sequence"],
        "representative_frames": analysis["representative_frames"],
        "warnings": analysis["warnings"],
    }


def tool_liveness_probe(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    _require_simulator(s, "liveness_probe")
    seconds = int(arguments.get("seconds", 5))
    if seconds < 1 or seconds > _LIVENESS_MAX_SECONDS:
        raise errors.invalid_argument(
            "seconds", seconds, f"must be between 1 and {_LIVENESS_MAX_SECONDS}",
        )
    sw, sh = _ensure_screenshot_dims(s)
    # Default to the middle of the screen: a tap there lands on content on
    # essentially any screen and is unlikely to trigger navigation.
    x = int(arguments.get("x", sw // 2))
    y = int(arguments.get("y", sh // 2))

    tap_error = None
    try:
        act.tap(x, y, sw, sh, udid=s.device.udid)
    except Exception as exc:  # noqa: BLE001 — a failed tap is part of the verdict
        tap_error = str(exc)

    analysis = _run_motion_capture(s, arguments, seconds * 1000)
    responsive = motion.liveness_verdict(analysis)

    # Corroborate with CPU: a frozen UI at 100% CPU is a spin, at ~0% a deadlock.
    # The campaign established its freeze exactly this way, by hand.
    cpu_pct = None
    if s.app_bundle_id:
        try:
            cpu_pct = perf.snapshot(s.device.udid, s.app_bundle_id).get("cpu_pct")
        except Exception:  # noqa: BLE001 — corroboration is optional
            cpu_pct = None

    if responsive:
        verdict = "the UI changed in response to the touch"
    elif cpu_pct is not None and cpu_pct > 50.0:
        verdict = (
            f"no UI change after the touch while the app burns {cpu_pct}% CPU — "
            "consistent with a spin/busy-loop rather than an idle deadlock"
        )
    else:
        verdict = (
            "no UI change after the touch"
            + (f" and the app is near-idle at {cpu_pct}% CPU" if cpu_pct is not None else "")
            + " — consistent with a hang. Corroborate with `logs` silence over the same window."
        )

    s.last_action_at = _now()
    return {
        "ok": True,
        "responsive": responsive,
        "tapped": [x, y],
        "tap_error": tap_error,
        "seconds": seconds,
        "max_delta": analysis["max_delta"],
        "mean_delta": analysis["mean_delta"],
        "frames": analysis["frames"],
        "distinct_states": analysis["distinct_states"],
        "transitions": analysis["transitions"],
        "effective_fps": analysis["effective_fps"],
        "source": analysis["source"],
        "cpu_pct": cpu_pct,
        "verdict": verdict,
        "warnings": analysis["warnings"],
    }


# --------------------- Performance / diagnostics / robustness ----------- #


def _resolve_bundle_id(s, arguments: dict) -> str:
    bid = arguments.get("app_bundle_id") or s.app_bundle_id
    if not bid:
        raise errors.invalid_argument(
            "app_bundle_id", None,
            "no bundle_id on session and none provided in arguments",
        )
    return bid


def tool_perf(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    bundle_id = _resolve_bundle_id(s, arguments)
    snap = perf.snapshot(s.device.udid, bundle_id)
    if snap.get("pid") is None:
        raise errors.SimdriveError(
            code="app_not_running",
            message=f"no PID found for {bundle_id} on {s.device.udid}",
            details={"bundle_id": bundle_id, "udid": s.device.udid},
        )
    s.last_action_at = _now()
    return snap


def tool_perf_baseline(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    bundle_id = _resolve_bundle_id(s, arguments)
    label = str(arguments.get("label") or "default")
    snap = perf.snapshot(s.device.udid, bundle_id)
    if snap.get("pid") is None:
        raise errors.SimdriveError(
            code="app_not_running",
            message=f"no PID found for {bundle_id} — cannot capture baseline",
            details={"bundle_id": bundle_id, "udid": s.device.udid},
        )
    record = {"label": label, **snap}
    s.perf_baselines[label] = record
    return record


def tool_perf_compare(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    bundle_id = _resolve_bundle_id(s, arguments)
    label = str(arguments.get("label") or "default")
    baseline = s.perf_baselines.get(label)
    if baseline is None:
        raise errors.SimdriveError(
            code="no_baseline",
            message=f"no baseline labeled {label!r}; call perf_baseline first.",
            details={"label": label, "available": list(s.perf_baselines)},
        )
    current = perf.snapshot(s.device.udid, bundle_id)
    delta = {
        "cpu_pct": round(current["cpu_pct"] - baseline["cpu_pct"], 2),
        "memory_rss_mb": round(current["memory_rss_mb"] - baseline["memory_rss_mb"], 2),
        "threads": current["threads"] - baseline["threads"],
    }
    return {
        "baseline": baseline,
        "current": current,
        "delta": delta,
        "severity": perf.severity(delta),
    }


def tool_memory(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    bundle_id = _resolve_bundle_id(s, arguments)
    return perf.memory_detail(s.device.udid, bundle_id)


def tool_doctor(arguments: dict) -> dict:
    _entitlement_gate()
    return diagnostics.doctor()


def tool_app_state(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    bundle_id = _resolve_bundle_id(s, arguments)
    if s.target == "device":
        return diagnostics.app_state_device(s.device.udid, bundle_id)
    return diagnostics.app_state(s.device.udid, bundle_id)


def tool_apps(arguments: dict) -> dict:
    _entitlement_gate()
    udid = arguments.get("udid")
    target = "simulator"
    if not udid:
        sid = arguments.get("session_id")
        if not sid:
            raise errors.invalid_argument(
                "session_id|udid", None,
                "supply either session_id or a literal udid",
            )
        s = session.get(sid)
        udid = s.device.udid
        target = s.target
    if target == "device":
        return {"apps": diagnostics.list_apps_device(udid)}
    return {"apps": diagnostics.list_apps(udid)}


def tool_crashes(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    since = bool(arguments.get("since_session_start", True))
    since_ts = s.started_at if since else 0.0
    bundle_id = arguments.get("app_bundle_id") or s.app_bundle_id  # optional
    max_results = int(arguments.get("max", 10))
    crashes = diagnostics.list_crashes(
        since_ts=since_ts, bundle_id=bundle_id, max_results=max_results,
    )
    return {"crashes": crashes}


def tool_dismiss_first_launch_alerts(arguments: dict) -> dict:
    """Tap permission-alert buttons; re-observe after each tap and retry once.

    Why retry: ~1-in-4 alert taps on iOS 26 fall through to the underlying view
    because SpringBoard hands off alert ownership while the tap is in flight.
    Re-observing 200 ms post-tap and retrying when the alert text persists
    closes that window without inflating the no-alert path.
    """
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    if s.target == "device":
        raise errors.device_input_unavailable("dismiss_first_launch_alerts")
    choice = str(arguments.get("choice", "allow"))
    if choice not in ("allow", "deny"):
        raise errors.invalid_argument("choice", choice, "must be 'allow' or 'deny'")
    retries = int(arguments.get("retries", 1))

    dismissed = 0
    attempts = 0
    while True:
        obs = observe.observe(s.device.udid, s.workdir / "observations")
        s.last_screenshot_w = obs.screenshot_w
        s.last_screenshot_h = obs.screenshot_h
        s.last_screenshot_path = obs.screenshot_path
        if obs.marks:
            # a12 — normalise to list[dict] for last_marks consistency
            s.last_marks = [m.to_dict() for m in obs.marks]
        target_mark = robustness.alert_button_match(obs.marks, choice)
        if target_mark is None:
            break
        attempts += 1
        cx, cy = target_mark.center
        try:
            act.tap(cx, cy, obs.screenshot_w, obs.screenshot_h, udid=s.device.udid)
            dismissed += 1
        except Exception:
            pass
        time.sleep(_ALERT_DISMISS_INTERVAL_SEC)
        if attempts > retries:
            break
    s.last_action_at = _now()
    return {"ok": True, "dismissed": dismissed, "attempts": attempts}


def tool_pre_grant_permissions(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    bundle_id = _resolve_bundle_id(s, arguments)
    perms = arguments.get("permissions") or []
    if not isinstance(perms, list) or not perms:
        raise errors.invalid_argument("permissions", perms, "must be a non-empty list")
    return robustness.grant_permissions(s.device.udid, bundle_id, [str(p) for p in perms])


def tool_set_appearance(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    appearance = str(arguments.get("appearance", "light"))
    return robustness.set_appearance(s.device.udid, appearance)


def tool_dismiss_sheet(arguments: dict) -> dict:
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    sw, sh = _ensure_screenshot_dims(s)
    direction = str(arguments.get("direction", "down")).lower()
    if direction not in ("down", "up"):
        raise errors.invalid_argument(
            "direction", direction,
            "must be 'down' (default — drag from top toward bottom, dismisses iOS "
            "sheets and pull-to-refresh) or 'up' (drag from bottom toward top, "
            "dismisses ascending modals)",
        )
    x_mid = sw // 2
    # Geometry: 20% <-> 70% of screen height, centred horizontally. Direction
    # flips the endpoints; identical magnitude either way so the swipe velocity
    # is consistent.
    if direction == "down":
        y_start, y_end = int(sh * 0.2), int(sh * 0.7)
    else:
        y_start, y_end = int(sh * 0.7), int(sh * 0.2)

    if s.target == "device":
        # WDA swipe path (F-006): pixel coords -> logical points via scale.
        wda = s.wda_client or _wda_client_for(s.device.udid)
        scale = _session_scale(s, wda=wda)
        wda.swipe(
            float(x_mid) / scale, float(y_start) / scale,
            float(x_mid) / scale, float(y_end) / scale,
            300,
        )
    else:
        act.swipe(x_mid, y_start, x_mid, y_end, sw, sh, 300, udid=s.device.udid)
    s.last_action_at = _now()
    session.append_action(s, {
        "action": "dismiss_sheet",
        "args": {"direction": direction},
        "resolved": {"x": x_mid, "y_start": y_start, "y_end": y_end},
        "at": _now(),
    })
    return {"ok": True, "direction": direction}


def tool_list_replays(arguments: dict) -> dict:
    _entitlement_gate()
    return {"replays": robustness.list_replays(recorder.recordings_root())}


def tool_validate_replay(arguments: dict) -> dict:
    _entitlement_gate()
    name = str(arguments["name"])
    return robustness.validate_replay(recorder.recordings_root(), name)


def tool_lint_recordings(arguments: dict) -> dict:
    """Lint every recording under `path` (or recordings root). a9.1."""
    _entitlement_gate()
    path_arg = arguments.get("path")
    target = Path(path_arg) if path_arg else recorder.recordings_root()
    results = recorder.lint_recordings(target)
    fail_count = sum(1 for r in results if r.status == "fail")
    return {
        "results": [r.to_dict() for r in results],
        "ok": len(results) - fail_count,
        "fail": fail_count,
    }


def tool_migrate_recording(arguments: dict) -> dict:
    """Backfill a `requires:` block onto an existing recording. a9.1."""
    _entitlement_gate()
    name = str(arguments["name"])
    force = bool(arguments.get("force", False))
    dry_run = bool(arguments.get("dry_run", False))
    try:
        result = recorder.migrate_recording(name, force=force, dry_run=dry_run)
    except recorder.MigrationError as exc:
        return {"migrated": False, "error": str(exc)}
    return {
        "migrated": result.migrated,
        "reason": result.reason,
        "dry_run": result.dry_run,
        "text_mark_count": result.text_mark_count,
        "primary_button_label": result.primary_button_label,
        "backup_path": str(result.backup_path) if result.backup_path else None,
    }


# ─── v0.3.0a3 ─────────────────────────────────────────────────────────── #


def tool_version(arguments: dict) -> dict:
    """Report the loaded vs. on-disk simdrive version. Zero-arg.

    `drift=True` means the running MCP server is stale relative to what's on
    disk (after `pip install --upgrade simdrive` without restarting). The
    fix is to restart the agent host / MCP server so the new code is loaded.

    INIT-2026-641 Wave 0 additions (additive only; `drift` above keeps its
    original version-string meaning, unchanged): for an editable install,
    the version string alone cannot see a working tree that has drifted
    from origin/main with no version bump. These fields carry that signal:

      - `editable`: True when this is an editable install (`pip install -e .`)
      - `git_sha_loaded`: the git sha this process loaded its code from
      - `git_sha_disk`: the git sha currently checked out on disk
      - `git_sha_drift`: sha_loaded != sha_disk, or None if undeterminable
      - `git_commits_behind`: commits behind local knowledge of
        origin/main (0 means current, verified), or None if undeterminable
      - `working_tree_dirty`: uncommitted changes present, or None if
        undeterminable
      - `git_state_error`: None when every field above was determined;
        otherwise why not (no origin remote, no origin/main ref, not a git
        checkout, etc). An undeterminable state is NEVER reported as
        `git_commits_behind: 0` or `git_sha_drift: False` -- both stay
        None, with the reason named here.

    All of the above are None (with `editable: False`, `git_state_error:
    None`) for a normal, non-editable install: nothing new applies there,
    which is a legitimate "not applicable," not "could not determine."
    """
    _entitlement_gate()
    disk = _disk_version()
    git_state = _editable_install_git_state()

    if git_state is None:
        editable = False
        git_sha_disk = None
        working_tree_dirty = None
        git_commits_behind = None
        git_state_error = None
    else:
        editable = True
        git_sha_disk = git_state.get("git_sha_disk")
        working_tree_dirty = git_state.get("working_tree_dirty")
        git_commits_behind = git_state.get("git_commits_behind")
        git_state_error = git_state.get("git_state_error")

    if git_state_error is not None or git_sha_disk is None or _LOADED_GIT_SHA is None:
        git_sha_drift: bool | None = None
    else:
        git_sha_drift = git_sha_disk != _LOADED_GIT_SHA

    return {
        "version": _LOADED_VERSION,
        "loaded_at": _LOADED_AT,
        "disk_version": disk,
        "drift": (disk is not None and disk != _LOADED_VERSION),
        "editable": editable,
        "git_sha_loaded": _LOADED_GIT_SHA,
        "git_sha_disk": git_sha_disk,
        "git_sha_drift": git_sha_drift,
        "git_commits_behind": git_commits_behind,
        "working_tree_dirty": working_tree_dirty,
        "git_state_error": git_state_error,
    }


def tool_perform_accessibility_action(arguments: dict) -> dict:
    """Fire a UIAccessibilityCustomAction by name on the simulator (host AX)."""
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    if s.target != "simulator":
        raise errors.invalid_argument(
            "target", s.target, "perform_accessibility_action is simulator-only (host AX)"
        )
    name = str(arguments.get("name", "")).strip()
    if not name:
        raise errors.invalid_argument("name", arguments.get("name"), "custom action name is required")
    try:
        # Start the observer first so an announcement this action triggers is captured.
        ax.start_announcement_observer()
        result = ax.perform_action(
            s.device.name,
            name,
            identifier=arguments.get("identifier"),
            label=arguments.get("label"),
            os_version=s.device.os_version,
        )
    except ax.AXError as exc:
        raise errors.invalid_argument("name", name, str(exc)) from exc
    s.last_action_at = _now()
    session.append_action(s, {"action": "perform_accessibility_action", "args": dict(arguments),
                              "result": result, "at": _now()})
    return result


def tool_set_text(arguments: dict) -> dict:
    """Set a text field's value directly via host AX (sim-only).

    For fields HID `type_text` can't reach — e.g. `UIAlertController` prompts.
    """
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    if s.target != "simulator":
        raise errors.invalid_argument(
            "target", s.target, "set_text is simulator-only (host AX); use type_text on device"
        )
    text = arguments.get("text")
    if text is None:
        raise errors.invalid_argument("text", text, "text is required")
    try:
        result = ax.set_text(
            s.device.name,
            str(text),
            identifier=arguments.get("identifier"),
            label=arguments.get("label"),
            os_version=s.device.os_version,
        )
    except ax.AXError as exc:
        raise errors.invalid_argument("session_id", arguments["session_id"], str(exc)) from exc
    s.last_action_at = _now()
    focus = {"state": "secure" if result.get("secure") else "plain"}
    rec_text, redaction = _typed_text_for_record(s, arguments, str(text), focus)
    if redaction["redacted"] and "value" in result:
        result = {**result, "value": rec_text, "redacted": True}
    logged_args = {**{k: v for k, v in arguments.items() if k != "text"}, "text": rec_text}
    session.append_action(s, {"action": "set_text", "args": logged_args,
                              "result": result, "redaction": redaction, "at": _now()})
    return result


def tool_get_announcements(arguments: dict) -> dict:
    """Return VoiceOver announcements captured by the host AX observer (sim-only)."""
    _entitlement_gate()
    s = session.get(arguments["session_id"])
    if s.target != "simulator":
        raise errors.invalid_argument(
            "target", s.target, "get_announcements is simulator-only (host AX)"
        )
    app_pid = None
    if s.app_bundle_id:
        app_pid = ax.resolve_app_pid(s.device.udid, s.app_bundle_id)
    try:
        return ax.get_announcements(
            since_ts=arguments.get("since_ts"),
            timeout_s=float(arguments.get("timeout_s", 0.0)),
            app_pid=app_pid,
            clear=bool(arguments.get("clear", False)),
        )
    except ax.AXError as exc:
        raise errors.invalid_argument("session_id", arguments["session_id"], str(exc)) from exc


def tool_clear_field(arguments: dict) -> dict:
    """Clear a focused text field.

    On simulator: Cmd-A then delete via HID.
    On device: WDA active-element clear.

    If a `target` is given, tap it first to ensure the field has first-responder
    focus before the clear operation.
    """
    _entitlement_gate()
    from . import hid_inject
    s = session.get(arguments["session_id"])
    target = arguments.get("target")
    # Capture pre-state so the recorder can serialize a clear_field step with a
    # "before" screenshot. Without this, b3 dogfood reported that
    # clear_field calls were entirely absent from recording.yaml — F-B3-009.
    pre_path = s.last_screenshot_path

    if s.target == "device":
        # Prefer the session-stored WdaClient so we reuse the open WDA session_id
        # established by session_start. A fresh client from _wda_client_for has
        # _session_id=None, causing wda_session_not_open on clear_field (F-005).
        wda = s.wda_client or _wda_client_for(s.device.udid)
        if target:
            sw, sh = _ensure_screenshot_dims(s)
            tx, ty, _, _ = _resolve_target_xy(s, target)
            scale = _session_scale(s)  # px->pt for tap-to-focus; clear_field has no coords (F-006)
            wda.tap(float(tx) / scale, float(ty) / scale)
            time.sleep(_FOCUS_SETTLE_SEC)
        wda.clear_field()
        s.last_action_at = _now()
        clear_args: dict = {"target": target}
        step_id = None
        if pre_path:
            step_id = _record_act_step(s, "clear_field", clear_args, pre_path)
        session.append_action(s, {
            "action": "clear_field",
            "args": clear_args,
            "backend": "wda",
            "at": _now(),
        })
        resp: dict = {"ok": True, "cleared": True}
        if step_id is not None:
            resp["step_id"] = step_id
        return resp

    if target:
        sw, sh = _ensure_screenshot_dims(s)
        tx, ty, _, _ = _resolve_target_xy(s, target)
        act.tap(tx, ty, sw, sh, udid=s.device.udid)
        time.sleep(_FOCUS_SETTLE_SEC)
    cleared = False
    try:
        hid_inject.chord(s.device.udid, "cmd", "a")
        act.press_key("delete", udid=s.device.udid)
        cleared = True
    except (OSError, subprocess.SubprocessError, RuntimeError) as e:
        _log.warning(
            "clear_field.hid_failed",
            extra={"session_id": s.session_id, "cause": str(e)},
        )
        cleared = False
    s.last_action_at = _now()
    clear_args = {"target": target}
    step_id = None
    if pre_path and cleared:
        # Only record successful clears — a failed HID dispatch shouldn't pollute
        # the replay stream with a "clear" step that wasn't actually a clear.
        step_id = _record_act_step(s, "clear_field", clear_args, pre_path)
    session.append_action(s, {
        "action": "clear_field",
        "args": clear_args,
        "at": _now(),
    })
    response: dict = {"ok": cleared, "cleared": cleared}
    if step_id is not None:
        response["step_id"] = step_id
    return response


# ─── SimDrive 1.0 — Journey runner MCP tool ──────────────────────────── #


async def tool_run_journey(arguments: dict) -> dict:
    """Execute a YAML journey against a running session via MCP sampling.

    Requires a valid license (calls check_entitlement() — raises LicenseError
    when the license is absent/expired/invalid).

    Uses MCPSamplingLLMClient — the connected MCP client (Claude Code, Cline,
    etc.) provides the LLM and credentials via session.create_message().  The
    anthropic package is NOT required for this code path.

    Parameters
    ----------
    session_id:    Active session to drive.
    journey_path:  Absolute or relative path to the journey YAML file.
    persona_path:  Absolute or relative path to the persona YAML file.
    budget_override: Optional dict with any subset of {max_steps, max_seconds,
                     max_llm_calls} to override the journey's default budget.

    Returns RunResult.to_dict().
    """
    # License gate — raises LicenseError on expiry / invalid / not found.
    _entitlement_gate()

    from simdrive.journey.schema import load_journey
    from simdrive.journey.persona import load_persona
    from simdrive.journey.runner import run_journey
    from simdrive.journey.mcp_sampling_client import MCPSamplingLLMClient

    # Acquire the MCP session for sampling — required on the MCP path.
    mcp_session = _get_current_mcp_session()
    if mcp_session is None:
        raise errors.SimdriveError(
            code="mcp_sampling_unavailable",
            message=(
                "tool_run_journey via MCP requires a connected MCP client that "
                "supports sampling (e.g. Claude Code). For standalone use, run "
                "`simdrive run path/to/journey.yaml` after "
                "`pip install simdrive[claude]`."
            ),
            details={},
        )

    session_id = arguments["session_id"]
    s = session.get(session_id)

    journey_path = arguments["journey_path"]
    persona_path = arguments["persona_path"]
    budget_override = arguments.get("budget_override")

    journey = load_journey(journey_path)

    # Apply any budget overrides before running.
    if budget_override:
        for key in ("max_steps", "max_seconds", "max_llm_calls"):
            if key in budget_override:
                setattr(journey.budget, key, int(budget_override[key]))

    persona = load_persona(persona_path)
    llm_client = MCPSamplingLLMClient(mcp_session)

    result = await run_journey(
        journey=journey,
        persona=persona,
        session=s,
        llm_client=llm_client,
    )
    return result.to_dict()


def tool_load_journey(arguments: dict) -> dict:
    """Load and parse a journey YAML, return its data so the agent can drive primitives directly.

    Use case: the agent in your MCP host reads the journey definition, then
    drives each step using existing primitives (observe / tap / type_text / etc.)
    — no LLM call inside simdrive, no API key needed, no MCP sampling required.

    This replaces the former `run_journey` MCP tool which required
    `sampling/createMessage` support (not implemented in Claude Code and most
    MCP clients). The agent-first workflow is now:
      1. tool_load_journey → get journey goals + success_criteria + budget
      2. tool_session_start → get session_id
      3. tool_observe → see the screen
      4. tool_tap / tool_type_text / tool_swipe → interact
      5. Repeat until success_criteria are met or budget exhausted

    Parameters
    ----------
    path:         Absolute path to the journey YAML file.
    persona_path: Optional absolute path to the persona YAML file.

    Returns dict with:
      ok:       True
      journey:  name, goals, success_criteria (as dicts), budget, target, tags
      persona:  slug, name, role, technical_comfort, patience, goals (or null)
    """
    _entitlement_gate()
    from simdrive.journey.schema import load_journey

    path = arguments["path"]
    persona_path = arguments.get("persona_path")

    journey = load_journey(Path(path))

    journey_data: dict = {
        "name": journey.name,
        "persona": journey.persona,
        "target": journey.target,
        "goals": journey.goals,
        "success_criteria": [sc.model_dump() for sc in journey.success_criteria],
        "budget": journey.budget.model_dump(),
        "tags": journey.tags,
        "app_bundle_id": journey.app_bundle_id,
        "replay_id": journey.replay_id,
    }

    persona_data = None
    if persona_path:
        from simdrive.journey.persona import load_persona
        persona = load_persona(Path(persona_path))
        persona_data = {
            "slug": persona.slug,
            "name": persona.name,
            "role": persona.role,
            "technical_comfort": persona.technical_comfort,
            "patience": persona.patience,
            "goals": persona.goals,
            "frustrations": persona.frustrations,
            "locale": persona.locale,
        }

    return {
        "ok": True,
        "journey": journey_data,
        "persona": persona_data,
    }


# ----------------------------- MCP wiring ------------------------------- #

# INIT-2026-641 item 4.2 (D4) — schema-to-handler sync guard.
#
# The concrete drift this closes: observe.py's compact/confidence_floor/
# mark_limit/capture_observability parameters were implemented, tested, and
# wired into tool_observe's own body, but never added to observe's advertised
# inputSchema, so no agent reading the tool description could discover them.
# The same defect independently affected tap's verify_change. Both are one
# instance of a general defect class: nothing checked that a handler's
# actually-accepted arguments were a subset of what the schema advertised.
# This is that check, generalized to every tool in _TOOLS so the class stays
# closed rather than being re-fixed one parameter at a time.
_ARG_GET_RE = re.compile(r'arguments\.get\(\s*[\'"]([A-Za-z_][A-Za-z0-9_]*)[\'"]')
_ARG_ITEM_RE = re.compile(r'arguments\[\s*[\'"]([A-Za-z_][A-Za-z0-9_]*)[\'"]\s*\]')

# Tool name -> set of param names a handler is known to accept but that are
# deliberately not advertised in the schema (e.g. an internal/legacy alias).
# Empty by design: every currently-known case has been fixed by declaring the
# parameter, not by exempting it. Keep this empty unless a future case has a
# genuine reason to stay hidden, and say why in a comment next to the entry.
_SCHEMA_SYNC_EXEMPT: dict[str, set[str]] = {}


def _handler_accepted_params(handler) -> set[str]:
    """Every parameter name `handler` reads directly off its own `arguments`
    dict, found by regex over the handler's own source.

    This mirrors the pattern every handler in this module uses: a single
    `arguments: dict` parameter read via `arguments.get("name", ...)` or
    `arguments["name"]`. It deliberately does NOT follow calls into helper
    functions that take a differently-named parameter (e.g. `_resolve_target_xy`'s
    `args`) — the guarantee this check enforces is specifically about what a
    handler reads off the top-level `arguments` object the MCP dispatch hands
    it, which is exactly the surface a schema is supposed to describe.
    """
    src = inspect.getsource(handler)
    return set(_ARG_GET_RE.findall(src)) | set(_ARG_ITEM_RE.findall(src))


def _schema_declared_params(tool: dict) -> set[str]:
    return set((tool.get("inputSchema") or {}).get("properties", {}).keys())


def _schema_handler_undeclared(tool: dict) -> set[str]:
    """Params `tool["handler"]` accepts that `tool["inputSchema"]` does not
    advertise, minus any documented exemption for that tool name.
    """
    accepted = _handler_accepted_params(tool["handler"])
    declared = _schema_declared_params(tool)
    exempt = _SCHEMA_SYNC_EXEMPT.get(tool.get("name", ""), set())
    return accepted - declared - exempt


# Tool name → (handler, json schema for arguments, description)
_TOOLS: list[dict] = [
    {
        "name": "session_start",
        "description": (
            "(sim + device) Boot/find an iOS simulator (or attach to a real device), optionally "
            "launch an app, and start a simdrive session. Returns session_id.\n\n"
            "When app_bundle_id is provided and verify_launch is True (default), simdrive polls "
            "app_state for up to 3000 ms (10x300 ms) after launch — long enough to cover SwiftUI "
            "cold-start + first-launch onboarding. The settle budget is env-tunable via "
            "SIMDRIVE_VERIFY_LAUNCH_BUDGET_MS (default 3000, clamped to [500, 15000]). "
            "Crash declaration requires TWO consecutive 'not-running' polls — a single launchctl "
            "flake never trips the verdict. If the app reaches foreground (sim) / running (device) "
            "state='active' is returned; if two consecutive polls show not-running, "
            "state='launched_then_exited' is returned along with crash_report_path (most recent .ips "
            "matching the bundle, sim only) and a recovery hint. On device, verification falls back "
            "to 'active' with a verification_available=False warning if devicectl's process list is "
            "unavailable. The response ALWAYS includes 'crash_report_path' and 'recovery' keys "
            "(None on success) so clients can assume the schema. Pass verify_launch=False to skip "
            "the poll (legacy fire-and-forget)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "launch_args": {"type": "array", "items": {"type": "string"}, "description": "Simulator only. Arguments passed to the app at launch (e.g. [\"-UITestMode\", \"YES\"]). Recorded in session.json."},
                "env": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Simulator only. Environment variables for the app (passed as SIMCTL_CHILD_<NAME>). Recorded in session.json; values under secret-looking names are masked there."},
                "seed": {"type": "object", "description": "Simulator only. NSUserDefaults {key: value} written into the app's preferences before launch (the app is terminated first). Every key must verify on disk or session_start fails with seed_unverified."},
                "target": {"type": "string", "enum": ["simulator", "device"], "default": "simulator", "description": "'simulator' (default) or 'device' for a real iPhone/iPad. Real-device sessions support observe, logs, app lifecycle, and (after `simdrive bootstrap-device`) tap/swipe/type_text/press_key via WebDriverAgent."},
                "device": {"type": "string", "description": "Device name, e.g. 'iPhone 17 Pro'. Optional if a sim is already booted. Alias: 'device_name'."},
                "device_name": {"type": "string", "description": "Alias for 'device'. Accepted by the handler but missing from this schema until INIT-2026-641 item 4.2, so no agent could discover it."},
                "os_version": {"type": "string", "description": "iOS version, e.g. '26.3'. Optional."},
                "udid": {"type": "string", "description": "Simulator UDID, or coredevice UUID when target='device'. Alias: 'device_udid'."},
                "device_udid": {"type": "string", "description": "Alias for 'udid'. Coredevice UUID for real-device sessions (target='device')."},
                "app_bundle_id": {"type": "string", "description": "Optional bundle id to launch after boot, e.g. 'com.apple.Preferences'."},
                "replace_existing": {"type": "boolean", "default": False, "description": "When True, end any existing session for the same UDID before starting a new one (app stays foreground). Avoids the 'session already active' error on reconnect."},
                "verify_launch": {"type": "boolean", "default": True, "description": "When True (default) and app_bundle_id is provided, poll app_state up to 10x300 ms (3000 ms total, tunable via SIMDRIVE_VERIFY_LAUNCH_BUDGET_MS env var, clamped to [500, 15000]) after launch. Requires TWO consecutive not-running polls to declare a crash — single launchctl flakes never trip the verdict. If the app never reaches foreground, return state='launched_then_exited' with crash_report_path and recovery hint instead of misleadingly returning state='active' for a crashed process. On device (target='device'), uses devicectl's process list and falls back to state='active' with a verification_available=False warning when the process list is unavailable. Pass False to skip the poll (legacy fire-and-forget)."},
            },
        },
        "handler": tool_session_start,
    },
    {
        "name": "relaunch",
        "description": (
            "(sim only) Terminate and relaunch the session's app, optionally with new "
            "launch_args, env, or a defaults seed applied before launch. Omitted "
            "launch_args/env reuse the session's previous ones. Verifies the launch like "
            "session_start, clears the cached marks (call observe next), and appends the "
            "launch to session.json `launches`."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "launch_args": {"type": "array", "items": {"type": "string"}, "description": "Arguments for the new launch; omit to reuse the previous ones."},
                "env": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Environment for the new launch; omit to reuse the previous one."},
                "seed": {"type": "object", "description": "NSUserDefaults {key: value} to write before the launch."},
                "verify_launch": {"type": "boolean", "default": True},
            },
        },
        "handler": tool_relaunch,
    },
    {
        "name": "session_end",
        "description": "(sim + device) End a simdrive session. Optionally terminate the launched app. Sim stays booted.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "terminate_app": {"type": "boolean", "default": True},
            },
        },
        "handler": tool_session_end,
    },
    {
        "name": "session_status",
        "description": "(sim + device) Return state of a session, or all sessions if session_id is omitted.",
        "inputSchema": {
            "type": "object",
            "properties": {"session_id": {"type": "string"}},
        },
        "handler": tool_session_status,
    },
    {
        "name": "observe",
        "description": (
            "(sim + device) Capture screenshot + numbered marks of all detected text/UI regions. "
            "Returns: screenshot_path (raw PNG), annotated_path (PNG with red numbered "
            "boxes drawn over each mark), marks (id, bbox, center, text). The agent can "
            "either look at the annotated image and tap by mark id/text, or look at the "
            "raw screenshot and tap by pixel coords. Set annotate=false to skip the SoM "
            "pass and get a faster, raw-only observation. Token-efficiency knobs "
            "compact/confidence_floor/mark_limit trim the marks payload for dense "
            "screens; capture_observability adds a debug breadcrumb per returned mark. "
            "On a single-simulator session, marks are AX-primary: each mark's `source` "
            "field is \"ax\" (ground truth from the app's own accessibility tree — real "
            "role, real enabled state, real control rect) or \"ocr\" (Vision text "
            "detection — no role/enabled, glyph-only bbox). The top-level "
            "`resolution_method` (\"ax\"/\"ax_reactivated\"/\"ocr\") and `degraded` "
            "fields report which path actually produced this observation — check them "
            "rather than assuming AX ran; a multi-simulator session or a headless sim "
            "always reports resolution_method=\"ocr\"."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "annotate": {"type": "boolean", "default": True, "description": "Run Set-of-Mark detection + annotation."},
                "capture_logs": {"type": "boolean", "default": False, "description": "Include a tail of recent simulator logs."},
                "log_lines": {"type": "integer", "default": 50},
                "log_predicate": {"type": "string", "description": "Optional NSPredicate to filter logs."},
                "allow_ax": {"type": "boolean", "default": True, "description": "Default true. Pass false to force the OCR view of the screen. AX-primary perception is ground truth where the app exposes its tree, but on some content-dense screens the tree yields only a few container marks while OCR resolves every visible label — if `marks` looks implausibly short for what is on screen, re-observe with allow_ax=false and compare. This can only narrow to OCR: a multi-simulator or headless session already reports resolution_method=\"ocr\" and passing true will not re-enable AX."},
                "include_screenshot_b64": {"type": "boolean", "default": False, "description": "Inline the PNG as base64 in the response. Off by default — the payload overflows the MCP token budget. Read screenshot_path from disk instead."},
                "compact": {"type": "boolean", "default": False, "description": "Emit the slim 7-key mark dict (id, stable_id, text, center, bbox, confidence_band, english_like) instead of the full diagnostic dict. Roughly 1.7x smaller on the wire (bbox/center/text are identical in both shapes, so most bytes are shared)."},
                "confidence_floor": {"type": "string", "enum": ["low", "med", "medium", "high"], "description": "Drop marks whose confidence_band ranks below this floor before returning. Default keeps every band."},
                "mark_limit": {"type": "integer", "description": "Cap the returned mark list to the top-N by (confidence_band, area), applied after confidence_floor. Default keeps every mark."},
                "capture_observability": {"type": "boolean", "default": False, "description": "Include a `_observability` array, one entry per returned mark, with the raw confidence, dictionary-check outcome, and reasoning behind its confidence_band — useful for debugging an unexpectedly low band. Default off."},
            },
        },
        "handler": tool_observe,
    },
    {
        "name": "tap",
        "description": (
            "(sim + device) Tap a target. Supply ONE of: {x, y} (screenshot pixel coords), "
            "{mark: <id>} (mark id from latest observe — reshuffles per observe), "
            "{stable_id: <hash>} (stable across observes; preferred for replay), "
            "{stable_id_loose: <hash>} (coarser 60px bucket — tolerates layout drift "
            "that escapes the tight 20px stable_id), or "
            "{text: \"...\"} (best-match against the last observe's marks; "
            "exact > prefix > substring). "
            "Response includes `tapped_mark` (stable_id + text echo) when a mark "
            "target resolved, and optional `settle_ms` waits before returning. "
            "When {text} matches >1 marks at the winning precedence tier (e.g. a "
            "screen title and a button both reading 'Sign In'), returns error "
            "`ambiguous_text_target` with `details.candidates` (up to 5; each "
            "carries stable_id, mark, bbox, confidence, text, position_hint) — "
            "re-call with stable_id, mark, or x/y to disambiguate. Single exact "
            "match still resolves even when other prefix/substring matches exist. "
            "verify_change defaults to true: the response carries a `post_state` "
            "key with a fresh compact marks array (capped at 20), screen_changed, "
            "ssim_delta, and screenshot_path, captured after settle_ms. Pass "
            "verify_change=false to skip this and get the bare tap response."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "allow_reveal": {"type": "boolean", "default": False, "description": "Allow a tap on a Show/Reveal control next to a secure field. Refused by default (error `reveal_refused`) because a revealed secret is plain text on screen and is no longer masked in screenshots."},
                "session_id": {"type": "string"},
                "x": {"type": "integer", "description": "Pixel x (paired with y)."},
                "y": {"type": "integer", "description": "Pixel y (paired with x)."},
                "mark": {"type": "integer", "description": "Mark id from the latest observe (reshuffles every observe)."},
                "stable_id": {"type": "string", "description": "Stable mark hash (text + 20px bucketed position) — survives reshuffling."},
                "stable_id_loose": {"type": "string", "description": "Coarser stable hash (text + 60px bucketed position) — tolerates >3px layout drift that breaks the tight stable_id."},
                "text": {"type": "string", "description": "Match a mark by visible text (exact > prefix > substring)."},
                "settle_ms": {"type": "integer", "description": "Sleep this many ms after the tap before returning. Useful for animations. Default 0.", "default": 0},
                "verify_change": {"type": "boolean", "default": True, "description": "Default true. Capture a post-tap screenshot, compare it against the pre-tap frame via SSIM, and return `post_state` {marks (compact, capped at 20), screen_changed, ssim_delta, screenshot_path}. Reuses whichever post-action OCR pass already ran rather than paying for a second one. Pass false to skip."},
            },
        },
        "handler": tool_tap,
    },
    {
        "name": "perform_accessibility_action",
        "description": (
            "(sim only) Fire a UIAccessibilityCustomAction by name — the actions a "
            "VoiceOver user reaches via the rotor (e.g. 'Read summary', 'Next page', "
            "'Toggle toolbar'), invisible to tap/observe. Host-AX: requires macOS "
            "Accessibility permission and the target sim's window on-screen (auto-raised). "
            "Searches the whole target window for the carrier (the action often sits on a "
            "deep child with no label), or scope with `identifier`/`label`. To assert a "
            "resulting announcement, read the clock, call this, then get_announcements with "
            "since_ts. Returns {ok, action} or {ok:false, error, available_actions?}."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "name"],
            "properties": {
                "session_id": {"type": "string"},
                "name": {"type": "string", "description": "Custom action label, e.g. 'Read summary'."},
                "identifier": {"type": "string", "description": "Optional accessibilityIdentifier of the carrier (or an ancestor) to scope the search."},
                "label": {"type": "string", "description": "Optional accessibility label substring to scope the search."},
            },
        },
        "handler": tool_perform_accessibility_action,
    },
    {
        "name": "set_text",
        "description": (
            "(sim only) Set a text field's value directly via the host Accessibility "
            "API — for fields that HID `type_text` can't reach, notably "
            "UIAlertController prompts (e.g. a 'Go to Page' dialog). Targets the field "
            "by `identifier`/`label`, else the first editable field in the window "
            "(which is the alert's field when a prompt is up). Returns {ok, value}. "
            "WORKS for UIKit fields (incl. UIAlertController). DOES NOT reliably commit "
            "a SwiftUI `SecureField`/`TextField` `@State` binding: set_text writes the "
            "AX value, which the field may DISPLAY while the @State stays empty, so the "
            "app never sees the input. For SwiftUI @State-bound fields, tap the field "
            "and use `type_text` (HID keystrokes) instead."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "text"],
            "properties": {
                "secret": {"type": "boolean", "default": False, "description": "Store the typed value as <REDACTED:length=N> in actions.jsonl and recordings. Applied automatically when the focused field is a secure field or cannot be classified."},
                "secret_key": {"type": "string", "description": "Name for a redacted value; replay fills it from SIMDRIVE_REPLAY_SECRET_<KEY>. Defaults to the field's accessibility identifier, else DEFAULT."},
                "session_id": {"type": "string"},
                "text": {"type": "string", "description": "Text to set into the field."},
                "identifier": {"type": "string", "description": "Optional accessibilityIdentifier of the target field."},
                "label": {"type": "string", "description": "Optional accessibility label/description of the target field."},
            },
        },
        "handler": tool_set_text,
    },
    {
        "name": "get_announcements",
        "description": (
            "(sim only) Return VoiceOver announcements (UIAccessibility.post(.announcement)) "
            "captured by the host-AX observer — invisible to OCR/screenshots. Pass `since_ts` "
            "(epoch seconds, read BEFORE the triggering action) to scope to new announcements, "
            "and `timeout_s` to wait for one to arrive. Announcements are softly scoped to the "
            "app-under-test's pid when resolvable (falls back to unscoped so async posts whose "
            "AX-attributed pid differs aren't dropped). Each item is {text, priority, pid, ts}. "
            "Returns {announcements, count, app_pid, pid_scoped}."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "since_ts": {"type": "number", "description": "Only return announcements newer than this epoch time."},
                "timeout_s": {"type": "number", "description": "Block up to this long waiting for a matching announcement. Default 0.", "default": 0},
                "clear": {"type": "boolean", "description": "Drain the buffer after reading. Default false.", "default": False},
            },
        },
        "handler": tool_get_announcements,
    },
    {
        "name": "tap_and_wait_keyboard",
        "description": (
            "(sim + device) Atomic composite: tap a target, wait for the keyboard "
            "to slide up, then observe the result. Use when you need to focus a "
            "text field and confirm the keyboard appeared BEFORE sending keystrokes "
            "via type_text. Returns the tap response plus a `post_state` key with "
            "the post-tap observation (marks, screenshot_path). Saves ~2 round-trips "
            "vs chaining tap + sleep + observe manually. Always waits at least the "
            "keyboard settle time before observing, even if settle_ms is passed or "
            "omitted."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "allow_reveal": {"type": "boolean", "default": False, "description": "Allow a tap on a Show/Reveal control next to a secure field. Refused by default (error `reveal_refused`) because a revealed secret is plain text on screen and is no longer masked in screenshots."},
                "session_id": {"type": "string"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "mark": {"type": "integer"},
                "stable_id": {"type": "string"},
                "stable_id_loose": {"type": "string"},
                "text": {"type": "string"},
                "annotate": {"type": "boolean", "description": "Whether the post-tap observe annotates marks. Default true.", "default": True},
                "settle_ms": {"type": "integer", "description": "Extra settle time in ms before the underlying tap's own post-action capture, on top of the built-in keyboard settle (whichever is larger wins). Default 0."},
            },
        },
        "handler": tool_tap_and_wait_keyboard,
    },
    {
        "name": "swipe",
        "description": (
            "(sim + device) Drag between two points. Supply EITHER {x1,y1,x2,y2} pixel coords OR "
            "{from: <target>, to: <target>} where each target is {x,y} | {mark} | {text}."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "x1": {"type": "integer"},
                "y1": {"type": "integer"},
                "x2": {"type": "integer"},
                "y2": {"type": "integer"},
                "from": {"type": "object", "description": "Start target: {x,y}, {mark}, or {text}."},
                "to": {"type": "object", "description": "End target: {x,y}, {mark}, or {text}."},
                "duration_ms": {"type": "integer", "default": 300},
                "settle_ms": {"type": "integer", "description": "Sleep this many ms after the swipe before returning. Useful for scroll/animation settle. Default 0.", "default": 0},
            },
        },
        "handler": tool_swipe,
    },
    {
        "name": "type_text",
        "description": (
            "(sim + device) Send text via the keyboard. If tap_first is given (a target dict), tap "
            "that target first to focus a field, then type. If clear_first=true, send "
            "Cmd-A + delete after focusing and before typing — convenient for resetting "
            "search fields. Returns ok, chars, injection_method ('hid' or 'cliclick' — "
            "the backend that actually dispatched), dispatch_succeeded (True when the "
            "keystrokes landed; reliable signal under HID where the soft keyboard isn't "
            "drawn), keyboard_visible (heuristic from a post-type observe; useful on the "
            "cliclick path), and focused_field (the stable_id of the tap_first target "
            "when one was supplied and resolved via mark/stable_id/text, else null). "
            "On the simulator path, verify_change defaults to true: the response also "
            "carries a `post_state` key with a fresh compact marks array (capped at 20), "
            "screen_changed, ssim_delta, and screenshot_path, reusing the same post-type "
            "observation keyboard_visible is derived from. Pass verify_change=false to "
            "skip it. Secret redaction is on by default: when the focused field is "
            "secure, cannot be classified, or secret=true, the value is stored as "
            "<REDACTED:length=N> and the response says redacted=true. A secure (or "
            "secret=true) value is pasted rather than keyed, and the pasteboard is "
            "cleared afterwards. `length_check` reports the character count AX reads "
            "back; a short count in a secure field returns ok=false with "
            "`typed_length_mismatch`."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "text"],
            "properties": {
                "require_focus": {"type": "boolean", "default": True, "description": "Simulator path. Default true: when host AX reports that no text field has focus, return error `no_keyboard_focus` before sending anything. Pass false for inputs that are not accessible text fields."},
                "secret": {"type": "boolean", "default": False, "description": "Store the typed value as <REDACTED:length=N> in actions.jsonl and recordings. Applied automatically when the focused field is a secure field or cannot be classified."},
                "secret_key": {"type": "string", "description": "Name for a redacted value; replay fills it from SIMDRIVE_REPLAY_SECRET_<KEY>. Defaults to the field's accessibility identifier, else DEFAULT."},
                "session_id": {"type": "string"},
                "text": {"type": "string"},
                "tap_first": {"type": "object", "description": "Optional focus target: {x,y}, {mark}, or {text}."},
                "clear_first": {
                    "type": "boolean",
                    "default": False,
                    "description": "Send Cmd-A + delete after focusing (and before typing) to clear the field.",
                },
                "verify_change": {"type": "boolean", "default": True, "description": "Simulator path only. Default true. Returns `post_state` {marks (compact, capped at 20), screen_changed, ssim_delta, screenshot_path} built from the same post-type observation keyboard_visible already uses. Pass false to skip."},
            },
        },
        "handler": tool_type_text,
    },
    {
        "name": "press_key",
        "description": "(sim + device) Press a hardware/special key. Supported: home, lock, shake, siri, return, tab, escape, space, delete, arrow-up/down/left/right.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "key"],
            "properties": {
                "session_id": {"type": "string"},
                "key": {"type": "string"},
            },
        },
        "handler": tool_press_key,
    },
    {
        "name": "record_start",
        "description": "(sim + device) Begin recording every act-tool call (with screenshots) under name. Stops via record_stop. Works on both simulator and real-device sessions. Device recordings include a target='device' discriminator in the YAML.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "name"],
            "properties": {
                "session_id": {"type": "string"},
                "name": {"type": "string"},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of free-form tags persisted into the recording's metadata.",
                },
            },
        },
        "handler": tool_record_start,
    },
    {
        "name": "record_stop",
        "description": "(sim + device) Finalize the active recording and write recording.yaml. Returns yaml_path + step count. Works on both simulator and real-device sessions.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {"session_id": {"type": "string"}},
        },
        "handler": tool_record_stop,
    },
    {
        "name": "replay",
        "description": (
            "(sim + device) Replay a recorded session by name. Works on both simulator "
            "and real-device sessions (a13). "
            "on_drift halt|warn|force; "
            "drift_threshold: default 0.85 for sim, 0.80 for device (slightly looser for "
            "hardware rendering variation). Pass explicitly to override. "
            "Pass mask_regions to exclude noisy areas (e.g. status-bar clock) from the "
            "similarity compute. When omitted, falls back to the recording's own ssim_masks. "
            "halt_on_state_mismatch (a9.0, default true) verifies the recorded "
            "requires: block before step 1 and halts with halt_reason="
            "'state_contract_mismatch' on failure. Set false to proceed with a warning. "
            "a13: also checks marks-count drift per step (50% drop halts when on_drift=halt). "
            "After the final step the live screen is compared against that step's recorded "
            "POST-state and reported as `final_state`, halting with halt_reason='outcome_drift' "
            "— without it a recording whose payload IS its last action passes no matter what "
            "the action did. A recording's final_expect strings are checked against the final "
            "screen; a miss halts with 'final_expect_failed', or 'final_expect_ocr_uncertain' "
            "when OCR read something nearly identical (evidence in `final_expect`). A crash "
            "during the run halts with 'crash_detected' (or 'app_exited' if the app vanished "
            "with no report) on every halt path, with `crash_after_step`. retry_noop_taps (default off, or per-recording via "
            "replay_policy.retry_noop_taps) re-sends a tap the UI provably ignored, which is "
            "common on freshly-presented SwiftUI menus; leave it off for flows with "
            "non-idempotent taps (Borrow, Return, Sign in) where a slow request is "
            "indistinguishable from a swallowed tap."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "name"],
            "properties": {
                "session_id": {"type": "string"},
                "name": {"type": "string"},
                "on_drift": {"type": "string", "enum": ["halt", "warn", "force"], "default": "halt"},
                "drift_threshold": {"type": "number", "default": 0.85},
                "halt_on_state_mismatch": {"type": "boolean", "default": True},
                "retry_noop_taps": {"type": "boolean", "description": "Re-dispatch a tap the UI ignored (screen unchanged after the tap and after a grace re-check, where the capture recorded a change). Off by default: a slow non-idempotent tap looks the same and would be double-submitted. Recordings can opt in via replay_policy.retry_noop_taps."},
                "mask_regions": {
                    "type": "array",
                    "description": "Rectangles to blank in both screenshots before similarity. Each entry is [x, y, w, h] OR {x, y, w, h}.",
                    "items": {
                        "oneOf": [
                            {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
                            {
                                "type": "object",
                                "required": ["x", "y", "w", "h"],
                                "properties": {
                                    "x": {"type": "integer"},
                                    "y": {"type": "integer"},
                                    "w": {"type": "integer"},
                                    "h": {"type": "integer"},
                                    "label": {"type": "string"},
                                },
                            },
                        ]
                    },
                },
            },
        },
        "handler": tool_replay,
    },
    {
        "name": "list_devices",
        "description": (
            "(device only) Enumerate real iPhones/iPads paired with this Mac. Use the returned "
            "udid in session_start({target: 'device', udid: ...}) to attach. "
            "Devices with hid_supported=true have a bootstrapped WebDriverAgent "
            "and support tap/swipe/type_text/press_key. Run "
            "`simdrive bootstrap-device <udid>` once to enable HID on a device. "
            "Pass compact=true to slim per-device entries to {udid, name, state, "
            "hid_supported} — useful when you only need to pick one to attach to."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "compact": {"type": "boolean", "default": False,
                            "description": "Slim per-device entries + drop diagnostic top-level fields."},
            },
        },
        "handler": tool_list_devices,
    },
    {
        "name": "logs",
        "description": (
            "(sim + device) Tail iOS logs. On simulator: uses `log show` "
            "(NSPredicate supported natively). "
            "IMPORTANT: `log show` hides .info and .debug records unless asked for them, "
            "and most apps narrate at .info — so `level` defaults to 'info' here. "
            "Set level='debug' only when you need it: it is a firehose. "
            "`last` sets the capture window ('30s', '5m', '2h'); `lines` slices AFTER "
            "capture, so raise `last` — not `lines` — to reach further back than 30s. "
            "On device: uses idevicesyslog — level/last do not apply; "
            "NSPredicate is NOT supported; pass predicate_kind='substring' or 'regex' "
            "for reliable filtering, or omit predicate_kind (defaults to 'nspredicate' "
            "which auto-downgrades to substring on device with a logged WARNING). "
            "predicate_kind values: 'nspredicate' (sim native / device downgrades), "
            "'substring' (Python str-in-line, sim + device), "
            "'regex' (Python re.search, sim + device)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "lines": {"type": "integer", "default": 200},
                "level": {
                    "type": "string",
                    "enum": ["default", "info", "debug"],
                    "default": "info",
                    "description": (
                        "(sim only) Log-level floor. 'default': default-level records only "
                        "— quietest, matches bare `log show`. 'info' (default): adds --info, "
                        "which is where most apps' own narration lives. 'debug': adds "
                        "--info --debug — very noisy, and on a busy app can bury the lines "
                        "you came for; choose it deliberately."
                    ),
                },
                "last": {
                    "type": "string",
                    "default": "30s",
                    "description": (
                        "(sim only) Capture window passed to `log show --last`: an integer "
                        "plus an optional s/m/h/d suffix ('30s', '5m', '2h'). `lines` slices "
                        "after capture, so this is what bounds how far back the tail reaches "
                        "— widen it for a defect you noticed a minute ago."
                    ),
                },
                "predicate": {"type": "string", "description": "Filter string. Interpretation depends on predicate_kind."},
                "predicate_kind": {
                    "type": "string",
                    "enum": ["nspredicate", "regex", "substring"],
                    "default": "nspredicate",
                    "description": (
                        "How to apply `predicate`. "
                        "'nspredicate': NSPredicate on sim (native), downgraded to substring on device. "
                        "'substring': Python `predicate in line` (sim + device). "
                        "'regex': Python re.search (sim + device)."
                    ),
                },
            },
        },
        "handler": tool_logs,
    },
    # ── App preferences (NSUserDefaults) ────────────────────────────────
    {
        "name": "app_defaults",
        "description": (
            "(sim only) Read the app's NSUserDefaults from its own container plist on disk. "
            "USE THIS instead of `xcrun simctl spawn <udid> defaults read <bundle> <key>`. "
            "That command is not just stale — it reads a DIFFERENT FILE. A simulator keeps "
            "two plists per domain: the app's sandboxed "
            "Containers/Data/Application/<uuid>/Library/Preferences/<bundle>.plist (what "
            "NSUserDefaults uses) and a device-wide data/Library/Preferences/<bundle>.plist "
            "(what a simctl-spawned `defaults` uses). They never sync, so keys the app wrote "
            "are invisible to `defaults read`, and keys `defaults write` set are invisible to "
            "the app. That is what produced a confidently-wrong 'this setting never persists' "
            "finding against a setting that persisted fine. "
            "Pass `keys` to filter; omit for the whole domain. A missing plist returns "
            "values={} plus a note, not an error. Keys found ONLY in the device-wide domain "
            "are reported in `device_domain_only` — that means someone set them with "
            "`simctl spawn defaults write` and the app has never seen them. "
            "Data values come back as {__type__:'data', base64:...} and dates as ISO-8601. "
            "Caveat: a live app may not have flushed a just-set value yet; background or "
            "relaunch the app and re-read if a fresh write seems missing."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "bundle_id": {
                    "type": "string",
                    "description": "Defaults to the session's launched app bundle id.",
                },
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Only return these keys. Keys not present in the plist come back "
                        "in `missing_keys` — absent is a distinct answer from false/0."
                    ),
                },
            },
        },
        "handler": tool_app_defaults,
    },
    {
        "name": "set_app_defaults",
        "description": (
            "(sim only) Write app NSUserDefaults into the domain the app actually reads, "
            "and VERIFY the result against disk. "
            "Do NOT hand-roll `simctl spawn <udid> defaults write <bundle> ...`: on a "
            "simulator that writes the DEVICE-WIDE plist, not the app's sandboxed one, so "
            "the app never sees it while `defaults read` cheerfully echoes it back at you. "
            "This tool runs `defaults` inside the simulator against the app's container "
            "plist as a path domain (so the simulator's cfprefsd, which a live app reads "
            "through, mediates the write), then re-reads that plist from disk to confirm. "
            "Anything not confirmed is reported in `unverified` rather than claimed as "
            "written — `defaults write` exiting 0 is not proof. "
            "Supported value types: bool, int, float, string, array, object. "
            "Relaunch the app after writing if it reads the value only at startup."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "values"],
            "properties": {
                "session_id": {"type": "string"},
                "values": {
                    "type": "object",
                    "description": "{key: value} pairs to write. Types are preserved (a bool stays a bool, not the string \"1\").",
                },
                "bundle_id": {
                    "type": "string",
                    "description": "Defaults to the session's launched app bundle id.",
                },
            },
        },
        "handler": tool_set_app_defaults,
    },
    # ── Motion capture (animation evidence) ─────────────────────────────
    {
        "name": "capture_motion",
        "description": (
            "(sim only) Measure on-screen MOTION over a time window and return NUMBERS, "
            "not frames. Use when the question is about animation rather than state: "
            "does this flicker, does the skeleton ever resolve, is the morph smooth, is "
            "the UI alive. A pair of screenshots can never answer any of those. "
            "Records with `simctl io recordVideo` and decodes with ffmpeg (install it: "
            "`brew install ffmpeg`); without ffmpeg it falls back to polling screenshots "
            "at roughly 1 fps and says so in `warnings` and `effective_fps`. "
            "PASS AN ROI. Whole-screen deltas are dominated by the status-bar clock; "
            "roi=[x,y,w,h] in screenshot pixel coordinates (same space as observe marks) "
            "crops before analysis. mask_regions blanks noisy rectangles instead. "
            "Returns: delta_series (per-frame difference vs the previous frame, 0-1), "
            "distinct_states (frames clustered perceptually), transitions, "
            "settled_at_ms (when motion stopped, or null if it never did), "
            "max_gap_ms, and representative_frames — ONE saved image per distinct state, "
            "never one per frame. "
            "Note: recordVideo is change-driven, so a static screen yields very few frames; "
            "that shows up as a `warnings` entry and is itself evidence of stillness. "
            "This is a separate channel from replay and does not affect drift semantics."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "duration_ms": {
                    "type": "integer", "default": 2000,
                    "description": "Capture window in milliseconds (max 120000).",
                },
                "fps": {
                    "type": "integer", "default": 30,
                    "description": "Frames per second to decode (1-60). The video path honours "
                                   "this; the screenshot fallback cannot — read `effective_fps`.",
                },
                "roi": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "minItems": 4, "maxItems": 4,
                    "description": "[x, y, w, h] in screenshot pixels. Strongly recommended: "
                                   "an unfocused capture measures the clock, not your control.",
                },
                "mask_regions": {
                    "type": "array",
                    "description": "Rectangles to blank before analysis, [x,y,w,h] each. "
                                   "Same concept as replay's mask_regions.",
                    "items": {"type": "array", "items": {"type": "integer"},
                              "minItems": 4, "maxItems": 4},
                },
                "source": {
                    "type": "string", "enum": ["auto", "video", "screenshots"], "default": "auto",
                    "description": "'auto' uses recordVideo+ffmpeg when available and degrades "
                                   "to screenshot polling; 'video' fails loudly without ffmpeg.",
                },
            },
        },
        "handler": tool_capture_motion,
    },
    {
        "name": "detect_flicker",
        "description": (
            "(sim only) Decide whether a region is OSCILLATING rather than merely changing. "
            "The motivating case: a button alternating between two labels several times a "
            "second, which screenshot sampling can neither prove nor disprove. "
            "A flicker is FEW distinct states visited MANY times — a one-way change, or a "
            "wizard stepping through screens, is not flicker no matter how many transitions. "
            "roi is REQUIRED: whole-screen motion cannot isolate one control. "
            "Returns {flickering, transitions, period_ms (a full cycle, not a half), states, "
            "revisits, transitions_per_second} plus the delta series and state sequence. "
            "If the capture rate is too low to support a verdict (no ffmpeg), returns "
            "ok=false with code 'insufficient_frame_rate' rather than guessing."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "roi"],
            "properties": {
                "session_id": {"type": "string"},
                "roi": {
                    "type": "array", "items": {"type": "integer"},
                    "minItems": 4, "maxItems": 4,
                    "description": "[x, y, w, h] in screenshot pixels — the control under suspicion.",
                },
                "duration_ms": {"type": "integer", "default": 2000,
                                "description": "How long to watch. 2000-3000 ms catches a "
                                               "several-Hz flicker comfortably."},
                "fps": {"type": "integer", "default": 30},
                "source": {"type": "string", "enum": ["auto", "video", "screenshots"],
                           "default": "auto"},
            },
        },
        "handler": tool_detect_flicker,
    },
    {
        "name": "liveness_probe",
        "description": (
            "(sim only) Is the UI alive? Injects a touch, samples the screen for `seconds`, "
            "and reports whether anything changed — with the app's CPU% alongside, so a spin "
            "(frozen at high CPU) reads differently from a deadlock (frozen at idle). "
            "Replaces the hand-rolled `ps` + log-silence routine that took an agent five "
            "minutes to establish a freeze. "
            "Taps the centre of the screen by default; pass x/y to probe a specific control. "
            "Works without ffmpeg (a coarse sampling rate is sufficient to answer "
            "'did anything change at all'). "
            "Corroborate a not-responsive verdict with `logs` over the same window."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "seconds": {"type": "integer", "default": 5,
                            "description": "How long to watch after the touch (1-60)."},
                "x": {"type": "integer", "description": "Tap x in screenshot pixels (default: centre)."},
                "y": {"type": "integer", "description": "Tap y in screenshot pixels (default: centre)."},
                "fps": {"type": "integer", "default": 10},
                "source": {"type": "string", "enum": ["auto", "video", "screenshots"],
                           "default": "auto"},
            },
        },
        "handler": tool_liveness_probe,
    },
    # ── Performance monitoring ──────────────────────────────────────────
    {
        "name": "perf",
        "description": (
            "(sim only) Snapshot CPU%, memory RSS (MB), and thread count for the active app. "
            "simctl + ps based — no XCTest bridge required."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "app_bundle_id": {"type": "string", "description": "Override the session's bundle id (optional)."},
            },
        },
        "handler": tool_perf,
    },
    {
        "name": "perf_baseline",
        "description": "(sim only) Capture a labeled perf snapshot on the session for later compare. Default label='default'.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "label": {"type": "string", "default": "default"},
                "app_bundle_id": {"type": "string"},
            },
        },
        "handler": tool_perf_baseline,
    },
    {
        "name": "perf_compare",
        "description": (
            "(sim only) Diff a fresh perf snapshot against the stored baseline. Returns "
            "{baseline, current, delta, severity}; severity is 'high' when "
            "memory_rss_mb_delta>50 or threads_delta>10, 'medium' when "
            "cpu_pct_delta>25, else 'low'."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "label": {"type": "string", "default": "default"},
                "app_bundle_id": {"type": "string"},
            },
        },
        "handler": tool_perf_compare,
    },
    {
        "name": "memory",
        "description": (
            "(sim only) Detailed memory breakdown (footprint/dirty/swapped/clean MB) via "
            "macOS `footprint`. Returns {available: false, reason} when the "
            "binary is missing — never raises for that case."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "app_bundle_id": {"type": "string"},
            },
        },
        "handler": tool_memory,
    },
    # ── Diagnostics ─────────────────────────────────────────────────────
    {
        "name": "doctor",
        "description": (
            "(sim + device) Environment readiness: Xcode CLT, simctl runtimes, booted devices, "
            "native HID helper presence. Returns {ok, checks: [{name, ok, detail}]}."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_doctor,
    },
    {
        "name": "app_state",
        "description": (
            "(sim + device) Heuristic app lifecycle state: foreground / not-running. (background/suspended "
            "are reserved — distinguishing them needs an XCTest bridge.)"
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "app_bundle_id": {"type": "string"},
            },
        },
        "handler": tool_app_state,
    },
    {
        "name": "apps",
        "description": (
            "(sim + device) List installed apps. Resolve UDID from session_id OR pass udid directly. "
            "Each entry: bundle_id, name, version, build, path. "
            "'version' is CFBundleShortVersionString; 'build' is CFBundleVersion."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "udid": {"type": "string"},
            },
        },
        "handler": tool_apps,
    },
    {
        "name": "crashes",
        "description": (
            "(sim only) Retrieve `.ips` crash reports from ~/Library/Logs/DiagnosticReports. "
            "Filter by session-start time (default true) and bundle id (optional). "
            "Returns up to `max` reports newest-first."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "since_session_start": {"type": "boolean", "default": True},
                "app_bundle_id": {"type": "string"},
                "max": {"type": "integer", "default": 10},
            },
        },
        "handler": tool_crashes,
    },
    # ── Robustness ──────────────────────────────────────────────────────
    {
        "name": "dismiss_first_launch_alerts",
        "description": (
            "(sim only) Tap Allow/Don't Allow on permission alerts. Re-observes 200 ms post-tap "
            "and retries once when the alert text persists (closes the 1-in-4 "
            "SpringBoard alert-handoff race)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "choice": {"type": "string", "enum": ["allow", "deny"], "default": "allow"},
                "retries": {"type": "integer", "default": 1},
            },
        },
        "handler": tool_dismiss_first_launch_alerts,
    },
    {
        "name": "pre_grant_permissions",
        "description": (
            "(sim only) Pre-grant permissions via `simctl privacy grant` BEFORE app launch. "
            "Permissions: location, photos, contacts, camera, microphone, calendar, "
            "reminders, motion, health, homekit, siri, speech, medialibrary, all."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "permissions"],
            "properties": {
                "session_id": {"type": "string"},
                "permissions": {"type": "array", "items": {"type": "string"}},
                "app_bundle_id": {"type": "string"},
            },
        },
        "handler": tool_pre_grant_permissions,
    },
    {
        "name": "set_appearance",
        "description": "(sim only) Toggle the simulator's UI appearance: 'light' or 'dark'.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "appearance"],
            "properties": {
                "session_id": {"type": "string"},
                "appearance": {"type": "string", "enum": ["light", "dark"]},
            },
        },
        "handler": tool_set_appearance,
    },
    {
        "name": "dismiss_sheet",
        "description": (
            "(sim + device) Dismiss a presented sheet/modal by swiping vertically "
            "(20% <-> 70% of screen height). direction='down' (default) drags top "
            "toward bottom — closes iOS sheets and pull-to-refresh affordances. "
            "direction='up' drags bottom toward top — closes ascending modals."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "direction": {"type": "string", "enum": ["down", "up"], "default": "down"},
            },
        },
        "handler": tool_dismiss_sheet,
    },
    {
        "name": "list_replays",
        "description": (
            "(sim + device) List saved replay recordings under SIMDRIVE_HOME/recordings. "
            "Each entry: name, path, steps, created_at, modified_at, simdrive_version, tags."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_list_replays,
    },
    {
        "name": "validate_replay",
        "description": (
            "(sim + device) Structural validation of a recording YAML without executing. Checks "
            "required fields, step structure, supported actions, screenshot file presence."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string"}},
        },
        "handler": tool_validate_replay,
    },
    # ── v0.3.0a3: stale-MCP detection + field-clear idiom ──────────────
    {
        "name": "version",
        "description": (
            "(sim + device) Report loaded simdrive version vs. on-disk version. Zero-arg. "
            "Returns {version, loaded_at, disk_version, drift}; drift=true means "
            "the running server is stale (`pip install --upgrade simdrive` without "
            "restarting the agent host). Cheap; safe to call any time."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_version,
    },
    {
        "name": "clear_field",
        "description": (
            "(sim + device) Clear a focused text field. "
            "On sim: Cmd-A + delete via HID. On device: WDA active-element clear. "
            "If `target` is given, tap it first so the field is the active "
            "first responder. Returns {ok, cleared}."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "target": {
                    "type": "object",
                    "description": "Optional focus target before clearing: {x,y}, {mark}, {text}, {stable_id}, or {stable_id_loose}.",
                },
            },
        },
        "handler": tool_clear_field,
    },
    # ── SimDrive 1.0 — Journey loader (agent-first, no API key required) ──
    {
        "name": "load_journey",
        "description": (
            "(sim + device) Load and parse a journey YAML, returning its goals, success criteria, "
            "budget, and persona data as structured JSON. "
            "\n\n"
            "AGENT-FIRST WORKFLOW (no API key needed, no MCP sampling required):\n"
            "  1. load_journey → get journey goals + success_criteria + budget\n"
            "  2. session_start → start a simulator or device session\n"
            "  3. observe → see the current screen\n"
            "  4. tap / type_text / swipe → interact with the app\n"
            "  5. Repeat observe → act until success_criteria are met\n"
            "\n"
            "The agent in your MCP host (Claude Code, Cline, etc.) drives the loop "
            "using simdrive primitives. simdrive does not make any LLM calls.\n"
            "\n"
            "Note: tool_run_journey is available as a standalone CLI command "
            "(`simdrive run path/to/journey.yaml`) for hosts that support MCP sampling, "
            "but it is not exposed as an MCP tool because most MCP clients (including "
            "Claude Code) do not implement sampling/createMessage."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute path to the journey YAML file.",
                },
                "persona_path": {
                    "type": "string",
                    "description": "Optional absolute path to the persona YAML file.",
                },
            },
        },
        "handler": tool_load_journey,
    },
    # ── SimDrive a9.1 — recording lint + migrate ────────────────────────
    {
        "name": "lint_recordings",
        "description": (
            "(sim + device) Walk a directory tree and lint every recording.yaml for state-contract "
            "(`requires:`) presence + shape. Returns one result per recording: "
            "ok / fail with reason. Use to find recordings that pre-date a9.0 "
            "and still need `migrate_recording` to backfill their state contract."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Optional directory to scan; defaults to the simdrive recordings root.",
                },
            },
        },
        "handler": tool_lint_recordings,
    },
    {
        "name": "migrate_recording",
        "description": (
            "(sim + device) Backfill a `requires:` state contract onto an existing recording by "
            "OCR'ing its step-0 pre_screenshot. Idempotent: no-op when the recording "
            "already has `requires:` (use force=true to overwrite). Writes a "
            ".pre-migrate.bak sibling before mutating so a botched migration is recoverable."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string", "description": "Recording name (directory under recordings root)."},
                "force": {"type": "boolean", "description": "Re-migrate even if `requires:` already present."},
                "dry_run": {"type": "boolean", "description": "Compute the would-be result without writing."},
            },
        },
        "handler": tool_migrate_recording,
    },
]


def list_tools() -> list[dict]:
    """Return the tool list (sans handlers) suitable for MCP tools/list."""
    return [{k: v for k, v in t.items() if k != "handler"} for t in _TOOLS]


def _check_quota_for_call(name: str, arguments: dict) -> None:
    """Defense-in-depth local quota check before dispatching a tool.

    Cheap, network-free: reads only the cached snapshot stored on the
    Session by the auth/refresh bootstrap. Authoritative enforcement
    still happens cloud-side on /v1/runs/increment — this just catches
    over-limit calls before they touch the cloud, so the user gets a
    fast, structured QuotaExceededError instead of an opaque 429.
    """
    sid = (arguments or {}).get("session_id")
    if not sid:
        return
    try:
        s = session.get(sid)
    except errors.SimdriveError:
        return
    check_local_quota(name, s)


def _attach_record_status(arguments: dict, result) -> None:
    """Add ``session_record`` to *result* when this session's record has new
    write failures (actions.jsonl or session.json). session_end reports its own."""
    if not isinstance(result, dict) or "session_record" in result:
        return
    sid = arguments.get("session_id")
    s = session._SESSIONS.get(sid) if sid else None
    if s is None:
        return
    status = session.take_record_status(s)
    if status:
        result["session_record"] = status


def call_tool(name: str, arguments: dict) -> dict:
    """Sync tool dispatcher — for non-MCP callers (CLI smokes, direct test calls).

    Does NOT support async handlers. Use call_tool_async inside the MCP event loop.
    """
    for t in _TOOLS:
        if t["name"] == name:
            handler = t["handler"]
            if inspect.iscoroutinefunction(handler):
                raise RuntimeError(
                    f"Tool '{name}' has an async handler — use call_tool_async "
                    "inside an async context (MCP server) instead of call_tool."
                )
            _check_quota_for_call(name, arguments or {})
            result = handler(arguments or {})
            _attach_record_status(arguments or {}, result)
            # F#1 — inject `_simdrive_warning` + `_simdrive_action` and
            # schedule a re-exec when the running server is stale relative
            # to the on-disk wheel. The handler's response still ships
            # before the re-exec lands (100ms delay), so the caller sees
            # the result + the "restarted" notice and the NEXT tool call
            # hits the new code.
            _maybe_handle_drift(result)
            return result
    raise ValueError(f"unknown tool: {name}")


async def call_tool_async(name: str, arguments: dict) -> dict:
    """Async-aware tool dispatcher — supports both sync and coroutine handlers.

    Used by the MCP server's _call_tool handler so async tools (like
    tool_run_journey after [internal-tracker]) are properly awaited.
    """
    for t in _TOOLS:
        if t["name"] == name:
            handler = t["handler"]
            _check_quota_for_call(name, arguments or {})
            if inspect.iscoroutinefunction(handler):
                result = await handler(arguments or {})
            else:
                result = handler(arguments or {})
            _attach_record_status(arguments or {}, result)
            _maybe_handle_drift(result)
            return result
    raise ValueError(f"unknown tool: {name}")


# ----------------------- async MCP server entry point ------------------ #


async def _serve_async() -> None:
    """Run as an MCP stdio server."""
    global _MCP_SERVER, _MCP_SERVER_MODE

    # b11 FIX 1 — mark MCP-server mode so the version-drift handler suppresses
    # auto-restart (os.execv would desync the client's stdio session → -32602).
    _MCP_SERVER_MODE = True

    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    import mcp.types as mtypes

    server: Server = Server("simdrive")

    # Populate the module-level holder so tool_run_journey can acquire the
    # active ServerSession via _get_current_mcp_session().
    _MCP_SERVER = server

    @server.list_tools()
    async def _list_tools() -> list[mtypes.Tool]:
        return [
            mtypes.Tool(
                name=t["name"],
                description=t["description"],
                inputSchema=t["inputSchema"],
            )
            for t in _TOOLS
        ]

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict | None) -> list[mtypes.TextContent | mtypes.ImageContent]:
        _note_call_start(arguments)
        try:
            return await _call_tool_inner(name, arguments)
        finally:
            _note_call_end()

    async def _call_tool_inner(name: str, arguments: dict | None) -> list[mtypes.TextContent | mtypes.ImageContent]:
        try:
            result = await call_tool_async(name, arguments or {})
        except errors.SimdriveError as exc:
            return [mtypes.TextContent(type="text", text=json.dumps(exc.to_dict()))]
        except Exception as exc:  # last-resort catch-all → wrap as 'internal' code
            envelope = {
                "ok": False,
                "error": {
                    "code": "internal",
                    "message": str(exc),
                    "details": {"exception_type": type(exc).__name__},
                },
            }
            return [mtypes.TextContent(type="text", text=json.dumps(envelope))]
        return [mtypes.TextContent(type="text", text=json.dumps(result))]

    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


_HELP_TEXT = """\
simdrive — MCP-native iOS simulator driver

Usage: simdrive (no args)   Run as MCP server on stdio.
       simdrive --version [--json] [--required-version VERSION]
       simdrive --help

Environment / version pin enforcement:
  simdrive version [--json] [--required-version VERSION]
                              Print the installed simdrive version. With
                              --required-version, exit 3 on mismatch and
                              print the pip-install command to align.
  simdrive doctor  [--json] [--required-version VERSION]
                              Probe Xcode CLT / simctl / booted devices /
                              HID helper. Exit 1 if any check fails, exit 3
                              if --required-version doesn't match.

Onboarding:
  simdrive demo               30-second sanity check: boots iPhone sim, opens
                              Settings, observes the screen, prints a summary.

SimDrive journey subcommands:
  simdrive run  --session-id <id> --journey <path> [--persona-override <path>]
                [--budget-override max_steps=N,max_seconds=N,max_llm_calls=N]
  simdrive ci   --session-id <id> [--journeys-dir <path>] [--tag <tag>...]

Recording maintenance:
  simdrive lint-recordings    [--path <dir>] [--quiet] [--json]
  simdrive migrate-recording  <name> [--force] [--dry-run]

Trial / license subcommands:
  simdrive trial start --email <you@example.com>
  simdrive trial start --email <you@example.com> --offline-dev
  simdrive auth <license-key>
  simdrive license show
  simdrive license path
"""


def _parse_budget_override(value: str) -> dict:
    """Parse ``max_steps=30,max_seconds=120`` into a dict."""
    result = {}
    for part in value.split(","):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            result[k.strip()] = int(v.strip())
    return result


def _cmd_run(args: list[str]) -> None:
    """Handle `specterqa-ios run ...` CLI subcommand.

    Requires a valid license. Instantiates ClaudeLLMClient and calls
    run_journey(). Prints the RunResult summary to stdout and exits with
    0 on pass, 1 on any other outcome.
    """
    import argparse
    import json as _json
    from simdrive.license.entitlement import check_entitlement
    from simdrive.license.errors import LicenseError
    from simdrive.journey.schema import load_journey
    from simdrive.journey.persona import load_persona
    from simdrive.journey.runner import run_journey
    try:
        from simdrive.journey.claude_client import ClaudeLLMClient
    except ModuleNotFoundError as exc:
        if "anthropic" in str(exc):
            import sys as _sys
            print(
                "ERROR: `simdrive run` requires the [claude] optional extra.\n"
                "Install with: pip install simdrive[claude]\n"
                "Or use the MCP server: run `simdrive` (no args) and let your MCP "
                "client (Claude Code, etc.) drive run_journey via sampling.",
                file=_sys.stderr,
            )
            _sys.exit(2)
        raise

    parser = argparse.ArgumentParser(prog="specterqa-ios run")
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--journey", required=True, metavar="PATH")
    parser.add_argument("--persona-override", metavar="PATH")
    parser.add_argument("--budget-override", metavar="KEY=VAL[,...]", default="")
    ns = parser.parse_args(args)

    # License gate
    try:
        check_entitlement()
    except LicenseError as exc:
        _log.error("LICENSE ERROR: %s", exc)
        import sys; sys.exit(2)

    journey = load_journey(ns.journey)

    if ns.budget_override:
        overrides = _parse_budget_override(ns.budget_override)
        for k in ("max_steps", "max_seconds", "max_llm_calls"):
            if k in overrides:
                setattr(journey.budget, k, overrides[k])

    # Load persona — use persona_override if supplied, otherwise look in same
    # dir as the journey file with the journey's persona slug.
    if ns.persona_override:
        persona = load_persona(ns.persona_override)
    else:
        import pathlib
        journey_dir = pathlib.Path(ns.journey).parent
        persona_path = journey_dir / ".." / "personas" / f"{journey.persona}.yaml"
        persona_path = persona_path.resolve()
        if not persona_path.exists():
            _log.error("persona file not found at %s — use --persona-override <path>", persona_path)
            import sys; sys.exit(2)
        persona = load_persona(persona_path)

    # Need an active session object — look it up from the in-memory registry.
    s = session.get(ns.session_id)

    llm_client = ClaudeLLMClient()
    result = asyncio.run(run_journey(journey=journey, persona=persona, session=s, llm_client=llm_client))

    print(_json.dumps(result.to_dict(), indent=2))
    import sys
    sys.exit(0 if result.passed else 1)


def _cmd_ci(args: list[str]) -> None:
    """Handle `specterqa-ios ci ...` CLI subcommand.

    Requires a valid license. Discovers journeys in --journeys-dir (default:
    .simdrive/journeys), runs them all, and prints a JUnit XML summary.
    """
    import argparse
    import json as _json
    from simdrive.license.entitlement import check_entitlement
    from simdrive.license.errors import LicenseError
    from simdrive.journey.ci import run_ci

    parser = argparse.ArgumentParser(prog="specterqa-ios ci")
    parser.add_argument("--session-id", required=False, help="(unused — CI manages sessions internally)")
    parser.add_argument("--journeys-dir", default=".simdrive/journeys")
    parser.add_argument("--tag", action="append", default=[])
    ns = parser.parse_args(args)

    # License gate
    try:
        check_entitlement()
    except LicenseError as exc:
        _log.error("LICENSE ERROR: %s", exc)
        import sys; sys.exit(2)

    from simdrive.journey.ci import CIRunOptions

    options = CIRunOptions(
        journeys_dir=ns.journeys_dir,
        tag_filter=ns.tag or [],
    )
    ci_result = run_ci(options)
    print(_json.dumps(ci_result.to_dict(), indent=2))
    import sys; sys.exit(ci_result.exit_code)


def _cmd_bootstrap_device(args: list[str]) -> None:
    """Handle `simdrive bootstrap-device <udid> [flags]` CLI subcommand."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="simdrive bootstrap-device",
        description=(
            "Bootstrap WebDriverAgent on a paired real iOS device.\n\n"
            "Steps:\n"
            "  1. Verify host tools (xcodebuild, idevicepair, xcrun devicectl)\n"
            "  2. Verify device paired + Developer Mode enabled\n"
            "  3. Clone WDA at pinned SHA\n"
            "  4. Resolve codesigning identity\n"
            "  5. xcodebuild build-for-testing\n"
            "  6. Install via xcrun devicectl\n"
            "  7. Launch WDA + discover HTTP port from syslog\n"
            "  8. Persist registry to ~/.simdrive/wda/<udid>.json\n"
            "  9. Smoke-test GET /status -> {ready: true}\n\n"
            "DEVICE TRUST: On first install trust the cert:\n"
            "  Settings > General > VPN & Device Management > [Identity] > Trust"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("udid", help="Device UDID (e.g. 00008150-00142D540A87801C)")
    parser.add_argument("--team-id", default=None, help="Apple Developer Team ID.")
    parser.add_argument("--signing-identity", default=None,
                        help="Full signing identity string.")
    parser.add_argument("--wireless", action="store_true", default=False,
                        help="Use CoreDevice wireless tunnel.")
    parser.add_argument("--wda-port", type=int, default=8100,
                        help="Override WDA HTTP port (default: 8100).")
    parser.add_argument("--rebuild", action="store_true", default=False,
                        help="Force a fresh WDA clone and build.")

    ns = parser.parse_args(args)
    from .wda.bootstrap import bootstrap_device

    try:
        bootstrap_device(
            udid=ns.udid,
            signing_identity=ns.signing_identity,
            team_id=ns.team_id,
            wireless=ns.wireless,
            wda_port=ns.wda_port,
            rebuild=ns.rebuild,
        )
    except Exception as exc:
        _log.error("bootstrap-device failed: %s", exc)
        sys.exit(1)


def _cmd_wda_up(args: list[str]) -> None:
    """Handle `simdrive wda-up <udid>` — re-launch a bootstrapped WDA daemon."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="simdrive wda-up",
        description=(
            "Re-launch a previously-bootstrapped WDA daemon without rebuilding.\n"
            "Reads ~/.simdrive/wda/<udid>.json for the cached xctestrun path."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("udid", help="Device UDID previously passed to bootstrap-device.")

    ns = parser.parse_args(args)
    from .wda.bootstrap import wda_up

    try:
        wda_up(ns.udid)
    except Exception as exc:
        _log.error("wda-up failed: %s", exc)
        sys.exit(1)


def _cmd_lint_recordings(args: list[str]) -> None:
    """Handle `simdrive lint-recordings [--path] [--quiet] [--json]` CLI subcommand."""
    import argparse
    import json as _json
    import sys

    parser = argparse.ArgumentParser(
        prog="simdrive lint-recordings",
        description=(
            "Walk a directory tree and lint every recording.yaml found.\n"
            "Reports OK / FAIL per recording with the failure reason.\n"
            "Exits non-zero if any recording fails the lint."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--path", default=None,
                        help="Directory to scan (default: simdrive recordings root).")
    parser.add_argument("--quiet", action="store_true", default=False,
                        help="Suppress [OK] lines; print only [FAIL] lines.")
    parser.add_argument("--json", action="store_true", default=False,
                        dest="json_out",
                        help="Emit a single JSON object instead of per-line records.")
    ns = parser.parse_args(args)

    target = Path(ns.path) if ns.path else recorder.recordings_root()
    results = recorder.lint_recordings(target)

    fail_count = sum(1 for r in results if r.status == "fail")
    ok_count = len(results) - fail_count

    if ns.json_out:
        print(_json.dumps({
            "results": [r.to_dict() for r in results],
            "ok": ok_count,
            "fail": fail_count,
        }))
    else:
        for r in results:
            if r.status == "ok":
                if ns.quiet:
                    continue
                meta = (f"{r.text_mark_count} text marks, "
                        f"requires app={r.app_bundle_id}, sim={r.sim_device}")
                print(f"[OK]   {r.path}  ({meta})")
            else:
                print(f"[FAIL] {r.path}  {r.reason}")

    sys.exit(1 if fail_count else 0)


def _cmd_replay(args: list[str]) -> None:
    """Handle `simdrive replay <name> [--json] [...]` CLI subcommand.

    INIT-2026-641 item 4.8 (D3) — runs a recorded journey headlessly, with
    no MCP session and no agent in the loop, so a replay result can be
    attached to a PR as evidence instead of the same agent that made the
    fix generating and paraphrasing its own "fix validated" claim. Boots or
    attaches to a real simulator/device directly via session.start()
    (bypassing the MCP dispatch layer entirely, since there is no client to
    dispatch through), defaulting device/os_version/app_bundle_id/target
    from the recording's own metadata when not passed explicitly.

    Exit code reflects the replay result's "ok" key (0 pass, 1 fail), so
    this can gate a CI job or a pre-merge check without parsing output.
    Exit code 2 means the recording itself could not be found/run at all
    (a setup failure, distinct from a replay that ran and failed).
    """
    import argparse
    import sys as _sys
    import yaml as _yaml

    from . import recorder as recorder_mod

    parser = argparse.ArgumentParser(
        prog="simdrive replay",
        description="Replay a recorded journey headlessly, no agent session required.",
    )
    parser.add_argument("name", help="Recording name (a directory under the recordings root).")
    parser.add_argument("--json", action="store_true",
                        help="Print the full replay result as JSON to stdout.")
    parser.add_argument("--udid", help="Simulator UDID / device UUID. Defaults to booting or "
                                       "finding one matching the recording's own device metadata.")
    parser.add_argument("--target", choices=["simulator", "device"], default=None,
                        help="Defaults to the recording's own recorded target.")
    parser.add_argument("--on-drift", choices=["halt", "warn", "force"], default="halt")
    parsed = parser.parse_args(args)

    rec_dir = recorder_mod.recordings_root() / parsed.name
    yaml_path = rec_dir / "recording.yaml"
    if not yaml_path.exists():
        print(f"ERROR: recording {parsed.name!r} not found at {yaml_path}", file=_sys.stderr)
        _sys.exit(2)
    payload = _yaml.safe_load(yaml_path.read_text()) or {}

    target = parsed.target or payload.get("target", "simulator")
    device_name = payload.get("device")
    os_version = payload.get("os_version")
    app_bundle_id = payload.get("app_bundle_id")

    s = session.start(
        device_name=device_name, os_version=os_version, udid=parsed.udid,
        app_bundle_id=app_bundle_id, target=target, verify_launch=True,
    )
    try:
        result = recorder_mod.replay(parsed.name, s, on_drift=parsed.on_drift)
    finally:
        # Headless CLI cleanup: end the session we started, but the sim/
        # device stays booted (matching session_end's own default), so a
        # follow-up manual inspection or another replay run isn't disrupted.
        try:
            session.end(s.session_id, terminate_app=False)
        except Exception:
            pass

    if parsed.json:
        print(json.dumps(result, default=str))
    else:
        print(_format_replay_summary(parsed.name, result))
    _sys.exit(0 if result.get("ok") else 1)


def _format_replay_summary(name: str, result: dict) -> str:
    """Human-readable `simdrive replay` verdict. The headline line is
    unchanged; a failing `final_expect` or a crash adds the evidence an
    engineer needs to tell a real failure from an OCR misread (FU-2026-070)
    and to find the crash report (FU-2026-071) without re-running --json."""
    status = "PASS" if result.get("ok") else "FAIL"
    lines = [f"replay {name}: {status} (halt_reason={result.get('halt_reason')})"]
    fe = result.get("final_expect") or {}
    if fe and not fe.get("ok"):
        lines.append(f"  final_expect: {fe.get('failure_kind')} "
                     f"(confidence={fe.get('confidence')})")
        for ev in fe.get("evidence") or []:
            nearest = ev.get("nearest_text")
            read = (f"nearest read {nearest!r} similarity={ev.get('nearest_similarity')}"
                    f" ocr_confidence={ev.get('nearest_ocr_confidence')}"
                    if nearest is not None else "nothing read")
            lines.append(f"    expected {ev.get('expected')!r}: {ev.get('failure_kind')} "
                         f"[{ev.get('confidence')}] — {read}")
        for path in fe.get("screenshot_paths") or []:
            lines.append(f"    screenshot: {path}")
    if result.get("halt_reason") in ("crash_detected", "app_exited"):
        where = (f" after step {result['crash_after_step']}"
                 if result.get("crash_after_step") is not None else "")
        before = result.get("halt_reason_before_crash_check")
        lines.append(f"  {result['halt_reason']}{where}"
                     + (f" (replay alone saw: {before})" if before else ""))
        for c in result.get("crashes") or []:
            lines.append(f"    crash report: {c.get('path')} ({c.get('exception')})")
    return "\n".join(lines)


def _cmd_migrate_recording(args: list[str]) -> None:
    """Handle `simdrive migrate-recording <name> [--force] [--dry-run]` CLI subcommand.

    Batch flags:
      --all               Migrate every recording under the recordings root.
      --missing-contract  Migrate only recordings that lack a `requires:` block.
    """
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="simdrive migrate-recording",
        description=(
            "Backfill a `requires:` state contract onto an old recording.\n"
            "Re-OCRs the step-0 pre_screenshot, builds a RequiresBlock, and\n"
            "writes the YAML back in place (with a .pre-migrate.bak sibling)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # Positional name is optional when --all / --missing-contract is used.
    parser.add_argument("name", nargs="?", default=None,
                        help="Recording name (directory under recordings root). "
                             "Omit when using --all or --missing-contract.")
    parser.add_argument("--force", action="store_true", default=False,
                        help="Re-migrate even if the recording already has `requires:`.")
    parser.add_argument("--dry-run", action="store_true", default=False,
                        help="Print what would be written; do not modify the file.")
    parser.add_argument("--all", dest="all_recordings", action="store_true", default=False,
                        help="Migrate every recording found under the recordings root.")
    parser.add_argument("--missing-contract", action="store_true", default=False,
                        help="Migrate only recordings that do not yet have a `requires:` block.")
    ns = parser.parse_args(args)

    # --- Batch modes ---
    if ns.all_recordings or ns.missing_contract:
        import yaml as _yaml
        root = recorder.recordings_root()
        if not root.exists():
            print("Migrated 0 recordings.")
            sys.exit(0)

        candidates = sorted(p for p in root.iterdir() if p.is_dir())
        migrated_count = 0
        for rec_dir in candidates:
            yaml_path = rec_dir / "recording.yaml"
            if not yaml_path.exists():
                continue
            # --missing-contract: skip recordings that already have requires.
            if ns.missing_contract:
                try:
                    payload = _yaml.safe_load(yaml_path.read_text()) or {}
                except Exception:
                    payload = {}
                if "requires" in payload:
                    continue

            try:
                result = recorder.migrate_recording(rec_dir.name, force=ns.force, dry_run=ns.dry_run)
            except recorder.MigrationError as exc:
                print(f"Error migrating {rec_dir.name}: {exc}", file=sys.stderr)
                continue

            suffix = " (dry-run)" if result.dry_run else ""
            if result.migrated:
                print(f"Migrated {result.name}{suffix}: {result.text_mark_count} text marks.")
                migrated_count += 1
            else:
                print(f"Skipped {result.name}: {result.reason}")

        print(f"Done. {migrated_count} recording(s) migrated.")
        sys.exit(0)

    # --- Single-recording mode ---
    if not ns.name:
        parser.error("Recording name is required unless --all or --missing-contract is specified.")

    try:
        result = recorder.migrate_recording(ns.name, force=ns.force, dry_run=ns.dry_run)
    except recorder.MigrationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    if not result.migrated:
        print(result.reason)
        sys.exit(0)

    suffix = " (dry-run)" if result.dry_run else ""
    backup_note = (f" Backup at {result.backup_path}."
                   if result.backup_path else "")
    print(
        f"Migrated {result.name}{suffix}: {result.text_mark_count} text marks"
        f" (primary button: {result.primary_button_label!r}).{backup_note}"
    )
    sys.exit(0)


def _cmd_wda_down(args: list[str]) -> None:
    """Handle `simdrive wda-down <udid>` — SIGTERM the running WDA daemon."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="simdrive wda-down",
        description=(
            "SIGTERM the WDA daemon for the given UDID (PID from pidfile).\n"
            "Use after a session, or before re-running bootstrap-device."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("udid", help="Device UDID previously passed to bootstrap-device.")

    ns = parser.parse_args(args)
    from .wda.bootstrap import wda_down

    try:
        wda_down(ns.udid)
    except Exception as exc:
        _log.error("wda-down failed: %s", exc)
        sys.exit(1)


def _cmd_trial(args: list[str]) -> None:
    """Handle `simdrive trial <subcommand> ...` CLI subcommand."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="simdrive trial")
    sub = parser.add_subparsers(dest="subcmd")

    start_p = sub.add_parser("start", help="Activate a 14-day free trial.")
    start_p.add_argument("--email", required=True, help="Your email address.")
    start_p.add_argument(
        "--offline-dev",
        action="store_true",
        default=False,
        help=(
            "Self-issue a local dev trial (no network required). "
            "The license is signed with the embedded dev key and valid for 14 days."
        ),
    )
    start_p.add_argument(
        "--license-path",
        default=None,
        help="Override the license.json path (default: ~/.simdrive/license.json).",
    )
    # ----- Source attribution (INIT-2026-556 W1; opt-in flip WS-0) ---------
    # Telemetry is OPT-IN BY DEFAULT OFF: no POST is made unless the user
    # explicitly opts in via --track (per-run) or `track = true` in
    # ~/.simdrive/telemetry.toml (durable). HEKA_TELEMETRY=off severs it
    # entirely (the single kill-switch). --source only tags an opted-in run.
    start_p.add_argument(
        "--source",
        default=None,
        help=(
            "Marketing source/channel that drove the install (e.g. hn, reddit, "
            "cursor.directory). Only used if you have opted in to telemetry "
            "(--track or `track = true` in ~/.simdrive/telemetry.toml). On its "
            "own it sends nothing. Omit to record as 'direct'."
        ),
    )
    start_p.add_argument(
        "--track",
        action="store_true",
        default=False,
        help=(
            "Opt IN to source-attribution telemetry for this run. Sends one "
            "POST to api.simdrive.dev/trial with SHA256(email) + source + "
            "timestamp + version + OS family — raw email never leaves the "
            "machine. Telemetry is OFF unless you pass this or persist "
            "`track = true`. HEKA_TELEMETRY=off overrides it."
        ),
    )
    start_p.add_argument(
        "--no-track",
        action="store_true",
        default=False,
        help=(
            "Explicitly skip the source-attribution POST for this invocation "
            "(redundant now that telemetry is off by default). The trial "
            "license is still generated locally."
        ),
    )

    ns = parser.parse_args(args)
    if ns.subcmd is None:
        parser.print_help()
        sys.exit(1)

    from pathlib import Path as _Path
    from simdrive.license.cli import cmd_trial_start, _DEFAULT_LICENSE_PATH
    from simdrive.license.errors import LicenseError
    from simdrive.license.telemetry import maybe_send_attribution

    license_path = _Path(ns.license_path) if ns.license_path else _DEFAULT_LICENSE_PATH

    try:
        result = cmd_trial_start(
            ns.email,
            offline_dev=ns.offline_dev,
            license_path=license_path,
        )
        print(result["message"])
        # Source attribution runs AFTER successful license issuance so a
        # telemetry failure can never block the trial. Errors swallowed
        # inside maybe_send_attribution; we just print the one-line notice.
        notice = maybe_send_attribution(
            ns.email,
            source=ns.source,
            no_track=ns.no_track,
            track=ns.track,
        )
        if notice:
            print(notice)
        sys.exit(0)
    except LicenseError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"Unexpected error: {exc}", file=sys.stderr)
        sys.exit(1)


def _cmd_license(args: list[str]) -> None:
    """Handle `simdrive license <subcommand> ...` CLI subcommand."""
    import argparse
    import sys
    import time as _time

    parser = argparse.ArgumentParser(prog="simdrive license")
    sub = parser.add_subparsers(dest="subcmd")
    sub.add_parser("show", help="Show current license details.")
    sub.add_parser("path", help="Print the resolved license.json path.")

    ns = parser.parse_args(args)
    if ns.subcmd is None:
        parser.print_help()
        sys.exit(1)

    from simdrive.license.entitlement import check_entitlement, _DEFAULT_LICENSE_PATH
    from simdrive.license.errors import LicenseError

    if ns.subcmd == "path":
        print(str(_DEFAULT_LICENSE_PATH))
        sys.exit(0)

    # show
    try:
        ent = check_entitlement()
        now = int(_time.time())
        days_left = max(0, (ent.expires_at - now) // 86400)
        print(
            f"subject:    {ent.customer_email}\n"
            f"tier:       {ent.tier}\n"
            f"expires_at: {ent.expires_at}\n"
            f"days_left:  {days_left}"
        )
        sys.exit(0)
    except LicenseError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        sys.exit(1)


def _cmd_auth(args: list[str]) -> None:
    """Handle ``simdrive auth <license-key>`` — write a paid key + validate."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="simdrive auth",
        description=(
            "Install a paid SimDrive license key (Pro / Team / Enterprise).\n"
            "The key is verified locally before being written to disk."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("license_key", help="The license key string from your receipt.")
    parser.add_argument(
        "--license-path",
        default=None,
        help="Override the license.json path (default: ~/.simdrive/license.json).",
    )

    ns = parser.parse_args(args)

    from pathlib import Path as _Path
    from simdrive.license.cli import _DEFAULT_LICENSE_PATH, cmd_auth
    from simdrive.license.errors import LicenseError

    license_path = _Path(ns.license_path) if ns.license_path else _DEFAULT_LICENSE_PATH

    try:
        result = cmd_auth(ns.license_key, license_path=license_path)
        print(result["message"])
        sys.exit(0)
    except LicenseError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        sys.exit(1)


def _cmd_demo(args: list[str]) -> None:
    """Handle `simdrive demo` — onboarding sanity check (boot sim, open Settings, observe)."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="simdrive demo",
        description="30-second sanity check: boot iPhone sim, open Settings, observe.",
    )
    ns = parser.parse_args(args)
    from simdrive._demo import run_demo
    sys.exit(run_demo(ns))


# ─── INIT-2026-553 — version-pin diagnostic + JSON output ────────────────── #
#
# Exit codes for `simdrive version` / `simdrive doctor`:
#   0  ok / version satisfies --required-version
#   3  version mismatch vs --required-version (machine-parseable signal for
#      monorepo Makefiles / CI scripts that pin a specific simdrive release).
#
# Why exit 3? Reserved by convention in this repo for "environment pin
# mismatch" — distinct from 1 (generic failure) and 2 (license / argparse).
# Operators surfaced this friction during the first sub-agent dogfood (INIT-
# 2026-553 P2): `make ios-smoke` exited 3 with a noisy traceback and no
# remediation hint, forcing a halt + ping the backend team. The fix below
# prints the installed vs required versions side-by-side and the exact `pip
# install` command to align.
_VERSION_MISMATCH_EXIT = 3


def _emit_version(*, required: str | None, as_json: bool) -> int:
    """Render the version line and, if `required` is given, enforce it.

    Returns the process exit code (0 = ok, 3 = mismatch).
    """
    import json as _json
    import sys

    installed = __version__
    mismatch = required is not None and installed != required

    if as_json:
        payload = {
            "version": installed,
            "package": "simdrive",
        }
        if required is not None:
            payload["required"] = required
            payload["satisfies_required"] = not mismatch
        print(_json.dumps(payload))
    else:
        if mismatch:
            print(
                f"simdrive version mismatch:\n"
                f"  installed: {installed}\n"
                f"  required:  {required}\n"
                f"\n"
                f"Align with:\n"
                f"  pip install 'simdrive=={required}'\n"
                f"\n"
                f"Docs: https://docs.simdrive.dev/troubleshooting#version-mismatch",
                file=sys.stderr,
            )
        else:
            print(f"simdrive {installed}")

    return _VERSION_MISMATCH_EXIT if mismatch else 0


def _cmd_version(args: list[str]) -> None:
    """Handle `simdrive version [--json] [--required-version X]`.

    Polished surface for the legacy `simdrive --version` flag. Consumer
    scripts (monorepo Makefiles, CI gates) can now parse a stable JSON
    payload and enforce a pinned release without scraping stderr:

        simdrive version --json | jq -e '.version == "1.0.0b6"'
        simdrive version --required-version 1.0.0b6  # exit 3 on mismatch
    """
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="simdrive version",
        description=(
            "Print the installed simdrive version. With --required-version, "
            "exit 3 (with a remediation hint) if the installed version differs."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit a JSON payload instead of plain text.",
    )
    parser.add_argument(
        "--required-version",
        default=None,
        metavar="VERSION",
        help=(
            "Required pinned version (e.g. 1.0.0b6). On mismatch, exit 3 and "
            "print the exact pip-install command to align."
        ),
    )
    ns = parser.parse_args(args)
    sys.exit(_emit_version(required=ns.required_version, as_json=ns.json))


def _cmd_doctor(args: list[str]) -> None:
    """Handle `simdrive doctor [--json] [--required-version X]`.

    Wraps :func:`diagnostics.doctor` for direct CLI consumption. Useful for
    consumer monorepos that want a single command to validate the local
    SimDrive environment *and* a pinned-version contract in one shot:

        simdrive doctor --required-version 1.0.0b6 --json

    Exit codes:
      0 — all checks ok, version satisfies --required-version
      1 — at least one diagnostic check failed (Xcode CLT / simctl / HID)
      3 — version mismatch vs --required-version (takes precedence over 1)
    """
    import argparse
    import json as _json
    import sys

    parser = argparse.ArgumentParser(
        prog="simdrive doctor",
        description=(
            "Probe local SimDrive readiness: Xcode CLT, simctl runtimes, "
            "booted devices, native HID helper. Optionally enforce a pinned "
            "simdrive package version with --required-version."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit a JSON payload instead of human-readable text.",
    )
    parser.add_argument(
        "--required-version",
        default=None,
        metavar="VERSION",
        help=(
            "Required pinned simdrive version (e.g. 1.0.0b6). On mismatch, "
            "exit 3 and print the exact pip-install command to align."
        ),
    )
    ns = parser.parse_args(args)

    installed = __version__
    required = ns.required_version
    mismatch = required is not None and installed != required

    report = diagnostics.doctor()
    checks_ok = bool(report.get("ok"))

    if ns.json:
        payload = {
            "ok": checks_ok and not mismatch,
            "version": installed,
            "package": "simdrive",
            "checks": report.get("checks", []),
        }
        if required is not None:
            payload["required_version"] = required
            payload["satisfies_required"] = not mismatch
        print(_json.dumps(payload))
    else:
        # Human-readable. Version line first so the operator sees the pin
        # state before scanning the check list.
        if mismatch:
            print(
                f"simdrive version mismatch:\n"
                f"  installed: {installed}\n"
                f"  required:  {required}\n"
                f"\n"
                f"Align with:\n"
                f"  pip install 'simdrive=={required}'\n"
                f"\n"
                f"Docs: https://docs.simdrive.dev/troubleshooting#version-mismatch",
                file=sys.stderr,
            )
        else:
            print(f"simdrive {installed}")
        for check in report.get("checks", []):
            mark = "ok " if check.get("ok") else "FAIL"
            print(f"  [{mark}] {check.get('name')}: {check.get('detail')}")
        print(f"\noverall: {'ok' if checks_ok else 'FAIL'}")

    # Mismatch takes precedence — operators care about pin alignment first;
    # a failing Xcode check is meaningless if the wrong simdrive is loaded.
    if mismatch:
        sys.exit(_VERSION_MISMATCH_EXIT)
    sys.exit(0 if checks_ok else 1)


def _cmd_update_check(args: list[str]) -> None:
    """Handle `simdrive update-check [--now] [--verbose] [--json]`.

    Pulls the signed release feed, verifies it locally, and prints an advisory.
    Never auto-installs; carries no user data; obeys the HEKA_TELEMETRY
    kill-switch and HEKA_OFFLINE. Non-fatal — always exits 0 unless --json is
    requested with a hard error.

    Exit codes: 0 = up to date / skipped / disabled; 10 = update available;
    11 = below minimum supported (upgrade urged).
    """
    import argparse
    import json as _json
    import sys

    from simdrive.update.check import check_for_update

    parser = argparse.ArgumentParser(
        prog="simdrive update-check",
        description=(
            "Check for a newer simdrive release via the signed pull-based feed. "
            "Advisory only — never installs. No user data is sent; obeys "
            "HEKA_TELEMETRY=off and HEKA_OFFLINE=1."
        ),
    )
    parser.add_argument("--now", action="store_true", default=False,
                        help="Force a fresh check, ignoring the cached cadence.")
    parser.add_argument("--verbose", action="store_true", default=False,
                        help="Print the advisory even when up to date.")
    parser.add_argument("--json", action="store_true", default=False,
                        help="Emit the result as JSON.")
    ns = parser.parse_args(args)

    result = check_for_update(force=ns.now)
    status = result.get("status", "unknown")

    if ns.json:
        print(_json.dumps(result, indent=2))
    else:
        # Stay quiet when up to date unless --verbose; always surface actionable
        # states (update available / below min).
        if status in ("update_available", "below_min") or ns.verbose:
            print(result.get("message", ""))

    sys.exit({"update_available": 10, "below_min": 11}.get(status, 0))


# Subcommand dispatch registry — maps the first CLI argument to its handler.
_SUBCOMMANDS: dict = {
    "demo": _cmd_demo,
    "doctor": _cmd_doctor,
    "version": _cmd_version,
    "run": _cmd_run,
    "ci": _cmd_ci,
    "bootstrap-device": _cmd_bootstrap_device,
    "wda-up": _cmd_wda_up,
    "wda-down": _cmd_wda_down,
    "trial": _cmd_trial,
    "license": _cmd_license,
    "auth": _cmd_auth,
    "update-check": _cmd_update_check,
    "lint-recordings": _cmd_lint_recordings,
    "migrate-recording": _cmd_migrate_recording,
    "replay": _cmd_replay,
}


def serve() -> None:
    """Console-script entry point. Blocks running the MCP server on stdio.

    Subcommand dispatch via _SUBCOMMANDS registry:
      "run"              → _cmd_run
      "ci"               → _cmd_ci
      "bootstrap-device" → _cmd_bootstrap_device
      "wda-up"           → _cmd_wda_up
      "wda-down"         → _cmd_wda_down
      "trial"            → _cmd_trial
      "license"          → _cmd_license
      "replay"           → _cmd_replay
    """
    import sys
    # Local-first, scrubbed crash sink (WS-4): records unhandled exceptions to
    # ~/.heka/crashes/*.json (stack shape + class + version, no PII) before the
    # traceback prints. Purely local — never opens a socket. Best-effort.
    try:
        from simdrive.observability.crash_sink import install_crash_sink
        install_crash_sink()
    except Exception:
        pass
    args = sys.argv[1:]
    if args:
        flag = args[0]
        if flag in ("--version", "-V"):
            # Delegate to the polished `version` subcommand so `--json` and
            # `--required-version` flags work consistently with the legacy
            # short-flag spelling (INIT-2026-553 P2).
            _cmd_version(args[1:])
            return
        if flag in ("--help", "-h"):
            print(_HELP_TEXT, end="")
            sys.exit(0)
        handler = _SUBCOMMANDS.get(flag)
        if handler is not None:
            handler(args[1:])
            return
    asyncio.run(_serve_async())


if __name__ == "__main__":
    serve()
