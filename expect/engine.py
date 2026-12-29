"""Expect engine: record expectations, check them at their deadline, surface only the gaps."""
import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from contextlib import suppress
from datetime import datetime

from . import probes as P
from . import templates as T
from .store import Store

DEFAULTS = {
    "shadow": True,                 # shadow: log everything, surface only to surface_card
    "surface_card": None,           # kanban task id that collects surprise comments
    "axl_checker": None,            # e.g. ~/dev/axl/axl.py (the AXL done-gate's checker)
    "axl_root": "~/Desk",
    "skip_prefixes": [],
    "hosts": {},                    # name -> ssh target, Python and optional remote path overrides
    "job_probes": {},               # job_id -> [probe spec], e.g. a log_block on the job's own log
    "skip_jobs": [],
    "reporter_jobs": [],            # job IDs whose PROBLEMS section quotes other jobs
    "fuzzy_command": None,          # argv of a LOCAL model judge; None = fuzzy probes stay unchecked
    "http_host_allowlist": [],      # exact owner-approved exceptions to the public-address check
    "probe_roots": [],               # no model-selected filesystem paths unless the owner opts in
    "repeat_window_s": 86400,
    "clock_skew_s": 30,             # not_before = tool-call start - this (rows can carry a slightly earlier clock)
    "recheck_min_s": 30,            # first recheck after a failed hard probe inside the window
    "recheck_max_s": 600,           # backoff cap between rechecks
    "ssh_timeout_s": 60,
}


def load_config(path=None, overrides=None):
    home = P.home_path()
    data = os.path.join(home, "plugin-data", "expect")
    cfg = dict(DEFAULTS, store=os.path.join(data, "expect.db"), events=os.path.join(data, "events.jsonl"),
               kanban_db=os.path.join(home, "kanban.db"), jobs_path=os.path.join(home, "cron", "jobs.json"),
               cron_output=os.path.join(home, "cron", "output"))
    path = os.path.expanduser(path or os.environ.get("EXPECT_SETTINGS") or os.path.join(data, "settings.json"))
    if os.path.exists(path):
        with open(path) as f:
            cfg.update(json.load(f))
    cfg.update(overrides or {})
    cfg["_hermes_home"] = home
    return cfg


