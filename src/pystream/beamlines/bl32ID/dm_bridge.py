#!/usr/bin/env python
"""Non-interactive JSON bridge to dmagic (APS Data Management / scheduling).

Runs inside the `dm` conda env, which has dmagic and the DM SDK; the agent
runs in a different env and drives this script through dm_tools.py:

    <dm-env>/bin/python -I dm_bridge.py  < {"action": "...", ...}
    -> stdout: {"ok": true|false, "result": ..., "log": [...], "error": ...}

The dmagic CLI is not used because its experiment pickers loop forever on
EOF and it rewrites ~/dmagic.conf after every command. Here every write
action takes explicit names, so the only prompts left (yes_or_no and the
email Y/N/T) are answered by the action itself: the agent's Yes/No dialog
has already confirmed it. Any other input() raises instead of hanging.

Stdlib + dmagic only; must not import pystream.
"""

import argparse
import builtins
import datetime
import json
import logging
import os
import sys

_REAL_STDOUT = sys.stdout
sys.stdout = sys.stderr          # dmagic print()s; keep stdout for the JSON

LOG = []


class _ListHandler(logging.Handler):
    def emit(self, record):
        try:
            LOG.append(f"{record.levelname}: {record.getMessage()}")
        except Exception:
            pass


def _no_input(prompt=""):
    raise RuntimeError(f"dmagic asked for interactive input: {prompt.strip()!r}")


builtins.input = _no_input

from dmagic import authorize, config, dm, log, message, scheduling, utils  # noqa: E402
from dmagic import tomolog as tomolog_utils                                # noqa: E402

log.logger.handlers[:] = [_ListHandler()]
log.logger.setLevel(logging.DEBUG)
log.logger.propagate = False


class BridgeError(Exception):
    pass


# ── helpers ─────────────────────────────────────────────────────────────

