"""Read-only probes. Each probe is a plain dict; run_probe(spec) returns a result dict:

    {"ok": True|False|None, "expected": ..., "observed": ..., "error": str|None}

ok=True   the world matches the prediction
ok=False  the world does not match (a surprise)
ok=None   could not be judged -> "unchecked" (e.g. no model or unavailable git remote)
error set the probe itself failed; ok indicates whether to treat that as a surprise

This file is stdlib-only and self-contained on purpose: for a probe with "host" set, the
engine ships this exact source over ssh to `python3 -` on that host and runs it there, so a
remote probe is the same read-only code as a local one. Nothing in here writes anything.
"""
import hashlib
import heapq
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

APPLE_EPOCH = 978307200
DEFAULT_AXL_REPO_ROOTS = ("~/dev",)
# Limits for inputs a model chose. Owner-configured probes are not subject to them.
_MAX_STATED_BYTES = 32 * 1024 * 1024
_SQL_LIMIT_S = 10
_SQL_VALUE_BYTES = 1000000
_JUDGE_LIMIT_S = 300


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
    if os.fstat(spec.input_ref[0]).st_size > _MAX_STATED_BYTES:
        raise ValueError("refused: model-selected file exceeds 32 MiB")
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
    if before[0] > _MAX_STATED_BYTES:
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
        # A query, or a view inside the file, must not hold the checker or fill its memory.
        deadline = time.monotonic() + _SQL_LIMIT_S
        con.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        if hasattr(con, "setlimit"):  # Python 3.11+
            con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, max(_SQL_VALUE_BYTES, before[0]))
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
        cursor = con.execute(q, spec.get("params") or [])
        if spec.get("scalar", True):
            row = cursor.fetchone()
            observed = row[0] if row else None
        else:
            observed = sum(1 for _ in cursor)
    finally:
        con.close()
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


def _pinned_connector(answers, deadline, opened):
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
                opened.append(sock.dup())  # a handle the time limit can still reach under TLS
            except OSError:
                if sock is not None:
                    sock.close()
                continue
            _http_remaining(deadline)
            return sock
        raise OSError("could not connect to a validated HTTP address")
    return connect


def _guarded_http_get(spec):
    """A socket timeout restarts with every byte, so a timer ends the connection at the limit."""
    timeout = min(float(spec.get("timeout_s", 10)), 30)
    if not 0 < timeout <= 30:
        raise ValueError("refused: invalid HTTP timeout")
    deadline = time.monotonic() + timeout
    opened = []

    def expire():
        for sock in list(opened):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    try:
        return _guarded_http_hops(spec, deadline, opened)
    except (OSError, http.client.HTTPException):
        _http_remaining(deadline)  # say "timed out" when the limit is what ended it
        raise
    finally:
        timer.cancel()
        for sock in opened:
            sock.close()


def _guarded_http_hops(spec, deadline, opened):
    url = spec["url"]
    origin = None
    allowed = spec["_http_host_allowlist"]
    allowed = {h.lower().rstrip(".") for h in allowed if isinstance(h, str)} if isinstance(allowed, list) else set()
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
            conn._create_connection = _pinned_connector(answers, deadline, opened)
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


_FILE_SUPERSEDE_GRACE_S = 2


