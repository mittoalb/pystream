"""
Data-acquisition and reconstruction tools for bl32ID.

Reconstructions run with `tomogui-cli` from the `tomogui` conda env on the
GPU hosts (tomo2 / tomo3, shared NFS home and /data2). Everything that is
specific to this beamline (hosts, data root, model, env) lives here, so the
generic agent / Slack bridge only has to call the tools by name.

Read-only : count_acquired_data, view_reconstruction, reconstruction_status,
            list_reconstruction_jobs, reconstruction_job_status
Writes    : start_reconstruction  (launches a background job on a GPU host)

Tools never raise; they return {"error": ...}.
"""

import base64
import datetime as _dt
import io
import json
import os
import re
import shlex
import socket
import subprocess
import time

from .plugin_settings import PYSTREAM_HOME

DATA_ROOT = "/data2/32ID"
CONDA_ROOT = "/home/beams/USERTXM/conda/anaconda"
TOMOGUI_CLI = f"{CONDA_ROOT}/envs/tomogui/bin/tomogui-cli"
AI_MODEL = (f"{CONDA_ROOT}/envs/tomoguiAI/lib/python3.11/site-packages/"
            "tomogui/AImodels/datav2_518_full_finetune/epoch_10.pth")
RECON_HOSTS = ("tomo2", "tomo3")
SSH_USER = "usertxm"
JOBS_DIR = os.path.join(PYSTREAM_HOME, "recon_jobs")

# Paths end up inside a remote (tcsh) command line: keep them boring.
_BAD_PATH_CHARS = re.compile(r"""[\s'"`$!\\;&|<>(){}*?\[\]~#]""")
_SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]


# ── helpers ─────────────────────────────────────────────────────────────

def _safe_data_path(path: str):
    """(realpath, None) if `path` exists under DATA_ROOT, else (None, error)."""
    if not path or not isinstance(path, str):
        return None, "path is required"
    if _BAD_PATH_CHARS.search(path):
        return None, "path contains characters that are not allowed"
    if not os.path.isabs(path):
        path, err = _resolve_relative(path)
        if err:
            return None, err
    real = os.path.realpath(path)
    root = os.path.realpath(DATA_ROOT)
    if os.path.commonpath([real, root]) != root:
        return None, f"path must be under {DATA_ROOT}"
    if not os.path.exists(real):
        return None, f"no such file or directory: {real}"
    return real, None


def _resolve_relative(name: str):
    """'<experiment>/<file>' is taken relative to DATA_ROOT. A bare name is
    searched in the experiment folders, newest experiment first: exact file
    name, name + '.h5', then a fragment of the file name (e.g. a scan number
    such as '190'). 'latest' is the newest projection file. Within the first
    experiment that matches, the match must be unique."""
    if "/" in name:
        return os.path.join(DATA_ROOT, name), None
    if os.path.isdir(os.path.join(DATA_ROOT, name)):      # an experiment folder
        return os.path.join(DATA_ROOT, name), None
    exps = []
    with os.scandir(DATA_ROOT) as top:
        for e in top:
            if e.is_dir() and not e.name.endswith("_rec"):
                exps.append((e.stat().st_mtime, e.path))
    exps.sort(reverse=True)
    q = name.lower()
    want_latest = q in ("latest", "last", "newest")
    for _m, folder in exps:
        try:
            files = [f for f in os.scandir(folder)
                     if f.is_file() and f.name.lower().endswith((".h5", ".hdf5", ".hdf"))
                     and not os.path.splitext(f.name.lower())[0].endswith("_rec")]
        except OSError:
            continue
        if want_latest:
            if files:
                return max(files, key=lambda f: f.stat().st_mtime).path, None
            continue
        for match in (lambda n: n.lower() == q,
                      lambda n: n.lower() in (q + ".h5", q + ".hdf5"),
                      lambda n: os.path.splitext(n.lower())[0].endswith("_" + q),
                      lambda n: q in n.lower()):
            hits = [f for f in files if match(f.name)]
            if hits:
                if len(hits) == 1:
                    return hits[0].path, None
                hits.sort(key=lambda f: f.stat().st_mtime, reverse=True)
                return None, (f"{name!r} matches several files in "
                              f"{os.path.basename(folder)}, be more specific: "
                              + ", ".join(h.name for h in hits[:6]))
    return None, f"{name!r} not found under {DATA_ROOT}"


