"""Read-only probes. Each probe is a plain dict; run_probe(spec) returns a result dict:

    {"ok": True|False|None, "expected": ..., "observed": ..., "error": str|None}

ok=True   the world matches the prediction
ok=False  the world does not match (a surprise)
ok=None   could not be judged on purpose (e.g. fuzzy probe with no local model) -> "unchecked"
error set the probe itself failed (unreadable file, timeout) -> also a surprise

This file is stdlib-only and self-contained on purpose: for a probe with "host" set, the
engine ships this exact source over ssh to `python3 -` on that host and runs it there, so a
remote probe is the same read-only code as a local one. Nothing in here writes anything.
"""
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import sqlite3
import stat
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

APPLE_EPOCH = 978307200


def home_path(*parts):
    # Lazy: detached ports and SSH probes with explicit paths don't need Hermes.
    from hermes_constants import get_hermes_home

    return os.path.join(get_hermes_home(), *parts)


def _x(path):
    return os.path.expanduser(str(path)) if path else path


_STATED_REQUIRED_PATH = {"sqlite": "db", "kv_key": "db", "file": "path",
                         "cron_output": "path", "log_block": "path"}
_STATED_PATH_OVERRIDE = {"imsg_row": "db", "imsg_since": "db", "kanban": "db",
                         "cron_job": "jobs", "fuzzy": "cron_output"}


def stated_path_field(spec):
    """Key for a required path or an explicitly named override, not a trusted default."""
    kind = spec["type"]
    field = _STATED_PATH_OVERRIDE.get(kind)
    return _STATED_REQUIRED_PATH.get(kind) or (field if field and spec.get(field) else None)


def _confined_path(path, roots):
    if not isinstance(roots, list) or not roots:
        raise ValueError("refused: no probe_roots configured for this host")
    if not isinstance(path, str) or not path or "\0" in path:
        raise ValueError("refused: invalid path for probe_roots")
    path = os.path.realpath(_x(path))
    for root in roots:
        if not isinstance(root, str) or "\0" in root or not os.path.isabs(_x(root)):
            continue
        root = os.path.realpath(_x(root))
        if os.path.commonpath((root, path)) == root:
            return path
    raise ValueError("refused: path is outside probe_roots")


