"""APS Data Management (dmagic) tools: users, proposals, ESAFs, DM
experiments, DAQs, data-access emails, TomoScan user-info tagging.

dmagic and the DM SDK live in the `dm` conda env, not in the env the agent
runs in, so every call goes through dm_bridge.py executed by that env's
Python (JSON on stdin/stdout). See dm_bridge.py for what each action does.

  dm_query   read-only, no dialog
  dm_manage  WRITE (in WRITE_TOOLS -> Yes/No dialog)

Optional: when the dm env python is not found the tools are not offered.
"""

import glob
import json
import os
import re
import shutil
import subprocess
import sys

_BRIDGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dm_bridge.py")
# Nothing here is site-specific; everything is discovered (env vars win):
#   PYSTREAM_DM_PYTHON  python of an env that has dmagic (default: a conda env
#                       named "dm" next to the running env, or the env of the
#                       `dmagic` command on PATH)
#   DM_SETUP_FILE       APS DM station setup script to take DM_* settings from
#                       (default: /home/dm_*/etc/dm.setup.sh, if any)
_MAX_STR = 600          # long ESAF descriptions etc. are trimmed
_MAX_LIST = 150

READ_ACTIONS = ("config", "current", "beamtimes", "beamtime", "esafs", "esaf",
                "experiments", "experiment", "user", "daq_status", "collected",
                "tag_pvs", "slides_url")
WRITE_ACTIONS = ("create", "create_manual", "add_users", "remove_users",
                 "daq_start", "daq_stop", "upload", "tag", "tag_experiment",
                 "email", "delete", "set_config")


def _conda_roots():
    roots = []
    for p in (sys.prefix, os.environ.get("CONDA_PREFIX", "")):
        if p and os.path.basename(os.path.dirname(p)) == "envs":
            roots.append(os.path.dirname(os.path.dirname(p)))
        elif p:
            roots.append(p)
    exe = os.environ.get("CONDA_EXE", "")
    if exe:
        roots.append(os.path.dirname(os.path.dirname(exe)))
    return list(dict.fromkeys(roots))


def _has_dmagic(py):
    env = os.path.dirname(os.path.dirname(py))
    return bool(glob.glob(os.path.join(env, "lib", "python3*", "site-packages", "dmagic")))


def _python():
    """Python of an environment that has dmagic, or None (tools not offered)."""
    cands = [os.environ.get("PYSTREAM_DM_PYTHON", "")]
    cands += [os.path.join(r, "envs", "dm", "bin", "python") for r in _conda_roots()]
    exe = shutil.which("dmagic")
    if exe:
        cands.append(os.path.join(os.path.dirname(exe), "python"))
    for p in cands:
        if p and os.access(p, os.X_OK) and _has_dmagic(p):
            return p
    return None


def _env():
    """The agent may be started without the DM_* exports from ~/.bashrc;
    take the missing ones from the station's DM setup script (plain
    `export DM_X=...` lines only; the script itself activates another
    conda env, so it is not sourced)."""
    env = dict(os.environ)
    setup = os.environ.get("DM_SETUP_FILE") or next(
        iter(sorted(glob.glob("/home/dm_*/etc/dm.setup.sh"))), "")
    try:
        with open(setup) as f:
            for line in f:
                m = re.match(r"\s*export\s+(DM_\w+)=(.*)$", line)
                if m and m.group(1) not in env:
                    env[m.group(1)] = m.group(2).strip().strip("'\"")
    except OSError:
        pass
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    return env


def _trim(o):
    if isinstance(o, str):
        return o if len(o) <= _MAX_STR else o[:_MAX_STR] + "…"
    if isinstance(o, list):
        out = [_trim(v) for v in o[:_MAX_LIST]]
        if len(o) > _MAX_LIST:
            out.append(f"… {len(o) - _MAX_LIST} more")
        return out
    if isinstance(o, dict):
        return {k: _trim(v) for k, v in o.items()}
    return o


def _call(req: dict, timeout: int) -> dict:
    py = _python()
    if py is None:
        return {"ok": False, "error": "no python environment with dmagic found "
                "(set PYSTREAM_DM_PYTHON)"}
    try:
        p = subprocess.run([py, "-I", _BRIDGE], input=json.dumps(req),
                           capture_output=True, text=True, timeout=timeout,
                           env=_env(), cwd="/tmp")
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"dmagic did not answer within {timeout} s "
                "(DM / scheduling web service slow or unreachable)"}
    except Exception as ex:
        return {"ok": False, "error": f"cannot run the dm bridge: {ex}"}
    try:
        res = json.loads(p.stdout)
    except ValueError:
        return {"ok": False, "error": "dm bridge crashed",
                "stderr": p.stderr[-2000:], "returncode": p.returncode}
    return _trim(res)


def _req(action, args):
    return {"action": action, **{k: v for k, v in args.items() if v not in (None, "")}}


def tool_dm_query(action: str, **kw) -> dict:
    if action not in READ_ACTIONS:
        return {"ok": False, "error": f"unknown read action {action!r}; "
                f"use one of {list(READ_ACTIONS)} (writes go through dm_manage)"}
    return _check_pvs(_call(_req(action, kw), timeout=150))