def _tomogui_remote_cmd(args) -> str:
    """`bash -lc '...'` that activates the tomogui env (the login shell on
    these hosts is tcsh, so bash is forced explicitly)."""
    inner = ("source ~/conda/anaconda/etc/profile.d/conda.sh && "
             "conda activate tomogui && tomogui-cli "
             + " ".join(shlex.quote(a) for a in args))
    return "bash -lc " + shlex.quote(inner)


def _parse_day(s: str, default: _dt.date) -> _dt.date:
    s = (s or "").strip()
    if not s:
        return default
    if s.lower() == "today":
        return _dt.date.today()
    if s.lower() == "yesterday":
        return _dt.date.today() - _dt.timedelta(days=1)
    return _dt.datetime.strptime(s, "%Y-%m-%d").date()


# ── read-only tools ─────────────────────────────────────────────────────

def tool_count_acquired_data(since: str = "", until: str = "",
                             experiment: str = "") -> dict:
    """Count acquired HDF5 datasets under /data2/32ID between two dates
    (default: last 7 days), by day and by experiment folder. Reconstruction
    output (*_rec folders / *_rec.h5) is not counted. Read-only."""
    try:
        today = _dt.date.today()
        d0 = _parse_day(since, today - _dt.timedelta(days=6))
        d1 = _parse_day(until, today)
        if d1 < d0:
            return {"error": "until is before since"}
        lo = time.mktime(d0.timetuple())
        hi = time.mktime((d1 + _dt.timedelta(days=1)).timetuple())
        want = experiment.lower().strip()
        by_day, by_exp, total_b, n = {}, {}, 0, 0
        with os.scandir(DATA_ROOT) as top:
            exps = sorted((e for e in top
                           if e.is_dir() and not e.name.endswith("_rec")
                           and (not want or want in e.name.lower())),
                          key=lambda e: e.name)
        for e in exps:
            for root, dirs, files in os.walk(e.path):
                dirs[:] = [d for d in dirs if not d.endswith("_rec")]
                if root[len(e.path):].count(os.sep) >= 2:
                    dirs[:] = []
                for f in files:
                    if not f.endswith(".h5") or f.endswith("_rec.h5"):
                        continue
                    try:
                        st = os.stat(os.path.join(root, f))
                    except OSError:
                        continue
                    if not (lo <= st.st_mtime < hi):
                        continue
                    day = time.strftime("%Y-%m-%d", time.localtime(st.st_mtime))
                    by_day[day] = by_day.get(day, 0) + 1
                    by_exp[e.name] = by_exp.get(e.name, 0) + 1
                    total_b += st.st_size
                    n += 1
        return {"root": DATA_ROOT, "since": str(d0), "until": str(d1),
                "datasets": n, "size_gb": round(total_b / 1e9, 1),
                "by_day": dict(sorted(by_day.items())),
                "by_experiment": dict(sorted(by_exp.items(),
                                             key=lambda kv: -kv[1])),
                "note": "counts every non-reconstruction .h5 file modified "
                        "in the range (includes flats/darks if saved as "
                        "separate files)"}
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}


def tool_view_reconstruction(path: str, slice: str = "mid",
                             max_dim: int = 1024) -> dict:
    """Render one slice of a reconstruction as a PNG using
    `tomogui-cli view`. `path` can be the projection .h5 (resolves to its
    *_rec output), a *_rec.h5, or a TIFF-stack folder. Read-only."""
    real, err = _safe_data_path(path)
    if err:
        return {"error": err}
    sl = str(slice or "mid").strip()
    if sl != "mid" and not sl.isdigit():
        return {"error": "slice must be 'mid' or a slice number"}
    if sl == "mid":   # this CLI version wants a number, so find the middle
        try:
            info = subprocess.run([TOMOGUI_CLI, "view", real, "--info", "--json"],
                                  capture_output=True, text=True, timeout=120)
            n = int(json.loads(info.stdout)["n_slices"])
            sl = str(n // 2)
        except Exception as ex:
            return {"error": f"could not read the slice count: "
                             f"{type(ex).__name__}: {ex}"}
    cmd = [TOMOGUI_CLI, "view", real, "--slice", sl, "--out", "-", "--quiet",
           "--pct-lo", "5", "--pct-hi", "95", "--cmap", "gray"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=180)
    except subprocess.TimeoutExpired:
        return {"error": "tomogui-cli view timed out after 180 s"}
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}
    png = p.stdout
    if not png.startswith(b"\x89PNG"):
        tail = (p.stderr or p.stdout).decode("utf-8", "replace")[-400:]
        return {"error": f"no image produced (exit {p.returncode}): {tail}"}
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(png))
        full = list(im.size)
        if im.mode in ("RGB", "RGBA"):
            im = im.convert("L")       # gray colormap: 3x smaller
        if max(im.size) > int(max_dim):
            im.thumbnail((int(max_dim), int(max_dim)))
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        png = buf.getvalue()
    except Exception:
        full = None
    return {"image_base64": base64.standard_b64encode(png).decode("ascii"),
            "media_type": "image/png", "source": real, "slice": sl,
            "original_size": full, "png_kb": round(len(png) / 1024, 1)}


