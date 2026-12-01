"""session.json: what a session ran against, written when the session starts.

A session folder holds screenshots and actions.jsonl; session.json says which
device, OS, app build and simdrive build produced them, so a result can be
tied to the exact binary under test.
"""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

SCHEMA = "simdrive.session/v1"
_FILENAME = "session.json"


_SECRET_KEY = re.compile(r"(?i)(password|passcode|passwd|pin|secret|token|credential|auth|cookie|session|api[_-]?key)")


def placeholder(value) -> str:
    return f"<REDACTED:length={len(str(value))}>"


def mask_secret_values(mapping) -> Any:
    """Copy of *mapping* with values under secret-looking keys replaced by a
    length placeholder. Used for defaults writes and launch env in the record."""
    if not isinstance(mapping, dict):
        return mapping
    return {k: (placeholder(v) if _SECRET_KEY.search(str(k)) else v)
            for k, v in mapping.items()}


def path_for(s) -> Path:
    return Path(s.workdir) / _FILENAME


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def simdrive_build() -> dict:
    """Version plus the git state of the source this process loaded.

    ``git_sha`` is None for a wheel install, with ``git_error`` saying why.
    """
    from . import __version__
    src = Path(__file__).resolve().parent
    out: dict[str, Any] = {"version": __version__, "source_dir": str(src),
                           "git_sha": None, "git_dirty": None, "git_error": None}
    try:
        sha = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=3)
        if sha.returncode != 0:
            out["git_error"] = (sha.stderr or "not a git checkout").strip()
            return out
        out["git_sha"] = sha.stdout.strip()
        st = subprocess.run(["git", "-C", str(src), "status", "--porcelain", "--", "."],
                            capture_output=True, text=True, timeout=5)
        out["git_dirty"] = bool(st.stdout.strip()) if st.returncode == 0 else None
    except Exception as exc:  # noqa: BLE001 — provenance is best-effort, never fatal
        out["git_error"] = f"{type(exc).__name__}: {exc}"
    return out


def app_binary_hashes(udid: str, bundle_id: Optional[str]) -> dict:
    """sha256 of the installed app executable and of ``*.debug.dylib`` if present.

    Xcode debug builds put the app code in ``<Executable>.debug.dylib`` and
    leave a small stub as the executable, so the dylib hash is the one that
    identifies the code under test.
    """
    out: dict[str, Any] = {"app_path": None, "executable": None,
                           "executable_sha256": None, "debug_dylib": None,
                           "debug_dylib_sha256": None, "error": None}
    if not bundle_id:
        out["error"] = "no app_bundle_id"
        return out
    try:
        from . import sim
        app = Path(sim.get_app_container(udid, bundle_id, "app"))
        out["app_path"] = str(app)
        with open(app / "Info.plist", "rb") as f:
            exe_name = plistlib.load(f).get("CFBundleExecutable")
        if exe_name:
            exe = app / exe_name
            out["executable"] = str(exe)
            out["executable_sha256"] = _sha256(exe)
            dylib = app / f"{exe_name}.debug.dylib"
            if dylib.exists():
                out["debug_dylib"] = str(dylib)
                out["debug_dylib_sha256"] = _sha256(dylib)
        else:
            out["error"] = "Info.plist has no CFBundleExecutable"
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def build_start_record(s, *, launch_args: Optional[list] = None,
                       launch_env: Optional[dict] = None,
                       seed: Optional[dict] = None,
                       verify_launch: bool = True) -> dict:
    lv = getattr(s, "launch_verification", None)
    if not s.app_bundle_id or not verify_launch:
        verify = {"performed": False}
    elif lv is None:
        verify = {"performed": True, "reached_foreground": True}
    else:
        verify = {"performed": True, "reached_foreground": False, **lv}
    record = {
        "schema": SCHEMA,
        "session_id": s.session_id,
        "started_at": s.started_at,
        "started_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(s.started_at)),
        "target": s.target,
        "udid": s.device.udid,
        "device": s.device.name,
        "os_version": s.device.os_version,
        "app_bundle_id": s.app_bundle_id,
        "launch_args": list(launch_args or []),
        "launch_env": mask_secret_values(dict(launch_env or {})),
        "defaults_seed": seed,
        "verify_launch": verify,
        "state": s.state,
        "simdrive": simdrive_build(),
        "app_binary": (app_binary_hashes(s.device.udid, s.app_bundle_id)
                       if s.target == "simulator"
                       else {"error": "not collected for target=device"}),
        "launches": [],
        "lease": {"pid": os.getpid(), "harness_lock": getattr(s, "harness_lock", None)},
    }
    return record


def write(s, record: dict) -> Optional[str]:
    """Write *record* atomically. Returns None on success, else the error text."""
    p = path_for(s)
    tmp = p.with_suffix(".json.tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(record, indent=2, default=str))
        os.replace(tmp, p)
        return None
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"


def read(s) -> Optional[dict]:
    try:
        return json.loads(path_for(s).read_text())
    except Exception:  # noqa: BLE001
        return None


def update(s, **fields) -> Optional[str]:
    """Merge *fields* into session.json. Returns None or the error text."""
    rec = read(s)
    if rec is None:
        return f"cannot read {path_for(s)}"
    rec.update(fields)
    return write(s, rec)
