"""Shared local observer; neither hook emits a decision or runs a probe."""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import sys
import threading
import time


PRE, POST = "PreToolUse", "PostToolUse"
RECEIPT_TTL = 3600
# Do not approximate a shell parser. Only this literal, foreground command is
# eligible, and recognized output is also required. The command is never run here.
WORD = r"[a-zA-Z0-9_,.:@%+/\-]"
TOKEN = r"[a-zA-Z0-9_]" + WORD + "*"
# No shell metacharacters (including !, glob/group qualifiers or ~), expansions,
# escapes, option-looking text, concatenated quoting, redirects or shell lists.
SEND = re.compile(r"imsg send --chat-id (?P<chat>[0-9]{1,15}) --text (?:" + TOKEN
                  + r"|'[a-zA-Z0-9_](?:" + WORD + r"| )*'|\"[a-zA-Z0-9_](?:"
                  + WORD + r"| )*\")(?P<json> --json)?", re.ASCII)


class Deadline(BaseException):
    """Escape even the shared engine's best-effort exception guards."""


def _deadline(*_):
    raise Deadline()


def _pairs(pairs):
    obj = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError("duplicate key")
        obj[key] = val
    return obj


def _invalid_constant(_):
    raise ValueError("non-JSON constant")


def _json(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_invalid_constant)


def _regular_open(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        raise ValueError("non-private state file")
    return fd


def settings(data_dir=None):
    raw = os.environ.get("CLAUDE_PLUGIN_DATA", "") if data_dir is None else data_dir
    if not os.path.isabs(raw):
        return None
    requested = Path(raw)
    data = requested.resolve(strict=True)
    if data_dir is not None and data != requested.parent.resolve(strict=True) / requested.name:
        return None  # The Grok namespace must not alias another host's state.
    with os.fdopen(_regular_open(data / "settings.json", os.O_RDONLY), "rb") as f:
        payload = f.read(4097)
    cfg = _json(payload) if len(payload) <= 4096 else None
    if not isinstance(cfg, dict) or cfg.get("enabled") is not True:
        return None
    return data, cfg.get("shadow") is not False


def observation(event, phase):
    if not isinstance(event, dict) or event.get("hook_event_name") != phase:
        return None
    name, args = event.get("tool_name"), event.get("tool_input")
    session, call = event.get("session_id"), event.get("tool_use_id")
    if not isinstance(args, dict) or not all(isinstance(s, str) and 0 < len(s) <= 256 for s in (session, call)):
        return None
    response = event.get("tool_response")
    if phase == POST and (not isinstance(response, dict) or response.get("error")
                          or response.get("isError") or response.get("success") is False):
        return None
    result = None
    if name in ("Write", "Edit"):
        path = args.get("file_path")
        key = "content" if name == "Write" else "new_string"
        text = args.get(key)
        if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path or not isinstance(text, str):
            return None
        if name == "Edit":
            old, replace_all = args.get("old_string"), args.get("replace_all", False)
            if not text.strip() or not isinstance(old, str) or type(replace_all) is not bool:
                return None
        if phase == POST:
            if response.get("filePath") != path:
                return None
            if name == "Write" and (response.get("type") not in ("create", "update")
                                    or response.get("content", text) != text):
                return None
            if name == "Edit" and (response.get("newString") != text
                                   or response.get("oldString", old) != old
                                   or response.get("replaceAll", replace_all) is not replace_all):
                return None
        normalized = {"path": path, key: text}
        kind = "write_file" if name == "Write" else "patch"
    elif name == "Bash":
        cmd = args.get("command")
        match = SEND.fullmatch(cmd) if isinstance(cmd, str) and len(cmd) <= 4096 else None
        if (not match
                or set(args) - {"command", "description", "timeout", "run_in_background", "dangerouslyDisableSandbox"}
                or any(args.get(k, False) is not False for k in ("run_in_background", "dangerouslyDisableSandbox"))):
            return None
        if phase == POST:
            stdout = response.get("stdout")
            if (response.get("interrupted") is not False or response.get("isImage") or response.get("backgroundTaskId")
                    or response.get("backgroundedByUser") or response.get("timedOutAfterMs") or response.get("stderr")
                    or type(response.get("exit_code", 0)) is not int or response.get("exit_code", 0) != 0
                    or not isinstance(stdout, str)):
                return None
            ack = (_json(stdout.encode("utf-8")) if match.group("json") else
                   {"status": "sent"} if stdout.strip() == "sent" else None)
            if not isinstance(ack, dict) or ack.get("status") != "sent":
                return None
            # Do not pass arbitrary tool output to the shared command parser.
            marker = {"status": "sent"}
            guid = ack.get("guid")
            if isinstance(guid, str) and re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", guid):
                marker["guid"] = guid
            result = {"output": json.dumps(marker), "exit_code": 0}
        # The engine needs only the literal command class and chat ID, not the message.
        normalized = {"command": "imsg send --chat-id " + match.group("chat")}
        kind = "terminal"
    else:
        return None
    ident = digest([session, call])
    fingerprint = digest([name, args])
    return ident, fingerprint, kind, normalized, result


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("ascii")).hexdigest()


