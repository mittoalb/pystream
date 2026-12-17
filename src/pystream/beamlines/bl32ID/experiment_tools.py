"""Reconstruct a whole experiment with tomogui, spread over the free GPUs.

  plan_experiment_reconstruction   read-only: what is missing, how it would be split
  start_experiment_reconstruction  WRITE: one `tomogui-cli batch` job per GPU
                                   (AI rotation centre + full reconstruction)
  experiment_progress              read-only: done / pending / running jobs
  set_rotation_center              WRITE: store a COR in tomogui's rot_cen.json

Jobs use the same records as start_reconstruction, so reconstruction_job_status
and list_reconstruction_jobs follow them too.
"""

import json
import os
import shlex
import socket
import subprocess
import time

from . import recon_tools as _rt

# A GPU counts as free below these (another reconstruction is not running).
FREE_UTIL_PCT, FREE_MEM_MIB = 15, 3000


def _experiment_dir(name: str):
    """(folder, error). Accepts an experiment folder name/path, a file inside
    it, or 'latest' (the newest experiment)."""
    real, err = _rt._safe_data_path(name or "latest")
    if err:
        return None, err
    if os.path.isfile(real):
        real = os.path.dirname(real)
    if real.endswith("_rec"):
        real = real[:-4]
    if os.path.realpath(os.path.dirname(real)) != os.path.realpath(_rt.DATA_ROOT):
        return None, "give an experiment folder directly under " + _rt.DATA_ROOT
    return real, None


def _status(folder: str):
    p = subprocess.run([_rt.TOMOGUI_CLI, "status", folder, "--json"],
                       capture_output=True, text=True, timeout=180)
    return json.loads(p.stdout)


def _free_gpus():
    """[(host, gpu)] of GPUs that look idle, across the reconstruction hosts."""
    out = []
    for h in _rt.RECON_HOSTS:
        for i, util, mem in (_rt._gpu_load(h) or []):
            if util < FREE_UTIL_PCT and mem < FREE_MEM_MIB:
                out.append((h, i))
    return out


def _split(files, n):
    """Balance by file size: biggest first onto the lightest chunk."""
    chunks = [[0, []] for _ in range(n)]
    for f in sorted(files, key=lambda f: f.get("size", 0), reverse=True):
        c = min(chunks, key=lambda c: c[0])
        c[0] += f.get("size", 0)
        c[1].append(f["path"])
    return [c[1] for c in chunks if c[1]]


def _running_for(folder):
    return [j for j in _rt.tool_list_reconstruction_jobs(limit=60).get("jobs", [])
            if j.get("state") == "running" and j.get("experiment") == folder]


def tool_plan_experiment_reconstruction(experiment: str = "latest",
                                        max_gpus: int = 2) -> dict:
    """What reconstructing a whole experiment would do: files without a full
    reconstruction, how many have a rotation centre, and the split over the
    idle GPUs. Read-only."""
    folder, err = _experiment_dir(experiment)
    if err:
        return {"error": err}
    try:
        st = _status(folder)
    except Exception as ex:
        return {"error": f"tomogui-cli status failed: {type(ex).__name__}: {ex}"}
    pending = [f for f in st if not f.get("has_full")]
    gpus = _free_gpus()
    n = max(1, min(int(max_gpus or 2), len(gpus) or 1))
    return {"experiment": folder, "n_files": len(st), "n_done": len(st) - len(pending),
            "n_pending": len(pending),
            "pending_gb": round(sum(f.get("size", 0) for f in pending) / 1e9, 1),
            "n_pending_with_center": sum(1 for f in pending if f.get("cor")),
            "idle_gpus": [f"{h}:{g}" for h, g in gpus],
            "would_use_gpus": n,
            "already_running": [j["job_id"] for j in _running_for(folder)],
            "first_pending": [f["name"] for f in pending[:5]],
            "summary": f"{len(pending)} of {len(st)} files still need a reconstruction; "
                       f"{n} job(s) in parallel (AI centre search + full recon)"}