def probe_file(spec):
    """{"path", "exists": true, "sha256"?, "contains"?, "mtime_after"?, "superseded_ok": true}
    superseded_ok: if the file changed after the action (mtime > action_ts + 2 s), a later write
    replaced it on purpose. An exact-name SENT sibling can also match as superseded."""
    p = _x(spec["path"])
    want_exists = spec.get("exists", True)
    confined = isinstance(spec, _ConfinedProbe)
    exists = spec.input_ref is not None if confined else os.path.exists(p)
    if not want_exists:
        return _res(not exists, {"exists": False}, {"exists": exists})
    renamed, superseded = None, False
    if not exists:
        # A confined probe reads only the file the owner's roots allow, never its neighbours.
        if confined:
            return _res(False, {"exists": True}, {"exists": False})
        renamed, st, superseded = _sent_sibling(p, spec)
        if not renamed:
            cleanup = _scratch_cleanup(p)
            return _res(None if cleanup else False, {"exists": True},
                        {"exists": False, "reason": cleanup} if cleanup else {"exists": False})
    else:
        st = os.fstat(spec.input_ref[0]) if confined else os.stat(p)
    if (spec.get("sha256") or spec.get("contains") is not None) and not stat.S_ISREG(st.st_mode):
        raise ValueError("refused: content checks need a regular file")  # a pipe or device can block forever
    obs = {"exists": True, "size": st.st_size, "mtime": int(st.st_mtime)}
    if renamed:
        obs["renamed_to"] = os.path.basename(renamed)
        obs["note"] = "renamed to SENT"
    act = spec.get("action_ts")
    if superseded or (not renamed and act and spec.get("superseded_ok", True)
                      and st.st_mtime > float(act) + _FILE_SUPERSEDE_GRACE_S):
        obs["superseded"] = True
        return _res(True, {"exists": True}, obs)
    if spec.get("mtime_after") and st.st_mtime < float(spec["mtime_after"]):
        return _res(False, {"mtime_after": spec["mtime_after"]}, obs)
    if spec.get("sha256"):
        if renamed:
            h = spec["sha256"]
        else:
            with _probe_open(spec, p, "rb") as f:
                h = hashlib.sha256(f.read()).hexdigest()
        obs["sha256"] = h[:16]
        if h != spec["sha256"]:
            return _res(False, {"sha256": spec["sha256"][:16]}, obs)
    if spec.get("contains") is not None:
        if renamed:
            found = True
        else:
            with _probe_open(spec, p, errors="replace") as f:
                if confined:
                    f.seek(0)  # A hash check may already have read this descriptor to EOF.
                found = spec["contains"] in f.read()
        obs["contains"] = found
        if not found:
            return _res(False, {"contains": True}, obs)
    return _res(True, {"exists": True}, obs)


def _file_stamp(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_contains(path, text):
    with open(path, errors="replace") as f:
        return text in f.read()


def _scratch_cleanup(path):
    """A missing durable file is a mismatch; an expired scratch location is not evidence."""
    p = os.path.realpath(path)
    workspaces = os.path.realpath(_x("~/.hermes/kanban/workspaces"))
    if p.startswith(workspaces + os.sep):
        task_dir = p[len(workspaces) + 1:].split(os.sep, 1)[0]
        return None if os.path.lexists(os.path.join(workspaces, task_dir)) else "kanban workspace removed"
    tmp = os.environ.get("TMPDIR")
    if (tmp and p.startswith(os.path.realpath(tmp).rstrip(os.sep) + os.sep)) or re.match(
            r"^/(?:private/)?var/folders/[^/]+/[^/]+/T/", p):
        return "temporary file no longer available"
    return None


def is_sent_name(original, candidate, allow_suffix=False):
    stem, ext = os.path.splitext(original)
    prefix, suffix = os.path.splitext(candidate)
    markers = {stem + "-SENT"}
    if stem.endswith("-DRAFT"):
        markers.add(stem[:-len("-DRAFT")] + "-SENT")
    return suffix == ext and (prefix in markers or (
        allow_suffix and any(prefix.startswith(marker + "-") for marker in markers)))


def _sent_sibling(path, spec):
    """Return (path, stat, superseded), preferring a sibling that satisfies the content checks."""
    parent, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    sha256, contains, mtime_after = (spec.get(k) for k in ("sha256", "contains", "mtime_after"))
    outbox = "outbox" in {part.lower() for part in os.path.normpath(parent).split(os.sep)}
    if not (sha256 or contains) and not (ext == ".txt" and (stem.endswith("-DRAFT") or outbox)):
        return None, None, False  # restrict name-only matches to explicit draft names or an outbox

    def meets_cutoff(st):
        return mtime_after in (None, "") or st.st_mtime >= float(mtime_after)

    fallbacks = []
    try:
        with os.scandir(parent or ".") as entries:
            for entry in entries:
                exact_name = is_sent_name(name, entry.name)
                if not exact_name and not (sha256 and is_sent_name(name, entry.name, allow_suffix=True)):
                    continue
                try:
                    before = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(before.st_mode) or not meets_cutoff(before):
                        continue
                    if ((not sha256 or _file_sha256(entry.path) == sha256)
                            and (contains is None or _file_contains(entry.path, contains))):
                        after = os.stat(entry.path, follow_symlinks=False)
                        if _file_stamp(before) == _file_stamp(after):
                            return entry.path, after, False
                        continue  # do not attach content proof to a changed sibling
                    # A suffixed archive name still needs the hash to tie it to the action.
                    if exact_name:
                        fallbacks.append(entry.path)
                except FileNotFoundError:  # another move during the scan
                    continue
    except (FileNotFoundError, NotADirectoryError):
        pass
    if not fallbacks or not spec.get("superseded_ok", True):
        return None, None, False
    try:
        action_ts = float(spec.get("action_ts"))
    except (TypeError, ValueError, OverflowError):
        return None, None, False
    if not math.isfinite(action_ts):
        return None, None, False
    for candidate in fallbacks:
        try:
            st = os.stat(candidate, follow_symlinks=False)
            if (stat.S_ISREG(st.st_mode) and meets_cutoff(st)
                    and st.st_mtime > action_ts + _FILE_SUPERSEDE_GRACE_S):
                return candidate, st, True
        except FileNotFoundError:
            continue
    return None, None, False


def probe_cron_job(spec):
    """{"job_id", "jobs": path override, "last_status": "ok", "ran_after"?: unix,
    "enabled": true}  The job exists, is enabled, and (if ran_after) has run since then with ok."""
    if spec.get("host_unresolved"):
        return _res(None, "cron job host known", "no unambiguous configured host")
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
    # Both are written to stay linear on long script output.
    re.compile(r"^[^\S\n]*Traceback \(most recent call last\)", re.M),
    re.compile(r"(?<![\w.])(?:(?![A-Za-z_])\w*\.)*[A-Za-z_][\w.]*(Error|Exception)(?=[:)\s])"),
    re.compile(r"\bexited with code [1-9]"),
]
_STATUS = re.compile(r"^\*\*Status:\*\* (.*)$", re.M)
_MODE = re.compile(r"^\*\*Mode:\*\* (.*)$", re.M)
LOUD_STATUS = ("script failed", "monitor source failed", "blocked", "error", "failed")
_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
_PLAIN_HEADING = re.compile(r"^[A-Z][A-Z0-9 \t&/_-]*(?:(?<=\s)\(\d+\))?$")
_PROBLEMS_HEADING = re.compile(r"^PROBLEMS(?:\s+\(\d+\))?$", re.I)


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


