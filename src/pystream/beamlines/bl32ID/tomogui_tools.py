"""What tomogui knows about a data set (read-only).

Per experiment folder tomogui keeps
  rot_cen.json       {<projection file>: center of rotation}
  recon_params.json  {<projection file>: {recon_way, cor_method, cuda_*, params}}
and writes reconstructions to <experiment>_rec/<name>_rec.h5.
This tool reads those files (and `tomogui-cli view --info`) and never writes.
"""

import json
import os
import subprocess

from . import recon_tools as _rt


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _source_for(real: str) -> str:
    """Projection file for a *_rec.h5 path (so a reconstruction can be asked about too)."""
    if real.endswith("_rec.h5"):
        folder = os.path.dirname(real)
        src_folder = folder[:-4] if folder.endswith("_rec") else folder
        return os.path.join(src_folder, os.path.basename(real)[:-len("_rec.h5")] + ".h5")
    return real


def _rec_path(src: str) -> str:
    folder, name = os.path.split(src)
    return os.path.join(folder + "_rec", os.path.splitext(name)[0] + "_rec.h5")


def _recon_params_in_file(rec: str) -> dict:
    """Parameters tomocupy stored in the reconstruction file itself
    (process/tomocupy-*/reconstruction/*)."""
    out = {}
    try:
        import h5py
        with h5py.File(rec, "r") as f:
            for tool, grp in (f.get("process") or {}).items():
                sub = grp.get("reconstruction") if hasattr(grp, "get") else None
                if sub is None:
                    continue
                out["_tool"] = tool
                for k, d in sub.items():
                    try:
                        v = d[()]
                        v = v[0] if getattr(v, "shape", None) == (1,) else v
                        out[k] = v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)
                    except Exception:
                        pass
                break
    except Exception as ex:
        out["_error"] = f"{type(ex).__name__}: {ex}"
    return out


def _experiment_summary(folder: str) -> dict:
    cor = _load(os.path.join(folder, "rot_cen.json"))
    projs = [e for e in os.listdir(folder) if e.lower().endswith(".h5")
             and not e.lower().endswith("_rec.h5")]
    done = [p for p in projs if os.path.exists(_rec_path(os.path.join(folder, p)))]
    last = sorted(((os.path.getmtime(_rec_path(os.path.join(folder, p))), p) for p in done),
                  reverse=True)[:5]
    return {"experiment": os.path.basename(folder), "n_projection_files": len(projs),
            "n_reconstructed": len(done), "n_with_center_of_rotation": len(cor),
            "latest_reconstructions": [p for _t, p in last]}


def tool_tomogui_info(path: str, stats: bool = False) -> dict:
    """What tomogui holds for a data set: center of rotation, reconstruction
    settings (only the ones switched on), whether/when it was reconstructed,
    volume size (and value statistics with stats=true). With an experiment
    folder: a summary of how much is reconstructed. Read-only."""
    real, err = _rt._safe_data_path(path)
    if err:
        return {"error": err}
    if os.path.isdir(real):
        folder = real[:-4] if real.endswith("_rec") else real
        return _experiment_summary(folder)
    src = _source_for(real)
    folder = os.path.dirname(src)
    out = {"file": src}
    cor = _load(os.path.join(folder, "rot_cen.json")).get(src)
    out["center_of_rotation"] = float(cor) if cor not in (None, "") else None
    rp = _load(os.path.join(folder, "recon_params.json")).get(src)
    if rp:
        out["settings"] = {k: rp[k] for k in ("recon_way", "recon_way_full", "cor_method",
                                              "cor_method_full", "cuda_try", "cuda_full",
                                              "use_conf") if k in rp}
        out["options_enabled"] = {k: v.get("value") for k, v in (rp.get("params") or {}).items()
                                  if isinstance(v, dict) and v.get("include")}
    rec = _rec_path(src)
    if os.path.exists(rec):
        import time
        out["reconstruction"] = {"path": rec, "size_gb": round(os.path.getsize(rec) / 1e9, 2),
                                 "modified": time.strftime("%Y-%m-%d %H:%M:%S",
                                                           time.localtime(os.path.getmtime(rec)))}
        used = _recon_params_in_file(rec)
        if used:
            out["reconstruction"]["parameters_used"] = used
            if out["center_of_rotation"] is None and "rotation-axis" in used:
                try:
                    out["center_of_rotation"] = float(used["rotation-axis"])
                    out["center_of_rotation_source"] = "stored in the reconstruction file"
                except ValueError:
                    pass
        cmd = [_rt.TOMOGUI_CLI, "view", src, "--info", "--json"] + (["--stats"] if stats else [])
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            info = json.loads(p.stdout)
            out["reconstruction"].update(n_slices=info.get("n_slices"), shape=info.get("shape"))
            if stats:
                out["reconstruction"]["value_stats"] = info.get("stats")
        except Exception as ex:
            out["reconstruction"]["info_error"] = f"{type(ex).__name__}: {ex}"
    else:
        out["reconstruction"] = None
    if out["center_of_rotation"] is None and not rp and out["reconstruction"] is None:
        out["note"] = "tomogui has no record for this file (never reconstructed here)"
    return out


TOMOGUI_TOOLS = [{
    "name": "tomogui_info",
    "description": "What tomogui knows about a data set: center of rotation "
                   "(COR), reconstruction settings, whether and when it was "
                   "reconstructed, number of slices / volume shape (stats=true "
                   "adds value statistics). path = file name, scan number, or "
                   "an experiment folder (then: how many files are "
                   "reconstructed, how many have a COR). Read-only.",
    "func": tool_tomogui_info,
    "schema": {"type": "object", "properties": {
        "path": {"type": "string"}, "stats": {"type": "boolean"}}, "required": ["path"]},
}]
