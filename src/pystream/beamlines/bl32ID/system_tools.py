"""Read-only host health tools for bl32ID (disk space).

`disk_usage` answers "how much space is left on /data2 / on txm4's disk?".
It never runs caller-supplied commands: the path must be on a short list and
the host must be a known beamline machine; remote hosts get one fixed
`df -P -k <path>` over ssh.
"""

import os
import shutil
import socket
import subprocess

# Shared NFS volumes show the same numbers from every host.
ALLOWED_PATHS = ("/data2", "/data", "/home", "/tmp", "/")
ALLOWED_HOSTS = ("txm4", "txmthree", "tomo1", "tomo2", "tomo3")
SSH_USER = "usertxm"
_SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]


def _gb(n):
    return round(n / 1e9, 1)


# One fixed command; nothing from the caller is ever put on a command line
# except the (allow-listed) host name and, for a single path, an allow-listed path.
_DF_ALL = ["df", "-P", "-k", "-T", "-x", "tmpfs", "-x", "devtmpfs",
           "-x", "squashfs", "-x", "overlay", "-x", "efivarfs"]


def _parse_df(out: str) -> list:
    rows = []
    for line in out.strip().splitlines()[1:]:
        f = line.split(None, 6)
        if len(f) < 7:
            continue
        try:
            total, used, free = int(f[2]) * 1024, int(f[3]) * 1024, int(f[4]) * 1024
        except ValueError:
            continue
        rows.append({"mount": f[6], "filesystem": f[0], "type": f[1],
                     "shared": f[1].startswith("nfs") or ":" in f[0],
                     "total_gb": _gb(total), "used_gb": _gb(used),
                     "free_gb": _gb(free),
                     "percent_used": round(100 * used / total, 1) if total else None})
    return rows


def _df(host: str, here: str, args) -> list:
    if host in ("", here):
        p = subprocess.run(args, capture_output=True, text=True, timeout=30)
    else:
        p = subprocess.run(_SSH + [f"{SSH_USER}@{host}"] + args,
                           capture_output=True, text=True, timeout=40)
    return _parse_df(p.stdout)


def tool_disk_usage(path: str = "all", host: str = "") -> dict:
    """Free / used space. Default: EVERY mounted disk on one host
    (host="" = the machine the bot runs on) or on all beamline hosts
    (host="all"; shared network disks are listed once). path may instead be
    one of /data2 /data /home /tmp / for a single disk. Read-only."""
    path = (path or "all").strip()
    host = (host or "").strip().lower()
    here = socket.gethostname().split(".")[0].lower()
    if path != "all":
        path = path.rstrip("/") or "/"
        if path not in ALLOWED_PATHS:
            return {"error": f"path must be 'all' or one of {', '.join(ALLOWED_PATHS)}"}
    if host not in ("", "all", here) and host not in ALLOWED_HOSTS:
        return {"error": f"host must be 'all' or one of {', '.join(ALLOWED_HOSTS)}"}
    args = _DF_ALL if path == "all" else ["df", "-P", "-k", "-T", path]
    try:
        if host == "all":
            hosts, shared, local, errors = ALLOWED_HOSTS, {}, {}, {}
            for h in hosts:
                try:
                    rows = _df(h, here, args)
                except Exception as ex:
                    errors[h] = f"{type(ex).__name__}"
                    continue
                if not rows:
                    errors[h] = "no answer"
                for r in rows:
                    if r["shared"]:
                        e = shared.setdefault((r["filesystem"], r["mount"]),
                                              dict(r, hosts=[]))
                        e["hosts"].append(h)
                    else:
                        local.setdefault(h, []).append(r)
            return {"shared_disks": [dict(v, shared=None) for v in shared.values()],
                    "local_disks": local, "unreachable": errors}
        rows = _df(host, here, args)
        if not rows:
            return {"error": "no disk information returned"}
        return {"host": host or here, "disks": rows}
    except subprocess.TimeoutExpired:
        return {"error": "timed out (a network disk may be hanging)"}
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}


SYSTEM_TOOLS = [{
    "name": "disk_usage",
    "description": (
        "Disk space (GB total/used/free, % used) for EVERY mounted disk. "
        "Default = all disks on this machine; host='all' = all disks on all "
        "beamline hosts (txm4, txmthree, tomo1, tomo2, tomo3) with shared "
        "network disks listed once; host=<name> for one host. Use "
        "path=/data2 (or /data, /home, /tmp, /) only for a single disk. "
        "Use for 'how full are the disks', 'space left on /data2', "
        "'any disk almost full?'. Read-only."),
    "schema": {"type": "object", "properties": {
        "path": {"type": "string", "description": "'all' (default) or /data2, /data, /home, /tmp, /"},
        "host": {"type": "string", "description": "'' = local, 'all', or txm4, txmthree, tomo1, tomo2, tomo3"}},
        "required": []},
    "func": tool_disk_usage,
}]