def _report_body_for_failure_scan(body):
    """Ignore only the reporter's quoted PROBLEMS section, not the rest of its output."""
    lines, problems_level = [], None
    for line in body.splitlines():
        text = line.strip()
        md = _MD_HEADING.fullmatch(text)
        title = (md[2] if md else text).strip("*:").strip()
        level = len(md[1]) if md else 0
        if (md or _PLAIN_HEADING.fullmatch(title)) and (problems_level is None or level <= problems_level):
            problems_level = level if _PROBLEMS_HEADING.fullmatch(title) else None
        # Only list items and blockquotes are treated as quoted job records. A label
        # such as "reporter: RuntimeError" alone is not evidence that another job failed.
        if problems_level is not None and re.match(r"^(?:[-*+]\s+|>)", text):
            continue
        lines.append(line)
    return "\n".join(lines)


def probe_cron_output(spec):
    """One cron run's output file. {"path", "reporter"?}.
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
        body = _report_body_for_failure_scan(info["body"]) if spec.get("reporter") else info["body"]
        hits = []
        for rx in HIDDEN_FAILURE:
            m = rx.search(body)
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
    r = subprocess.run(["pgrep", "-f", "--", spec["pattern"]], capture_output=True, text=True, timeout=10)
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
        keys = heapq.nsmallest(20, (r[0] for r in con.execute(
            "select %s from %s" % (spec.get("key_col", "k"), spec.get("table", "kv")))))
    finally:
        con.close()
    return _res(row is not None, {"key": spec["key"], "present": True},
                {"present": row is not None, "keys": keys})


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
    seen = set()
    for root in roots or []:
        root = _x(root)
        if not os.path.isdir(root):
            continue
        cands = [root] if os.path.exists(os.path.join(root, ".git")) else [
            os.path.join(root, d) for d in sorted(os.listdir(root)) if os.path.exists(os.path.join(root, d, ".git"))]
        for r in cands:
            resolved = os.path.realpath(r)
            if resolved in seen:
                continue
            seen.add(resolved)
            ok = _git(r, "cat-file", "-e", sha + "^{commit}", timeout=10).returncode == 0
            if ok:
                out.append(r)
    return out


def probe_axl(spec):
    """The card's AXL note checks GREEN (the AXL done-gate as one probe type).
    {"note", "task_id"?, "gate_dir": "~/dev/axl-gate", "checker", "root", "kanban", "repo_roots"?}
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
    roots = spec.get("repo_roots")
    if roots is None:
        roots = DEFAULT_AXL_REPO_ROOTS
    for sha in m:
        for repo in _repos_with_commit(sha, roots):
            if repo not in repos:
                repos.append(repo)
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
                       capture_output=True, text=True,
                       timeout=min(float(spec.get("timeout_s", 120)), _JUDGE_LIMIT_S))
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        return _res(None, spec["question"], error="local model gave no verdict")
    if "ok" not in out:
        return _res(None, spec["question"], "no verdict: " + str(out.get("why", ""))[:160])
    yes = bool(out.get("ok"))
    # invert: the question asks "did it fail?", so a Yes is the mismatch
    return _res((not yes) if spec.get("invert") else yes, spec["question"], out.get("why", "")[:200])