def tool_reconstruction_slice_count(path: str) -> dict:
    """Number of slices in a reconstruction (tomogui-cli view --info). Read-only."""
    real, err = _safe_data_path(path)
    if err:
        return {"error": err}
    try:
        info = subprocess.run([TOMOGUI_CLI, "view", real, "--info", "--json"],
                              capture_output=True, text=True, timeout=120)
        return {"path": real, "n_slices": int(json.loads(info.stdout)["n_slices"])}
    except Exception as ex:
        return {"error": f"could not read the slice count: {type(ex).__name__}: {ex}"}


def tool_reconstruction_status(path: str) -> dict:
    """Which projection files in a folder (or next to a file) already have a
    reconstruction, via `tomogui-cli status --json`. Read-only."""
    real, err = _safe_data_path(path)
    if err:
        return {"error": err}
    folder = real if os.path.isdir(real) else os.path.dirname(real)
    try:
        p = subprocess.run([TOMOGUI_CLI, "status", folder, "--json"],
                           capture_output=True, text=True, timeout=120)
        try:
            data = json.loads(p.stdout)
        except ValueError:
            return {"error": f"unparseable output (exit {p.returncode}): "
                             f"{(p.stderr or p.stdout)[-300:]}"}
        if isinstance(data, list) and len(data) > 60:
            data = data[:60] + [f"... {len(data) - 60} more"]
        return {"folder": folder, "status": data}
    except subprocess.TimeoutExpired:
        return {"error": "tomogui-cli status timed out"}
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}


# ── reconstruction jobs ─────────────────────────────────────────────────

def _job_path(job_id, ext):
    return os.path.join(JOBS_DIR, f"{job_id}.{ext}")