@contextmanager
def open_confined(path, roots):
    """Open the canonical file without following links created after validation."""
    path = _confined_path(path, roots)
    base, *parts = Path(path).parts
    if not parts:
        raise ValueError("refused: model-stated path probes require regular files")
    *dirs, name = parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(base, flags)
    fd = None
    try:
        try:
            for directory in dirs:
                child = os.open(directory, flags, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            yield None  # An allowed path can be checked for absence.
            return
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("refused: model-stated path probes require regular files")
        yield fd, parent, name
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


class _ConfinedProbe(dict):
    """Transient open-file reference; it cannot be supplied through probe JSON."""


def _probe_open(spec, path, mode="r", **kwargs):
    if not isinstance(spec, _ConfinedProbe):
        return open(_x(path), mode, **kwargs)
    if spec.input_ref is None:
        raise FileNotFoundError(path)
    return open(os.dup(spec.input_ref[0]), mode, **kwargs)


def _probe_db(spec, path):
    if not isinstance(spec, _ConfinedProbe):
        return _ro_connect(path)
    if spec.input_ref is None:
        raise FileNotFoundError(path)
    fd, parent, name = spec.input_ref

    def check_sidecars():
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                os.stat(name + suffix, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise ValueError("refused: model-selected SQLite needs a sidecar-free rollback database")

    def stamp():
        st = os.fstat(fd)
        return st.st_size, st.st_mtime_ns, st.st_ctime_ns

    before = stamp()
    if before[0] > 32 * 1024 * 1024:
        raise ValueError("refused: model-selected SQLite exceeds 32 MiB")
    check_sidecars()
    image = os.pread(fd, before[0], 0)
    check_sidecars()
    if len(image) != before[0] or before != stamp() or image[18:20] != b"\x01\x01":
        raise ValueError("refused: model-selected SQLite needs a stable rollback database")
    # SQLite opens only a memory DB, never the source pathname or its sidecars.
    if not hasattr(sqlite3.Connection, "deserialize"):
        raise ValueError("refused: this Python/SQLite cannot read a model-selected database snapshot")
    con = sqlite3.connect(":memory:")
    try:
        con.deserialize(image)
        con.execute("pragma query_only=on")
        con.execute("pragma trusted_schema=off")
    except BaseException:
        con.close()
        raise
    return con


def _ro_connect(path, timeout=10):
    """Open SQLite read-only. Some files refuse mode=ro (e.g. a db whose journal can't be
    opened from this process); fall back to immutable=1, which never writes either."""
    path = _x(path)
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    uri = Path(path).absolute().as_uri()  # Quote the filename, not just the SQLite options.
    con = None
    try:
        con = sqlite3.connect(uri + "?mode=ro", uri=True, timeout=timeout)
        con.execute("select 1 from sqlite_master limit 1").fetchall()
        return con
    except sqlite3.Error as exc:
        if con is not None:
            con.close()
        if not isinstance(exc, sqlite3.OperationalError):
            raise
        return sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True, timeout=timeout)


_READ_ONLY_SQL = re.compile(r"^\s*(select|with)\b", re.I)
_WRITE_WORDS = re.compile(r"\b(insert|update|delete|replace|drop|alter|create|attach|pragma|vacuum)\b", re.I)


def compare(observed, exp):
    """exp: {"op": "==|!=|>=|<=|>|<|in|truthy|falsy|contains|regex", "value": ...}"""
    op = exp.get("op", "==")
    v = exp.get("value")
    if op == "==":
        return observed == v
    if op == "!=":
        return observed != v
    if op in (">=", "<=", ">", "<"):
        if observed is None:
            return False
        return {">=": observed >= v, "<=": observed <= v, ">": observed > v, "<": observed < v}[op]
    if op == "in":
        return observed in v
    if op == "truthy":
        return bool(observed)
    if op == "falsy":
        return not observed
    if op == "contains":
        return observed is not None and str(v) in str(observed)
    if op == "regex":
        return observed is not None and re.search(v, str(observed)) is not None
    raise ValueError("unknown op " + str(op))


def probe_sqlite(spec):
    """{"db", "query", "params", "expect": {...}, "scalar": true}
    scalar (default true): observed = first column of first row (None if no row).
    scalar false: observed = number of rows."""
    q = spec["query"]
    if not _READ_ONLY_SQL.match(q) or _WRITE_WORDS.search(q):
        return _res(None, q, error="refused: probe SQL must be a single SELECT")
    con = _probe_db(spec, spec["db"])
    try:
        rows = con.execute(q, spec.get("params") or []).fetchall()
    finally:
        con.close()
    if spec.get("scalar", True):
        observed = rows[0][0] if rows else None
    else:
        observed = len(rows)
    exp = spec.get("expect", {"op": "truthy"})
    return _res(compare(observed, exp), exp, observed)


def probe_imsg_row(spec):
    """Messages chat.db row by guid (or rowid): it left the machine.
    Sent = is_sent=1 and (is_delivered=1 or error=0). error alone is not failure
    (relay rows carry error=4 and still deliver); is_sent=0 after the deadline is."""
    db = spec.get("db") or "~/Library/Messages/chat.db"
    con = _probe_db(spec, db)
    try:
        if spec.get("guid"):
            row = con.execute("select ROWID,is_sent,is_delivered,error from message where guid=?",
                              (spec["guid"],)).fetchone()
        else:
            row = con.execute("select ROWID,is_sent,is_delivered,error from message where ROWID=?",
                              (int(spec["rowid"]),)).fetchone()
    finally:
        con.close()
    expected = "is_sent=1 and (is_delivered=1 or error=0)"
    if row is None:
        return _res(False, expected, "row not found")
    rid, sent, delivered, err = row
    obs = {"rowid": rid, "is_sent": sent, "is_delivered": delivered, "error": err}
    return _res(bool(sent == 1 and (delivered == 1 or err == 0)), expected, obs)


def probe_imsg_since(spec):
    """Every outgoing row since a time is sent: {"since": unix, "until": unix?, "chat_id"?, "min_rows": 1}"""
    db = spec.get("db") or "~/Library/Messages/chat.db"
    since = int((float(spec["since"]) - APPLE_EPOCH) * 1e9)
    until = int((float(spec.get("until") or time.time()) - APPLE_EPOCH) * 1e9)
    q = ("select m.ROWID,m.is_sent,m.is_delivered,m.error from message m "
         "where m.is_from_me=1 and m.date between ? and ?")
    params = [since, until]
    if spec.get("chat_id") is not None:
        q = ("select m.ROWID,m.is_sent,m.is_delivered,m.error from message m join chat_message_join j "
             "on j.message_id=m.ROWID where m.is_from_me=1 and m.date between ? and ? and j.chat_id=?")
        params.append(int(spec["chat_id"]))
    con = _probe_db(spec, db)
    try:
        rows = con.execute(q, params).fetchall()
    finally:
        con.close()
    bad = [r[0] for r in rows if not (r[1] == 1 and (r[2] == 1 or r[3] == 0))]
    need = int(spec.get("min_rows", 1))
    obs = {"rows": len(rows), "not_sent_rowids": bad[:20]}
    return _res(len(rows) >= need and not bad, {"rows_at_least": need, "all_sent": True}, obs)


def _http_target(url):
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f\\]", url):
        raise ValueError("refused: invalid HTTP URL")
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    if parts.scheme not in ("http", "https") or not host or "%" in host or parts.username is not None:
        raise ValueError("refused: only HTTP(S) URLs with a host and no credentials are allowed")
    port = parts.port
    if port == 0:
        raise ValueError("refused: invalid HTTP port")
    return parts, host.encode("idna").decode("ascii").lower(), port