def _log(cfg, **row):
    path = os.path.expanduser(cfg["events"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    row["ts"] = round(time.time(), 3)
    with open(path, "a") as f:
        f.write(json.dumps(row, default=str) + "\n")


def _stated_probe_allowed(spec):
    if not isinstance(spec, dict) or not isinstance(spec.get("type"), str):
        return False
    kind = spec["type"]
    # A regular expression cannot be time-limited, so a model cannot supply one.
    if isinstance(spec.get("expect"), dict) and spec["expect"].get("op") == "regex":
        return False
    # Git remote helpers and AXL modules are not safe model-selected probes.
    return kind in P.PROBES and kind not in {"axl", "git_pushed"} and not (
        kind == "fuzzy" and "command" in spec
    )


class Engine:
    def __init__(self, cfg, store=None, surfacer=None, remote_runner=None):
        self.cfg = cfg
        self.store = store or Store(cfg["store"])
        self.surfacer = surfacer or KanbanSurfacer(cfg)
        self.remote_runner = remote_runner or self._ssh_run

    # ---- record -------------------------------------------------------------------------
    def record_tool_call(self, tool_name, args, result, tool_call_id=None, task_id=None, now=None, started_at=None,
                         replay=False):
        """now = when the tool returned; started_at = when it was called (post_tool_call's duration_ms
        gives it). Windows are anchored on the start: a send that waits for its own readback has a
        row stamped before the tool returns."""
        now = time.time() if now is None else now
        started = float(started_at) if started_at else now
        tcfg = dict(self.cfg, task_id=task_id, started_at=started, replay=replay)
        n = 0
        if tool_name == "terminal":
            self._supersede_files((args or {}).get("command") or "", (args or {}).get("workdir"), now)
        for e in T.for_tool_call(tool_name, args, result, now, tcfg):
            aid = "tool:%s:%s" % (tool_name, tool_call_id or hashlib.sha1(
                json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:12] + ":%d" % int(now))
            if tool_name == "terminal" and e["kind"] == "cron_changed":
                host, _ = self._cron_change_route(e)
                e["host"] = host
            if self.store.add(aid, e["kind"], e["summary"], e["probes"], e.get("deadline_s", 30),
                              source="template:" + tool_name, owner_task=e.get("owner_task") or task_id,
                              host=e.get("host"), now=now, max_wait_s=e.get("max_wait_s"),
                              not_before=e.get("not_before"), fire_at=e.get("fire_at")):
                n += 1
        return n

    def _supersede_files(self, cmd, workdir, now):
        """A later mv/rm of a just-written file is the agent moving on, not a failed write."""
        if not re.search(r"\b(mv|rm)\b", cmd):
            return 0
        pend = self.store.pending_files()
        if not pend:
            return 0
        base = T._cd_prefix(cmd, workdir) or os.getcwd()
        n = 0
        for seg in re.split(r"&&|\|\||;|\n", cmd):
            try:
                toks = shlex.split(seg)
            except ValueError:
                continue
            while toks and toks[0] in ("sudo", "command"):
                toks = toks[1:]
            if not toks or toks[0] not in ("mv", "rm"):
                continue
            srcs = [t for t in toks[1:] if not t.startswith("-")]
            dest = None
            if toks[0] == "mv":
                if len(srcs) == 2:
                    dest = os.path.abspath(os.path.join(base, os.path.expanduser(srcs[-1])))
                srcs = srcs[:-1]
            paths = {os.path.abspath(os.path.join(base, os.path.expanduser(t))) for t in srcs}
            for eid, path in pend:
                source = os.path.abspath(os.path.expanduser(path))
                if source in paths:
                    if (dest and os.path.dirname(dest) == os.path.dirname(source)
                            and P.is_sent_name(os.path.basename(source), os.path.basename(dest), allow_suffix=True)):
                        continue  # The file probe still needs to verify the renamed draft's contents.
                    self.store.settle(eid, "match", [{"probe": {"type": "file", "path": path}, "ok": True,
                                                      "observed": {"superseded": toks[0]}, "expected": None,
                                                      "error": None}], now)
                    _log(self.cfg, event="superseded", id=eid, by=toks[0])
                    n += 1
        return n

    def record_stated(self, action, probes, deadline_s=60, owner_task=None, host=None, now=None,
                      max_wait_s=None, fire_at=None):
        """The agent states its own prediction (the `expect` tool). fire_at: the action is scheduled;
        nothing is judged before fire_at + deadline_s."""
        if not all(_stated_probe_allowed(probe) for probe in probes):
            raise ValueError("invalid stated probe: Git/AXL probes are template-only, fuzzy commands come from "
                             "owner settings, and the regex operator is for owner settings only")
        aid = "agent:" + hashlib.sha1((action + json.dumps(probes, sort_keys=True)).encode()).hexdigest()[:16]
        return self.store.add(aid, "stated", action, probes, deadline_s, source="agent", owner_task=owner_task,
                              host=host, now=now, max_wait_s=max_wait_s, fire_at=fire_at)

    # ---- check --------------------------------------------------------------------------
    def check_due(self, now=None, max_rounds=20, recheck_unavailable=True):
        total = None
        for _ in range(max_rounds):
            stats = self._check_batch(now, recheck_unavailable)
            if total is None:
                total = stats
            else:
                for k, v in stats.items():
                    total[k] += v
            if stats["checked"] == 0:
                break
        return total

    def _check_batch(self, now=None, recheck_unavailable=True):
        due = self.store.due(now)
        by_host = {}
        for e in due:
            if e["kind"] == "cron_changed" and e["source"] in ("template:terminal", "replay"):
                host, resolved = self._cron_change_route(e)
                e["host"] = host
                for p in e["probes"]:
                    if p.get("type") == "cron_job":
                        p["host_unresolved"] = not resolved
                        if host:
                            p["jobs"] = self.cfg["hosts"][host].get("jobs_path") or "~/.hermes/cron/jobs.json"
            by_host.setdefault(e.get("host") or "", []).append(e)
        now = time.time() if now is None else now
        stats = {"checked": 0, "probes": 0, "match": 0, "surprise": 0, "loud": 0, "unchecked": 0, "fuzzy_flag": 0,
                 "surfaced": 0, "rechecked": 0}
        for host, items in by_host.items():
            specs, index = [], []
            for e in items:
                probes = e["probes"]
                if e["source"] == "agent" and not all(_stated_probe_allowed(p) for p in probes):
                    continue  # legacy model-written entries settle unchecked without running any probe
                for p in self._order(probes):
                    p = self._prepare(p, host, source=e["source"])
                    specs.append(p)
                    index.append(e["id"])
            if host and specs:
                try:
                    results = self.remote_runner(host, specs)
                except Exception as exc:
                    error = "ssh %s: %s" % (host, str(exc)[:160])
                    results = [P._unavailable("host reachable", "git probe host unreachable")
                               if p.get("type") == "git_pushed" else P._res(False, "host reachable", error=error)
                               for p in specs]
            else:
                results, failed = [], set()
                for eid, s in zip(index, specs):
                    if s.get("type") in P.FUZZY and eid in failed:
                        results.append(P._res(None, s.get("question"), "skipped: a deterministic probe already failed"))
                        continue
                    r = P.run_probe(s)
                    if r.get("ok") is False:
                        failed.add(eid)
                    results.append(r)
            per = {}
            for eid, spec, res in zip(index, specs, results):
                per.setdefault(eid, []).append((spec, res))
            for e in items:
                pairs = per.get(e["id"], [])
                if e["kind"] == "cron_changed" and e["source"] in ("template:terminal", "replay"):
                    pairs = [(p, P._unavailable("cron job state readable", "cron job probe unavailable"))
                             if p.get("type") == "cron_job" and r.get("error") else (p, r) for p, r in pairs]
                state = self.classify([r for _, r in pairs], [s for s, _ in pairs],
                                      self.cfg.get("fuzzy_surfaces", False))
                stats["checked"] += 1
                stats["probes"] += len(pairs)
                brief = [dict(probe=_brief(s), **r) for s, r in pairs]
                within_window = now < (e.get("max_wait") or 0)
                attempts = int(e.get("attempts") or 0)
                unchecked_git = state == "unchecked" and recheck_unavailable and any(
                    s.get("type") == "git_pushed" and r.get("error") for s, r in pairs)
                if (state == "surprise" and within_window) or (unchecked_git and (within_window or not attempts)):
                    # Inside the window: a delayed write may still land. Check again; surface only at max_wait.
                    # If a git probe's first observation came after max_wait, allow one later read.
                    step = min(self.cfg.get("recheck_min_s", 30) * (2 ** attempts),
                               self.cfg.get("recheck_max_s", 600))
                    nxt = min(now + step, e["max_wait"]) if within_window else now + step
                    self.store.recheck(e["id"], nxt, brief, now)
                    stats["rechecked"] += 1
                    _log(self.cfg, event="recheck", id=e["id"], kind=e["kind"], attempt=attempts + 1,
                         next_check=round(nxt, 3), summary=e["summary"], host=host or None)
                    continue
                stats[state] += 1
                self.store.settle(e["id"], state, brief)
                _log(self.cfg, event="checked", id=e["id"], kind=e["kind"], state=state, summary=e["summary"],
                     host=host or None, source=e["source"])
                if state == "surprise":
                    if self._surface(e, pairs):
                        stats["surfaced"] += 1
        return stats

    def _cron_change_route(self, e):
        probe = next((p for p in e["probes"] if p.get("type") == "cron_job"), {})
        if probe.get("host_unresolved") or not probe.get("job_id"):
            return None, False
        host = e.get("host")
        if not host or probe.get("host_from_history"):
            seen = self.store.cron_hosts(probe["job_id"])
            if len(seen) != 1:
                return None, False
            host = next(iter(seen))
        if host and not (self.cfg.get("hosts", {}).get(host) or {}).get("ssh"):
            return None, False
        return host, True

    @staticmethod
    def _order(probes):
        # deterministic probes first, fuzzy (local model) last
        return sorted(probes, key=lambda p: 1 if p.get("type") in P.FUZZY else 0)

    def _prepare(self, p, host=None, *, source=None):
        p = dict(p)
        # Attach policy from trusted provenance/settings, never from a stored probe field.
        p.pop("_http_host_allowlist", None)
        p.pop("_probe_roots", None)
        if p.get("type") == "http" and source in {"agent", "template:terminal"}:
            p["_http_host_allowlist"] = self.cfg.get("http_host_allowlist")
        if p.get("type") == "fuzzy" and not p.get("command"):
            p["command"] = self.cfg.get("fuzzy_command")
        paths = self.cfg.get("hosts", {}).get(host, {}) if host else self.cfg
        if source == "agent" and P.stated_path_field(p):
            p["_probe_roots"] = paths.get("probe_roots")
        for kind, field, setting in (("kanban", "db", "kanban_db"),
                                     ("cron_job", "jobs", "jobs_path"), ("axl", "kanban", "kanban_db")):
            if p.get("type") == kind and not p.get(field):
                p[field] = paths.get(setting)
        if p.get("type") == "cron_output" and p.get("reporter") is None:
            if p.get("job_id") in (paths.get("reporter_jobs") or []):
                p["reporter"] = True
        if p.get("type") == "axl" and p.get("repo_roots") is None:
            p["repo_roots"] = self.cfg.get("axl_repo_roots")
        return p

    @staticmethod
    def classify(results, specs=None, fuzzy_surfaces=False):
        """match | surprise | loud (the action already reported its own failure) | unchecked |
        fuzzy_flag (only the local model disagreed; logged, not surfaced unless fuzzy_surfaces)."""
        if not results:
            return "unchecked"
        if any(isinstance(r.get("observed"), dict) and r["observed"].get("loud") for r in results):
            return "loud"
        specs = specs or [{}] * len(results)
        hard = [r for s, r in zip(specs, results) if s.get("type") not in P.FUZZY and r.get("ok") is False]
        soft = [r for s, r in zip(specs, results) if s.get("type") in P.FUZZY and r.get("ok") is False]
        if hard or (soft and fuzzy_surfaces):
            return "surprise"
        if soft:
            return "fuzzy_flag"
        if all(r.get("ok") is True for r in results):
            return "match"
        return "unchecked"

    def signature(self, e, pairs):
        bad = [(s.get("type"), _key(s), _norm(r)) for s, r in pairs if r.get("ok") is False]
        base = e["kind"] + "|" + (e.get("host") or "") + "|" + json.dumps(bad, sort_keys=True, default=str)
        return hashlib.sha1(base.encode()).hexdigest()[:16]

    def _surface(self, e, pairs):
        sig = self.signature(e, pairs)
        count = self.store.note_surprise(sig, e["id"])
        if count > 1:   # repeat-pause: one notice per identical surprise, later repeats only counted
            _log(self.cfg, event="repeat_held", id=e["id"], sig=sig, count=count)
            return False
        target = self.cfg.get("surface_card") if self.cfg.get("shadow") else (e.get("owner_task") or self.cfg.get("surface_card"))
        body = render_surprise(e, pairs)
        try:
            where = self.surfacer(target, body)
        except BaseException:
            self.store.forget_surprise(sig)  # never delivered: the next one must not count as a repeat
            raise
        self.store.mark_surfaced(sig, where or "none")
        _log(self.cfg, event="surfaced", id=e["id"], sig=sig, to=where)
        return bool(where)

    # ---- remote ---------------------------------------------------------------------------
    def _ssh_run(self, host, specs):
        h = self.cfg["hosts"].get(host)
        if not h:
            raise RuntimeError("unknown host " + host)
        src = open(P.__file__).read().split("\nif __name__ == \"__main__\":")[0]
        program = src + "\nprint(json.dumps([run_probe(s) for s in json.loads(%r)], default=str))\n" % json.dumps(specs)
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", h["ssh"],
                            h.get("python", "/usr/bin/python3"), "-"], input=program, capture_output=True,
                           text=True, timeout=self.cfg.get("ssh_timeout_s", 60))
        if r.returncode != 0:
            raise RuntimeError("rc=%d %s" % (r.returncode, r.stderr.strip()[-160:]))
        out = json.loads(r.stdout.strip().splitlines()[-1])
        if len(out) != len(specs):
            raise RuntimeError("probe count mismatch")
        return out

    def ssh_list(self, host, snippet):
        h = self.cfg["hosts"][host]
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", h["ssh"],
                            h.get("python", "/usr/bin/python3"), "-"], input=snippet, capture_output=True,
                           text=True, timeout=self.cfg.get("ssh_timeout_s", 60))
        if r.returncode != 0:
            raise RuntimeError("rc=%d %s" % (r.returncode, r.stderr.strip()[-160:]))
        return json.loads(r.stdout.strip().splitlines()[-1])