def tool_start_experiment_reconstruction(experiment: str = "latest",
                                         max_gpus: int = 2) -> dict:
    """WRITE. Reconstruct every file of an experiment that has no full
    reconstruction yet (AI rotation centre + full), as one batch job per idle
    GPU on tomo2/tomo3. Returns the job ids; follow with
    experiment_progress / reconstruction_job_status."""
    folder, err = _experiment_dir(experiment)
    if err:
        return {"success": False, "error": err}
    if _running_for(folder):
        return {"success": False, "error": "this experiment is already being "
                "reconstructed (jobs " + ", ".join(j["job_id"] for j in _running_for(folder)) + ")"}
    try:
        pending = [f for f in _status(folder) if not f.get("has_full")]
    except Exception as ex:
        return {"success": False, "error": f"tomogui-cli status failed: {ex}"}
    if not pending:
        return {"success": False, "error": "nothing to do: every file already has a full reconstruction"}
    gpus = _free_gpus()
    if not gpus:
        return {"success": False, "error": "no idle GPU on " + ", ".join(_rt.RECON_HOSTS)
                + " (all busy); try again later"}
    chunks = _split(pending, max(1, min(int(max_gpus or 2), len(gpus))))
    base = time.strftime("%Y%m%d-%H%M%S")
    os.makedirs(_rt.JOBS_DIR, exist_ok=True)
    jobs = []
    for k, files in enumerate(chunks):
        host, gpu = gpus[k]
        job_id = f"{base}-{chr(97 + k)}"
        listfile = os.path.join(_rt.JOBS_DIR, job_id + ".files")
        with open(listfile, "w") as f:
            f.write("\n".join(files) + "\n")
        args = ["batch", "--files-from", listfile, "--phases", "ai,full",
                "--model", _rt.AI_MODEL, "--gpu", str(gpu), "--json"]
        ssh_cmd = _rt._SSH + [f"{_rt.SSH_USER}@{host}", _rt._tomogui_remote_cmd(args)]
        runner = (f"{shlex.join(ssh_cmd)} > {shlex.quote(_rt._job_path(job_id, 'log'))}"
                  f" 2>&1; echo $? > {shlex.quote(_rt._job_path(job_id, 'exit'))}")
        try:
            proc = subprocess.Popen(["bash", "-c", runner], start_new_session=True,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except Exception as ex:
            return {"success": bool(jobs), "error": f"{type(ex).__name__}: {ex}", "jobs": jobs}
        rec = {"job_id": job_id, "path": folder, "experiment": folder, "kind": "batch",
               "host": host, "gpu": gpu, "n_files": len(files), "started": time.time(),
               "pid": proc.pid, "launcher_host": socket.gethostname()}
        with open(_rt._job_path(job_id, "json"), "w") as f:
            json.dump(rec, f)
        jobs.append({"job_id": job_id, "host": host, "gpu": gpu, "kind": "batch",
                     "n_files": len(files), "path": folder, "experiment": folder, "log": _rt._job_path(job_id, "log")})
    first = jobs[0]
    return {"success": True, "experiment": folder, "n_files": len(pending), "jobs": jobs,
            "job_id": first["job_id"], "host": first["host"], "gpu": first["gpu"],
            "kind": "batch"}


def tool_experiment_progress(experiment: str = "latest") -> dict:
    """How far an experiment's reconstruction is: files done / pending, and the
    running reconstruction jobs for it. Read-only."""
    folder, err = _experiment_dir(experiment)
    if err:
        return {"error": err}
    try:
        st = _status(folder)
    except Exception as ex:
        return {"error": f"tomogui-cli status failed: {ex}"}
    done = sum(1 for f in st if f.get("has_full"))
    jobs = [j for j in _rt.tool_list_reconstruction_jobs(limit=60).get("jobs", [])
            if j.get("experiment") == folder][:6]
    return {"experiment": folder, "n_files": len(st), "n_done": done,
            "n_pending": len(st) - done, "percent": round(100 * done / max(1, len(st)), 1),
            "jobs": [{"job_id": j["job_id"], "state": j.get("state"), "host": j.get("host"),
                      "gpu": j.get("gpu"), "n_files": j.get("n_files"),
                      "elapsed_min": j.get("elapsed_min")} for j in jobs]}


def tool_set_rotation_center(path: str, center: float) -> dict:
    """WRITE. Store the rotation centre (pixels) of one data file in tomogui's
    rot_cen.json (`tomogui-cli cor set`); used by later reconstructions."""
    real, err = _rt._safe_data_path(path)
    if err:
        return {"success": False, "error": err}
    if not os.path.isfile(real) or real.endswith("_rec.h5"):
        return {"success": False, "error": "give a projection .h5 file"}
    try:
        c = float(center)
    except (TypeError, ValueError):
        return {"success": False, "error": "center must be a number"}
    if not 0 < c < 20000:
        return {"success": False, "error": "center is outside a plausible pixel range"}
    p = subprocess.run([_rt.TOMOGUI_CLI, "cor", "set", real, f"{c:.2f}"],
                       capture_output=True, text=True, timeout=60)
    return {"success": p.returncode == 0, "path": real, "center": c,
            "error": (p.stderr or p.stdout)[-300:] if p.returncode else ""}


_S = {"type": "string"}
_I = {"type": "integer"}

EXPERIMENT_TOOLS = [
    _rt._spec("plan_experiment_reconstruction",
              "Dry run for reconstructing a whole experiment with tomogui: how many "
              "files still lack a full reconstruction, idle GPUs and the split. "
              "experiment = folder name, a file in it, or 'latest'. Read-only.",
              tool_plan_experiment_reconstruction, {"experiment": _S, "max_gpus": _I}),
    _rt._spec("start_experiment_reconstruction",
              "WRITE. Reconstruct every file of an experiment that has no full "
              "reconstruction yet (AI rotation centre + full), one batch job per "
              "idle GPU on tomo2/tomo3. Always call plan_experiment_reconstruction first.",
              tool_start_experiment_reconstruction, {"experiment": _S, "max_gpus": _I}),
    _rt._spec("experiment_progress",
              "Progress of an experiment's reconstruction: files done/pending, "
              "percent, and its running/finished jobs. Read-only.",
              tool_experiment_progress, {"experiment": _S}),
    _rt._spec("set_rotation_center",
              "WRITE. Store the rotation centre (pixels) of one projection file in "
              "tomogui's rot_cen.json for later reconstructions.",
              tool_set_rotation_center, {"path": _S, "center": {"type": "number"}},
              ["path", "center"]),
]