_PUBLIC_IPV6 = ipaddress.ip_network("2000::/3")
_HTTP_SPECIAL_V4 = tuple(map(ipaddress.ip_network, ("192.0.0.0/24", "192.88.99.0/24")))
_HTTP_SPECIAL_V6 = tuple(map(ipaddress.ip_network, ("2001::/23", "2002::/16", "3fff::/20")))


def _public_http_address(address):
    ip = ipaddress.ip_address(address)
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return False
    # Be conservative about special-purpose ranges across Python versions.
    # IPv4-mapped addresses are outside IPv6 global unicast, regardless of
    # the IPv4 address they encode.
    if ip.version == 4:
        return not any(ip in net for net in _HTTP_SPECIAL_V4)
    return ip in _PUBLIC_IPV6 and not any(ip in net for net in _HTTP_SPECIAL_V6)


def _http_remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("guarded HTTP probe timed out")
    return remaining


def _pinned_connector(answers, deadline):
    # HTTP(S)Connection uses this TCP factory; TLS still uses the URL hostname
    # for SNI and certificate validation. No second DNS lookup or ambient proxy.
    def connect(_target, _timeout, _source):
        for family, kind, proto, _, addr in answers:
            remaining = _http_remaining(deadline)
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                sock.settimeout(remaining)
                sock.connect(addr)
                return sock
            except OSError:
                if sock is not None:
                    sock.close()
        raise OSError("could not connect to a validated HTTP address")
    return connect


def _guarded_http_get(spec):
    url = spec["url"]
    origin = None
    allowed = spec["_http_host_allowlist"]
    allowed = {h.lower().rstrip(".") for h in allowed if isinstance(h, str)} if isinstance(allowed, list) else set()
    timeout = min(float(spec.get("timeout_s", 10)), 30)
    if not 0 < timeout <= 30:
        raise ValueError("refused: invalid HTTP timeout")
    deadline = time.monotonic() + timeout
    limit = max(0, min(int(spec.get("max_bytes", 200000)), 200000))
    for _ in range(6):
        parts, host, port = _http_target(url)
        hostname = host.rstrip(".")
        if origin is None:
            origin = hostname
        elif hostname != origin:
            raise ValueError("refused: cross-host HTTP redirect")
        tls = parts.scheme == "https"
        port = port if port is not None else (443 if tls else 80)
        answers = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        if not answers or (hostname not in allowed and not all(_public_http_address(a[4][0]) for a in answers)):
            raise ValueError("refused: HTTP host did not resolve exclusively to public addresses")
        cls = http.client.HTTPSConnection if tls else http.client.HTTPConnection
        with closing(cls(host, port, timeout=_http_remaining(deadline))) as conn:
            conn._create_connection = _pinned_connector(answers, deadline)
            target = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
            conn.request("GET", target, headers={"User-Agent": spec.get("user_agent", "hermes-expect/0.1 (read-only probe)")})
            with conn.getresponse() as response:
                _http_remaining(deadline)
                status = response.status
                location = response.getheader("Location")
                if status in (301, 302, 303, 307, 308) and location:
                    url = urllib.parse.urljoin(url, location)
                    continue
                body = response.read(limit).decode("utf-8", "replace") if spec.get("contains") and status < 400 else ""
                _http_remaining(deadline)
                return status, body
    raise ValueError("refused: too many HTTP redirects")