def _key(s):
    for k in ("job_id", "path", "guid", "rowid", "url", "task_id", "key", "repo", "db"):
        if s.get(k):
            return str(s[k])
    return s.get("type")


def _norm(r):
    """Observed value with clock times and big numbers removed, so identical failures share a signature."""
    t = json.dumps({"o": r.get("observed"), "e": r.get("error")}, sort_keys=True, default=str)
    t = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?([+-]\d\d:?\d\d|Z)?", "<t>", t)
    return re.sub(r"\b\d{5,}\b", "<n>", t)


def _brief(spec):
    hidden = {"note", "text", "command", "content", "_http_host_allowlist", "_probe_roots"}
    s = {k: v for k, v in spec.items() if k not in hidden}
    return s


def render_surprise(e, pairs):
    when = datetime.fromtimestamp(e["created_at"]).strftime("%-m-%-d %-I:%M %p")
    lines = ["**Expect: surprise** · %s · %s%s" % (e["kind"], when, (" · host " + e["host"]) if e.get("host") else ""),
             "", "Action: " + e["summary"], ""]
    for s, r in pairs:
        if r.get("ok") is False:
            lines.append("- %s `%s`" % (s.get("type"), _key(s)))
            lines.append("  expected: %s" % json.dumps(r.get("expected"), default=str)[:300])
            lines.append("  observed: %s" % json.dumps(r.get("observed"), default=str)[:300])
            if r.get("error"):
                lines.append("  probe error: %s" % r["error"][:200])
    lines += ["", "Read-only check. Nothing was retried, resent or fixed. Expectation %s." % e["id"]]
    return "\n".join(lines)