def _git(repo, *args, timeout=30):
    """One git command in ``repo``. These only read the repository and its settings; none contacts a
    remote, so none runs a program the repository names (a partial clone may not fetch either)."""
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout,
                          env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1"))


@contextmanager
def _outside_git():
    """git run from an empty folder, for the calls that reach a remote. The repository being checked can
    name an SSH command, a credential helper or a proxy in its own settings; whoever can write there
    must not get a program run by the checker. Your own user-level git settings still apply."""
    with tempfile.TemporaryDirectory(prefix="expect-git-") as folder:
        env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_ENV}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL=_git_transports(), GIT_CEILING_DIRECTORIES=os.path.dirname(os.path.realpath(folder)))

        def git(*args, timeout=30):
            return subprocess.run(["git", "-c", "protocol.ext.allow=never", *args], cwd=folder, env=env,
                                  capture_output=True, text=True, timeout=timeout)
        yield git


# Ways to reach a remote that run nothing but git, ssh and git's own https. Anything else (`ext::`, or a
# `name::address` that starts a program called git-remote-name) is refused, so the check stays open.
_GIT_TRANSPORTS = ("file", "git", "http", "https", "ssh")


def _git_transports():
    own = os.environ.get("GIT_ALLOW_PROTOCOL")
    return ":".join(t for t in _GIT_TRANSPORTS if own is None or t in own.split(":"))


def push_address(git_output):
    """A short fingerprint of where a push goes (`git remote get-url --push --all`), never the address."""
    lines = [ln for ln in (git_output or "").splitlines() if ln]
    return hashlib.sha256("\n".join(lines).encode("utf-8", "surrogateescape")).hexdigest()[:16] if lines else None


_GIT_REPO_ENV = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX"}


def probe_git_pushed(spec):
    """{"repo", "sha", "remote"?, "ref"?} tests the captured push target using git ls-remote.
    Legacy specs without a sha field still check the current branch for a manually stated probe."""
    repo = _x(spec["repo"])
    expected = "local HEAD equals the remote branch head"
    if not repo or re.search(r"\$(?:\w|\{)", repo):
        return _res(None, expected, "repository path was not resolved at record time")

    def git(*a, timeout=30):
        return _git(repo, *a, timeout=timeout)

    with _outside_git() as reach:
        return _probe_captured_push(spec, git, reach) if "sha" in spec else _probe_current_branch(spec, git, reach)


def _probe_current_branch(spec, git, reach):
    expected = "local HEAD equals the remote branch head"

    remote = spec.get("remote", "origin")
    head_result = git("rev-parse", "HEAD")
    branch_result = git("rev-parse", "--abbrev-ref", "HEAD")
    head, branch = head_result.stdout.strip(), branch_result.stdout.strip()
    if head_result.returncode or branch_result.returncode or not head or not branch or branch == "HEAD":
        return _unavailable(expected, "could not resolve local HEAD and branch")
    ref = "refs/heads/" + branch
    urls = git("remote", "get-url", "--", remote, timeout=5)
    endpoint = urls.stdout.splitlines()[0] if not urls.returncode and urls.stdout.strip() else remote
    target = _git_read_target(reach, _absolute(spec, endpoint), _raw_urls(git, remote))
    if target is None:
        return _unavailable(expected, "remote address could not be resolved outside the repository")
    r = reach("ls-remote", "--", target, ref)
    if r.returncode != 0:
        return _unavailable(expected, "ls-remote failed (exit %d)" % r.returncode)
    rhead = next((sha for sha, _, name in (line.partition("\t") for line in r.stdout.splitlines())
                  if name == ref), "")
    return _res(head == rhead, {"remote_head": head[:12]},
                {"branch": branch, "remote_head": rhead[:12] or "missing"})