def _legacy_http_get(spec):
    req = urllib.request.Request(spec["url"], method="GET",
                                 headers={"User-Agent": spec.get("user_agent", "hermes-expect/0.1 (read-only probe)")})
    status, body = None, ""
    try:
        with urllib.request.urlopen(req, timeout=float(spec.get("timeout_s", 10))) as r:
            status = r.status
            body = r.read(int(spec.get("max_bytes", 200000))).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        status = e.code
    return status, body


def probe_http(spec):
    """{"url", "status": 200, "contains": "..."} GET only."""
    getter = _guarded_http_get if "_http_host_allowlist" in spec else _legacy_http_get
    status, body = getter(spec)
    want = int(spec.get("status", 200))
    ok = status == want
    obs = {"status": status}
    if ok and spec.get("contains"):
        found = spec["contains"] in body
        obs["contains"] = found
        ok = found
    return _res(ok, {"status": want, "contains": spec.get("contains")}, obs)


def probe_file(spec):
    """{"path", "exists": true, "sha256"?, "contains"?, "mtime_after"?, "superseded_ok": true}
    superseded_ok: if the file changed after the action (mtime > action_ts + 2 s), a later write
    replaced it on purpose; content checks are skipped and the probe passes on existence."""
    p = _x(spec["path"])
    want_exists = spec.get("exists", True)
    confined = isinstance(spec, _ConfinedProbe)
    exists = spec.input_ref is not None if confined else os.path.exists(p)
    if not want_exists:
        return _res(not exists, {"exists": False}, {"exists": exists})
    if not exists:
        return _res(False, {"exists": True}, {"exists": False})
    st = os.fstat(spec.input_ref[0]) if confined else os.stat(p)
    obs = {"exists": True, "size": st.st_size, "mtime": int(st.st_mtime)}
    act = spec.get("action_ts")
    if act and spec.get("superseded_ok", True) and st.st_mtime > float(act) + 2:
        obs["superseded"] = True
        return _res(True, {"exists": True}, obs)
    if spec.get("mtime_after") and st.st_mtime < float(spec["mtime_after"]):
        return _res(False, {"mtime_after": spec["mtime_after"]}, obs)
    if spec.get("sha256"):
        with _probe_open(spec, p, "rb") as f:
            h = hashlib.sha256(f.read()).hexdigest()
        obs["sha256"] = h[:16]
        if h != spec["sha256"]:
            return _res(False, {"sha256": spec["sha256"][:16]}, obs)
    if spec.get("contains") is not None:
        with _probe_open(spec, p, errors="replace") as f:
            if confined:
                f.seek(0)  # A hash check may already have read this descriptor to EOF.
            text = f.read()
        found = spec["contains"] in text
        obs["contains"] = found
        if not found:
            return _res(False, {"contains": True}, obs)
    return _res(True, {"exists": True}, obs)


def probe_cron_job(spec):
    """{"job_id", "jobs": path override, "last_status": "ok", "ran_after"?: unix,
    "enabled": true}  The job exists, is enabled, and (if ran_after) has run since then with ok."""
    path = _x(spec.get("jobs") or home_path("cron", "jobs.json"))
    with _probe_open(spec, path) as f:
        d = json.load(f)
    jobs = d["jobs"] if isinstance(d, dict) else d
    job = next((j for j in jobs if j.get("id") == spec["job_id"]), None)
    if job is None:
        return _res(False, "job exists", "job not found")
    obs = {"enabled": job.get("enabled"), "last_status": job.get("last_status"),
           "last_run_at": job.get("last_run_at"), "failure_streak": job.get("failure_streak")}
    exp = {"enabled": spec.get("enabled", True)}
    if obs["enabled"] != exp["enabled"]:
        return _res(False, exp, obs)
    if spec.get("ran_after") is not None:
        exp["ran_after"] = spec["ran_after"]
        exp["last_status"] = spec.get("last_status", "ok")
        lr = job.get("last_run_at")
        if not lr:
            return _res(False, exp, obs)
        lr_ts = datetime.fromisoformat(lr).timestamp()
        if lr_ts < float(spec["ran_after"]):
            return _res(False, exp, obs)
        if job.get("last_status") != exp["last_status"]:
            return _res(False, exp, obs)
    return _res(True, exp, obs)


