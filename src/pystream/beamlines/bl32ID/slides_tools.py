"""Find the Google Slides presentation a data set was posted to.

tomolog (run from tomogui) appends one record per upload to ~/.tomolog:

    - beamline: 32-ID
      date: '2026-04-30 16:02:24'
      file: /data2/32ID/<experiment>/<scan>.h5
      presentation_url: https://docs.google.com/presentation/d/<id>/edit...
      username: ...

This tool searches that log. Read-only; it never contacts Google.
"""

import os
import re

TOMOLOG_FILE = os.path.expanduser("~/.tomolog")
_cache = {"mtime": None, "entries": []}
_FIELD = re.compile(r"^\s{2}(\w+):\s*(.*)$")


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1]
    return v


def _entries():
    """All upload records, oldest first (parsed once per file change)."""
    try:
        mt = os.path.getmtime(TOMOLOG_FILE)
    except OSError:
        return []
    if _cache["mtime"] == mt:
        return _cache["entries"]
    out, cur = [], None
    with open(TOMOLOG_FILE, errors="replace") as f:
        for line in f:
            if line.startswith("- "):
                cur = {}
                out.append(cur)
                line = "  " + line[2:]
            m = _FIELD.match(line.rstrip("\n"))
            if m and cur is not None:
                cur[m.group(1)] = _unquote(m.group(2))
    out = [e for e in out if e.get("presentation_url")]
    out.sort(key=lambda e: e.get("date", ""))
    _cache.update(mtime=mt, entries=out)
    return out


def _short(e):
    return {"file": e.get("file"), "date": e.get("date"),
            "url": e.get("presentation_url"), "user": e.get("username")}


def tool_find_slides_link(query: str = "latest", limit: int = 5) -> dict:
    """Google Slides link(s) a data set was uploaded to by tomolog.
    query = file name, scan number, experiment folder, user name or
    'latest'. Read-only."""
    ents = _entries()
    if not ents:
        return {"error": f"no tomolog upload records found in {TOMOLOG_FILE}"}
    limit = max(1, min(int(limit or 5), 20))
    q = (query or "latest").strip()
    if q.lower() in ("latest", "last", "newest", ""):
        return {"matches": [_short(e) for e in ents[-limit:][::-1]]}

    real = None
    try:
        from .recon_tools import _safe_data_path
        real, _err = _safe_data_path(q)
    except Exception:
        pass
    ql = q.lower()
    base = os.path.basename(real).lower() if real and os.path.isfile(real) else None

    def fname(e):
        return os.path.basename(e.get("file", "")).lower()

    if base:                                     # the exact data set (files may have moved)
        hits = [e for e in ents if fname(e) == base]
    else:
        hits = [e for e in ents
                if ql in e.get("file", "").lower() or ql in e.get("username", "").lower()]
    res = {"query": q, "resolved": real, "matches": [_short(e) for e in hits[-limit:][::-1]]}

    # Same experiment folder: the deck the neighbours went to.
    folder = os.path.basename(os.path.dirname(real)) if real and os.path.isfile(real) \
        else (os.path.basename(real) if real else "")
    if folder:
        urls = {}
        for e in ents:
            if os.path.basename(os.path.dirname(e.get("file", ""))) == folder:
                u = urls.setdefault(e["presentation_url"], {"url": e["presentation_url"],
                                                            "uploads": 0, "last": ""})
                u["uploads"] += 1
                u["last"] = max(u["last"], e.get("date", ""))
        res["experiment"] = folder
        res["experiment_links"] = sorted(urls.values(), key=lambda u: u["last"], reverse=True)[:5]
    if not res["matches"] and not res.get("experiment_links"):
        res["note"] = "this data set has not been uploaded with tomolog"
    return res


SLIDES_TOOLS = [{
    "name": "find_slides_link",
    "description": "Google Slides presentation(s) a data set was posted to "
                   "(tomolog upload log written by tomogui). query = file "
                   "name, scan number, experiment folder, user or 'latest'. "
                   "Also returns the decks used by the other files of the "
                   "same experiment. Read-only.",
    "func": tool_find_slides_link,
    "schema": {"type": "object", "properties": {
        "query": {"type": "string"}, "limit": {"type": "integer"}}, "required": []},
}]