def no_external_io(event, _args):
    if event.startswith(("socket.", "subprocess.")) or event in {"os.system", "os.exec", "os.posix_spawn"}:
        raise PermissionError("Expect is local-only")


def _messages_path():
    # Accept the host's HOME alias, but not redirection below it.
    library = Path.home() / "Library"
    directory = library / "Messages"
    if not directory.is_absolute() or not all(stat.S_ISDIR(p.lstat().st_mode) for p in (library, directory)):
        raise ValueError("Messages directory is not canonical")
    return directory / "chat.db"


def _messages_stamp(path, fd):
    def fingerprint(st):
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink)

    if os.pread(fd, 20, 0)[18:20] != b"\x01\x01":
        raise ValueError("Messages database is not in rollback mode")
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise ValueError("Messages database has a sidecar")
    stamp = fingerprint(os.fstat(fd))
    if stamp[-1] != 1 or stamp != fingerprint(path.lstat()):
        raise ValueError("Messages database changed identity")
    return stamp


@contextmanager
def _local_messages_probes():
    # Only the detached, single-threaded Claude tick uses this adapter. Reuse the
    # public queries and result logic without changing or weakening Hermes probes.
    from expect import probes

    run, connect = probes.run_probe, probes._ro_connect

    def run_local(spec):
        kind = spec.get("type")
        if kind not in {"imsg_row", "imsg_since"}:
            return run(spec)
        try:
            path = _messages_path()  # Never use a path supplied by a persisted probe.
            with os.fdopen(_regular_open(path, os.O_RDONLY), "rb") as source:
                stamp = _messages_stamp(path, source.fileno())
                # mode=ro alone can create WAL/SHM files. Query immutable only;
                # discard the result if the source changed during the readback.
                probes._ro_connect = lambda _path: sqlite3.connect(
                    path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0)
                result = probes.PROBES[kind](spec)
                if _messages_path() == path and _messages_stamp(path, source.fileno()) == stamp:
                    return result
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            pass
        finally:
            probes._ro_connect = connect
        return probes._res(None, "readable Messages database without WAL or journal", "no immutable readback")

    probes.run_probe = run_local
    try:
        yield
    finally:
        probes.run_probe = run