# Script output that reads like a failure even though the run "succeeded".
HIDDEN_FAILURE = [
    re.compile(r"^\s*Traceback \(most recent call last\)", re.M),
    re.compile(r"\b[A-Za-z_][\w.]*(Error|Exception)\b(?=[:)\s])"),
    re.compile(r"\bexited with code [1-9]"),
]
_STATUS = re.compile(r"^\*\*Status:\*\* (.*)$", re.M)
_MODE = re.compile(r"^\*\*Mode:\*\* (.*)$", re.M)
LOUD_STATUS = ("script failed", "monitor source failed", "blocked", "error", "failed")


def parse_cron_output(text):
    status = _STATUS.search(text)
    mode = _MODE.search(text)
    if "## Response" in text:
        body = text.split("## Response", 1)[1]
    elif "\n---\n" in text:
        body = text.split("\n---\n", 1)[1]
    else:
        body = ""
    return {"status": status.group(1).strip() if status else None,
            "mode": mode.group(1).strip() if mode else None, "body": body}


def probe_cron_output(spec):
    """One cron run's output file. {"path"}.
    loud:   the scheduler itself recorded a failure (already alerted) -> ok False, loud True
    hidden: status ok/absent, but a no-agent script's output reads like a failure -> ok False
    Agent-run reports are not pattern-checked here (that's the fuzzy probe's job)."""
    p = _x(spec["path"])
    with _probe_open(spec, p, errors="replace") as f:
        info = parse_cron_output(f.read())
    st = (info["status"] or "ok").lower()
    obs = {"status": info["status"] or "ok (output present)", "mode": info["mode"]}
    if any(st.startswith(w) for w in LOUD_STATUS):
        obs["loud"] = True
        return _res(False, "run ok", obs)
    if info["mode"] and info["mode"].startswith("no_agent"):
        hits = []
        for rx in HIDDEN_FAILURE:
            m = rx.search(info["body"])
            if m:
                hits.append(m.group(0).strip()[:80])
        if hits:
            obs["hidden"] = hits[:3]
            return _res(False, "run ok and output free of failure lines", obs)
    return _res(True, "run ok", obs)


_HDR = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d) (?:(\w+) )?rc=(-?\d+) lines=\d+$")


def probe_log_block(spec):
    """A wrapper log that writes `<iso time> [step ]rc=<n> lines=<m>` then indented lines.
    {"path", "at": unix (run time), "window_s": 900, "forbid": ["Traceback"]}
    Every block whose header time is within [at-60, at+window_s] must have rc=0 and no
    forbidden line. No block in the window = the run left no trace = mismatch."""
    p = _x(spec["path"])
    at = float(spec["at"])
    lo, hi = at - float(spec.get("before_s", 60)), at + float(spec.get("window_s", 900))
    forbid = spec.get("forbid", ["Traceback"])
    blocks, cur = [], None
    with _probe_open(spec, p, errors="replace") as log:
        for ln in log:
            m = _HDR.match(ln.rstrip("\n"))
            if m:
                ts = datetime.fromisoformat(m.group(1)).timestamp()
                cur = {"ts": ts, "step": m.group(2) or "main", "rc": int(m.group(3)), "bad": []}
                blocks.append(cur)
            elif cur is not None and any(f in ln for f in forbid):
                cur["bad"].append(ln.strip()[:120])
    inwin = [b for b in blocks if lo <= b["ts"] <= hi]
    if not inwin:
        return _res(False, "a log block for this run", "no block in window")
    failed = [b for b in inwin if b["rc"] != 0 or b["bad"]]
    obs = [{"at": datetime.fromtimestamp(b["ts"]).isoformat(timespec="seconds"), "step": b["step"],
            "rc": b["rc"], "lines": b["bad"][:2]} for b in (failed or inwin)]
    return _res(not failed, "every step rc=0, no " + "/".join(forbid), obs)


