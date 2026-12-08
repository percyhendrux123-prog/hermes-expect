"""Built-in expectation templates: what the world should look like after a common action.

Each template returns a list of Expectation dicts:
    {"kind", "summary", "probes": [spec...], "deadline_s", "max_wait_s"?, "not_before"?, "fire_at"?, "host"?}

Window (A686): deadline_s is the settle time (first check), max_wait_s the latest check. A hard
probe that fails before max_wait is rechecked, not surfaced: delayed writes are not failures.
Time windows inside probes are anchored on the tool-call START (cfg["started_at"]) minus a small
skew, because a send that waits for its own readback has a row stamped before the tool returns.
fire_at: a scheduled/armed action; nothing is judged before it fires.

Templates only predict; they never act. They should be cheap and conservative: an action
they don't recognise gets no expectation (silence), never a guess.
"""
import hashlib
import json
import os
import re
import shlex
from datetime import datetime

from .probes import home_path, open_confined

DEFAULT_SKIP_PREFIXES = ("/tmp/", "/private/tmp/", "/var/folders/")
_HEX12 = re.compile(r"\b[0-9a-f]{12}\b")


def _is_scratch(path, skip_prefixes, defaults=True):
    p = os.path.abspath(os.path.expanduser(path))
    if not defaults:
        return any(p.startswith(os.path.abspath(os.path.expanduser(x)).rstrip("/") + "/") for x in skip_prefixes)
    for pre in tuple(skip_prefixes) + DEFAULT_SKIP_PREFIXES:
        pre = os.path.abspath(os.path.expanduser(pre))
        if p == pre or p.startswith(pre.rstrip("/") + "/"):
            return True
    return "/scratch/" in p or "/.cache/" in p or "/__pycache__/" in p


def _text(result):
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result)
    except Exception:
        return str(result)


def _failed_result(result):
    """The tool itself already said it failed: nothing to predict (the agent saw the error)."""
    t = _text(result)[:400].lower()
    return t.startswith('{"error"') or '"success": false' in t or t.startswith("error")


def write_file(args, result, now, cfg):
    path = args.get("path")
    if not path or _is_scratch(path, cfg.get("skip_prefixes", ()), cfg.get("skip_defaults", True)) or _failed_result(result):
        return []
    content = args.get("content", "")
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return [{"kind": "file_written", "summary": "write_file " + os.path.basename(path),
             "deadline_s": 30, "max_wait_s": 120,
             "probes": [{"type": "file", "path": path, "sha256": sha, "action_ts": now}]}]


def patch(args, result, now, cfg):
    path = args.get("path")
    new = args.get("new_string")
    if not path or new is None or _is_scratch(path, cfg.get("skip_prefixes", ()), cfg.get("skip_defaults", True)) or _failed_result(result):
        return []
    probe = {"type": "file", "path": path, "action_ts": now}
    if new.strip():
        probe["contains"] = new.strip().splitlines()[0][:200]
    return [{"kind": "file_patched", "summary": "patch " + os.path.basename(path), "deadline_s": 30,
             "max_wait_s": 120, "probes": [probe]}]


def _cd_prefix(cmd, workdir):
    m = re.match(r"^\s*cd\s+([^;&|]+?)\s*(&&|;)", cmd)
    if m:
        return os.path.expanduser(m.group(1).strip().strip("'\""))
    return workdir


def _exit_code(result):
    t = _text(result)
    m = re.search(r'"exit_code":\s*(-?\d+)', t)
    return int(m.group(1)) if m else None


def _output(result):
    if isinstance(result, dict):
        return str(result.get("output") or "")
    t = _text(result)
    try:
        d = json.loads(t)
        if isinstance(d, dict) and "output" in d:
            return str(d.get("output") or "")
    except Exception:
        pass
    return t


# A real send invocation: the sender runs as a command (not read by cat/grep/sed/diff/--help).
_SENDER = r"(?:guarded_imsg_send\.py|imsg_send_verified\.py|\bimsg\s+send\b)"
_READERS = {"cat", "grep", "rg", "sed", "diff", "head", "tail", "less", "wc", "ls", "awk", "vi", "vim", "nano",
            "cp", "mv", "chmod", "git", "echo", "printf", "file", "stat", "md5", "shasum", "open", "bat"}
