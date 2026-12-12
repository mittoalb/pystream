"""B-hutch vacuum gauge reading, via the CamRead webcam OCR script.

/home/beams/USERTXM/Software/CamRead/read_gauge.py decodes the 7-segment
display seen by the 32-ID-B webcam. This wraps it as a read-only agent tool
(no arguments from the caller, nothing written) and attaches a crop of the
display so a person can check the number against the picture.
"""

import os
import re
import subprocess

CAMREAD_DIR = "/home/beams/USERTXM/Software/CamRead"
TOMOGUI_PY = "/home/beams/USERTXM/conda/anaconda/envs/tomogui/bin/python"
CROP_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "gauge_crop.py")
# "<iso time> <value>  (display <text>)"
_OK_RE = re.compile(r"^(\S+)\s+([0-9.]+e[+-]\d+)\s+\(display (.*)\)\s*$")


def tool_read_b_hutch_pressure() -> dict:
    """Read the B-hutch vacuum gauge from the webcam (CamRead/read_gauge.py).
    Read-only. Returns the decoded value, or why it could not be read, plus
    an image crop of the display."""
    script = os.path.join(CAMREAD_DIR, "read_gauge.py")
    if not (os.path.exists(script) and os.path.exists(TOMOGUI_PY)):
        return {"error": "gauge reader or its python env is not installed"}
    out = {}
    try:
        p = subprocess.run([TOMOGUI_PY, script], cwd=CAMREAD_DIR,
                           capture_output=True, text=True, timeout=90)
        m = _OK_RE.match(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else None
        if p.returncode == 0 and m:
            out.update({"ok": True, "time": m.group(1),
                        "pressure": float(m.group(2)),
                        "pressure_text": m.group(2),
                        "display_text": m.group(3),
                        "note": "value as shown on the gauge display; the "
                                "unit is not recorded by the script"})
        else:
            why = {2: "could not decode the display (haze/glare or camera "
                      "moved since calibration)",
                   3: "camera error"}.get(p.returncode, "failed")
            out.update({"ok": False, "reason": why,
                        "detail": (p.stderr or p.stdout).strip()[-300:],
                        "note": "no value was read; do NOT estimate one"})
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "timed out reading the camera"}
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}
    try:
        c = subprocess.run([TOMOGUI_PY, CROP_HELPER], capture_output=True,
                           text=True, timeout=60)
        if c.returncode == 0 and c.stdout.strip():
            out["image_base64"] = c.stdout.strip()
            out["media_type"] = "image/png"
    except Exception:
        pass
    return out


GAUGE_TOOLS = [{
    "name": "read_b_hutch_pressure",
    "description": (
        "Read the B-hutch vacuum pressure from the 32-ID-B webcam looking at "
        "the green gauge display (runs CamRead/read_gauge.py, ~5 s). Returns "
        "the decoded value, or why it could not be read, and attaches a "
        "photo of the display. If ok is false, say you could not read it and "
        "show the picture. NEVER guess or estimate a value. Read-only."),
    "schema": {"type": "object", "properties": {}, "required": []},
    "func": tool_read_b_hutch_pressure,
}]