def probe_process(spec):
    """{"pattern"} at least one process whose command line matches (pgrep -f)."""
    r = subprocess.run(["pgrep", "-f", spec["pattern"]], capture_output=True, text=True, timeout=10)
    pids = [x for x in r.stdout.split() if x.strip()]
    want = spec.get("alive", True)
    return _res(bool(pids) == want, {"alive": want}, {"pids": len(pids)})


def probe_kanban(spec):
    """{"db": kanban.db, "task_id", "field": "status", "expect": {"op": "==", "value": "done"}}"""
    field = spec.get("field", "status")
    if not re.match(r"^[a-z_]+$", field):
        return _res(None, field, error="bad field name")
    con = _probe_db(spec, spec.get("db") or home_path("kanban.db"))
    try:
        row = con.execute("select " + field + " from tasks where id=?", (spec["task_id"],)).fetchone()
    finally:
        con.close()
    obs = row[0] if row else "card not found"
    exp = spec.get("expect", {"op": "==", "value": "done"})
    return _res(bool(row) and compare(obs, exp), exp, obs)


def probe_kv_key(spec):
    """A key exists in a key/value table. {"db", "table": "kv", "key_col": "k", "key"}"""
    for name in (spec.get("table", "kv"), spec.get("key_col", "k")):
        if not re.match(r"^\w+$", name):
            return _res(None, name, error="bad identifier")
    con = _probe_db(spec, spec["db"])
    try:
        row = con.execute("select 1 from %s where %s=?" % (spec.get("table", "kv"), spec.get("key_col", "k")),
                          (spec["key"],)).fetchone()
        keys = [r[0] for r in con.execute("select %s from %s" % (spec.get("key_col", "k"), spec.get("table", "kv")))]
    finally:
        con.close()
    return _res(row is not None, {"key": spec["key"], "present": True},
                {"present": row is not None, "keys": sorted(keys)[:20]})


def _load_axl_gate(gate_dir):
    """The AXL done-gate plugin's core if installed: reuse its block extraction and
    checker driver instead of re-implementing them."""
    import importlib.util
    path = os.path.join(_x(gate_dir), "core.py")
    if not os.path.exists(path):
        return None
    spec = importlib.util.spec_from_file_location("_expect_axl_gate_core", path)
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _repos_with_commit(sha, roots):
    out = []
    for root in roots or []:
        root = _x(root)
        if not os.path.isdir(root):
            continue
        cands = [root] if os.path.isdir(os.path.join(root, ".git")) else [
            os.path.join(root, d) for d in sorted(os.listdir(root)) if os.path.isdir(os.path.join(root, d, ".git"))]
        for r in cands:
            ok = subprocess.run(["git", "-C", r, "cat-file", "-e", sha + "^{commit}"], capture_output=True,
                                timeout=10).returncode == 0
            if ok:
                out.append(r)
    return out


def probe_axl(spec):
    """The card's AXL note checks GREEN (the AXL done-gate as one probe type).
    {"note", "task_id"?, "gate_dir": "~/dev/axl-gate", "checker", "root", "kanban", "repo_roots": ["~/dev"]}
    Uses the installed axl-gate core when present. commit: evidence is resolved against the
    card's workspace, then any repo under repo_roots that has the commit. A checker that can't
    run gives ok=None (unchecked), not a surprise: the gate fails open the same way."""
    gate = _load_axl_gate(spec.get("gate_dir") or "~/dev/axl-gate")
    if gate is None:
        return _res(None, "GREEN", "axl-gate not installed")
    block = gate.extract_block(spec["note"])
    if not block:
        return _res(False, "GREEN", "LEGACY: no AXL/1 block")
    st = gate.Settings()
    st.checker = spec.get("checker") or st.checker
    st.root = spec.get("root") or st.root
    if spec.get("python"):
        st.python = spec["python"]
    m = re.findall(r"(?:^|\s)commit:([0-9a-f]{7,40})", block)
    repos = []
    for sha in m:
        repos += [r for r in _repos_with_commit(sha, spec.get("repo_roots") or ["~/dev"]) if r not in repos]
    st.repos = repos
    db = _x(spec.get("kanban") or home_path("kanban.db"))
    try:
        card = gate.read_card(db, spec["task_id"]) if spec.get("task_id") else gate.Card("unknown", None, [])
    except Exception:
        card = gate.Card(spec.get("task_id") or "unknown", None, [])
    try:
        status, reason = gate.run_checker(block, card, st, db)
    except Exception as e:
        return _res(None, "GREEN", "checker could not run: %s" % str(e)[:160])
    return _res(status == "GREEN", "GREEN", (status + ": " + reason)[:200])