_SENT_LINE = re.compile(r"^SENT chat (\d+)\b", re.M)
_GUID = re.compile(r'\\?"guid\\?"\s*:\s*\\?"([0-9A-Fa-f-]{36})')
_SENT_OK_ROW = re.compile(r"^OK\s+(\d+)\b", re.M)


def _send_segments(cmd):
    """Shell segments that actually run a sender, and whether that segment goes over ssh."""
    out = []
    for seg in re.split(r"&&|\|\||;|\n|\|", cmd):
        if not re.search(_SENDER, seg):
            continue
        try:
            toks = shlex.split(seg, comments=True)
        except ValueError:
            toks = seg.split()
        while toks and (re.match(r"^\w+=", toks[0]) or toks[0] in ("sudo", "env", "command", "nohup", "time", "exec")):
            toks = toks[1:]
        if not toks or "--help" in toks or "-h" in toks:
            continue
        head = os.path.basename(toks[0])
        if head in _READERS:
            continue
        if head == "ssh":
            out.append(("ssh", seg))
        elif head in ("imsg",) or re.match(r"python[\d.]*$", head) or head.endswith((".py",)) or head in ("bash", "sh"):
            if head in ("bash", "sh") and not any(re.search(_SENDER, t) for t in toks[1:2]):
                continue
            out.append(("local", seg))
    return out


def _host_for(seg, cfg):
    for name, h in (cfg.get("hosts") or {}).items():
        target = (h or {}).get("ssh") or ""
        if target and target in seg:
            return name
    return None


def _imsg_expectations(cmd, result, now, cfg):
    segs = _send_segments(cmd)
    if not segs:
        return []
    code = _exit_code(result)
    if code not in (None, 0):
        return []
    out_text = _output(result)
    sent_chats = _SENT_LINE.findall(out_text)
    guids = _GUID.findall(out_text)
    ok_rows = _SENT_OK_ROW.findall(out_text) if "imsg_send_verified" in cmd else []
    raw_sent = bool(re.search(r'\\?"status\\?"\s*:\s*\\?"sent', out_text)) and "imsg send" in cmd
    if not (sent_chats or guids or ok_rows or raw_sent):
        return []          # held, dry run, or a read of the script: nothing was sent, nothing to predict
    where, seg = segs[0]
    host = None
    if where == "ssh":
        host = _host_for(seg, cfg)
        if not host:
            return []      # a send on a machine we have no read path to: stay silent, never guess
    start = float(cfg.get("started_at") or now)
    skew = float(cfg.get("clock_skew_s", 30))
    settle, max_wait = 120, 900
    m = re.search(r"--chat-id\s+(\d+)", seg)
    chat = sent_chats[0] if sent_chats else (m.group(1) if m else None)
    if guids:
        probes = [{"type": "imsg_row", "guid": g} for g in dict.fromkeys(guids)]
    elif ok_rows:
        probes = [{"type": "imsg_row", "rowid": int(r)} for r in dict.fromkeys(ok_rows)]
    else:
        probes = [{"type": "imsg_since", "since": start - skew, "until": start + max_wait + skew}]
        if chat:
            probes[0]["chat_id"] = int(chat)
    return [{"kind": "imsg_sent", "summary": "iMessage send" + (" chat %s" % chat if chat else "") +
             (" on " + host if host else " from this Mac"), "deadline_s": settle, "max_wait_s": max_wait,
             "not_before": start - skew, "host": host, "probes": probes}]


def _script_path(name):
    if not name:
        return None
    p = os.path.expanduser(name)
    return p if os.path.isabs(p) else home_path("scripts", p)


