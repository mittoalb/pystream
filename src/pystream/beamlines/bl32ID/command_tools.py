"""
Conda environments and a catalog of named commands for bl32ID.

The agent never gets a free-form shell. Instead it can run *recipes* from a
catalog: a named command template with a conda env, a host and typed,
validated parameters (data conversion, rendering, ...). Recipes live in
~/.pystream/commands.json (the file is re-read on every call, entries there
override the built-in defaults below), so new ones need no code change.

Read-only: list_conda_envs, list_conda_packages, list_catalog_commands,
           run_info_command (only recipes marked "readonly": true, run now)
Write    : run_command      (any recipe, background job, held for the bot
                             manager's confirmation by the Slack bridge)
Jobs reuse recon_tools' job records, so command_job_status works for both.

Where recipes are defined (later wins): built-ins below, then
~/.pystream/commands.json, then the "commands" key of the bot config
~/.pystream/slack_bridge.json. "command" is either an argv list or a shell
string (run with bash -c; every {param} is shell-quoted automatically).
Optional "cwd" (absolute folder) is entered first; "env" may be omitted.

Catalog entry:
  "name": {
    "description": "...",
    "env": "tomogui",                  # conda env under CONDA_ROOT/envs
    "host": "local" | txm4 | txmthree | tomo1-3 | "auto-gpu",
    "command": ["h5ls", "-r", "{path}"],   # argv; {param} placeholders
    "params": {"path": {"type": "data_path"},
               "n": {"type": "int", "min": 1, "max": 100, "default": 10},
               "mode": {"type": "choice", "values": ["a", "b"]},
               "tag": {"type": "text"}},
    "readonly": true,                  # safe to run for any user, no job
    "timeout_s": 120
  }
`{outdir}` in the command is replaced by a fresh output folder under
~/.pystream/exports/<job_id> (created for the job).
"""

import json
import os
import re
import shlex
import socket
import subprocess
import time

from . import recon_tools as _rt
from .plugin_settings import PYSTREAM_HOME

CONDA_ROOT = _rt.CONDA_ROOT
ENVS_DIR = os.path.join(CONDA_ROOT, "envs")
CATALOG_FILE = os.path.join(PYSTREAM_HOME, "commands.json")
BRIDGE_CONFIG = os.path.join(PYSTREAM_HOME, "slack_bridge.json")  # key "commands"
ALLOWED_HOSTS = ("local", "txm4", "txmthree", "tomo1", "tomo2", "tomo3")
_CWD_OK = re.compile(r"^/[A-Za-z0-9_./-]{0,200}$")
EXPORTS_DIR = os.path.join(PYSTREAM_HOME, "exports")
_ENV_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
_TEXT_OK = re.compile(r"^[A-Za-z0-9_.,:=+@%/-]{1,80}$")

DEFAULT_CATALOG = {
    "h5_contents": {
        "description": "List the groups and datasets inside an HDF5 file "
                       "(h5ls -r).",
        "env": "tomogui", "host": "local", "readonly": True, "timeout_s": 60,
        "command": ["h5ls", "-r", "{path}"],
        "params": {"path": {"type": "data_path"}},
    },
    "export_slices": {
        "description": "Render slices of a reconstruction to PNG files "
                       "(tomogui-cli view). slices: 'every:64', 'A:B:S', "
                       "'A,B,C' or 'all'. Output goes to {outdir}.",
        "env": "tomogui", "host": "local", "timeout_s": 900,
        "command": ["tomogui-cli", "view", "{path}", "--slices", "{slices}",
                    "--out", "{outdir}", "--quiet"],
        "params": {"path": {"type": "data_path"},
                   "slices": {"type": "text", "default": "every:64"}},
    },
}


# ── conda ───────────────────────────────────────────────────────────────

def tool_list_conda_envs() -> dict:
    """Conda environments with their Python version. Read-only, instant."""
    try:
        out = []
        for name in sorted(os.listdir(ENVS_DIR)):
            py = os.path.join(ENVS_DIR, name, "bin", "python")
            if not os.path.exists(py):
                continue
            ver = ""
            try:
                meta = [f for f in os.listdir(os.path.join(ENVS_DIR, name, "conda-meta"))
                        if f.startswith("python-3") or re.match(r"python-\d", f)]
                if meta:
                    ver = meta[0].split("-")[1]
            except OSError:
                pass
            out.append({"name": name, "python": ver})
        return {"root": ENVS_DIR, "envs": out}
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}


def tool_list_conda_packages(env: str, filter: str = "") -> dict:
    """Installed packages of one conda env (name, version), optionally
    filtered by a substring. Read-only."""
    if not _ENV_NAME.match(env or ""):
        return {"error": "env must be a conda env name, see list_conda_envs"}
    meta = os.path.join(ENVS_DIR, env, "conda-meta")
    if not os.path.isdir(meta):
        return {"error": f"no such env: {env}"}
    want = (filter or "").lower()
    pk = []
    for f in sorted(os.listdir(meta)):
        if not f.endswith(".json"):
            continue
        parts = f[:-5].rsplit("-", 2)
        if len(parts) == 3 and (not want or want in parts[0].lower()):
            pk.append({"name": parts[0], "version": parts[1]})
    return {"env": env, "n_packages": len(pk), "packages": pk[:150],
            "truncated": len(pk) > 150}