@contextmanager
def ledger(data, *, file_only=False):
    # Import from the copied plugin, never the tool's working directory or PYTHONPATH.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from expect.engine import Engine
    from expect.store import SCHEMA, Store, _NEW_COLS

    class LocalStore(Store):
        def __init__(self, path):
            # The public Store constructor has a 15-second busy timeout, even
            # during schema setup. Reuse its schema and methods, but initialize
            # this observer connection without waiting on an outside writer.
            self.path = path
            self.lock = threading.RLock()
            self.con = sqlite3.connect(path, timeout=0, check_same_thread=False)
            try:
                self.con.executescript(SCHEMA)
                have = {row[1] for row in self.con.execute("pragma table_info(expectations)")}
                for name, typ in _NEW_COLS:
                    if name not in have:
                        self.con.execute("alter table expectations add column %s %s" % (name, typ))
                self.con.execute("create index if not exists idx_exp_due2 on expectations(state, next_check, deadline)")
                self.con.commit()
            except BaseException:
                self.con.close()
                raise

        def due(self, now=None, limit=50):
            # Do not activate other Hermes probe types, even if a foreign store is copied here.
            expected = {"file_written": {"file"}, "file_patched": {"file"}}
            if not file_only:
                expected["imsg_sent"] = {"imsg_row", "imsg_since"}
            admitted = []
            for item in super().due(now, limit):
                tags = expected.get(item["kind"], ())
                if (not item["host"] and item["probes"]
                        and all(p.get("type") in tags for p in item["probes"])):
                    if item["kind"] == "imsg_sent":
                        item["probes"] = [dict(p, db="~/Library/Messages/chat.db") for p in item["probes"]]
                    admitted.append(item)
                else:
                    self.settle(item["id"], "unchecked", [])
            return admitted

    # Serialize independent hook/tick processes, including repeat counts and log appends.
    lock = _regular_open(data / "observer.lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db, events = data / "expect.db", data / "events.jsonl"
        for path in (db, data / "expect.db-journal", data / "expect.db-shm", data / "expect.db-wal", events):
            try:
                os.close(_regular_open(path, os.O_RDONLY))
            except FileNotFoundError:
                pass
        store = LocalStore(str(db))
        with closing(store.con):
            yield Engine, store, {"store": str(db), "events": str(events), "hosts": {}, "skip_defaults": False}
    finally:
        os.close(lock)


def process_hook(phase, data, shadow, *, normalize=None):
    payload = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
    if len(payload) > 2 * 1024 * 1024:
        return
    event = _json(payload)
    if normalize is not None:
        event = normalize(event, phase)
    item = observation(event, phase)
    if item is None:
        return
    ident, fingerprint, kind, args, result = item
    if phase == POST and not (data / "expect.db").is_file():
        return
    now = time.time()
    occurred = event["timestamp_seconds"] if normalize is not None else now
    if not 0 <= now - occurred < RECEIPT_TTL:
        return
    with ledger(data) as (Engine, store, cfg):
        with store.con:
            store.con.execute("create table if not exists claude_receipts "
                              "(ident text primary key, fingerprint text not null, started real not null)")
            store.con.execute("delete from claude_receipts where started < ?", (now - RECEIPT_TTL,))
            if phase == PRE:
                store.con.execute("insert or ignore into claude_receipts values (?,?,?)", (ident, fingerprint, occurred))
                return
            row = store.con.execute("select fingerprint, started from claude_receipts where ident=?", (ident,)).fetchone()
            if not row or row[0] != fingerprint or row[1] > now or (normalize is not None and row[1] >= occurred):
                return
            # Keep the identity for a full replay window after consumption. An
            # empty fingerprint cannot match any PreToolUse input digest.
            store.con.execute("update claude_receipts set fingerprint='', started=? where ident=?",
                              (time.time(), ident))
        Engine(dict(cfg, shadow=shadow), store=store, surfacer=lambda *_: None).record_tool_call(
            kind, args, result, tool_call_id=ident, now=now, started_at=row[1])


def tick(data, shadow, *, file_only=False):
    if not (data / "expect.db").is_file():
        return

    def surface(_target, body):
        if not shadow:
            fd = _regular_open(data / "surprises.md", os.O_WRONLY | os.O_APPEND | os.O_CREAT)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(body + "\n\n---\n\n")
            return "local:surprises.md"
        return None

    with ledger(data, file_only=file_only) as (Engine, store, cfg):
        if not shadow and os.path.lexists(data / "surprises.md"):
            os.close(_regular_open(data / "surprises.md", os.O_WRONLY | os.O_APPEND))
        engine = Engine(dict(cfg, shadow=shadow), store=store, surfacer=surface)
        if file_only:
            engine.check_due(max_rounds=1)
        else:
            with _local_messages_probes():
                engine.check_due(max_rounds=1)


def run(phase, *, data_dir=None, normalize=None, file_only=False):
    if phase not in (PRE, POST, "tick"):
        return 0
    os.umask(0o077)
    signal.signal(signal.SIGALRM, _deadline)
    signal.setitimer(signal.ITIMER_REAL, 2 if phase != "tick" else 15)
    sys.addaudithook(no_external_io)
    try:
        config = settings(data_dir)
        if config:
            if phase == "tick":
                tick(*config, file_only=file_only)
            else:
                process_hook(phase, *config, normalize=normalize)
    except FileNotFoundError:
        pass  # No config/install state is an ordinary no-op.
    except (Deadline, Exception):
        if phase == "tick":
            print("Expect: local check incomplete; inspect plugin data/settings and retry.", file=sys.stderr)
            return 1
        # Never print hook input, a decision, context, or a rewritten tool result.
    return 0


def main():
    return run(sys.argv[1] if len(sys.argv) == 2 else None)


if __name__ == "__main__":
    sys.exit(main())