class KanbanSurfacer:
    """Default alert surface: a comment on a kanban card. Falls back to an outbox file."""

    def __init__(self, cfg, *, allow_board=True):
        self.cfg = cfg
        self.allow_board = allow_board

    def __call__(self, task_id, body):
        if task_id and self.allow_board:
            # Only the standalone checker uses the scripting surface. Live
            # hooks must not dispatch a board write outside the agent executor.
            try:
                hermes = self.cfg.get("hermes_bin") or "hermes"
                r = subprocess.run([hermes, "kanban", "comment", task_id, body],
                                   env=dict(os.environ, HERMES_HOME=self.cfg.get("_hermes_home") or P.home_path()),
                                   capture_output=True, text=True, timeout=60)
                if r.returncode == 0:
                    return "card:" + task_id
                error = "Kanban comment returned exit %s" % r.returncode
            except Exception as exc:
                error = "Kanban comment failed: %s" % type(exc).__name__
            with suppress(OSError):
                _log(self.cfg, event="surface_error", error=error)
        path = os.path.expanduser(os.path.join(os.path.dirname(self.cfg["events"]), "outbox.md"))
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a") as f:
            f.write(body + "\n\n---\n\n")
        return "file:" + path


# ---- poll sources (actions that happen outside tool calls) -----------------------------------

