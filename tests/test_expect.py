import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import conftest  # synthetic Hermes home for stdlib unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from expect import probes as P  # noqa: E402
from expect import templates as T  # noqa: E402
from expect.engine import Engine, load_config, poll_local_cron, render_surprise  # noqa: E402
from expect.store import Store  # noqa: E402

APPLE = 978307200


def chat_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("create table message (ROWID integer primary key, guid text, is_sent int, is_delivered int,"
                " error int, date int, is_from_me int)")
    con.execute("create table chat_message_join (chat_id int, message_id int)")
    for r in rows:
        con.execute("insert into message values (?,?,?,?,?,?,?)", r)
    con.commit()
    con.close()


class Tmp(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="expect-test-", dir=os.path.realpath("/tmp"))
        self.addCleanup(directory.cleanup)
        self.d = directory.name
        # Durable fixture paths must not live under the configured scratch root.
        env = patch.dict(os.environ, TMPDIR=self.p("ephemeral"))
        env.start()
        self.addCleanup(env.stop)

    def p(self, *a):
        return os.path.join(self.d, *a)

    def engine(self, **over):
        base = dict(store=self.p("x.db"), events=self.p("ev.jsonl"), cron_output=self.p("cron"),
                    kanban_db=self.p("k.db"), skip_defaults=False, probe_roots=[self.d])
        base.update(over)
        cfg = load_config(self.p("none.json"), base)
        self.surfaced = []
        eng = Engine(cfg, surfacer=lambda tid, body: self.surfaced.append((tid, body)) or "test")
        self.addCleanup(eng.store.con.close)
        return eng