def _plain(o):
    """DM SDK objects are UserDicts; make everything JSON-friendly."""
    if hasattr(o, "data") and isinstance(o.data, dict):
        o = o.data
    if isinstance(o, dict):
        return {str(k): _plain(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [_plain(v) for v in o]
    if isinstance(o, (str, int, float, bool)) or o is None:
        return o
    return str(o)


def _args(req):
    """dmagic's argparse Namespace, built from ~/dmagic.conf exactly as the
    CLI would (all sections), plus per-request overrides."""
    conf = req.get("config") or config.CONFIG_FILE_NAME
    parser = argparse.ArgumentParser(allow_abbrev=False)
    sections = tuple(s for s in config.SECTIONS if s != "general")
    config.Params(sections=sections).add_arguments(parser)
    args = parser.parse_args(config.config_to_list(conf))
    args.config = conf
    if req.get("set_days") is not None:
        args.set = float(req["set_days"])
    return args


def _auth(args):
    auth = authorize.basic(args.credentials)
    if auth is None:
        raise BridgeError(f"cannot read scheduling credentials {args.credentials}")
    return auth


def _station(args):
    return os.environ.get("DM_STATION_NAME") or args.experiment_type


def _usernames(req, key="badges"):
    """Badges (int/str, list or comma string) or 'd<badge>' -> {'d<badge>'}."""
    raw = req.get(key) or []
    if isinstance(raw, (str, int)):
        raw = str(raw).split(",")
    out = set()
    for b in raw:
        b = str(b).strip()
        if not b:
            continue
        b = b[1:] if b[0] in "dD" and b[1:].isdigit() else b
        if not b.isdigit():
            raise BridgeError(f"not a badge number: {b!r}")
        out.add("d" + b)
    if not out:
        raise BridgeError(f"no badge numbers given in '{key}'")
    return out


def _require_exp(name):
    if not name:
        raise BridgeError("exp_name is required (see dm_list_experiments)")
    exp = dm.get_experiment(name)
    if exp is None:
        raise BridgeError(f"DM experiment not found: {name}")
    return exp


def _user_summary(uname):
    u = dm.get_user(uname)
    if not u:
        return {"username": uname, "found": False}
    return {"username": uname, "badge": u.get("badge"),
            "name": dm.make_pretty_user_name(u), "email": u.get("email", "")}


def _dates(req, default_start):
    today = datetime.date.today()
    return (req.get("start_date") or default_start(today).isoformat(),
            req.get("end_date") or today.isoformat())


def _proposal_summary(prop, with_esaf=True):
    pi = scheduling.get_current_pi(prop) or {}
    bt = prop.get("beamtime", {}) or {}
    p = bt.get("proposal", {}) or {}
    esaf = str(prop.get("experimentId") or "")
    out = {
        "gup": str(scheduling.get_current_proposal_id(prop)),
        "title": scheduling.get_current_proposal_title(prop),
        "start": prop.get("startTime"), "end": prop.get("endTime"),
        "pi": {k: pi.get(k) for k in ("firstName", "lastName", "institution",
                                      "email", "badge")},
        "proposal_type": (p.get("proposalType") or {}).get("display"),
        "granted_shifts": bt.get("grantedShifts"),
        "scheduled_shifts": bt.get("scheduledShifts"),
        "proprietary": p.get("proprietaryFlag"), "mail_in": p.get("mailInFlag"),
        "user_emails": scheduling.get_current_emails(prop, False),
        "esaf": esaf,
    }
    if with_esaf and esaf:
        out["esaf_doi"] = dm.get_esaf_doi(esaf)
        out["esaf_users"] = sorted(dm.get_esaf_users(esaf))
    return out


# ── read actions ────────────────────────────────────────────────────────

def a_config(req, args):
    d = {k: v for k, v in vars(args).items() if not k.startswith("_")}
    d["dm_env"] = {k: v for k, v in os.environ.items() if k.startswith("DM_")}
    return d


def a_current(req, args):
    """Proposal active now (+ args.set days) from the APS schedule."""
    auth = _auth(args)
    run = scheduling.current_run(auth, args)
    output = scheduling.beamtime_requests(run, auth, args)
    try:
        proposals = output[0]["activities"]
    except (IndexError, TypeError, KeyError):
        return {"run": run, "active": None, "note": "no beamtime found for this run"}
    if isinstance(proposals, dict) and "message" in proposals:
        raise BridgeError(f"scheduling system: {proposals['message']}")
    when = datetime.datetime.now().astimezone() + datetime.timedelta(args.set)
    prop = scheduling.get_current_proposal(proposals, args)
    return {"run": run, "date_searched": when.isoformat(timespec="minutes"),
            "set_days": args.set,
            "active": _proposal_summary(prop) if prop else None}


def a_beamtimes(req, args):
    start, end = _dates(req, lambda t: t.replace(month=1, day=1))
    rows = scheduling.list_beamtimes_in_range(start, end, _auth(args), args)
    return {"start_date": start, "end_date": end, "beamtimes": _plain(rows or [])}


def a_beamtime(req, args):
    gup = str(req.get("gup") or "").strip()
    if not gup:
        raise BridgeError("gup is required")
    bt = scheduling.get_beamtime(gup, _auth(args), args)
    if bt is None:
        raise BridgeError(f"GUP {gup} not found in the scheduling system")
    out = _proposal_summary(bt)
    exps = dm.build_gup_experiment_index(args.experiment_type, years=3).get(gup, [])
    out["dm_experiments"] = [e.get("name") for e in exps]
    return out


def a_esafs(req, args):
    start, end = _dates(req, lambda t: t.replace(day=1))
    rows = dm.list_esafs(start, end, station=_station(args))
    return {"start_date": start, "end_date": end, "esafs": _plain(rows)}


def a_esaf(req, args):
    esaf = str(req.get("esaf") or "").strip()
    if not esaf:
        raise BridgeError("esaf is required")
    users = sorted(dm.get_esaf_users(esaf))
    return {"esaf": esaf, "doi": dm.get_esaf_doi(esaf),
            "users": [_user_summary(u) for u in users]}


def a_experiments(req, args):
    years = int(req.get("years") or 2)
    exps = dm.list_experiments_by_station(args.experiment_type, years=years)
    keep = ("name", "description", "startDate", "endDate", "rootPath", "createDate")
    return {"station": args.experiment_type,
            "experiments": [{k: e.get(k) for k in keep} for e in exps]}


def a_experiment(req, args):
    exp = _require_exp(req.get("exp_name"))
    d = _plain(exp)
    users = d.pop("experimentUsernameList", []) or []
    d["users"] = [_user_summary(u) for u in sorted(users)]
    d["emailed_users"] = sorted(dm.get_emailed_users(exp["name"]))
    args._exp_name, args._year_month = exp["name"], exp.get("rootPath", "")
    d["globus_link"] = dm.make_data_link(args)
    return d


def a_user(req, args):
    return [_user_summary(u) for u in sorted(_usernames(req))]


def a_daq_status(req, args):
    daqs = dm.list_running_daqs(args.experiment_type)
    out = []
    for d in daqs:
        d = _plain(d)
        d.pop("processingInfo", None)
        errs = d.pop("processingErrors", {}) or {}
        d["processingErrors"] = dict(list(errs.items())[:20])
        out.append(d)
    return {"station": args.experiment_type, "daqs": out}


def a_collected(req, args):
    start, end = _dates(req, lambda t: t.replace(month=1, day=1))
    bts = scheduling.list_beamtimes_in_range(start, end, _auth(args), args) or []
    years = max(2, datetime.date.today().year - int(start[:4]) + 1)
    index = dm.build_gup_experiment_index(args.experiment_type, years=years)
    rows = []
    for b in bts:
        cands = index.get(b.get("gup_number", ""), [])
        month = (b.get("start_time") or "")[:7]
        exp = next((e for e in cands if e.get("rootPath") == month),
                   cands[0] if cands else None)
        rows.append({"gup": b.get("gup_number"),
                     "pi": f"{b.get('pi_first_name') or ''} {b.get('pi_last_name') or ''}".strip(),
                     "start": b.get("start_time"), "end": b.get("end_time"),
                     "title": b.get("gup_title"),
                     "dm_experiment": exp.get("name") if exp else None})
    return {"start_date": start, "end_date": end, "rows": rows}


def a_tag_pvs(req, args):
    """What the TomoScan user-info PVs currently say."""
    import epics
    names = ("UserName", "UserLastName", "UserInstitution", "UserBadge",
             "UserEmail", "ProposalNumber", "ProposalTitle", "UserInfoUpdate",
             "ExperimentYearMonth", "ESAFNumber", "ESAFDOINumber")
    pvs = [args.tomoscan_prefix + n for n in names]
    vals = epics.caget_many(pvs, as_string=True, timeout=2.0, connection_timeout=1.5)
    return {"prefix": args.tomoscan_prefix, "pvs": dict(zip(names, vals))}


def a_slides_url(req, args):
    gup = str(req.get("gup") or "").strip()
    if not gup:
        raise BridgeError("gup is required")
    return {"gup": gup,
            "presentation_url": tomolog_utils.get_presentation_url(gup, args.tomolog_home)}


# ── write actions ───────────────────────────────────────────────────────

def _finish_create(args, exp_name, users):
    new_exp = dm.create_experiment(args)
    if new_exp is None:
        raise BridgeError("DM experiment creation failed (see log)")
    dm.add_users(new_exp, users)
    exp = dm.get_experiment(exp_name) or new_exp
    return {"exp_name": exp_name, "year_month": args.year_month,
            "users": sorted(exp.get("experimentUsernameList", []) or []),
            "globus_link": dm.make_data_link(args)}


def a_create(req, args):
    """dmagic create, picking the beamtime by GUP instead of a prompt."""
    gup = str(req.get("gup") or "").strip()
    if not gup:
        raise BridgeError("gup is required (see dm_beamtimes)")
    auth = _auth(args)
    bts = scheduling.list_beamtimes(auth, args) or []
    bt = next((b for b in bts if str(b.get("gup_number")) == gup), None)
    if bt is None:
        today = datetime.date.today()
        bts = scheduling.list_beamtimes_in_range(
            (today - datetime.timedelta(days=365)).isoformat(),
            (today + datetime.timedelta(days=365)).isoformat(), auth, args) or []
        bt = next((b for b in bts if str(b.get("gup_number")) == gup), None)
    if bt is None:
        raise BridgeError(f"no beamtime for GUP {gup} on {args.beamline} within ±1 year")
    for k in ("year_month", "pi_last_name", "pi_first_name", "pi_institution",
              "pi_email", "pi_badge", "gup_number", "gup_title"):
        setattr(args, k, bt[k])
    args.esaf_number = bt.get("esaf_number", "")
    gup_users, esaf_users = dm.make_dm_username_list(args)
    users = set() if gup_users is None else (gup_users | esaf_users)
    return _finish_create(args, dm.make_experiment_name(args), users)


def a_create_manual(req, args):
    """dmagic create-manual (commissioning / no proposal)."""
    start = req.get("start")
    start_d = (datetime.datetime.strptime(start, "%Y-%m-%d") if start
               else datetime.datetime.now().replace(day=1))
    end = req.get("end")
    end_d = (datetime.datetime.strptime(end, "%Y-%m-%d") if end
             else start_d + datetime.timedelta(days=14))
    args.year_month = start_d.strftime("%Y-%m")
    args.pi_last_name = req.get("last_name") or "Staff"
    args.pi_first_name = req.get("first_name") or ""
    args.pi_institution = req.get("institution") or ""
    args.pi_email = req.get("email") or ""
    args.pi_badge = ""
    args.gup_number = str(int(req.get("gup") or 0))
    args.gup_title = req.get("title") or "Commissioning"
    args.manual = True
    args.manual_start = start_d.strftime("%d-%b-%y")
    args.manual_end = end_d.strftime("%d-%b-%y")
    users = {"d" + str(args.primary_beamline_contact_badge),
             "d" + str(args.secondary_beamline_contact_badge)}
    if req.get("badges"):
        users |= _usernames(req)
    return _finish_create(args, dm.make_experiment_name(args), users)


def a_delete(req, args):
    name = req.get("exp_name")
    if not name or req.get("confirm_name") != name:
        raise BridgeError("delete needs exp_name and confirm_name set to the "
                          "same exact experiment name")
    exp = _require_exp(name)
    info = {k: exp.get(k) for k in ("storageDirectory", "dataDirectory",
                                     "analysisDirectory")}
    if not dm.delete_experiment(name):
        raise BridgeError("delete failed (see log)")
    return {"deleted": name, **info}


def a_add_users(req, args):
    exp = _require_exp(req.get("exp_name"))
    dm.add_users(exp, _usernames(req))
    exp = dm.get_experiment(exp["name"])
    return {"exp_name": exp["name"],
            "users": sorted(exp.get("experimentUsernameList", []) or [])}


def a_remove_users(req, args):
    exp = _require_exp(req.get("exp_name"))
    dm.remove_users(exp["name"], _usernames(req))
    exp = dm.get_experiment(exp["name"])
    return {"exp_name": exp["name"],
            "users": sorted(exp.get("experimentUsernameList", []) or [])}


def _local(req, args):
    return (req.get("data_host") or args.data_host,
            req.get("data_top_dir") or args.data_top_dir,
            args.dm_direct_mount if req.get("dm_direct_mount") is None
            else bool(req["dm_direct_mount"]))


def a_daq_start(req, args):
    exp = _require_exp(req.get("exp_name"))
    host, top, direct = _local(req, args)
    ok = dm.start_daq(exp["name"], host, top, dm_direct_mount=direct)
    if not ok:
        raise BridgeError("DAQ start failed (see log)")
    return {"exp_name": exp["name"], "data_host": host, "data_top_dir": top,
            "running": _plain([d for d in dm.list_running_daqs(args.experiment_type)
                               if d.get("experimentName") == exp["name"]])}


def a_daq_stop(req, args):
    name = req.get("exp_name")
    if not name:
        raise BridgeError("exp_name is required (see dm_daq_status)")
    if not dm.stop_daq(name):
        raise BridgeError("DAQ stop failed (see log)")
    left = [d for d in dm.list_running_daqs(args.experiment_type)
            if d.get("experimentName") == name]
    return {"exp_name": name, "still_running": len(left)}


def a_upload(req, args):
    exp = _require_exp(req.get("exp_name"))
    host, top, direct = _local(req, args)
    if not dm.upload(exp["name"], host, top, dm_direct_mount=direct):
        raise BridgeError("upload failed (see log)")
    return {"exp_name": exp["name"], "data_host": host, "data_top_dir": top}


def _import_main():
    from dmagic import __main__ as cli
    return cli


def a_tag(req, args):
    """dmagic tag: write the active proposal into the TomoScan user PVs."""
    cli = _import_main()
    cli.tag(args)
    return a_tag_pvs(req, args)


def a_tag_experiment(req, args):
    """dmagic tag-manual for a named DM experiment."""
    exp = _require_exp(req.get("exp_name"))
    cli = _import_main()
    parts = exp["name"].split("-")
    gup = parts[-1] if len(parts) >= 4 else "0"
    pi, esaf = None, ""
    if gup.isdigit() and int(gup) != 0:
        try:
            bt = scheduling.get_beamtime(gup, _auth(args), args)
            if bt is not None:
                pi = scheduling.get_current_pi(bt)
                esaf = str(bt.get("experimentId") or "")
        except Exception as ex:
            LOG.append(f"WARNING: scheduling lookup failed: {ex}")
    if pi is None:
        pi = {"firstName": "", "lastName": parts[2] if len(parts) >= 4 else "",
              "institution": "", "email": "", "badge": ""}
    ok = cli._update_tag_pvs(args, pi, gup, exp.get("description", exp["name"]),
                             exp.get("rootPath", ""), esaf,
                             dm.get_esaf_doi(esaf) or "")
    if not ok:
        raise BridgeError(f"TomoScan IOC {args.tomoscan_prefix} not reachable")
    return a_tag_pvs(req, args)


def a_email(req, args):
    """dmagic email for a named experiment. mode: all | new | test."""
    exp = _require_exp(req.get("exp_name"))
    mode = (req.get("mode") or "").lower()
    if mode not in ("all", "new", "test"):
        raise BridgeError("mode must be 'all', 'new' (only users not emailed "
                          "before) or 'test' (secondary beamline contact only)")
    args._exp_name = exp["name"]
    args._year_month = exp.get("rootPath", "")
    url = (req.get("presentation_url") or "").strip()
    args.presentation_url = url or tomolog_utils.get_presentation_url(
        exp["name"].rsplit("-", 1)[-1], args.tomolog_home)
    all_users = set(exp.get("experimentUsernameList", []) or [])
    already = dm.get_emailed_users(exp["name"])
    new = all_users - already
    if mode == "new":
        if not new:
            raise BridgeError("no new users: everyone on the experiment was "
                              "already emailed (use mode='all' to re-send)")
        args._user_filter = sorted(new)
    else:
        args._user_filter = None
    args.msg = message.message(args)
    message._send_prompt = lambda: "t" if mode == "test" else "y"
    sent = message.send_email(args)
    if sent:
        dm.set_emailed_users(exp["name"], already | (new if mode == "new" else all_users))
    return {"exp_name": exp["name"], "mode": mode, "sent": bool(sent) or mode == "test",
            "presentation_url": args.presentation_url,
            "recipients": [l.split(" to ", 1)[1] for l in LOG
                           if "Sending informational message to" in l]}


def a_set_config(req, args):
    section, key = req.get("section"), req.get("key")
    opts = config.SECTIONS.get(section or "", {}).get(key or "")
    if section == "general" or opts is None:
        raise BridgeError("unknown section/key; valid: " + ", ".join(
            f"{s}.{k}" for s in config.SECTIONS if s != "general"
            for k in config.SECTIONS[s]))
    attr = key.replace("-", "_")
    old = getattr(args, attr, None)
    value = req.get("value")
    if opts.get("type") and value not in (None, ""):
        value = opts["type"](value)
    elif "action" in opts:
        value = str(value).lower() in ("1", "true", "yes", "on")
    setattr(args, attr, value)
    config.write(args.config, args=args, sections=(section,))
    return {"file": args.config, "section": section, "key": key,
            "old": old, "new": getattr(_args(req), attr)}


ACTIONS = {k[2:]: v for k, v in globals().items() if k.startswith("a_")}


def main():
    try:
        req = json.loads(sys.stdin.read() or "{}")
        action = req.get("action")
        fn = ACTIONS.get(action)
        if fn is None:
            raise BridgeError(f"unknown action {action!r}; known: {sorted(ACTIONS)}")
        if not dm._DM_AVAILABLE:
            raise BridgeError("DM SDK not importable in this env")
        res = {"ok": True, "result": _plain(fn(req, _args(req)))}
    except BridgeError as ex:
        res = {"ok": False, "error": str(ex)}
    except Exception as ex:
        res = {"ok": False, "error": f"{type(ex).__name__}: {ex}"}
    res["log"] = LOG[-80:]
    _REAL_STDOUT.write(json.dumps(res, default=str))
    _REAL_STDOUT.flush()


if __name__ == "__main__":
    main()