def _check_pvs(res):
    """tag / tag_pvs return the user-info PVs; all None = IOC not answering."""
    pvs = (res.get("result") or {}).get("pvs") if isinstance(res.get("result"), dict) else None
    if res.get("ok") and pvs and all(v is None for v in pvs.values()):
        res["ok"] = False
        res["error"] = "no user-info PV answered: the TomoScan IOC is down or unreachable"
    return res


def tool_dm_manage(action: str, **kw) -> dict:
    if action not in WRITE_ACTIONS:
        return {"ok": False, "error": f"unknown write action {action!r}; "
                f"use one of {list(WRITE_ACTIONS)} (reads go through dm_query)"}
    return _check_pvs(_call(_req(action, kw), timeout=600))


_COMMON = {
    "exp_name": {"type": "string", "description": "DM experiment name, "
                 "e.g. 2026-12-Das-1020657 (dm_query experiments lists them)"},
    "gup": {"type": "string", "description": "GUP / proposal number"},
    "badges": {"type": "string", "description": "Comma-separated badge "
               "numbers (DM usernames are 'd'+badge)"},
    "set_days": {"type": "number", "description": "Day offset from today for "
                 "'current'/'tag' (default: `set` in ~/dmagic.conf)"},
}

DM_TOOLS = [
    {
        "name": "dm_query",
        "description": (
            "Read APS Data Management / scheduling info via dmagic (no dialog). "
            "action: config (dmagic.conf + DM_* env) | current (proposal active "
            "now: PI, GUP, title, dates, user emails, ESAF users/DOI) | "
            "beamtimes (start_date/end_date, default Jan 1→today) | beamtime "
            "(gup: proposal details + its DM experiments) | esafs (start_date/"
            "end_date, default this month) | esaf (esaf: users with names/"
            "emails, DOI) | experiments (DM experiments of the station, years=2) | "
            "experiment (exp_name: dirs, users with names/emails, who was already "
            "emailed, Globus link) | user (badges: name/email) | daq_status "
            "(running DAQs, file counts, errors) | collected (beamtime → DM "
            "experiment, start_date/end_date) | tag_pvs (TomoScan user-info PVs) | "
            "slides_url (gup: tomolog Google Slides deck). "
            "Returns {ok, result, log, error}."),
        "func": tool_dm_query,
        "available": lambda: _python() is not None,   # dm conda env present
        "schema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": list(READ_ACTIONS)},
            **_COMMON,
            "esaf": {"type": "string", "description": "ESAF number"},
            "start_date": {"type": "string", "description": "YYYY-MM-DD"},
            "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            "years": {"type": "integer", "description": "experiments: years back"},
        }, "required": ["action"]},
    },
    {
        "name": "dm_manage",
        "description": (
            "WRITE. Change APS Data Management state via dmagic (Yes/No dialog). "
            "State the action and its target in one line before calling. "
            "action: create (gup: DM experiment from the schedule + all proposal/"
            "ESAF users) | create_manual (commissioning: last_name, first_name, "
            "title, gup=0, start/end YYYY-MM-DD, email, institution, badges) | "
            "add_users / remove_users (exp_name, badges) | daq_start (exp_name; "
            "continuous sync of data_top_dir/<exp> and <exp>_rec to Sojourner; "
            "data_host/data_top_dir default from dmagic.conf) | daq_stop "
            "(exp_name) | upload (exp_name, one-shot) | tag (write the active "
            "proposal into the TomoScan user PVs) | tag_experiment (exp_name → "
            "user PVs) | email (exp_name, mode=all|new|test, optional "
            "presentation_url; sends the Globus data-access email — 'test' goes "
            "only to the secondary beamline contact) | delete (exp_name AND "
            "confirm_name identical; PERMANENTLY deletes the DM experiment and "
            "its data on Sojourner — only when the user explicitly asked, naming "
            "it) | set_config (section, key, value in ~/dmagic.conf). "
            "Look the target up with dm_query first."),
        "func": tool_dm_manage,
        "available": lambda: _python() is not None,   # dm conda env present
        "schema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": list(WRITE_ACTIONS)},
            **_COMMON,
            "confirm_name": {"type": "string", "description": "delete: repeat exp_name"},
            "mode": {"type": "string", "enum": ["all", "new", "test"]},
            "presentation_url": {"type": "string"},
            "last_name": {"type": "string"}, "first_name": {"type": "string"},
            "title": {"type": "string"}, "institution": {"type": "string"},
            "email": {"type": "string"},
            "start": {"type": "string", "description": "YYYY-MM-DD"},
            "end": {"type": "string", "description": "YYYY-MM-DD"},
            "data_host": {"type": "string"}, "data_top_dir": {"type": "string"},
            "dm_direct_mount": {"type": "boolean"},
            "section": {"type": "string"}, "key": {"type": "string"},
            "value": {"type": "string"},
        }, "required": ["action"]},
    },
]