_RUN_FILE = re.compile(r"^(\d{4}-\d\d-\d\d)_(\d\d)-(\d\d)-(\d\d)\.md$")


def run_ts(fname):
    m = _RUN_FILE.match(fname)
    if not m:
        return None
    return datetime.strptime("%s %s:%s:%s" % m.groups(), "%Y-%m-%d %H:%M:%S").timestamp()


def poll_local_cron(engine, now=None):
    """Every finished cron run is an action. First poll only baselines (no flags for history)."""
    cfg = engine.cfg
    root = os.path.expanduser(cfg["cron_output"])
    cur = engine.store.cursor("cron:local")
    latest, n = {}, 0
    if not os.path.isdir(root):
        return 0
    for job in sorted(os.listdir(root)):
        d = os.path.join(root, job)
        if not os.path.isdir(d) or job in cfg.get("skip_jobs", []):
            continue
        files = sorted(f for f in os.listdir(d) if _RUN_FILE.match(f))
        if not files:
            continue
        latest[job] = files[-1]
        if cur is None:
            continue
        last = cur.get(job, "")
        for f in files:
            if f > last:
                e = T.cron_run(job, os.path.join(d, f), run_ts(f), cfg.get("job_probes", {}).get(job),
                               fuzzy_agent_runs=cfg.get("fuzzy_agent_runs", False))
                if engine.store.add("cron:local:%s:%s" % (job, f), e["kind"], e["summary"], e["probes"], 0,
                                    source="template:cron_run", now=now, max_wait_s=e.get("max_wait_s")):
                    n += 1
    merged = dict(cur or {})
    merged.update(latest)
    engine.store.set_cursor("cron:local", merged)
    return n