def _gpu_load(host: str):
    """[(gpu_index, util_pct, mem_used_mib)] for a host, or None."""
    try:
        p = subprocess.run(
            _SSH + [f"{SSH_USER}@{host}", "nvidia-smi",
                    "--query-gpu=index,utilization.gpu,memory.used",
                    "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=20)
        rows = []
        for line in p.stdout.strip().splitlines():
            i, u, m = [x.strip() for x in line.split(",")]
            rows.append((int(i), int(u), int(m)))
        return rows or None
    except Exception:
        return None


def _pick_gpu(host: str = "auto", gpu=None):
    """(host, gpu_index, load_rows) — the least busy GPU among RECON_HOSTS."""
    hosts = RECON_HOSTS if host in ("", "auto", None) else (host,)
    if any(h not in RECON_HOSTS for h in hosts):
        return None, None, f"host must be one of {', '.join(RECON_HOSTS)}"
    best = None
    for h in hosts:
        rows = _gpu_load(h)
        if not rows:
            continue
        for i, util, mem in rows:
            if gpu is not None and int(gpu) != i:
                continue
            key = (util, mem)
            if best is None or key < best[0]:
                best = (key, h, i)
    if best is None:
        return None, None, f"no reachable GPU on {', '.join(hosts)}"
    return best[1], best[2], None


def tool_plan_reconstruction(path: str) -> dict:
    """Dry run of start_reconstruction: what would run, without starting
    anything. Read-only."""
    real, err = _safe_data_path(path)
    if err:
        return {"error": err}
    if os.path.isfile(real):
        if not real.endswith(".h5") or real.endswith("_rec.h5"):
            return {"error": "give a projection .h5 file or a folder"}
        return {"path": real, "kind": "ai-full",
                "summary": "AI rotation-centre search + full reconstruction"}
    if os.path.dirname(real) == os.path.realpath(DATA_ROOT):
        from .experiment_tools import tool_plan_experiment_reconstruction as _plan
        r = _plan(real)
        if not r.get("error"):
            r.update(path=real, kind="experiment")
        return r
    n = sum(1 for f in os.listdir(real)
            if f.endswith(".h5") and not f.endswith("_rec.h5"))
    return {"path": real, "kind": "batch", "n_files": n,
            "summary": f"AI centre + full reconstruction of {n} .h5 file(s)"}


def tool_start_reconstruction(path: str, host: str = "auto",
                              gpu: int = None) -> dict:
    """Start a reconstruction in the background on the least busy GPU of
    tomo2/tomo3. A single .h5 file runs `ai-full` (AI rotation-centre search
    then full reconstruction); a folder runs `batch --phases ai,full`.
    WRITE action. Returns {job_id, host, gpu, ...} immediately; follow it
    with reconstruction_job_status."""
    real, err = _safe_data_path(path)
    if err:
        return {"error": err, "success": False}
    if os.path.isfile(real):
        if not real.endswith(".h5") or real.endswith("_rec.h5"):
            return {"error": "give a projection .h5 file or a folder",
                    "success": False}
        args = ["ai-full", real, "--model", AI_MODEL, "--json"]
    elif os.path.dirname(real) == os.path.realpath(DATA_ROOT):
        # a whole experiment: split the missing files over the idle GPUs
        from .experiment_tools import tool_start_experiment_reconstruction as _start
        return _start(real)
    else:
        args = ["batch", "--data-folder", real, "--phases", "ai,full",
                "--model", AI_MODEL, "--json"]
    for j in tool_list_reconstruction_jobs(limit=20).get("jobs", []):
        if j.get("path") == real and j.get("state") == "running":
            return {"error": f"already running as job {j['job_id']} on "
                             f"{j['host']}", "success": False}
    h, g, err = _pick_gpu(host, gpu)
    if err:
        return {"error": err, "success": False}
    args += ["--gpu", str(g)]
    job_id = time.strftime("%Y%m%d-%H%M%S")
    os.makedirs(JOBS_DIR, exist_ok=True)
    ssh_cmd = _SSH + [f"{SSH_USER}@{h}", _tomogui_remote_cmd(args)]
    runner = (f"{shlex.join(ssh_cmd)} > {shlex.quote(_job_path(job_id, 'log'))}"
              f" 2>&1; echo $? > {shlex.quote(_job_path(job_id, 'exit'))}")
    try:
        proc = subprocess.Popen(["bash", "-c", runner], start_new_session=True,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}", "success": False}
    rec = {"job_id": job_id, "path": real, "kind": args[0], "host": h,
           "gpu": g, "started": time.time(), "pid": proc.pid,
           "launcher_host": socket.gethostname()}
    with open(_job_path(job_id, "json"), "w") as f:
        json.dump(rec, f)
    return {"success": True, "job_id": job_id, "host": h, "gpu": g,
            "kind": args[0], "path": real,
            "log": _job_path(job_id, "log")}


def _job_state(rec: dict) -> dict:
    """Merge the job record with its live state (running/done/failed)."""
    out = dict(rec)
    exit_f = _job_path(rec["job_id"], "exit")
    if os.path.exists(exit_f):
        try:
            code = int(open(exit_f).read().strip())
        except ValueError:
            code = -1
        out["state"] = "done" if code == 0 else "failed"
        out["exit_code"] = code
        out["finished"] = os.path.getmtime(exit_f)
    else:
        alive = False
        if rec.get("launcher_host") == socket.gethostname():
            try:
                os.kill(int(rec["pid"]), 0)
                alive = True
            except (OSError, ValueError):
                alive = False
        out["state"] = "running" if alive else "unknown"
    out["elapsed_min"] = round(
        (out.get("finished") or time.time()) - rec["started"]) // 60
    return out


def tool_reconstruction_job_status(job_id: str) -> dict:
    """State of one reconstruction job (running / done / failed) with the
    tail of its log. Read-only."""
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}", job_id or ""):
        return {"error": "job_id looks like 20261211-153000"}
    try:
        rec = json.load(open(_job_path(job_id, "json")))
    except (OSError, ValueError):
        return {"error": f"no such job: {job_id}"}
    out = _job_state(rec)
    try:
        with open(_job_path(job_id, "log"), "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 3000))
            out["log_tail"] = f.read().decode("utf-8", "replace")[-1500:]
    except OSError:
        out["log_tail"] = ""
    return out


def tool_list_reconstruction_jobs(limit: int = 10) -> dict:
    """Recent reconstruction jobs started through the agent, newest first,
    with their state. Read-only."""
    try:
        names = sorted((n for n in os.listdir(JOBS_DIR) if n.endswith(".json")),
                       reverse=True)[:max(1, int(limit))]
    except OSError:
        return {"jobs": []}
    jobs = []
    for n in names:
        try:
            jobs.append(_job_state(json.load(open(os.path.join(JOBS_DIR, n)))))
        except (OSError, ValueError):
            continue
    return {"jobs": jobs}


# ── registration (consumed by agent_tools.TOOLS) ────────────────────────

def _spec(name, description, func, properties=None, required=()):
    return {"name": name, "description": description, "func": func,
            "schema": {"type": "object", "properties": properties or {},
                       "required": list(required)}}


_S = {"type": "string"}

RECON_TOOLS = [
    _spec("reconstruction_slice_count",
          "Number of slices in a reconstruction. Read-only.",
          tool_reconstruction_slice_count, {"path": {"type": "string"}}, ["path"]),
    _spec("count_acquired_data",
          "How much data was acquired: number of HDF5 datasets (and GB) under "
          "/data2/32ID between two dates, by day and by experiment. Default "
          "range is the last 7 days. Use for 'how many datasets this week / "
          "today / for experiment X'. Read-only.",
          tool_count_acquired_data,
          {"since": {"type": "string", "description":
                     "YYYY-MM-DD, 'today' or 'yesterday'. Default: 6 days ago."},
           "until": {"type": "string", "description":
                     "YYYY-MM-DD (inclusive). Default: today."},
           "experiment": {"type": "string", "description":
                          "Substring of the experiment folder name, e.g. 'Das'."}}),
    _spec("view_reconstruction",
          "Show one slice of a reconstruction as an image (tomogui-cli "
          "view). path = a projection .h5 under /data2/32ID (resolves to its "
          "_rec output), a *_rec.h5, or a TIFF folder. slice = 'mid' or a "
          "number. Read-only.",
          tool_view_reconstruction,
          {"path": _S, "slice": {"type": "string", "description":
                                 "'mid' (default) or a slice number."}},
          ["path"]),
    _spec("reconstruction_status",
          "Which files in a data folder already have a reconstruction "
          "(tomogui-cli status). path = folder or a file in it under "
          "/data2/32ID. Read-only.",
          tool_reconstruction_status, {"path": _S}, ["path"]),
    _spec("start_reconstruction",
          "WRITE. Start a background reconstruction on the least busy GPU of "
          "tomo2/tomo3: a projection .h5 file -> ai-full (AI rotation centre "
          "+ full reconstruction); a folder -> batch ai,full. path must be "
          "under /data2/32ID. Returns a job_id; poll with "
          "reconstruction_job_status.",
          tool_start_reconstruction,
          {"path": _S, "host": {"type": "string", "description":
                                "tomo2, tomo3 or auto (default)."},
           "gpu": {"type": "integer"}},
          ["path"]),
    _spec("plan_reconstruction",
          "Dry run: what start_reconstruction would do for a path (file -> "
          "ai-full, folder -> batch), without starting anything. Read-only.",
          tool_plan_reconstruction, {"path": _S}, ["path"]),
    _spec("reconstruction_job_status",
          "State (running/done/failed), elapsed minutes and log tail of a "
          "reconstruction job started with start_reconstruction. Read-only.",
          tool_reconstruction_job_status, {"job_id": _S}, ["job_id"]),
    _spec("list_reconstruction_jobs",
          "Recent reconstruction jobs started through the agent, with state. "
          "Read-only.",
          tool_list_reconstruction_jobs, {"limit": {"type": "integer"}}),
]
