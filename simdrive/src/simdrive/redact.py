"""Secret redaction for screenshots, action logs and recordings (on by default).

See docs/REDACTION_SPEC.md. Three rules:

* Every simulator screenshot is captured into a private temporary folder,
  secure text fields are painted black, and only then is the PNG written into
  the session folder. Secure fields are found through host AX; when AX cannot
  classify the screen, OCR marks that read as bullet runs are masked instead
  and the result says the classification was degraded.
* A typed value is stored as ``<REDACTED:length=N>`` when the focused field is
  secure, when the caller passes ``secret=true``, or when the field cannot be
  classified at all (fail closed).
* A tap on a "Show"/"Reveal" control next to a secure field is refused unless
  the caller passes ``allow_reveal=true``.

``SIMDRIVE_DISABLE_REDACTION=1`` turns all of it off and says so on stderr.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable, Optional

from PIL import Image, ImageDraw

INFLATE_PX = 4
METHOD_AX = "secure_field_bbox_v1"
METHOD_OCR = "ocr_bullet_fallback_v1"
_PLACEHOLDER_RE = re.compile(r"^<REDACTED:length=(\d+)>$")
_BULLET_RUN = re.compile(r"^[•●∙·⦁◦*]{2,}.?$")
_REVEAL_LABEL = re.compile(r"(?i)^\s*(show|show password|reveal|reveal password|view password|"
                           r"show pin|unhide|eye|eye\.fill)\s*$")


class RedactionError(RuntimeError):
    """Classification failed in a way that makes writing the PNG unsafe."""


def enabled() -> bool:
    if os.environ.get("SIMDRIVE_DISABLE_REDACTION") == "1":
        print("WARN redaction=DISABLED (SIMDRIVE_DISABLE_REDACTION=1)", file=sys.stderr)
        return False
    return True


def placeholder(text: str) -> str:
    return f"<REDACTED:length={len(text)}>"


def is_placeholder(text: Any) -> bool:
    return isinstance(text, str) and bool(_PLACEHOLDER_RE.match(text))


# ── device identity (for AX window matching) ────────────────────────────────

_IDENTITY: dict[str, tuple[str, str]] = {}


def device_identity(udid: str, device_name: Optional[str] = None,
                    os_version: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    """(name, os_version) for *udid*; looked up once from simctl when not given."""
    if device_name:
        return device_name, os_version
    if udid in _IDENTITY:
        return _IDENTITY[udid]
    try:
        from . import sim
        d = sim.find_device(udid=udid)
        if d:
            _IDENTITY[udid] = (d.name, d.os_version)
            return _IDENTITY[udid]
    except Exception:  # noqa: BLE001
        pass
    return None, None


# ── screenshot masking ──────────────────────────────────────────────────────


def _inflate(box: Iterable[int], w: int, h: int, pad: int = INFLATE_PX) -> list[int]:
    x, y, bw, bh = [int(v) for v in box]
    x0, y0 = max(0, x - pad), max(0, y - pad)
    x1, y1 = min(w, x + bw + pad), min(h, y + bh + pad)
    return [x0, y0, max(0, x1 - x0), max(0, y1 - y0)]


def mask_image(img: Image.Image, regions: list[list[int]]) -> list[list[int]]:
    """Paint each region (inflated by INFLATE_PX) solid black; return the rects."""
    w, h = img.size
    draw = ImageDraw.Draw(img)
    painted = []
    for r in regions:
        x, y, bw, bh = _inflate(r, w, h)
        if bw <= 0 or bh <= 0:
            continue
        draw.rectangle([x, y, x + bw - 1, y + bh - 1], fill=(0, 0, 0))
        painted.append([x, y, bw, bh])
    return painted


def _intersects(a, b) -> bool:
    return not (a[0] + a[2] <= b[0] or b[0] + b[2] <= a[0]
                or a[1] + a[3] <= b[1] or b[1] + b[3] <= a[1])


def classify_screen(udid: str, png: Path, size: tuple[int, int], *,
                    device_name: Optional[str], os_version: Optional[str],
                    allow_ax: bool = True,
                    fixed_regions: Optional[list] = None) -> dict:
    """Find secure-field regions. Never returns silently unclassified.

    *fixed_regions* skips the OCR fallback and reuses regions found earlier
    (the motion sampler classifies its first frame only when AX is missing).
    """
    from . import ax
    name, ver = (device_identity(udid, device_name, os_version) if allow_ax
                 else (None, None))
    ax_error = None
    if not allow_ax:
        ax_error = "ax_routing_disabled"
    elif name and ax.is_available():
        try:
            return {"regions": ax.secure_field_bboxes(name, size[0], size[1], os_version=ver),
                    "method": METHOD_AX, "classified": True, "error": None}
        except ax.AXError as exc:
            ax_error = str(exc)
    else:
        ax_error = "host AX unavailable" if name else "device name unknown"
    if fixed_regions is not None:
        return {"regions": [list(r) for r in fixed_regions], "method": METHOD_OCR,
                "classified": False, "error": ax_error, "reused_regions": True}
    from . import som
    marks = som.detect_marks(png)
    regions = [[m.x, m.y, m.w, m.h] for m in marks
               if _BULLET_RUN.match((m.text or "").strip())]
    return {"regions": regions, "method": METHOD_OCR, "classified": False,
            "error": ax_error, "ocr_marks": marks}


def capture_screenshot(udid: str, dest: Path, *, device_name: Optional[str] = None,
                       os_version: Optional[str] = None, allow_ax: bool = True,
                       screenshot_fn=None, fixed_regions: Optional[list] = None) -> dict:
    """Capture a simulator screenshot to *dest* with secure fields masked.

    The unmasked capture exists only in a private temporary folder, which is
    removed before this returns. If classification raises anything other than
    an AX failure, nothing is written to *dest* and RedactionError is raised.
    Returns the redaction metadata (also written next to *dest*).
    """
    from . import sim
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix="simdrive-raw-"))
    try:
        raw = tmpdir / "raw.png"
        (screenshot_fn or sim.screenshot)(udid, raw)
        reuse = None
        enabled_now = enabled()
        if not enabled_now:
            shutil.move(str(raw), str(dest))
            meta = {"redacted": False, "enabled": False, "schema": "v1"}
        else:
            try:
                with Image.open(raw) as im:
                    img = im.convert("RGB")
                cls = classify_screen(udid, raw, img.size,
                                      device_name=device_name, os_version=os_version,
                                      allow_ax=allow_ax, fixed_regions=fixed_regions)
                painted = mask_image(img, cls["regions"])
            except Exception as exc:  # noqa: BLE001 — fail closed
                raise RedactionError(
                    f"secure-field classification failed; screenshot not written: {exc}"
                ) from exc
            img.save(dest)
            # OCR already ran on the unmasked capture in the fallback path;
            # hand back its marks minus anything under a mask so the caller
            # does not OCR twice and never sees text from a masked region.
            reuse = None
            if cls.get("ocr_marks") is not None:
                reuse = [m for m in cls["ocr_marks"]
                         if not any(_intersects([m.x, m.y, m.w, m.h], r) for r in painted)]
            meta = {
                "redacted": bool(painted),
                "enabled": True,
                "redaction_method": cls["method"],
                "classified_by_ax": cls["classified"],
                "classification_error": cls["error"],
                "redacted_regions": [dict(zip("xywh", r)) for r in painted],
                "detected_regions": [list(r) for r in cls["regions"]],
                "schema": "v1",
            }
        try:
            dest.with_suffix(".meta.json").write_text(json.dumps(meta, indent=2))
        except OSError:
            pass
        if enabled_now and reuse is not None:
            meta["_ocr_marks"] = reuse
        return meta
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ── typed values ────────────────────────────────────────────────────────────


def classify_focus(udid: str, device_name: Optional[str], os_version: Optional[str],
                   *, allow_ax: bool = True) -> dict:
    """What has keyboard focus: ``{"state": "secure"|"plain"|"none"|"unknown", ...}``.

    "unknown" means AX could not answer; callers treat it as secure.
    """
    from . import ax
    name, ver = device_identity(udid, device_name, os_version)
    if not allow_ax:
        return {"state": "unknown", "reason": "ax_routing_disabled", "field": None}
    if not name or not ax.is_available():
        return {"state": "unknown", "reason": "host AX unavailable", "field": None}
    try:
        f = ax.focused_text_field(name, os_version=ver)
    except ax.AXError as exc:
        return {"state": "unknown", "reason": str(exc), "field": None}
    if f is None:
        return {"state": "none", "reason": None, "field": None}
    return {"state": "secure" if f["secure"] else "plain", "reason": None, "field": f}


def should_redact_text(secret_arg: bool, focus: dict) -> tuple[bool, Optional[str]]:
    if not enabled():
        return False, None
    if secret_arg:
        return True, "caller_secret"
    if focus.get("state") == "secure":
        return True, "secure_field"
    if focus.get("state") == "unknown":
        return True, "unclassified_field"
    return False, None


# ── reveal toggles ──────────────────────────────────────────────────────────


def _m(m: Any, key: str):
    return m.get(key) if isinstance(m, dict) else getattr(m, key, None)


def _box(m: Any) -> tuple[int, int, int, int]:
    if isinstance(m, dict) and m.get("bbox"):
        x, y, w, h = m["bbox"][:4]
        return int(x), int(y), int(w), int(h)
    return int(_m(m, "x") or 0), int(_m(m, "y") or 0), int(_m(m, "w") or 0), int(_m(m, "h") or 0)


def is_reveal_label(text: Optional[str]) -> bool:
    return bool(text) and bool(_REVEAL_LABEL.match(text))


def mark_at(marks: list, x: int, y: int):
    hits = [m for m in marks or []
            if (lambda b: b[0] <= x <= b[0] + b[2] and b[1] <= y <= b[1] + b[3])(_box(m))]
    return min(hits, key=lambda m: _box(m)[2] * _box(m)[3]) if hits else None


def reveal_guard(target_mark, marks: list) -> Optional[str]:
    """Reason to refuse a tap on *target_mark*, or None to allow it.

    Refuses a reveal-labelled control on the same row as a secure field. When
    no mark carries a role (OCR only), a reveal label cannot be cleared as
    harmless, so it is refused too.
    """
    if target_mark is None or not enabled():
        return None
    if not is_reveal_label(_m(target_mark, "text")):
        return None
    roles = [_m(m, "role") for m in marks or []]
    if not any(roles):
        return "reveal control tapped while secure fields cannot be classified"
    tx, ty, tw, th = _box(target_mark)
    for m in marks or []:
        if _m(m, "role") != "secure_text_field":
            continue
        x, y, w, h = _box(m)
        same_row = not (ty + th < y - h or ty > y + 2 * h)
        if same_row:
            return "reveal control next to a secure field"
    return None


# ── replay ──────────────────────────────────────────────────────────────────


def replay_text(args: dict) -> str:
    """The text to type for a recorded type_text step.

    A redacted step is filled from ``SIMDRIVE_REPLAY_SECRET_<KEY>`` (KEY from
    the step's ``secret_key``, else ``DEFAULT``). Without it, replay fails
    instead of typing the placeholder.
    """
    text = args.get("text", "")
    if not is_placeholder(text):
        return text
    key = re.sub(r"[^A-Za-z0-9]+", "_", str(args.get("secret_key") or "DEFAULT")).upper()
    env = f"SIMDRIVE_REPLAY_SECRET_{key}"
    value = os.environ.get(env)
    if value is None:
        raise RedactionError(
            f"recorded type_text is redacted ({text}); set {env} to replay it")
    return value