# ── catalog ─────────────────────────────────────────────────────────────

def _load_catalog() -> dict:
    cat = {k: dict(v) for k, v in DEFAULT_CATALOG.items()}
    for fn, key in ((CATALOG_FILE, None), (BRIDGE_CONFIG, "commands")):
        try:
            with open(fn) as f:
                user = json.load(f)
            if key:
                user = user.get(key)
            if isinstance(user, dict):
                cat.update({k: v for k, v in user.items() if isinstance(v, dict)})
        except (OSError, ValueError, AttributeError):
            pass
    return cat


def tool_list_catalog_commands() -> dict:
    """The named commands the agent can run, with their parameters. Read-only."""
    out = []
    for name, r in sorted(_load_catalog().items()):
        out.append({"name": name, "description": r.get("description", ""),
                    "params": r.get("params", {}),
                    "readonly": bool(r.get("readonly")),
                    "env": r.get("env"), "host": r.get("host", "local")})
    return {"commands": out, "catalog_file": CATALOG_FILE}


def _validate_params(recipe: dict, given: dict):
    """(clean_values, error). Every value is checked against its declared type."""
    given = dict(given or {})
    spec = recipe.get("params", {}) or {}
    extra = set(given) - set(spec)
    if extra:
        return None, f"unknown parameter(s): {', '.join(sorted(extra))}"
    vals = {}
    for pname, p in spec.items():
        if pname in given:
            v = given[pname]
        elif "default" in p:
            v = p["default"]
        else:
            return None, f"missing parameter: {pname}"
        t = p.get("type", "text")
        if t == "data_path":
            real, err = _rt._safe_data_path(str(v))
            if err:
                return None, f"{pname}: {err}"
            v = real
        elif t == "int":
            try:
                v = int(v)
            except (TypeError, ValueError):
                return None, f"{pname}: must be an integer"
            if v < p.get("min", -10**9) or v > p.get("max", 10**9):
                return None, f"{pname}: must be between {p.get('min')} and {p.get('max')}"
        elif t == "choice":
            if str(v) not in [str(x) for x in p.get("values", [])]:
                return None, f"{pname}: must be one of {p.get('values')}"
            v = str(v)
        else:
            v = str(v)
            if not _TEXT_OK.match(v):
                return None, (f"{pname}: only letters, digits and _ . , : = + @ % / - "
                              "are allowed (max 80 characters)")
        vals[pname] = v
    return vals, None


def _argv(recipe: dict, vals: dict, outdir: str = ""):
    cmd = recipe.get("command")
    if isinstance(cmd, str) and cmd.strip():
        q = {k: shlex.quote(str(v)) for k, v in vals.items()}
        q["outdir"] = shlex.quote(outdir)
        try:
            return ["bash", "-c", cmd.format_map(q)], None
        except (KeyError, IndexError, ValueError) as ex:
            return None, f"bad placeholder in recipe command: {ex}"
    if not (isinstance(cmd, list) and cmd and all(isinstance(c, str) for c in cmd)):
        return None, "recipe has no valid 'command' list"
    try:
        return [c.format_map(dict(vals, outdir=outdir)) for c in cmd], None
    except (KeyError, IndexError, ValueError) as ex:
        return None, f"bad placeholder in recipe command: {ex}"


def _inner_cmd(env: str, argv: list, cwd: str = "") -> str:
    pre = f"cd {shlex.quote(cwd)} && " if cwd else ""
    if env:
        pre += ("source ~/conda/anaconda/etc/profile.d/conda.sh && "
                f"conda activate {env} && ")
    return pre + " ".join(shlex.quote(a) for a in argv)


def _full_cmd(recipe: dict, env: str, argv: list, host: str):
    """The process argv that runs `argv` in conda env `env` on `host`."""
    inner = _inner_cmd(env, argv, recipe.get("cwd", ""))
    if host == "local":
        return ["bash", "-c", inner]
    return _rt._SSH + [f"{_rt.SSH_USER}@{host}", "bash -lc " + shlex.quote(inner)]