def probe_fuzzy(spec):
    """Judged by a small LOCAL model command, never a hosted frontier model.
    {"question", "text", "command": [argv...]}. The command gets {"question","text"} JSON on
    stdin and prints {"ok": true|false, "why": "..."}. No command configured -> unchecked."""
    cmd = spec.get("command")
    if not cmd:
        return _res(None, spec.get("question"), "no local model configured")
    text = spec.get("text", "")
    if spec.get("cron_output"):  # read at check time so the text is never stored
        with _probe_open(spec, spec["cron_output"], errors="replace") as f:
            text = parse_cron_output(f.read())["body"].strip()
        if not text or text.splitlines()[-1].strip() == "[SILENT]":
            return _res(True, spec["question"], "silent report")
    r = subprocess.run(cmd, input=json.dumps({"question": spec["question"], "text": text}),
                       capture_output=True, text=True, timeout=float(spec.get("timeout_s", 120)))
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        return _res(None, spec["question"], error="local model gave no verdict")
    if "ok" not in out:
        return _res(None, spec["question"], "no verdict: " + str(out.get("why", ""))[:160])
    yes = bool(out.get("ok"))
    # invert: the question asks "did it fail?", so a Yes is the mismatch
    return _res((not yes) if spec.get("invert") else yes, spec["question"], out.get("why", "")[:200])


def probe_git_pushed(spec):
    """{"repo", "remote": "origin"} local HEAD equals the remote branch head (git ls-remote, read-only)."""
    repo = _x(spec["repo"])
    remote = spec.get("remote", "origin")
    def git(*a):
        return subprocess.run(["git", "-C", repo] + list(a), capture_output=True, text=True, timeout=30)
    head = git("rev-parse", "HEAD").stdout.strip()
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    r = git("ls-remote", remote, "refs/heads/" + branch)
    if r.returncode != 0:
        return _res(False, "remote reachable", error="ls-remote failed: " + r.stderr.strip()[:120])
    rhead = (r.stdout.split() or [""])[0]
    return _res(bool(head) and head == rhead, {"remote_head": head[:12]},
                {"branch": branch, "remote_head": rhead[:12] or "missing"})


PROBES = {
    "git_pushed": probe_git_pushed,
    "sqlite": probe_sqlite, "imsg_row": probe_imsg_row, "imsg_since": probe_imsg_since,
    "http": probe_http, "file": probe_file, "cron_job": probe_cron_job,
    "cron_output": probe_cron_output, "log_block": probe_log_block, "process": probe_process,
    "kanban": probe_kanban, "kv_key": probe_kv_key, "axl": probe_axl, "fuzzy": probe_fuzzy,
}
FUZZY = {"fuzzy"}


def _res(ok, expected, observed=None, error=None):
    return {"ok": ok if error is None else False, "expected": expected, "observed": observed, "error": error}


def run_probe(spec):
    fn = PROBES.get(spec.get("type"))
    if fn is None:
        return _res(None, spec.get("type"), error="unknown probe type")
    try:
        if "_probe_roots" in spec:
            field = stated_path_field(spec)
            if field:
                with open_confined(spec.get(field), spec["_probe_roots"]) as ref:
                    bound = _ConfinedProbe(spec)
                    bound.input_ref = ref
                    return fn(bound)
        return fn(spec)
    except Exception as e:  # a probe that can't run is itself a finding
        return _res(False, spec.get("type"), error="%s: %s" % (type(e).__name__, str(e)[:200]))


def _remote_main():
    import sys
    specs = json.loads(sys.stdin.readline())
    print(json.dumps([run_probe(s) for s in specs], default=str))


if __name__ == "__main__":
    _remote_main()
