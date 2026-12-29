"""Built-in expectation templates: what the world should look like after a common action.

Each template returns a list of Expectation dicts:
    {"kind", "summary", "probes": [spec...], "deadline_s", "max_wait_s"?, "not_before"?, "fire_at"?, "host"?}

Window: deadline_s is the settle time (first check), max_wait_s the latest check. A hard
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
import subprocess
from datetime import datetime

from .probes import home_path, open_confined, push_address

DEFAULT_SKIP_PREFIXES = ("/tmp/", "/private/tmp/", "/var/folders/")
_HEX12 = re.compile(r"\b[0-9a-f]{12}\b")
_CRON_CHANGE = re.compile(r"\bhermes\s+cron\s+(create|add|edit|update|resume)\b")
_CRON_ACTIONS = {"create", "add", "edit", "update", "resume"}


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
    # One blank then one greedy run: overlapping blank patterns here took seconds per thousand characters.
    m = re.match(r"^\s*cd\s([^;&|]*)(?:&&|;)", cmd)
    if m and m.group(1).strip():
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


def _command_segments(cmd):
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=";&|\n()")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    segments = [[]]
    for token in tokens:
        if token and not token.strip(";&|\n()"):
            segments.append([])
        else:
            segments[-1].append(token)
    commands = []
    for toks in segments:
        while toks and (re.match(r"^\w+=", toks[0]) or toks[0] in ("env", "command", "exec", "sudo")):
            toks = toks[1:]
        if toks:
            commands.append([os.path.basename(toks[0]), *toks[1:]])
    return commands


def _ssh_host(toks, cfg):
    """Only reuse a configured SSH endpoint when no option changes where it connects."""
    i = 1
    while i < len(toks) and toks[i].startswith("-"):
        option = toks[i]
        i += 1
        if option == "--":
            break
        if option in ("-T", "-t", "-q", "-v", "-vv", "-vvv"):
            continue
        if option == "-o" and i < len(toks) and re.fullmatch(
                r"(?:BatchMode|ConnectTimeout|LogLevel)=[\w-]+", toks[i], re.I):
            i += 1
            continue
        return None
    if i >= len(toks):
        return None
    # OpenSSH can also accept options after the destination. Don't reuse the configured
    # endpoint if a trailing option (e.g. -p) could make this a different connection.
    if i + 1 < len(toks) and toks[i + 1].startswith("-"):
        return None
    matches = [name for name, h in (cfg.get("hosts") or {}).items() if h.get("ssh") == toks[i]]
    return matches[0] if len(matches) == 1 else None


def _cron_route(commands, cfg):
    routes = set()
    for toks in commands:
        if toks[0] == "hermes" and len(toks) >= 3 and toks[1] == "cron" and toks[2] in _CRON_ACTIONS:
            routes.add((False, None))
        elif toks[0] not in _READERS and _CRON_CHANGE.search(" ".join(toks[1:])):
            if toks[0] == "ssh":
                routes.add((True, _ssh_host(toks, cfg)))
            elif re.search(r"\bssh\b", " ".join(toks[1:])):
                routes.add((True, None))  # wrapped SSH; do not fall back to local/history
    if len(routes) == 1:
        return routes.pop()
    return (True, None) if routes else None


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
        commands = _command_segments(seg)
        host = _ssh_host(commands[0], cfg) if commands and commands[0][0] == "ssh" else None
        if not host:
            return []      # a send on a machine we have no read path to: stay silent, never guess
    start = float(cfg.get("started_at") or now)
    skew = float(cfg.get("clock_skew_s", 30))
    since = start - max(15, skew)  # the sender/remote clock can stamp the row before the tool call
    settle, max_wait = 120, 900
    m = re.search(r"--chat-id\s+(\d+)", seg)
    chat = sent_chats[0] if sent_chats else (m.group(1) if m else None)
    if guids:
        probes = [{"type": "imsg_row", "guid": g} for g in dict.fromkeys(guids)]
    elif ok_rows:
        probes = [{"type": "imsg_row", "rowid": int(r)} for r in dict.fromkeys(ok_rows)]
    else:
        probes = [{"type": "imsg_since", "since": since, "until": start + max_wait + skew}]
        if chat:
            probes[0]["chat_id"] = int(chat)
    return [{"kind": "imsg_sent", "summary": "iMessage send" + (" chat %s" % chat if chat else "") +
             (" on " + host if host else " from this Mac"), "deadline_s": settle, "max_wait_s": max_wait,
             "not_before": since, "host": host, "probes": probes}]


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
    commands = _command_segments(cmd) if re.search(r"\b(?:git|hermes)\b", cmd) else []
    succeeded = _exit_code(result) in (None, 0)
    push_probes = (_git_push_probes(commands, args.get("workdir"), _output(result), cfg.get("replay"))
                   if succeeded else [])
    if push_probes:
        repo = push_probes[0]["repo"]
        out.append({"kind": "git_pushed", "summary": "git push in " + os.path.basename(repo.rstrip("/")),
                    "deadline_s": 60, "max_wait_s": 300, "probes": push_probes})
    out.extend(_imsg_expectations(cmd, result, now, cfg))
    if re.search(r"\bnetlify\s+deploy\b.*--prod", cmd):
        m = re.search(r"(?:Website URL|Deployed to production URL|Production URL):\s*(https://[^\s\"'\\]+)",
                      _text(result))
        if m:
            out.append({"kind": "deployed", "summary": "netlify deploy --prod", "deadline_s": 60, "max_wait_s": 600,
                        "probes": [{"type": "http", "url": m.group(1), "status": 200}]})
    route = _cron_route(commands, cfg) if succeeded and _CRON_CHANGE.search(cmd) else None
    if route is not None:
        ids = _HEX12.findall(_text(result)) or _HEX12.findall(cmd)
        over_ssh, host = route
        if ids:
            probe = {"type": "cron_job", "job_id": ids[0], "jobs": cfg.get("jobs_path")}
            if over_ssh and not host:
                probe["host_unresolved"] = True
            if not over_ssh:
                probe["host_from_history"] = True
            out.append({"kind": "cron_changed", "summary": "cron job " + ids[0] + " changed", "deadline_s": 30,
                        "max_wait_s": 120, "host": host, "probes": [probe]})
        sm = re.search(r"--script[=\s]+(\S+)", cmd)
        if sm and re.search(r"\bcron\s+(create|add)\b", cmd) and not over_ssh:
            job = ids[0] if ids else _newest_job_for_script(sm.group(1).strip("'\""), cfg)
            if job:
                out.extend(armed_send(job, sm.group(1).strip("'\""), result, now, cfg))
    return out


def _git_push_probes(commands, workdir, output, replay):
    def path(value, base=None):
        expanded = os.path.expanduser(os.path.expandvars(value))
        return expanded if os.path.isabs(expanded) else (os.path.join(base, expanded) if base else None)

    base = path(workdir) if workdir else None
    for i, toks in enumerate(commands):
        if toks[0] == "cd" and len(toks) == 2:
            base = path(toks[1], base)
        if toks[:2] == ["git", "push"]:
            repo, args = base, toks[2:]
        elif toks[:2] == ["git", "-C"] and toks[3:4] == ["push"]:
            repo, args = path(toks[2], base), toks[4:]
        else:
            continue
        # The callback runs after the whole command. A later git command may have
        # changed the push source, so do not snapshot a historical/wrong SHA.
        capture = not replay and not any(t[0] == "git" for t in commands[i + 1:])
        return _git_push_specs(repo, args, output, capture) if repo else []
    return []


_PUSH_FLAGS = {"--atomic", "--force", "--force-with-lease", "--force-if-includes", "--set-upstream",
               "--no-verify", "--porcelain", "--progress", "--quiet", "--verbose"}


def _reported_destination(output, dest):
    """Only resolve shorthand when output proves a namespace, not from a later lookup."""
    refs = set()
    for line in output.splitlines():
        porcelain = re.fullmatch(r"[ =*+]\t[^:\t]+:(refs/[^\t]+)\t.*", line)
        created = re.fullmatch(r"\s*\*\s+\[new (branch|tag)\]\s+\S+\s+->\s+(\S+)\s*", line)
        if porcelain and porcelain[1].split("/", 2)[-1] == dest:
            refs.add(porcelain[1])
        if created and created[2] == dest:
            refs.add("refs/" + ("heads" if created[1] == "branch" else "tags") + "/" + dest)
    return next(iter(refs)) if len(refs) == 1 else None


def _git_push_specs(repo, args, output, capture):
    positionals, options = [], True
    for arg in args:
        if options and arg == "--":
            options = False
        elif options and arg.startswith("-"):
            if (arg in _PUSH_FLAGS or arg.startswith("--force-with-lease=") or
                    re.fullmatch(r"-[ufqv]+", arg)):
                continue
            return []  # dry run, deletion, wildcard modes, or an option we cannot interpret
        else:
            positionals.append(arg)
    remote = positionals[0] if positionals else None
    if remote and not re.fullmatch(r"[\w./-]+", remote):
        return []  # configured remote names only; never record a URL or credentials

    def git(*argv):
        r = subprocess.run(["git", "-C", repo, *argv], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if not r.returncode else ""

    def resolve(source, *mode):
        return git("rev-parse", *mode, "--verify", "--end-of-options", source)

    def setting(key):
        return git("config", "--get", key)

    refspecs = positionals[1:]
    if any(not ref or ref.startswith(":") or "*" in ref or ref.endswith(":") for ref in refspecs):
        return []
    base = {"type": "git_pushed", "repo": repo, "sha": None}
    if remote:
        base["remote"] = remote
    if not capture or re.search(r"\$(?:\w|\{)", repo):
        return [base]

    specs = []
    try:
        branch = git("symbolic-ref", "--quiet", "HEAD") if not refspecs else ""
        branch_key = "branch." + branch.removeprefix("refs/heads/") if branch else None
        upstream_remote = setting(branch_key + ".remote") if branch_key else None
        if not remote:
            configured = ((setting(branch_key + ".pushRemote") if branch_key else None)
                          or setting("remote.pushDefault") or upstream_remote)
            names = git("remote").splitlines()
            remote = configured or (names[0] if len(names) == 1 else "origin")
            if remote not in names:
                return [base]
            base["remote"] = remote
        base["address"] = push_address(git("remote", "get-url", "--push", "--all", "--", remote))
        remote_key = "remote." + remote
        if git("config", "--bool", "--get", remote_key + ".mirror") == "true":
            return [base]
        mappings = (git("config", "--get-all", remote_key + ".push").splitlines()
                    if not refspecs or any(":" not in r for r in refspecs) else [])
        if any(not r or r.startswith(":") or "*" in r or r.endswith(":") for r in mappings):
            return [base]  # cannot identify a single source for wildcard/matching modes
        if not refspecs and not mappings:
            mode = setting("push.default") or "simple"
            if not branch_key or mode not in ("current", "simple", "upstream", "tracking"):
                return [base]
            dest = branch
            if mode in ("upstream", "tracking"):
                merges = git("config", "--get-all", branch_key + ".merge").splitlines()
                if remote != upstream_remote or len(merges) != 1 or not merges[0].startswith("refs/"):
                    return [base]
                dest = merges[0]
            sha = resolve("HEAD^{object}")
            return [dict(base, ref=dest, sha=sha or None)]
        for refspec in refspecs or mappings:
            source, _, dest = refspec.lstrip("+").partition(":")
            if not source or ":" in dest:
                return [base]
            if not dest:
                full = resolve(source, "--symbolic-full-name")
                if not full.startswith("refs/"):
                    return [base]
                dest = full
                for mapping in mappings:
                    left, _, right = mapping.lstrip("+").partition(":")
                    if right and resolve(left, "--symbolic-full-name") == full:
                        dest = right
                        break
            if not dest.startswith("refs/"):
                dest = _reported_destination(output, dest)
            sha = resolve(source + "^{object}") if dest else None
            specs.append(dict(base, ref=dest, sha=sha or None))
    except (OSError, subprocess.TimeoutExpired):
        return [base]  # no trustworthy capture; do not try again with a later local HEAD
    return specs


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
STATUS_REPORT_JOBS = {"36444a091a22"}  # brief reader reports the current piles, not task completion


def cron_run(job_id, output_path, run_ts, extra_probes=None, host=None, fuzzy_agent_runs=False):
    """A cron run already happened: its output must not show a failure, plus any probes the
    job registry adds for this job (e.g. its own log block). With fuzzy_agent_runs, an agent
    job's report is also read by the local model (local runs only)."""
    probes = [{"type": "cron_output", "path": output_path, "job_id": job_id}]
    if fuzzy_agent_runs and not host and job_id not in STATUS_REPORT_JOBS:
        try:
            with open(os.path.expanduser(output_path), errors="replace") as f:
                head = f.read()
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