def _fire_at(job_id, result, cfg):
    """Next run of a just-armed job: jobs.json next_run_at, else 'Next run: <iso>' in the output."""
    try:
        with open(os.path.expanduser(cfg.get("jobs_path") or home_path("cron", "jobs.json"))) as f:
            d = json.load(f)
        jobs = d["jobs"] if isinstance(d, dict) else d
        j = next((x for x in jobs if x.get("id") == job_id), None)
        if j and j.get("next_run_at"):
            return datetime.fromisoformat(j["next_run_at"]).timestamp()
    except Exception:
        pass
    m = re.search(r"Next run:\s*(\d{4}-\d\d-\d\dT[\d:]+(?:[+-]\d\d:\d\d)?)", _text(result))
    if m:
        try:
            return datetime.fromisoformat(m.group(1)).timestamp()
        except ValueError:
            return None
    return None


def armed_send(job_id, script, result, now, cfg):
    """A job armed to send an iMessage later: judged only after it fires (pending until then)."""
    sp = _script_path(script)
    roots = cfg.get("probe_roots")
    roots = [home_path("scripts")] + (roots if isinstance(roots, list) else [])
    try:
        with open_confined(sp, roots) as ref:
            if ref is None:
                return []
            with open(os.dup(ref[0]), errors="replace") as source:
                body = source.read()
    except (OSError, ValueError):
        return []
    if not re.search(_SENDER, body) or re.search(r"\bssh\b", body):
        return []
    fire = _fire_at(job_id, result, cfg)
    if not fire or fire <= now:
        return []
    m = re.search(r"--chat-id\s+(\d+)", body)
    skew = float(cfg.get("clock_skew_s", 30))
    probe = {"type": "imsg_since", "since": fire - skew, "until": fire + 900 + skew}
    if m:
        probe["chat_id"] = int(m.group(1))
    return [{"kind": "imsg_armed", "summary": "armed iMessage send%s by cron %s (guarded: a hold also shows as no row)"
             % (" chat " + m.group(1) if m else "", job_id), "deadline_s": 120, "max_wait_s": 900,
             "fire_at": fire, "not_before": fire - skew, "probes": [probe]}]


def terminal(args, result, now, cfg):
    cmd = args.get("command") or ""
    out = []
    if _failed_result(result):
        return out
    workdir = _cd_prefix(cmd, args.get("workdir"))
    if re.search(r"\bgit\s+(-C\s+\S+\s+)?push\b", cmd) and workdir:
        m = re.search(r"\bgit\s+-C\s+(\S+)\s+push", cmd)
        repo = os.path.expanduser(m.group(1)) if m else workdir
        out.append({"kind": "git_pushed", "summary": "git push in " + os.path.basename(repo.rstrip("/")),
                    "deadline_s": 60, "max_wait_s": 300, "probes": [{"type": "git_pushed", "repo": repo}]})
    out.extend(_imsg_expectations(cmd, result, now, cfg))
    if re.search(r"\bnetlify\s+deploy\b.*--prod", cmd):
        m = re.search(r"(?:Website URL|Deployed to production URL|Production URL):\s*(https://[^\s\"'\\]+)",
                      _text(result))
        if m:
            out.append({"kind": "deployed", "summary": "netlify deploy --prod", "deadline_s": 60, "max_wait_s": 600,
                        "probes": [{"type": "http", "url": m.group(1), "status": 200}]})
    if re.search(r"\bhermes\s+cron\s+(create|add|edit|update|resume)\b", cmd):
        ids = _HEX12.findall(_text(result)) or _HEX12.findall(cmd)
        if ids:
            out.append({"kind": "cron_changed", "summary": "cron job " + ids[0] + " changed", "deadline_s": 30,
                        "max_wait_s": 120,
                        "probes": [{"type": "cron_job", "job_id": ids[0], "jobs": cfg.get("jobs_path")}]})
        sm = re.search(r"--script[=\s]+(\S+)", cmd)
        if sm and re.search(r"\bcron\s+(create|add)\b", cmd) and not re.search(r"^\s*ssh\b", cmd):
            job = ids[0] if ids else _newest_job_for_script(sm.group(1).strip("'\""), cfg)
            if job:
                out.extend(armed_send(job, sm.group(1).strip("'\""), result, now, cfg))
    return out