def _absolute(spec, endpoint):
    """A remote kept as a relative folder is relative to the repository, not to where git now runs."""
    if endpoint.startswith("/") or re.match(r"[^/]*:", endpoint):
        return endpoint
    return os.path.normpath(os.path.join(_x(spec["repo"]), endpoint))


def _raw_urls(git, name):
    """The addresses as written in the settings, before any ``insteadOf`` rewrite."""
    found = []
    for key in ("pushurl", "url"):
        found += git("config", "--get-all", "remote." + name + "." + key, timeout=5).stdout.splitlines()
    return found


def _probe_captured_push(spec, git, reach):
    sha, ref, remote = (spec.get(k) for k in ("sha", "ref", "remote"))
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        return _unavailable("git push verified", "expected full SHA was not recorded at push time")
    expected = {"sha": sha[:12], "remote": remote, "ref": ref}
    if ref and not ref.startswith("refs/"):
        return _unavailable(expected, "destination ref is not fully qualified")
    names = git("remote", timeout=5)
    remotes = names.stdout.splitlines()
    if names.returncode or not remotes or (remote and remote not in remotes):
        return _unavailable(expected, "push remote not configured or unavailable")
    if "address" in spec:  # recorded with the push: a remote that points elsewhere now says nothing about it
        try:
            now = git("remote", "get-url", "--push", "--all", "--", remote, timeout=5) if remote else None
        except subprocess.TimeoutExpired:
            now = None
        if spec["address"] is None or now is None or now.returncode or push_address(now.stdout) != spec["address"]:
            return _unavailable(expected, "the remote's address changed since the push, or was not recorded")

    failed = False
    deadline = time.monotonic() + 30
    for name in ([remote] if remote else remotes):
        try:
            urls = git("remote", "get-url", "--push", "--all", "--", name, timeout=5)
            # Try the addresses as written, then as resolved. Check each expansion offline so
            # insteadOf is never applied twice.
            aliases = _raw_urls(git, name)
        except subprocess.TimeoutExpired:
            failed = True
            continue
        endpoints = list(dict.fromkeys(urls.stdout.splitlines()))
        if urls.returncode or not endpoints:
            failed = True
            continue
        matched = []
        for endpoint in endpoints:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _unavailable(expected, "git target checks timed out")
            try:
                target = _git_read_target(reach, _absolute(spec, endpoint), aliases)
                if target is None:
                    failed = True
                    continue
                r = reach("ls-remote", "--refs", "--", target,
                        *([ref] if ref else []), timeout=min(remaining, 30 if remote else 8))
            except subprocess.TimeoutExpired:
                failed = True
                continue
            if r.returncode:
                failed = True
                continue
            match = next((n for s, tab, n in (line.partition("\t") for line in r.stdout.splitlines())
                          if tab and s == sha and (not ref or n == ref)), None)
            if match:
                matched.append(match)
        if matched and (not remote or len(matched) == len(endpoints)):
            return _res(True, expected, {"remote": name, "ref": matched[0], "remote_head": sha[:12]})
    if failed:
        return _unavailable(expected, "one or more git targets unreadable or ambiguous")
    return _res(False, expected, {"remote_head": "expected SHA not advertised at target"})


def _git_read_target(git, endpoint, aliases):
    for target in dict.fromkeys([*aliases, endpoint]):
        result = git("ls-remote", "--get-url", "--", target, timeout=3)  # no network
        if not result.returncode and result.stdout.rstrip("\n") == endpoint:
            return target
    return None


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


def _unavailable(expected, error):
    return dict(_res(None, expected), error=error)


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
        if spec.get("type") == "git_pushed":
            return _unavailable("git push verified", "git probe unavailable: " + type(e).__name__)
        return _res(False, spec.get("type"), error="%s: %s" % (type(e).__name__, str(e)[:200]))


def _remote_main():
    import sys
    specs = json.loads(sys.stdin.readline())
    print(json.dumps([run_probe(s) for s in specs], default=str))


if __name__ == "__main__":
    _remote_main()