def _prepare(name: str, params: dict, outdir_for: str = ""):
    """(recipe, env, host, argv, vals, error) for a catalog recipe."""
    recipe = _load_catalog().get(name)
    if recipe is None:
        return None, None, None, None, None, \
            f"no such command: {name}; see list_catalog_commands"
    env = recipe.get("env", "") or ""
    if env and (not _ENV_NAME.match(env)
                or not os.path.isdir(os.path.join(ENVS_DIR, env))):
        return None, None, None, None, None, f"recipe env {env!r} does not exist"
    cwd = recipe.get("cwd", "")
    if cwd and not _CWD_OK.match(cwd):
        return None, None, None, None, None, f"recipe cwd {cwd!r} is not an allowed path"
    vals, err = _validate_params(recipe, params)
    if err:
        return None, None, None, None, None, err
    host = recipe.get("host", "local")
    if host == "auto-gpu":
        host, _g, err = _rt._pick_gpu("auto", None)
        if err:
            return None, None, None, None, None, err
    elif host not in ALLOWED_HOSTS:
        return None, None, None, None, None, f"recipe host {host!r} is not allowed"
    argv, err = _argv(recipe, vals, outdir_for)
    if err:
        return None, None, None, None, None, err
    return recipe, env, host, argv, vals, None


def tool_run_info_command(name: str, params: dict = None) -> dict:
    """Run a catalog recipe marked "readonly" now and return its output.
    Read-only recipes only; anything else needs run_command."""
    recipe, env, host, argv, vals, err = _prepare(name, params)
    if err:
        return {"error": err}
    if not recipe.get("readonly"):
        return {"error": f"{name} is not a read-only command; it needs run_command "
                         "(bot manager, with confirmation)"}
    try:
        p = subprocess.run(_full_cmd(recipe, env, argv, host), capture_output=True,
                           text=True, timeout=int(recipe.get("timeout_s", 120)))
    except subprocess.TimeoutExpired:
        return {"error": f"{name} timed out"}
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}
    out = (p.stdout or "")
    return {"command": name, "exit_code": p.returncode,
            "output": out[:6000], "truncated": len(out) > 6000,
            "stderr": (p.stderr or "")[-500:] if p.returncode else ""}


def tool_run_command(name: str, params: dict = None) -> dict:
    """WRITE. Start a catalog recipe as a background job. Returns a job_id;
    follow it with command_job_status."""
    job_id = time.strftime("%Y%m%d-%H%M%S")
    outdir = os.path.join(EXPORTS_DIR, job_id)
    recipe, env, host, argv, vals, err = _prepare(name, params, outdir)
    if err:
        return {"error": err, "success": False}
    if "{outdir}" in " ".join(recipe.get("command", [])):
        os.makedirs(outdir, exist_ok=True)
    os.makedirs(_rt.JOBS_DIR, exist_ok=True)
    runner = (f"{shlex.join(_full_cmd(recipe, env, argv, host))} > "
              f"{shlex.quote(_rt._job_path(job_id, 'log'))} 2>&1; echo $? > "
              f"{shlex.quote(_rt._job_path(job_id, 'exit'))}")
    try:
        proc = subprocess.Popen(["bash", "-c", runner], start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}", "success": False}
    path = next((v for k, v in vals.items()
                 if recipe["params"][k].get("type") == "data_path"), "")
    rec = {"job_id": job_id, "path": path, "kind": name, "host": host, "gpu": None,
           "started": time.time(), "pid": proc.pid,
           "launcher_host": socket.gethostname(), "outdir": outdir}
    with open(_rt._job_path(job_id, "json"), "w") as f:
        json.dump(rec, f)
    return {"success": True, "job_id": job_id, "kind": name, "host": host,
            "path": path, "outdir": outdir if os.path.isdir(outdir) else "",
            "log": _rt._job_path(job_id, "log")}


# ── registration (consumed by agent_tools.TOOLS) ────────────────────────

_S = {"type": "string"}
_PARAMS = {"type": "object", "description":
           "Parameter values by name, as listed by list_catalog_commands."}

COMMAND_TOOLS = [
    _rt._spec("list_conda_envs",
              "List the conda environments (name, Python version). Read-only.",
              tool_list_conda_envs),
    _rt._spec("list_conda_packages",
              "Packages installed in one conda env, optionally filtered by a "
              "substring (e.g. env='tomocupy', filter='cuda'). Read-only.",
              tool_list_conda_packages, {"env": _S, "filter": _S}, ["env"]),
    _rt._spec("list_catalog_commands",
              "The named commands (data conversion, rendering, ...) that can "
              "be run, with their parameters and whether they are read-only. "
              "Call this before run_info_command / run_command. Read-only.",
              tool_list_catalog_commands),
    _rt._spec("run_info_command",
              "Run a catalog command that is marked readonly (e.g. h5_contents) "
              "and return its output now. Refuses everything else.",
              tool_run_info_command, {"name": _S, "params": _PARAMS}, ["name"]),
    _rt._spec("run_command",
              "WRITE. Run any catalog command as a background job (conda env "
              "and host come from the recipe). Returns job_id; report progress "
              "with command_job_status. Only commands from the catalog, with "
              "validated parameters: no free-form shell.",
              tool_run_command, {"name": _S, "params": _PARAMS}, ["name"]),
    _rt._spec("command_job_status",
              "State (running/done/failed), elapsed minutes and log tail of a "
              "job started with run_command (or start_reconstruction). "
              "Read-only.",
              _rt.tool_reconstruction_job_status, {"job_id": _S}, ["job_id"]),
]
