"""Exercise exec-form hooks from a detached copy with synthetic tool events."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "claude-plugin/expect"
PRE, POST = "PreToolUse", "PostToolUse"


def insert_sent_message(conn):
    conn.executescript("CREATE TABLE message (is_sent, is_delivered, error, is_from_me, date);"
                       "CREATE TABLE chat_message_join (message_id, chat_id);")
    conn.execute("INSERT INTO message VALUES (1,1,0,1,?)", (int((time.time() - 978307200) * 1e9),))
    conn.execute("INSERT INTO chat_message_join VALUES (1,7)")


class ClaudeExpect(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.bundle = self.root / "installed plugin's copy"
        shutil.copytree(PLUGIN, self.bundle, ignore=shutil.ignore_patterns("__pycache__"))
        self.data = self.root / "plugin data"
        self.data.mkdir()
        self.home = self.root / "test home"
        self.home.mkdir()
        self.cwd = self.root / "untrusted project"
        self.cwd.mkdir()
        self.bin = self.root / "test bin"
        self.bin.mkdir()
        (self.bin / "python3").symlink_to(sys.executable)
        self.env = {"PATH": str(self.bin) + os.pathsep + os.defpath,
                    "HOME": str(self.home), "CLAUDE_PLUGIN_DATA": str(self.data),
                    "PYTHONPATH": str(self.cwd)}
        (self.cwd / "expect.py").write_text("raise AssertionError('project module loaded')")
        self.settings = self.data / "settings.json"
        self.db = self.data / "expect.db"
        self.events = self.data / "events.jsonl"
        self.notices = self.data / "surprises.md"
        self.target = self.cwd / "note.txt"
        self.content = "Synthetic content, not a real file"
        self.inputs = {"file_path": str(self.target), "content": self.content}
        self.response = {"filePath": str(self.target), "type": "create"}

    def hook_command(self, phase):
        hooks = json.loads((self.bundle / "hooks/hooks.json").read_text())["hooks"]
        entry, = hooks[phase]
        self.assertEqual(entry["matcher"], "Write|Edit|Bash")
        handler, = entry["hooks"]
        self.assertEqual(handler["type"], "command")
        self.assertEqual(handler["onFailure"], "continue")
        self.assertEqual(handler["timeout"], 3)
        self.assertFalse(handler.get("async", False) or handler.get("asyncRewake", False))
        return [handler["command"], *(a.replace("${CLAUDE_PLUGIN_ROOT}", str(self.bundle)) for a in handler["args"])]

    def invoke(self, phase, *, name="Write", inputs=None, response=None, sid="fixture", tid="toolu_fixture",
               payload=None):
        if payload is None:
            event = {"session_id": sid, "tool_use_id": tid, "cwd": str(self.cwd), "tool_name": name,
                     "hook_event_name": phase, "tool_input": self.inputs if inputs is None else inputs}
            if phase == POST:
                event["tool_response"] = self.response if response is None else response
            payload = json.dumps(event).encode()
        self.run_process(self.hook_command(phase), payload)

    def run_process(self, command, payload=b"", status=0):
        result = subprocess.run(command, input=payload, capture_output=True,
                                env=self.env, cwd=self.cwd, timeout=7)
        self.assertEqual((result.returncode, result.stdout), (status, b""))
        self.assertEqual(result.stderr, b"" if status == 0 else
                         b"Expect: local check incomplete; inspect plugin data/settings and retry.\n")

    def tick(self, status=0):
        self.run_process([sys.executable, "-I", "-B", str(self.bundle / "observe.py"), "tick"], status=status)

    def query(self, sql, params=()):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(sql, params).fetchall()

    def due(self):
        self.query("UPDATE expectations SET deadline = 1, max_wait = 1, next_check = NULL")

    def test_off_by_default_and_disabled_hooks_observe_nothing(self):
        for config in (None, '{"enabled":false}', '{"enabled":"true"}', '{"enabled":true',
                       '{"enabled":false,"enabled":true}'):
            with self.subTest(config=config):
                if config is not None:
                    self.settings.write_text(config)
                # While off, do not even try to consume an idle stdin pipe.
                for phase in (PRE, POST):
                    with subprocess.Popen(self.hook_command(phase), env=self.env, cwd=self.cwd,
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
                        try:
                            self.assertEqual(p.wait(timeout=1.5), 0)
                            self.assertEqual((p.stdout.read(), p.stderr.read()), (b"", b""))
                        finally:
                            if p.poll() is None:
                                p.kill()
                self.tick(status=1 if config in ('{"enabled":true', '{"enabled":false,"enabled":true}') else 0)
                self.assertEqual(list(self.data.iterdir()), [] if config is None else [self.settings])
                self.assertEqual(list(self.home.iterdir()), [])

    def test_hook_launch_failure_is_silent_and_never_exits_two(self):
        (self.bundle / "observe.py").unlink()
        for fault in ("missing observer", "missing python"):
            if fault == "missing python":
                self.env["PATH"] = str(self.bin)
                (self.bin / "python3").unlink()
            for phase in (PRE, POST):
                with self.subTest(fault=fault, phase=phase):
                    self.invoke(phase)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_write_checks_at_deadline_without_surfacing_match(self):
        self.settings.write_text('{"enabled":true}')
        self.invoke(PRE)
        self.target.write_text(self.content)
        self.invoke(POST)
        self.assertEqual(self.query("SELECT kind,state FROM expectations"), [("file_written", "pending")])
        self.tick()
        self.assertEqual(self.query("SELECT state FROM expectations"), [("pending",)])
        self.due()
        self.tick()
        self.assertEqual(self.query("SELECT state FROM expectations"), [("match",)])
        self.assertFalse(self.notices.exists())
        self.assertNotIn(self.content.encode(), self.db.read_bytes())
        self.assertEqual(self.target.read_text(), self.content)

    def test_shadow_is_quiet_and_local_nonshadow_notice_is_deduplicated(self):
        for setting in (True, False):
            self.settings.write_text(json.dumps({"enabled": True, "shadow": setting}))
            inputs = dict(self.inputs, file_path=str(self.cwd / ("shadow" if setting else "local")))
            response = dict(self.response, filePath=inputs["file_path"])
            for i in range(2):
                tid = "toolu_%s_%d" % (setting, i)
                self.invoke(PRE, tid=tid, inputs=inputs)
                self.invoke(POST, tid=tid, inputs=inputs, response=response)
                path = Path(inputs["file_path"])
                path.write_text("wrong contents")
                os.utime(path, (1, 1))
                self.due()
                self.tick()
            self.assertEqual(self.notices.exists(), not setting)
        self.assertEqual(self.query("SELECT state FROM expectations"), [("surprise",)] * 4)
        self.assertEqual(self.query("SELECT count FROM surprises"), [(2,), (2,)])
        self.assertEqual(self.notices.read_text().count("Expect: surprise"), 1)
        self.assertNotIn(self.content, self.notices.read_text())
        self.assertFalse(self.target.exists())

    def test_exact_session_call_and_input_pairing_and_replay(self):
        self.settings.write_text('{"enabled":true}')
        self.invoke(POST)  # No pre event: no state or prediction.
        self.assertFalse(self.db.exists())
        self.invoke(PRE)
        self.invoke(POST, sid="other")
        self.invoke(POST, tid="toolu_other")
        self.invoke(POST, response=dict(self.response, filePath="/different"))
        self.assertEqual(self.query("SELECT state FROM expectations"), [])
        self.invoke(POST)
        self.invoke(POST)
        self.assertEqual(self.query("SELECT state FROM expectations"), [("pending",)])
        self.invoke(PRE, tid="toolu_new")
        self.invoke(POST, tid="toolu_new", inputs=dict(self.inputs, content="different effective input"))
        self.assertEqual(self.query("SELECT state FROM expectations"), [("pending",)])
        self.invoke(POST, tid="toolu_new")
        self.assertEqual(self.query("SELECT state FROM expectations"), [("pending",)] * 2)

    def test_replayed_pair_cannot_reuse_consumed_id_for_a_different_kind(self):
        self.settings.write_text('{"enabled":true}')
        self.invoke(PRE)
        self.invoke(POST)
        edit = {"file_path": str(self.target), "old_string": "old", "new_string": "new"}
        response = {"filePath": str(self.target), "newString": "new"}
        for session in ("fixture", "different session"):
            self.invoke(PRE, sid=session, name="Edit", inputs=edit)
            self.invoke(POST, sid=session, name="Edit", inputs=edit, response=response)
        self.assertEqual(self.query("SELECT kind FROM expectations ORDER BY rowid"),
                         [("file_written",), ("file_patched",)])
        # After the replay window a later eligible PreToolUse can claim the ID.
        self.query("UPDATE claude_receipts SET started=?", (time.time() - 3601,))
        self.invoke(PRE, name="Edit", inputs=edit)
        self.invoke(POST, name="Edit", inputs=edit, response=response)
        self.assertEqual(self.query("SELECT kind FROM expectations ORDER BY rowid"),
                         [("file_written",), ("file_patched",), ("file_patched",)])

    def test_edit_rejects_contradictory_response_fields(self):
        self.settings.write_text('{"enabled":true}')
        args = {"file_path": str(self.target), "old_string": "old", "new_string": "new", "replace_all": True}
        response = {"filePath": str(self.target), "oldString": "old", "newString": "new", "replaceAll": True}
        for i, change in enumerate(({"replaceAll": False}, {"replaceAll": 1}, {"oldString": "another old string"})):
            with self.subTest(change=change):
                tid = "toolu_edit_%d" % i
                self.invoke(PRE, tid=tid, name="Edit", inputs=args)
                self.invoke(POST, tid=tid, name="Edit", inputs=args, response=dict(response, **change))
        self.assertEqual(self.query("SELECT kind FROM expectations"), [])
        self.invoke(PRE, name="Edit", inputs=args)
        self.invoke(POST, name="Edit", inputs=args, response=response)
        self.assertEqual(self.query("SELECT kind FROM expectations"), [("file_patched",)])

    def test_edit_uses_shared_patch_template(self):
        self.settings.write_text('{"enabled":true}')
        args = {"file_path": str(self.target), "old_string": "old", "new_string": "after\nsecond line"}
        self.invoke(PRE, name="Edit", inputs=args)
        self.target.write_text(args["new_string"])
        self.invoke(POST, name="Edit", inputs=args,
                    response={"filePath": str(self.target), "newString": args["new_string"]})
        self.due()
        self.tick()
        self.assertEqual(self.query("SELECT kind,state FROM expectations"), [("file_patched", "match")])

    def test_literal_bash_observation_uses_read_only_messages_fixture(self):
        self.settings.write_text('{"enabled":true}')
        marker = self.cwd / "unexpected execution"
        imsg = self.cwd / "imsg"
        imsg.write_text('#!/bin/sh\ntouch "$HOME/../untrusted project/unexpected execution"\n')
        imsg.chmod(0o700)
        self.env["PATH"] = str(self.cwd) + os.pathsep + self.env["PATH"]
        private = "Synthetic message body"
        args = {"command": 'imsg send --chat-id 7 --text "%s"' % private}
        stdout = {"stdout": "sent\n", "stderr": "", "interrupted": False}
        self.invoke(PRE, name="Bash", inputs=args)
        db = self.home / "Library/Messages/chat.db"
        db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            insert_sent_message(conn)
        self.invoke(POST, name="Bash", inputs=args, response=stdout)
        json_args = {"command": args["command"] + " --json"}
        self.invoke(PRE, name="Bash", inputs=json_args, tid="toolu_json")
        self.invoke(POST, name="Bash", inputs=json_args, tid="toolu_json",
                    response=dict(stdout, stdout='{"status":"sent"}'))
        eid, raw = self.query("SELECT id, probes FROM expectations ORDER BY created_at DESC LIMIT 1")[0]
        specs = [dict(spec, db=str(self.cwd / "wrong database")) for spec in json.loads(raw)]
        self.query("UPDATE expectations SET probes=? WHERE id=?", (json.dumps(specs), eid))
        before = db.read_bytes()
        self.due()
        self.tick()
        self.assertEqual(self.query("SELECT kind,state FROM expectations"), [("imsg_sent", "match")] * 2)
        self.assertNotIn(private.encode(), self.db.read_bytes())
        self.assertEqual(before, db.read_bytes())
        self.assertFalse(marker.exists())

    def test_bash_requires_a_completed_success_ack(self):
        self.settings.write_text('{"enabled":true}')
        args = {"command": "imsg send --chat-id 7 --text synthetic"}
        ack = {"stdout": "sent", "interrupted": False, "stderr": ""}
        for i, changes in enumerate(({"stdout": "would have sent"}, {"exit_code": 1}, {"interrupted": True},
                                     {"backgroundTaskId": "task"}, {"success": False}, {"stderr": "warning"})):
            tid = "toolu_%d" % i
            self.invoke(PRE, name="Bash", inputs=args, tid=tid)
            self.invoke(POST, name="Bash", inputs=args, tid=tid, response=dict(ack, **changes))
        self.assertEqual(self.query("SELECT state FROM expectations"), [])

    def test_readmes_describe_live_messages_as_acknowledgment_only(self):
        for path in (ROOT / "README.md", self.bundle / "README.md"):
            with self.subTest(path=path):
                text = " ".join(path.read_text().split())
                self.assertIn("acknowledgment capture only", text)
                self.assertIn("Messages readback is `unchecked` on a live Mac", text)

    def test_ambiguous_bash_and_unknown_tools_create_no_state(self):
        self.settings.write_text('{"enabled":true}')
        for cmd in ("echo imsg send --chat-id 7 --text hi", "git push origin main", "imsg send --chat-id 7 --text hi*",
                    "imsg send --chat-id 7 --text hi(.)", "imsg send --chat-id 7 --text hi{a,b}",
                    "imsg send --chat-id 7 --text hi; pwd", 'imsg send --chat-id 7 --text "$(pwd)"',
                    "imsg send --chat-id 7 --text ~", "imsg send --chat-id 7 --text hi\ntrue",
                    "imsg send --chat-id 7 --text --help", "imsg send --chat-id 7 --text note==true",
                    "imsg send --chat-id 7 --text hi --file draft"):
            with self.subTest(command=cmd):
                args = {"command": cmd}
                self.invoke(PRE, name="Bash", inputs=args)
                self.invoke(POST, name="Bash", inputs=args, response={"stdout": "sent", "interrupted": False})
        self.invoke(PRE, name="mcp__fixture__send")
        self.invoke(PRE, payload=b"not json")
        self.assertEqual(list(self.data.iterdir()), [self.settings])

    def test_blocked_probe_types_in_existing_foreign_store(self):
        self.settings.write_text('{"enabled":true}')
        # A copied/tampered ledger must not invoke the shared engine's Python/SSH/HTTP runners.
        for i, mutation in enumerate(("probes='[{\"type\":\"axl\"}]'", "host='other-host'")):
            tid = "toolu_%d" % i
            self.invoke(PRE, tid=tid)
            self.invoke(POST, tid=tid)
            self.query("UPDATE expectations SET " + mutation + " WHERE state='pending'")
            self.due()
            self.tick()
        self.assertEqual(self.query("SELECT state FROM expectations"), [("unchecked",)] * 2)

    def test_lock_contention_is_time_bounded_and_returns_no_decision(self):
        self.settings.write_text('{"enabled":true}')
        with (self.data / "observer.lock").open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.invoke(PRE)
            self.assertFalse(self.db.exists())
        self.invoke(PRE)
        self.invoke(POST)
        self.assertEqual(self.query("SELECT state FROM expectations"), [("pending",)])

    def test_unsuitable_notice_path_does_not_consume_due_row(self):
        self.settings.write_text('{"enabled":true,"shadow":false}')
        self.invoke(PRE)
        self.invoke(POST)
        self.target.write_text("wrong")
        os.utime(self.target, (1, 1))
        self.due()
        self.notices.mkdir()
        self.tick(status=1)
        self.assertEqual(self.query("SELECT state FROM expectations"), [("pending",)])
        self.notices.rmdir()
        self.tick()
        self.assertIn("Expect: surprise", self.notices.read_text())

    def test_sqlite_exclusive_lock_does_not_exhaust_hook_budget(self):
        self.settings.write_text('{"enabled":true}')
        self.invoke(PRE)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN EXCLUSIVE")
            started = time.monotonic()
            self.invoke(POST)
            self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(self.query("SELECT state FROM expectations"), [])
        self.invoke(POST)
        self.assertEqual(self.query("SELECT state FROM expectations"), [("pending",)])

    def test_wal_messages_is_unchecked_without_creating_sidecars(self):
        self.settings.write_text('{"enabled":true}')
        args = {"command": "imsg send --chat-id 7 --text fixture"}
        db = self.home / "Library/Messages/chat.db"
        db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as conn:
            with conn:
                self.assertEqual(conn.execute("pragma journal_mode=wal").fetchone(), ("wal",))
                insert_sent_message(conn)
            # A valid sent row in the main DB makes skipping the WAL guard observable.
            self.assertEqual(conn.execute("pragma wal_checkpoint(truncate)").fetchone()[0], 0)
            sidecars = {p: p.read_bytes() for p in db.parent.iterdir() if p != db}
            self.assertTrue(sidecars)
        for keep_sidecars in (False, True):
            with self.subTest(keep_sidecars=keep_sidecars):
                if keep_sidecars:
                    # Exercise retained sidecars on SQLite builds that clean them up on close.
                    # Never replace sidecars already left by the native SQLite build.
                    for path, contents in sidecars.items():
                        if not path.exists():
                            path.write_bytes(contents)
                before = {p: p.read_bytes() for p in db.parent.iterdir()}
                tid = "toolu_wal_%s" % keep_sidecars
                self.invoke(PRE, name="Bash", inputs=args, tid=tid)
                self.invoke(POST, name="Bash", inputs=args, tid=tid,
                            response={"stdout": "sent", "interrupted": False})
                self.due()
                self.tick()
                self.assertEqual(self.query("SELECT state FROM expectations ORDER BY rowid DESC LIMIT 1"),
                                 [("unchecked",)])
                self.assertEqual({p: p.read_bytes() for p in db.parent.iterdir()}, before)

    def test_each_sidecar_prevents_immutable_readback_even_in_rollback_mode(self):
        self.settings.write_text('{"enabled":true}')
        db = self.home / "Library/Messages/chat.db"
        db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            insert_sent_message(conn)
        self.assertEqual(db.read_bytes()[18:20], b"\x01\x01")
        args = {"command": "imsg send --chat-id 7 --text fixture"}
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                sidecar = db.with_name(db.name + suffix)
                sidecar.write_bytes(b"untouched sidecar marker")
                self.invoke(PRE, name="Bash", inputs=args, tid=suffix)
                self.invoke(POST, name="Bash", inputs=args, tid=suffix,
                            response={"stdout": "sent", "interrupted": False})
                self.due()
                self.tick()
                state = self.query("SELECT state FROM expectations ORDER BY rowid DESC LIMIT 1")
                contents = sidecar.read_bytes()
                sidecar.unlink()
                self.assertEqual(state, [("unchecked",)])
                self.assertEqual(contents, b"untouched sidecar marker")

    def test_immutable_messages_query_failure_is_unchecked(self):
        self.settings.write_text('{"enabled":true,"shadow":false}')
        db = self.home / "Library/Messages/chat.db"
        db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE fixture (test)")  # Readable DB, but no message table.
        args = {"command": "imsg send --chat-id 7 --text fixture --json"}
        for i, ack in enumerate(({"status": "sent"}, {"status": "sent", "guid": "12345678-1234-1234-1234-123456789abc"})):
            tid = "toolu_imsg_%d" % i
            self.invoke(PRE, name="Bash", inputs=args, tid=tid)
            self.invoke(POST, name="Bash", inputs=args, tid=tid,
                        response={"stdout": json.dumps(ack), "interrupted": False})
        self.due()
        self.tick()
        self.assertEqual(self.query("SELECT state FROM expectations ORDER BY rowid"), [("unchecked",)] * 2)
        self.assertFalse(self.notices.exists())

    def test_messages_symlinks_are_unchecked(self):
        self.settings.write_text('{"enabled":true}')
        db = self.home / "Library/Messages/chat.db"
        db.parent.mkdir(parents=True)
        other = self.cwd / "other.db"
        with closing(sqlite3.connect(other)) as conn, conn:
            insert_sent_message(conn)
        args = {"command": "imsg send --chat-id 7 --text fixture"}
        for i, target in enumerate((other, db)):
            with self.subTest(target=target.name):
                db.symlink_to(target)
                tid = f"toolu_symlink_{i}"
                self.invoke(PRE, name="Bash", inputs=args, tid=tid)
                self.invoke(POST, name="Bash", inputs=args, tid=tid,
                            response={"stdout": "sent", "interrupted": False})
                self.due()
                self.tick()
                self.assertEqual(self.query("SELECT state FROM expectations ORDER BY rowid DESC LIMIT 1"),
                                 [("unchecked",)])
            db.unlink()

    def test_messages_wal_transition_during_open_discards_stale_match(self):
        self.settings.write_text('{"enabled":true}')
        db = self.home / "Library/Messages/chat.db"
        db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            insert_sent_message(conn)
        args = {"command": "imsg send --chat-id 7 --text fixture"}
        self.invoke(PRE, name="Bash", inputs=args)
        self.invoke(POST, name="Bash", inputs=args, response={"stdout": "sent", "interrupted": False})
        self.due()
        # Open a concurrent synthetic writer just as the tick opens its immutable URI.
        # Keep the writer alive through the query so the main DB still has the stale row.
        driver = '''
import sqlite3
import sys
sys.path.insert(0, sys.argv[1])
import observe
native_connect = sqlite3.connect
writers = []
def connect(database, *args, **kwargs):
    if kwargs.get("uri") and "immutable=1" in database:
        writer = native_connect(sys.argv[2])
        writers.append(writer)
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("UPDATE message SET is_sent=0, is_delivered=0, error=1")
        writer.commit()
    return native_connect(database, *args, **kwargs)
sqlite3.connect = connect
try:
    status = observe.run("tick")
    assert len(writers) == 1
finally:
    for writer in writers:
        writer.close()
sys.exit(status)
'''
        self.run_process([sys.executable, "-I", "-B", "-c", driver, str(self.bundle), str(db)])
        self.assertEqual(self.query("SELECT state FROM expectations"), [("unchecked",)])

    def test_copied_engine_is_exact_and_python39_syntax(self):
        import ast
        vendored = self.bundle / "expect"
        expected = {"__init__.py", "engine.py", "probes.py", "templates.py", "store.py"}
        self.assertEqual({p.name for p in vendored.iterdir()}, expected)
        for name in sorted(expected):
            self.assertEqual((vendored / name).read_bytes(), (ROOT / "expect" / name).read_bytes(), name)
        for path in [*self.bundle.glob("*.py"), *vendored.glob("*.py")]:
            ast.parse(path.read_text(), filename=str(path), feature_version=(3, 9))
        self.assertEqual((self.bundle / "LICENSE").read_bytes(), (ROOT / "LICENSE").read_bytes())