class ProbeTests(Tmp):
    def test_imsg_row_sent_failed_and_relay_error(self):
        db = self.p("chat.db")
        chat_db(db, [(1, "g-ok", 1, 1, 0, 0, 1), (2, "g-fail", 0, 0, 0, 0, 1), (3, "g-relay", 1, 1, 4, 0, 1),
                     (4, "g-noreceipt", 1, 0, 0, 0, 1), (5, "g-err", 1, 0, 4, 0, 1)])
        r = {g: P.run_probe({"type": "imsg_row", "db": db, "guid": g})["ok"]
             for g in ("g-ok", "g-fail", "g-relay", "g-noreceipt", "g-err", "missing")}
        self.assertEqual(r, {"g-ok": True, "g-fail": False, "g-relay": True, "g-noreceipt": True,
                             "g-err": False, "missing": False})

    def test_imsg_since_needs_a_row_and_all_sent(self):
        db = self.p("chat.db")
        now = time.time()
        ns = int((now - APPLE) * 1e9)
        chat_db(db, [(1, "a", 1, 1, 0, ns, 1), (2, "b", 0, 0, 0, ns, 1)])
        self.assertFalse(P.run_probe({"type": "imsg_since", "db": db, "since": now - 10, "until": now + 10})["ok"])
        self.assertFalse(P.run_probe({"type": "imsg_since", "db": db, "since": now + 100, "until": now + 200})["ok"])

    def test_log_block(self):
        log = self.p("cron.log")
        open(log, "w").write("2026-11-25T11:08:22 enroll rc=1 lines=2\n  Traceback (most recent call last):\n"
                             "  x.ApiError: admin oepull: network TimeoutError\n"
                             "2026-11-25T11:08:22 rc=0 lines=1\n  fine\n"
                             "2026-11-25T11:38:00 rc=0 lines=1\n  fine\n")
        from datetime import datetime
        t1 = datetime(2026, 11, 25, 11, 8, 0).timestamp()
        t2 = datetime(2026, 11, 25, 11, 37, 0).timestamp()
        t3 = datetime(2026, 11, 25, 13, 0, 0).timestamp()
        r1 = P.run_probe({"type": "log_block", "path": log, "at": t1, "window_s": 600})
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["observed"][0]["step"], "enroll")
        self.assertTrue(P.run_probe({"type": "log_block", "path": log, "at": t2, "window_s": 600})["ok"])
        r3 = P.run_probe({"type": "log_block", "path": log, "at": t3, "window_s": 600})
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["observed"], "no block in window")

    def _out(self, name, text):
        path = self.p(name)
        open(path, "w").write(text)
        return path

    def test_cron_output_states(self):
        hdr = "# Cron Job: x\n\n**Job ID:** j\n**Run Time:** t\n**Mode:** no_agent (script)\n"
        silent = self._out("a.md", hdr + "**Status:** silent (empty output)\n")
        loud = self._out("b.md", hdr + "**Status:** script failed\n\nScript exited with code 1\n")
        hidden = self._out("c.md", hdr + "\n---\n\nNIGHTLY SYNC: the step stopped (x.ApiError: fetch: "
                                         "network TimeoutError). Will retry next run.\n")
        fine = self._out("d.md", hdr + "\n---\n\n3 new rows, 0 errors\n")
        agent = self._out("e.md", "# Cron Job: y\n\n## Prompt\n\nTraceback words in a skill\n\n## Response\n\n"
                                  "Job z had a TimeoutError yesterday; all good today.\n")
        self.assertTrue(P.run_probe({"type": "cron_output", "path": silent})["ok"])
        r = P.run_probe({"type": "cron_output", "path": loud})
        self.assertFalse(r["ok"])
        self.assertTrue(r["observed"]["loud"])
        r = P.run_probe({"type": "cron_output", "path": hidden})
        self.assertFalse(r["ok"])
        self.assertIn("hidden", r["observed"])
        self.assertTrue(P.run_probe({"type": "cron_output", "path": fine})["ok"])
        self.assertTrue(P.run_probe({"type": "cron_output", "path": agent})["ok"])

    def test_kv_key(self):
        db = self.p("desk.db")
        con = sqlite3.connect(db)
        con.execute("create table kv (k text primary key, v text)")
        con.execute("insert into kv values ('last_check','1')")
        con.commit()
        con.close()
        self.assertFalse(P.run_probe({"type": "kv_key", "db": db, "key": "live"})["ok"])
        self.assertTrue(P.run_probe({"type": "kv_key", "db": db, "key": "last_check"})["ok"])

    def test_sqlite_refuses_writes_and_db_is_untouched(self):
        db = self.p("w.db")
        con = sqlite3.connect(db)
        con.execute("create table t (a int)")
        con.execute("insert into t values (1)")
        con.commit()
        con.close()
        before = open(db, "rb").read()
        r = P.run_probe({"type": "sqlite", "db": db, "query": "delete from t"})
        self.assertIn("refused", r["error"])
        r = P.run_probe({"type": "sqlite", "db": db, "query": "select count(*) from t; drop table t"})
        self.assertFalse(r["ok"])
        self.assertTrue(P.run_probe({"type": "sqlite", "db": db, "query": "select a from t",
                                     "expect": {"op": "==", "value": 1}})["ok"])
        self.assertEqual(before, open(db, "rb").read())

    def test_file_probe_hash_and_superseded(self):
        f = self.p("out.txt")
        open(f, "w").write("hello")
        import hashlib
        now = time.time()
        good = hashlib.sha256(b"hello").hexdigest()
        self.assertTrue(P.run_probe({"type": "file", "path": f, "sha256": good, "action_ts": now})["ok"])
        self.assertFalse(P.run_probe({"type": "file", "path": f, "sha256": "0" * 64, "action_ts": now})["ok"])
        # a later write replaced it on purpose: passes on existence
        self.assertTrue(P.run_probe({"type": "file", "path": f, "sha256": "0" * 64, "action_ts": now - 60})["ok"])
        self.assertFalse(P.run_probe({"type": "file", "path": self.p("nope")})["ok"])

    def test_cron_job_probe(self):
        jobs = self.p("jobs.json")
        json.dump({"jobs": [{"id": "abc123abc123", "enabled": True, "last_status": "error",
                             "last_run_at": "2026-11-26T08:38:00-06:00"}]}, open(jobs, "w"))
        self.assertTrue(P.run_probe({"type": "cron_job", "jobs": jobs, "job_id": "abc123abc123"})["ok"])
        self.assertFalse(P.run_probe({"type": "cron_job", "jobs": jobs, "job_id": "abc123abc123",
                                      "ran_after": 0})["ok"])
        self.assertFalse(P.run_probe({"type": "cron_job", "jobs": jobs, "job_id": "000000000000"})["ok"])

    def test_fuzzy_unchecked_without_model_and_judged_with_one(self):
        self.assertIsNone(P.run_probe({"type": "fuzzy", "question": "q", "text": "t"})["ok"])
        judge = self.p("judge.py")
        open(judge, "w").write("import json,sys\nd=json.load(sys.stdin)\n"
                               "print(json.dumps({'ok': 'fine' in d['text'], 'why': 'test'}))\n")
        cmd = [sys.executable, judge]
        self.assertTrue(P.run_probe({"type": "fuzzy", "question": "q", "text": "all fine", "command": cmd})["ok"])
        self.assertFalse(P.run_probe({"type": "fuzzy", "question": "q", "text": "broken", "command": cmd})["ok"])

    def test_unknown_probe_and_crash_are_findings(self):
        self.assertFalse(P.run_probe({"type": "kv_key", "db": self.p("missing.db"), "key": "x"})["ok"])
        self.assertIsNotNone(P.run_probe({"type": "nope"})["error"])

    def test_probes_module_runs_standalone_as_remote_program(self):
        db = self.p("chat.db")
        chat_db(db, [(1, "g", 0, 0, 0, 0, 1)])
        src = open(P.__file__).read().split("\nif __name__ == \"__main__\":")[0]
        prog = src + "\nprint(json.dumps([run_probe(s) for s in json.loads(%r)], default=str))\n" % json.dumps(
            [{"type": "imsg_row", "db": db, "guid": "g"}])
        r = subprocess.run([sys.executable, "-I", "-"], input=prog, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(json.loads(r.stdout.strip())[0]["ok"])


class TemplateTests(unittest.TestCase):
    def test_scratch_writes_skipped(self):
        self.assertEqual(T.for_tool_call("write_file", {"path": "/tmp/a.txt", "content": "x"}, "{}", 0, {}), [])
        self.assertEqual(T.for_tool_call("write_file", {"path": "/x/.cache/scratch/a", "content": "x"}, "{}", 0, {}), [])
        self.assertEqual(len(T.for_tool_call("write_file", {"path": "/home/u/Desk/a.md", "content": "x"}, "{}", 0, {})), 1)

    def test_failed_tool_result_gets_no_prediction(self):
        self.assertEqual(T.for_tool_call("write_file", {"path": "/home/u/a", "content": "x"},
                                         '{"error": "denied"}', 0, {}), [])

    def test_terminal_patterns(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            e = T.for_tool_call("terminal", {"command": "cd ~/dev/repo && git push origin main"}, "{}", 0, {})
        self.assertEqual([x["kind"] for x in e], ["git_pushed"])
        sent = json.dumps({"output": '{"status":"sent","id":7}', "exit_code": 0})
        e = T.for_tool_call("terminal", {"command": "imsg send --chat-id 5 --text hi --json"}, sent, 100, {})
        self.assertEqual(e[0]["probes"][0]["type"], "imsg_since")
        self.assertEqual(e[0]["probes"][0]["chat_id"], 5)
        e = T.for_tool_call("terminal", {"command": "netlify deploy --prod"},
                            '{"output": "Website URL: https://example.org"}', 0, {})
        self.assertEqual(e[0]["probes"][0]["url"], "https://example.org")
        self.assertEqual(T.for_tool_call("terminal", {"command": "ls -la"}, "{}", 0, {}), [])

    def test_cronjob_and_kanban(self):
        e = T.for_tool_call("cronjob_manage", {"action": "create", "paused": True},
                            '{"job_id": "abcdefabcdef"}', 0, {})
        self.assertEqual(e[0]["probes"][0]["enabled"], False)
        self.assertEqual(T.for_tool_call("cronjob_manage", {"action": "list"}, "{}", 0, {}), [])
        e = T.for_tool_call("kanban_complete", {"task_id": "t_1", "summary": "AXL/1  X · DONE"}, "{}", 0,
                            {"axl_checker": "c"})
        self.assertEqual([p["type"] for p in e[0]["probes"]], ["kanban", "axl"])


class EngineTests(Tmp):
    def test_match_is_silent_mismatch_surfaces_once_then_repeat_held(self):
        eng = self.engine(surface_card="t_shadow")
        f = self.p("Desk", "note.md")
        os.makedirs(os.path.dirname(f))
        open(f, "w").write("right")
        now = time.time()
        eng.record_tool_call("write_file", {"path": f, "content": "right"}, "{}", "c1", now=now)
        eng.record_tool_call("write_file", {"path": self.p("Desk", "never.md"), "content": "x"}, "{}", "c2", now=now)
        eng.record_tool_call("write_file", {"path": self.p("Desk", "never.md"), "content": "x"}, "{}", "c3", now=now)
        stats = eng.check_due(now + 60)       # inside the window: the miss is rechecked, not surfaced
        self.assertEqual((stats["match"], stats["surprise"], stats["rechecked"], len(self.surfaced)), (1, 0, 2, 0))
        stats = eng.check_due(now + 121)      # at max_wait (120 s for write_file) it surfaces
        self.assertEqual((stats["surprise"], stats["surfaced"]), (2, 1))
        self.assertEqual(len(self.surfaced), 1)
        tid, body = self.surfaced[0]
        self.assertEqual(tid, "t_shadow")
        self.assertIn("expected", body)
        self.assertIn("Nothing was retried", body)
        events = [json.loads(x) for x in open(self.p("ev.jsonl"))]
        self.assertEqual(sum(1 for e in events if e["event"] == "repeat_held"), 1)

    def test_parallel_tool_calls_from_threads_all_recorded(self):
        import threading
        eng = self.engine()
        os.makedirs(self.p("Desk"), exist_ok=True)

        def go(i):
            eng.record_tool_call("write_file", {"path": self.p("Desk", "f%d" % i), "content": "x"}, "{}", "c%d" % i)
        ts = [threading.Thread(target=go, args=(i,)) for i in range(20)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(eng.store.con.execute("select count(*) from expectations").fetchone()[0], 20)

    def test_nothing_checked_before_deadline(self):
        eng = self.engine()
        now = time.time()
        eng.record_stated("did a thing", [{"type": "file", "path": self.p("x")}], deadline_s=300, now=now)
        self.assertEqual(eng.check_due(now + 10)["checked"], 0)
        self.assertEqual(eng.check_due(now + 301)["checked"], 1)

    def test_shadow_routes_to_surface_card_not_owner(self):
        eng = self.engine(surface_card="t_shadow", shadow=True)
        eng.record_stated("x", [{"type": "file", "path": self.p("nope")}], 0, owner_task="t_owner")
        eng.check_due(time.time() + 1)
        self.assertEqual(self.surfaced[0][0], "t_shadow")
        eng2 = self.engine(surface_card="t_shadow", shadow=False, store=self.p("y.db"))
        eng2.record_stated("y", [{"type": "file", "path": self.p("nope2")}], 0, owner_task="t_owner")
        eng2.check_due(time.time() + 1)
        self.assertEqual(self.surfaced[0][0], "t_owner")

    def test_remote_probes_go_to_remote_runner_and_ssh_failure_is_a_surprise(self):
        calls = []

        def runner(host, specs):
            calls.append((host, len(specs)))
            return [{"ok": True, "expected": 1, "observed": 1, "error": None} for _ in specs]
        cfg = load_config(self.p("none.json"), dict(store=self.p("r.db"), events=self.p("ev.jsonl")))
        eng = Engine(cfg, surfacer=lambda t, b: "x", remote_runner=runner)
        self.addCleanup(eng.store.con.close)
        eng.record_stated("a", [{"type": "imsg_row", "guid": "g"}], 0, host="h1")
        eng.record_stated("b", [{"type": "imsg_row", "guid": "g2"}], 0, host="h1")
        self.assertEqual(eng.check_due(time.time() + 1)["match"], 2)
        self.assertEqual(calls, [("h1", 2)])

        def broken(host, specs):
            raise RuntimeError("Connection timed out")
        eng2 = Engine(dict(cfg, store=self.p("r2.db")), surfacer=lambda t, b: "x", remote_runner=broken)
        self.addCleanup(eng2.store.con.close)
        eng2.record_stated("c", [{"type": "imsg_row", "guid": "g"}], 0, host="h1")
        self.assertEqual(eng2.check_due(time.time() + 1)["surprise"], 1)

    def test_fuzzy_runs_after_deterministic(self):
        order = Engine._order([{"type": "fuzzy"}, {"type": "file"}, {"type": "http"}])
        self.assertEqual([p["type"] for p in order], ["file", "http", "fuzzy"])

    def test_classify(self):
        c = Engine.classify
        self.assertEqual(c([{"ok": True}, {"ok": True}]), "match")
        self.assertEqual(c([{"ok": True}, {"ok": None}]), "unchecked")
        self.assertEqual(c([{"ok": True}, {"ok": False}]), "surprise")
        self.assertEqual(c([{"ok": False, "observed": {"loud": True}}]), "loud")

    def test_fuzzy_only_disagreement_is_logged_not_surfaced(self):
        judge = self.p("no.py")
        open(judge, "w").write("import json\nprint(json.dumps({'ok': False, 'why': 'model says no'}))\n")
        f = self.p("there.txt")
        open(f, "w").write("x")
        eng = self.engine(surface_card="t", fuzzy_command=[sys.executable, judge])
        eng.record_stated("a", [{"type": "file", "path": f}, {"type": "fuzzy", "question": "q", "text": "t"}], 0)
        st = eng.check_due(time.time() + 1)
        self.assertEqual((st["fuzzy_flag"], st["surfaced"]), (1, 0))
        eng2 = self.engine(surface_card="t", fuzzy_command=[sys.executable, judge], fuzzy_surfaces=True,
                           store=self.p("z.db"))
        eng2.record_stated("b", [{"type": "file", "path": f}, {"type": "fuzzy", "question": "q", "text": "t"}], 0)
        self.assertEqual(eng2.check_due(time.time() + 1)["surprise"], 1)

    def test_fuzzy_skipped_when_deterministic_already_failed(self):
        calls = self.p("calls.txt")
        judge = self.p("j.py")
        open(judge, "w").write("import json\nopen(%r,'a').write('x')\nprint(json.dumps({'ok': True}))\n" % calls)
        eng = self.engine(fuzzy_command=[sys.executable, judge])
        eng.record_stated("a", [{"type": "fuzzy", "question": "q", "text": "t"}, {"type": "file", "path": self.p("no")}], 0)
        eng.check_due(time.time() + 1)
        self.assertFalse(os.path.exists(calls))

    def test_loud_failures_are_not_surfaced(self):
        eng = self.engine(surface_card="t")
        out = self.p("loud.md")
        open(out, "w").write("**Mode:** no_agent (script)\n**Status:** script failed\n")
        eng.record_stated("cron run", [{"type": "cron_output", "path": out}], 0)
        st = eng.check_due(time.time() + 1)
        self.assertEqual((st["loud"], st["surfaced"]), (1, 0))

    def test_poll_local_cron_baselines_then_records_new_runs(self):
        eng = self.engine()
        d = self.p("cron", "job1")
        os.makedirs(d)
        open(os.path.join(d, "2026-11-24_10-00-00.md"), "w").write("**Status:** silent (empty output)\n")
        self.assertEqual(poll_local_cron(eng), 0)  # baseline: history is not flagged
        open(os.path.join(d, "2026-11-24_10-30-00.md"), "w").write(
            "**Mode:** no_agent (script)\n\n---\n\nTraceback (most recent call last):\n")
        self.assertEqual(poll_local_cron(eng), 1)
        self.assertEqual(poll_local_cron(eng), 0)
        self.assertEqual(eng.check_due(time.time() + 1)["surprise"], 0)    # log block may still land
        self.assertEqual(eng.check_due(time.time() + 301)["surprise"], 1)

    def test_render_has_no_note_text(self):
        e = {"kind": "card_done", "created_at": time.time(), "summary": "card t_1 completed", "id": "x_1"}
        body = render_surprise(e, [({"type": "axl", "note": "SECRET NOTE", "task_id": "t_1"},
                                    {"ok": False, "expected": "GREEN", "observed": "RED: x", "error": None})])
        self.assertNotIn("SECRET NOTE", body)


class PluginTests(Tmp):
    def _ctx(self, enabled):
        test = self

        class Ctx:
            hooks, tools = {}, {}

            def get_config(self, key, default=None):
                return {"enabled": enabled, "tools": True, "settings_path": test.p("settings.json")}.get(key, default)

            def register_hook(self, name, fn):
                self.hooks[name] = fn
                if name == "post_tool_call":
                    def close_engine():
                        for engine in fn.__self__._engines.values():
                            engine.store.con.close()
                    test.addCleanup(close_engine)

            def register_tool(self, name, toolset, schema, handler):
                self.tools[name] = handler
        json.dump({"store": self.p("p.db"), "events": self.p("ev.jsonl"), "skip_defaults": False}, open(self.p("settings.json"), "w"))
        return Ctx()

    def _load(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("hermes_expect_plugin", os.path.join(ROOT, "__init__.py"),
                                                      submodule_search_locations=[ROOT])
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["hermes_expect_plugin"] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_disabled_records_nothing_enabled_records(self):
        mod = self._load()
        for enabled, want in ((False, 0), (True, 1)):
            ctx = self._ctx(enabled)
            mod.register(ctx)
            ctx.hooks["post_tool_call"](tool_name="write_file", args={"path": self.p("Desk", "a.md"), "content": "x"},
                                        result="{}", tool_call_id="c%d" % want)
            db = Store(self.p("p.db"))
            self.addCleanup(db.con.close)
            n = db.con.execute("select count(*) from expectations").fetchone()[0]
            self.assertEqual(n, want)

    def test_tools_are_opt_in(self):
        mod = self._load()
        ctx = self._ctx(True)
        ctx.get_config = lambda key, default=None: {"enabled": True, "settings_path": self.p("settings.json")}.get(key, default)
        ctx.tools = {}
        mod.register(ctx)
        self.assertEqual(ctx.tools, {})
        self.assertIn("post_tool_call", ctx.hooks)

    def test_expect_tool_and_hook_never_raise(self):
        mod = self._load()
        ctx = self._ctx(True)
        mod.register(ctx)
        out = json.loads(ctx.tools["expect"]({"action": "deploy", "probes": [{"type": "http", "url": "https://x"}]}))
        self.assertTrue(out["ok"])
        self.assertIn("error", json.loads(ctx.tools["expect"]({"action": "x", "probes": []})))
        self.assertIsNone(ctx.hooks["post_tool_call"](tool_name="write_file", args=None, result=object()))


class ReplayCliTests(Tmp):
    def test_replay_end_to_end(self):
        db = self.p("chat.db")
        chat_db(db, [(1, "ok", 1, 1, 0, 0, 1), (2, "bad", 0, 0, 0, 0, 1)])
        acts = self.p("acts.jsonl")
        with open(acts, "w") as f:
            for g in ("ok", "bad"):
                f.write(json.dumps({"action_id": g, "kind": "imsg_sent", "summary": g, "label": g,
                                    "probes": [{"type": "imsg_row", "db": db, "guid": g}]}) + "\n")
        json.dump({}, open(self.p("s.json"), "w"))
        out = self.p("res.jsonl")
        from pathlib import Path
        Path(self.p("hermes_constants.py")).write_text(
            "from pathlib import Path\ndef get_hermes_home(): return Path(%r)\n" % self.p("profile"))
        r = subprocess.run([sys.executable, "-m", "expect.cli", "--settings", self.p("s.json"), "replay", acts,
                            "--out", out], cwd=ROOT, env=dict(os.environ, PYTHONPATH=os.path.dirname(acts)),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        states = {json.loads(x)["label"]: json.loads(x)["state"] for x in open(out)}
        self.assertEqual(states, {"ok": "match", "bad": "surprise"})




def _sent_result(chat=3, guid="0000AAAA-1111-4222-8333-444455556666", rowid=4018):
    inner = json.dumps({"message_id": guid, "status": "sent", "id": rowid, "guid": guid})
    return json.dumps({"output": "SENT chat %d: x.txt :: %s\n" % (chat, inner), "exit_code": 0, "error": None})


class WindowTests(Tmp):
    """settle window + recheck. Delayed or scheduled writes are not failed actions."""

    def _chat(self, rows):
        db = self.p("chat.db")
        chat_db(db, [r[:7] for r in rows])
        con = sqlite3.connect(db)
        for r in rows:
            con.execute("insert into chat_message_join values (?,?)", (r[7], r[0]))
        con.commit()
        con.close()
        return db

    @staticmethod
    def _apple(ts):
        return int((ts - APPLE) * 1e9)

    def _with_db(self, exps, db):
        for e in exps:
            for p in e["probes"]:
                p["db"] = db
        return exps

    def test_read_only_mentions_of_the_sender_predict_nothing(self):
        out = json.dumps({"output": "usage: guarded_imsg_send.py ...", "exit_code": 0})
        for cmd in ("python3 ~/.hermes/scripts/guarded_imsg_send.py --help 2>&1 | head -20",
                    "cd ~/.hermes/scripts; cat guarded_imsg_send.py; sed -n 1,40p imsg_send_verified.py",
                    "grep -n after-row guarded_imsg_send.py | head",
                    "diff guarded_imsg_send.py.bak guarded_imsg_send.py",
                    "wc -l scripts/guarded_imsg_send.py"):
            self.assertEqual(T.for_tool_call("terminal", {"command": cmd}, out, 100, {}), [], cmd)

    def test_held_send_predicts_nothing(self):
        held = json.dumps({"output": "HOLD: thread moved past row 5; x.txt not sent.", "exit_code": 0})
        cmd = "python3 ~/.hermes/scripts/guarded_imsg_send.py --chat-id 3 --draft x.txt --after-row 5"
        self.assertEqual(T.for_tool_call("terminal", {"command": cmd}, held, 100, {}), [])

    def test_ssh_send_needs_a_configured_host(self):
        cmd = "ssh peer@192.0.2.10 'python3 ~/.hermes/scripts/guarded_imsg_send.py --chat-id 9 --draft d.txt'"
        self.assertEqual(T.for_tool_call("terminal", {"command": cmd}, _sent_result(9), 100, {}), [])
        e = T.for_tool_call("terminal", {"command": cmd}, _sent_result(9), 100,
                            {"hosts": {"peer": {"ssh": "peer@192.0.2.10"}}})
        self.assertEqual((len(e), e[0]["host"]), (1, "peer"))

    def test_late_anchor_row_before_the_tool_returned_matches(self):
        # guarded send waits for readback: row stamped at start+1, tool returns at start+27
        start = time.time() - 200
        db = self._chat([(4021, "G-1", 1, 1, 0, self._apple(start + 1), 1, 3)])
        cmd = "python3 ~/.hermes/scripts/guarded_imsg_send.py --chat-id 3 --draft d.txt --after-row 4020"
        res = json.dumps({"output": "SENT chat 3: d.txt :: {}\n", "exit_code": 0})
        eng = self.engine()
        exps = self._with_db(T.for_tool_call("terminal", {"command": cmd}, res, start + 27,
                                             dict(eng.cfg, started_at=start)), db)
        self.assertEqual(exps[0]["probes"][0]["chat_id"], 3)
        self.assertLess(exps[0]["probes"][0]["since"], start + 1)
        # the 0.1.0 anchor (return time - 5 s) misses this row
        old = {"type": "imsg_since", "db": db, "since": start + 27 - 5, "until": start + 27 + 120}
        self.assertFalse(P.run_probe(old)["ok"])
        self.assertTrue(P.run_probe(exps[0]["probes"][0])["ok"])

    def test_post_tool_call_anchors_on_duration(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("expect_plugin", os.path.join(ROOT, "__init__.py"),
                                                      submodule_search_locations=[ROOT])
        mod = importlib.util.module_from_spec(spec)
        sys.modules["expect_plugin"] = mod
        spec.loader.exec_module(mod)
        seen = {}

        class Eng:
            def record_tool_call(self, *a, **kw):
                seen.update(kw)
        pl = mod.Plugin(type("C", (), {"get_config": lambda self, k, d=None: True if k == "enabled" else d})())
        pl.engine = Eng
        os.environ["EXPECT_ENABLED"] = "1"
        try:
            pl.on_post_tool_call("terminal", {"command": "true"}, "{}", "c1", duration_ms=27000)
        finally:
            del os.environ["EXPECT_ENABLED"]
        self.assertAlmostEqual(seen["now"] - seen["started_at"], 27.0, places=2)

    def test_guid_in_output_probes_that_exact_row(self):
        e = T.for_tool_call("terminal", {"command": "python3 guarded_imsg_send.py --chat-id 3 --draft d.txt"},
                            _sent_result(), 100, {})
        self.assertEqual(e[0]["probes"], [{"type": "imsg_row", "guid": "0000AAAA-1111-4222-8333-444455556666"}])

    def test_delayed_write_arriving_within_max_wait_matches_and_is_never_surfaced(self):
        eng = self.engine(surface_card="t_s")
        db = self.p("chat.db")
        chat_db(db, [])
        t0 = time.time()
        eng.record_stated("send queued", [{"type": "imsg_row", "db": db, "guid": "LATE"}], deadline_s=60,
                          max_wait_s=900, now=t0)
        s1 = eng.check_due(t0 + 61)
        self.assertEqual((s1["rechecked"], s1["surprise"]), (1, 0))
        con = sqlite3.connect(db)
        con.execute("insert into message values (1,'LATE',1,1,0,0,1)")
        con.commit()
        con.close()
        self.assertEqual(eng.check_due(t0 + 61 + 31)["match"], 1)   # matched at the first recheck: settles
        self.assertEqual(eng.check_due(t0 + 2000)["checked"], 0)
        self.assertEqual(self.surfaced, [])

    def test_never_arriving_write_surfaces_once_at_max_wait(self):
        eng = self.engine(surface_card="t_s")
        db = self.p("chat.db")
        chat_db(db, [])
        t0 = time.time()
        eng.record_stated("send queued", [{"type": "imsg_row", "db": db, "guid": "NEVER"}], deadline_s=60,
                          max_wait_s=300, now=t0)
        t, rechecks = t0 + 60, 0
        while t < t0 + 300:
            st = eng.check_due(t)
            rechecks += st["rechecked"]
            self.assertEqual(st["surprise"], 0)
            t += 30
        self.assertGreaterEqual(rechecks, 2)
        row = eng.store.con.execute("select attempts, next_check from expectations").fetchone()
        self.assertLessEqual(row[1], t0 + 300)                       # backoff never passes max_wait
        st = eng.check_due(t0 + 300)
        self.assertEqual((st["surprise"], st["surfaced"]), (1, 1))
        self.assertEqual(len(self.surfaced), 1)

    def test_loud_settles_at_once_inside_the_window(self):
        eng = self.engine()
        d = self.p("cron", "j")
        os.makedirs(d)
        f = os.path.join(d, "2026-11-24_10-00-00.md")
        open(f, "w").write("**Mode:** no_agent (script)\n**Status:** script failed\n")
        e = T.cron_run("j", f, 0)
        eng.store.add("cron:j", e["kind"], e["summary"], e["probes"], 0, max_wait_s=e["max_wait_s"])
        st = eng.check_due(time.time() + 1)
        self.assertEqual((st["loud"], st["rechecked"], st["checked"]), (1, 0, 1))

    def test_scheduled_send_pending_until_fire_then_judged(self):
        fire = time.time() + 3600
        jobs = self.p("jobs.json")
        json.dump({"jobs": [{"id": "a1b2c3d4e5f6", "script": "a.sh", "enabled": True,
                             "next_run_at": datetime.fromtimestamp(fire).astimezone().isoformat()}]}, open(jobs, "w"))
        script = self.p("a.sh")
        open(script, "w").write("out=$(python3 ~/.hermes/scripts/guarded_imsg_send.py --chat-id 3 --draft d.txt)\n")
        eng = self.engine(jobs_path=jobs)
        res = json.dumps({"output": "Created job a1b2c3d4e5f6\n  Next run: x", "exit_code": 0})
        n = eng.record_tool_call("terminal", {"command": 'hermes cron create "0 9 27 11 *" --script %s --no-agent'
                                              % script}, res, "c1")
        self.assertEqual(n, 2)                                       # cron_changed + imsg_armed
        kinds = dict(eng.store.con.execute("select kind, fire_at from expectations").fetchall())
        self.assertAlmostEqual(kinds["imsg_armed"], fire, delta=1)
        self.assertEqual(eng.store.counts().get("armed"), 1)
        db = self.p("chat.db")
        chat_db(db, [])
        eng.store.con.execute("update expectations set probes=json_set(probes,'$[0].db',?) where kind='imsg_armed'",
                              (db,))
        eng.store.con.commit()
        st = eng.check_due(fire - 10)                                # before fire: armed one is not judged
        self.assertEqual(eng.store.con.execute("select state from expectations where kind='imsg_armed'").fetchone()[0],
                         "pending")
        con = sqlite3.connect(db)
        con.execute("insert into message values (9,'G9',1,1,0,?,1)", (self._apple(fire + 3),))
        con.execute("insert into chat_message_join values (3, 9)")
        con.commit()
        con.close()
        st = eng.check_due(fire + 121)
        self.assertEqual(st["match"], 1)

    def test_cronjob_tool_arming_a_send(self):
        fire = time.time() + 600
        jobs = self.p("jobs.json")
        json.dump({"jobs": [{"id": "abcdefabcdef", "next_run_at": datetime.fromtimestamp(fire).astimezone().isoformat()}]},
                  open(jobs, "w"))
        script = self.p("s.sh")
        open(script, "w").write("imsg send --chat-id 4 --text hi\n")
        e = T.for_tool_call("cronjob_manage", {"action": "create", "script": script}, '{"job_id": "abcdefabcdef"}', 0,
                            {"jobs_path": jobs, "probe_roots": [self.d]})
        self.assertEqual([x["kind"] for x in e], ["cron_changed", "imsg_armed"])
        self.assertEqual(e[1]["probes"][0]["chat_id"], 4)

    def test_later_mv_of_a_written_file_supersedes_it(self):
        eng = self.engine()
        os.makedirs(self.p("Desk", "outbox"))
        f = self.p("Desk", "outbox", "note.txt")
        open(f, "w").write("x")
        eng.record_tool_call("write_file", {"path": f, "content": "x"}, "{}", "w1")
        eng.record_tool_call("terminal", {"command": "cd %s && mv outbox/note.txt archive.txt" % self.p("Desk")},
                             '{"output": "", "exit_code": 0}', "t1")
        self.assertEqual(eng.store.con.execute("select state from expectations").fetchone()[0], "match")

    def test_old_store_gets_new_columns(self):
        path = self.p("old.db")
        con = sqlite3.connect(path)
        con.executescript("""create table expectations (id text primary key, action_id text not null, kind text not null,
          source text not null, summary text not null, owner_task text, host text, created_at real not null,
          deadline real not null, probes text not null, state text not null default 'pending', checked_at real,
          results text);
          insert into expectations values ('x_old','a','k','s','sum',null,null,1,1,'[]','pending',null,null);""")
        con.commit()
        con.close()
        st = Store(path)
        self.addCleanup(st.con.close)
        due = st.due(10)
        self.assertEqual((due[0]["id"], due[0]["max_wait"]), ("x_old", 1))   # legacy row: single check, as before


from datetime import datetime  # noqa: E402

if __name__ == "__main__":
    unittest.main()
