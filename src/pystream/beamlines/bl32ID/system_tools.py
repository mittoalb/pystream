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


def tool_disk_usage(path: str = "/data2", host: str = "") -> dict:
    """Free / used space on a disk, locally or on a beamline host. Read-only.
    path: one of /data2 (default), /data, /home, /tmp, /. host: txm4,
    txmthree, tomo1, tomo2 or tomo3 (default: the machine the bot runs on)."""
    path = (path or "/data2").rstrip("/") or "/"
    if path not in ALLOWED_PATHS:
        return {"error": f"path must be one of {', '.join(ALLOWED_PATHS)}"}
    host = (host or "").strip().lower()
    here = socket.gethostname().split(".")[0].lower()
    try:
        if host in ("", here):
            u = shutil.disk_usage(path)
            total, used, free, where = u.total, u.used, u.free, here
        else:
            if host not in ALLOWED_HOSTS:
                return {"error": f"host must be one of {', '.join(ALLOWED_HOSTS)}"}
            p = subprocess.run(_SSH + [f"{SSH_USER}@{host}", "df", "-P", "-k", path],
                               capture_output=True, text=True, timeout=25)
            row = p.stdout.strip().splitlines()[-1].split()
            total, used, free = (int(row[1]) * 1024, int(row[2]) * 1024,
                                 int(row[3]) * 1024)
            where = host
        return {"host": where, "path": path, "total_gb": _gb(total),
                "used_gb": _gb(used), "free_gb": _gb(free),
                "percent_used": round(100 * used / total, 1) if total else None,
                "note": "same value from every host" if path in ("/data2", "/data", "/home") else ""}
    except subprocess.TimeoutExpired:
        return {"error": f"timed out asking {host}"}
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}


SYSTEM_TOOLS = [{
    "name": "disk_usage",
    "description": (
        "Free and used disk space (GB, % used) for /data2 (default), /data, "
        "/home, /tmp or / , on this machine or on txm4 / txmthree / tomo1-3. "
        "Use for 'how much space is left on /data2', 'is the disk full'. "
        "/data2 and /home are shared, so the answer is the same from every "
        "host. Read-only."),
    "schema": {"type": "object", "properties": {
        "path": {"type": "string", "description": "/data2 (default), /data, /home, /tmp or /"},
        "host": {"type": "string", "description": "txm4, txmthree, tomo1, tomo2, tomo3; empty = local"}},
        "required": []},
    "func": tool_disk_usage,
}]