def _newest_job_for_script(script, cfg):
    try:
        with open(os.path.expanduser(cfg.get("jobs_path") or home_path("cron", "jobs.json"))) as f:
            d = json.load(f)
        jobs = d["jobs"] if isinstance(d, dict) else d
        cands = [j for j in jobs if j.get("script") == script and j.get("enabled", True)]
        cands.sort(key=lambda j: j.get("created_at") or "")
        return cands[-1]["id"] if cands else None
    except Exception:
        return None


def cronjob_manage(args, result, now, cfg):
    action = (args.get("action") or "").lower()
    if action not in ("create", "update", "pause", "resume") or _failed_result(result):
        return []
    ids = ([args["job_id"]] if args.get("job_id") else []) or _HEX12.findall(_text(result))
    if not ids:
        return []
    enabled = not (action == "pause" or (action == "create" and args.get("paused")))
    out = [{"kind": "cron_changed", "summary": "cron %s %s" % (action, ids[0]), "deadline_s": 30, "max_wait_s": 120,
            "probes": [{"type": "cron_job", "job_id": ids[0], "jobs": cfg.get("jobs_path"), "enabled": enabled}]}]
    if action == "create" and enabled and args.get("script"):
        out.extend(armed_send(ids[0], args["script"], result, now, cfg))
    return out


def kanban_complete(args, result, now, cfg):
    tid = args.get("task_id") or cfg.get("task_id")
    if not tid or _failed_result(result):
        return []
    probes = [{"type": "kanban", "db": cfg.get("kanban_db"), "task_id": tid, "field": "status",
               "expect": {"op": "==", "value": "done"}}]
    note = args.get("summary") or args.get("result") or ""
    if note.lstrip().startswith("AXL/1") and cfg.get("axl_checker"):
        probes.append({"type": "axl", "note": note, "task_id": tid, "checker": cfg["axl_checker"],
                       "root": cfg.get("axl_root"), "gate_dir": cfg.get("axl_gate_dir"),
                       "repo_roots": cfg.get("axl_repo_roots")})
    return [{"kind": "card_done", "summary": "card %s completed" % tid, "deadline_s": 20, "max_wait_s": 120,
             "probes": probes, "owner_task": tid}]


TOOL_TEMPLATES = {
    "write_file": write_file,
    "patch": patch,
    "terminal": terminal,
    "cronjob_manage": cronjob_manage,
    "cronjob": cronjob_manage,
    "kanban_complete": kanban_complete,
}


def for_tool_call(tool_name, args, result, now, cfg):
    fn = TOOL_TEMPLATES.get(tool_name)
    if fn is None or not isinstance(args, dict):
        return []
    try:
        return fn(args, result, now, cfg)
    except Exception:
        return []


AGENT_RUN_QUESTION = "Does this report say the task was done?"


def cron_run(job_id, output_path, run_ts, extra_probes=None, host=None, fuzzy_agent_runs=False):
    """A cron run already happened: its output must not show a failure, plus any probes the
    job registry adds for this job (e.g. its own log block). With fuzzy_agent_runs, an agent
    job's report is also read by the local model (local runs only)."""
    probes = [{"type": "cron_output", "path": output_path}]
    if fuzzy_agent_runs and not host:
        try:
            head = open(os.path.expanduser(output_path), errors="replace").read()
        except OSError:
            head = ""
        if "## Response" in head:
            probes.append({"type": "fuzzy", "question": AGENT_RUN_QUESTION, "cron_output": output_path})
    for p in extra_probes or []:
        p = dict(p)
        if p.get("type") == "log_block":
            p["at"] = run_ts
        probes.append(p)
    # max_wait: a job's own log block can land a little after its run file
    return {"kind": "cron_run", "summary": "cron %s run %s" % (job_id, os.path.basename(output_path)),
            "deadline_s": 0, "max_wait_s": 300, "probes": probes, "host": host}


def shell_quote(s):
    return shlex.quote(s)