_REMOTE_LIST = r'''
import json, os, re, sys
root = %r
if not root:
    from hermes_constants import get_hermes_home
    root = os.path.join(get_hermes_home(), "cron", "output")
root = os.path.abspath(os.path.expanduser(root))
out = {}
for job in sorted(os.listdir(root)) if os.path.isdir(root) else []:
    d = os.path.join(root, job)
    if os.path.isdir(d):
        fs = sorted(f for f in os.listdir(d) if re.match(r"^\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.md$", f))
        if fs:
            out[job] = fs[-40:]
print(json.dumps([root, out]))
'''


def poll_remote_cron(engine, host, now=None):
    cfg = engine.cfg
    h = cfg["hosts"][host]
    root, listing = engine.ssh_list(host, _REMOTE_LIST % h.get("cron_output"))
    key = "cron:" + host
    cur = engine.store.cursor(key)
    n = 0
    jobs_filter = h.get("jobs")
    for job, files in listing.items():
        if jobs_filter and job not in jobs_filter:
            continue
        if cur is None:
            continue
        last = cur.get(job, "")
        for f in files:
            if f > last:
                path = root.rstrip("/") + "/" + job + "/" + f
                e = T.cron_run(job, path, run_ts(f), (h.get("job_probes") or {}).get(job), host=host)
                if engine.store.add("cron:%s:%s:%s" % (host, job, f), e["kind"], e["summary"], e["probes"], 0,
                                    source="template:cron_run", host=host, now=now, max_wait_s=e.get("max_wait_s")):
                    n += 1
    merged = dict(cur or {})
    merged.update({j: fs[-1] for j, fs in listing.items()})
    engine.store.set_cursor(key, merged)
    return n


def poll_kanban(engine, now=None):
    """Cards completed since the last poll (by any process, gate or no gate)."""
    cfg = engine.cfg
    con = P._ro_connect(cfg["kanban_db"])
    try:
        cur = engine.store.cursor("kanban:completed")
        if cur is None:
            mx = con.execute("select max(completed_at) from tasks").fetchone()[0] or 0
            engine.store.set_cursor("kanban:completed", mx)
            return 0
        rows = con.execute("select id, completed_at from tasks where completed_at>? order by completed_at",
                           (cur,)).fetchall()
        n = 0
        for tid, done_at in rows:
            note = con.execute("select summary from task_runs where task_id=? and summary is not null "
                               "order by id desc limit 1", (tid,)).fetchone()
            args = {"task_id": tid, "summary": (note[0] if note else "") or ""}
            for e in T.kanban_complete(args, None, done_at, cfg):
                if engine.store.add("kanban:%s:%s" % (tid, done_at), e["kind"], e["summary"], e["probes"], 0,
                                    source="template:kanban_poll", owner_task=tid, now=now,
                                    max_wait_s=e.get("max_wait_s")):
                    n += 1
            cur = max(cur, done_at)
        engine.store.set_cursor("kanban:completed", cur)
        return n
    finally:
        con.close()


def tick(engine, now=None):
    """One scheduler pass: pick up new actions from poll sources, then check what's due."""
    found = {"cron_local": 0, "kanban": 0}
    errors = []
    try:
        found["cron_local"] = poll_local_cron(engine, now)
    except Exception as exc:
        errors.append("cron_local: %s" % exc)
    try:
        found["kanban"] = poll_kanban(engine, now)
    except Exception as exc:
        errors.append("kanban: %s" % exc)
    for host in engine.cfg.get("hosts", {}):
        try:
            found["cron_" + host] = poll_remote_cron(engine, host, now)
        except Exception as exc:
            errors.append("cron_%s: %s" % (host, str(exc)[:160]))
    stats = engine.check_due(now)
    _log(engine.cfg, event="tick", found=found, stats=stats, errors=errors)
    return found, stats, errors
