"""Run QGMax (image-mean optimisation of two motors) from the agent / Slack.

QGMax lives in the pystream GUI. Its background watcher polls
~/.pystream/qgmax_request.json (shared NFS home), runs one optimisation cycle
for a new timestamp and reports in ~/.pystream/qgmax_response.json. This tool
uses exactly that handshake (the one XANES 2D uses), so pystream must be open
on a host that shares ~/.pystream.

  request  {"ts": T}
  ack      {"started_ts": T, ...}            (watcher picked it up)
  done     {"last_completed_ts": T, ...}
"""

import json
import os
import time

from .plugin_settings import PYSTREAM_HOME, SETTINGS_FILE

REQUEST_FILE = os.path.join(PYSTREAM_HOME, "qgmax_request.json")
RESPONSE_FILE = os.path.join(PYSTREAM_HOME, "qgmax_response.json")
SCAN_BUSY_PV = "32id:TomoScan:StartScan"       # Done / Acquire


def _read(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _motors():
    s = _read(SETTINGS_FILE).get("QGMaxDialog", {})
    return [p for p in (s.get("motor1_pv"), s.get("motor2_pv")) if p]


def _positions(pvs):
    try:
        import epics
        vals = epics.caget_many([p + ".RBV" for p in pvs], timeout=2.0,
                                connection_timeout=1.5)
        return {p: (round(float(v), 4) if v is not None else None)
                for p, v in zip(pvs, vals)}
    except Exception:
        return {}


def tool_run_qgmax(timeout_s: int = 300, force: bool = False) -> dict:
    """WRITE. Run one QGMax optimisation (moves its two motors) and wait for
    it. Needs pystream open (its QGMax watcher does the work)."""
    timeout_s = max(30, min(int(timeout_s or 300), 900))
    resp = _read(RESPONSE_FILE)
    req = _read(REQUEST_FILE)
    # A previous request that was acknowledged but never completed => running.
    if (resp.get("started_ts") and resp.get("started_ts") != resp.get("last_completed_ts")
            and time.time() - float(resp.get("started_at", 0)) < 900
            and float(req.get("ts", 0)) <= float(resp.get("started_ts", 0))):
        return {"success": False, "error": "QGMax looks busy (a run started "
                f"{int(time.time() - float(resp.get('started_at', 0)))} s ago and has not "
                "finished). Wait for it."}
    try:
        import epics
        if not force and epics.caget(SCAN_BUSY_PV, as_string=True, timeout=2.0) == "Acquire":
            return {"success": False, "error": "a TomoScan is acquiring; QGMax would move "
                    "motors under it. Retry when it is done (or force=true)."}
    except Exception:
        pass
    motors = _motors()
    before = _positions(motors)
    ts = time.time()
    try:
        with open(REQUEST_FILE, "w") as f:
            json.dump({"ts": ts}, f)
    except OSError as ex:
        return {"success": False, "error": f"cannot write the request file: {ex}"}

    t0 = time.time()
    acked = False
    while time.time() - t0 < timeout_s:
        time.sleep(1.0)
        r = _read(RESPONSE_FILE)
        if r.get("started_ts") == ts:
            acked = True
        if r.get("last_completed_ts") == ts:
            return {"success": True, "elapsed_s": round(time.time() - t0, 1),
                    "motors_before": before, "motors_after": _positions(motors)}
        if not acked and time.time() - t0 > 15:
            return {"success": False,
                    "error": "QGMax did not react within 15 s: pystream is probably not "
                             "running (its background QGMax watcher answers the request), "
                             "or runs on a host that does not share ~/.pystream."}
    return {"success": False, "acknowledged": acked,
            "error": f"QGMax had not finished after {timeout_s} s (it may still be running; "
                     "check the pystream QGMax window).",
            "motors_before": before, "motors_now": _positions(motors)}


QGMAX_TOOLS = [{
    "name": "run_qgmax",
    "description": "WRITE. Run one QGMax cycle (optimises the two QGMax "
                   "motors to maximise the image mean) via pystream's "
                   "background watcher, wait for it and report the motor "
                   "positions before/after. Refuses while a TomoScan is "
                   "acquiring or QGMax is already running. Needs pystream "
                   "open.",
    "func": tool_run_qgmax,
    "schema": {"type": "object", "properties": {
        "timeout_s": {"type": "integer"}, "force": {"type": "boolean"}}, "required": []},
}]
