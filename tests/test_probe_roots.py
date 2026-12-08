import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import conftest  # supply Hermes home for unittest
from expect.engine import Engine, load_config
from expect.probes import PROBES, run_probe


class ProbeRoots(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.allowed, self.other = tmp / "notes", tmp / "notes-other"
        for root in (self.allowed, self.other):
            root.mkdir()
            (root / "report.txt").write_text("synthetic")
        self.cfg = load_config(tmp / "no-settings.json", {"store": str(tmp / "expect.db"),
                                                           "events": str(tmp / "events.jsonl"),
                                                           "probe_roots": [str(self.allowed)]})
        self.eng = Engine(self.cfg, surfacer=lambda *_: None)
        self.addCleanup(self.eng.store.con.close)

    def check(self, spec, *, stated=True, host=None):
        if stated:
            eid = self.eng.record_stated("synthetic probe", [spec], 0, now=1, host=host)
        else:
            eid = self.eng.store.add("owner:1", "cron_run", "owner probe", [spec], 0,
                                     source="template:cron_run", now=1)
        self.eng.check_due(now=2)
        row = self.eng.store.con.execute("select results from expectations where id=?", (eid,)).fetchone()[0]
        return json.loads(row)[0]

    def test_file_inside_roots(self):
        self.assertTrue(self.check(dict(type="file", path=str(self.allowed / "report.txt"), contains="synthetic"))["ok"])

    def test_parent_escape(self):
        path = self.allowed / ".." / self.other.name / "report.txt"
        self.assertIn("probe_roots", self.check(dict(type="file", path=str(path)))["error"])

    def test_symlink_escape(self):
        link = self.allowed / "link"
        link.symlink_to(self.other, target_is_directory=True)
        self.assertIn("probe_roots", self.check(dict(type="file", path=str(link / "report.txt")))["error"] or "")

    def test_missing_roots_fails_closed(self):
        self.cfg.pop("probe_roots")
        spec = dict(type="file", path=str(self.allowed / "report.txt"), _probe_roots=[str(self.allowed)])
        self.assertIn("probe_roots", self.check(spec)["error"])

    def test_owner_configured_path_does_not_require_roots(self):
        self.cfg.pop("probe_roots")
        self.assertTrue(self.check(dict(type="file", path=str(self.other / "report.txt")), stated=False)["ok"])

    def test_database_filename_is_literal(self):
        db = self.allowed / "data?#.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("create table kv (k text)")
            conn.execute("insert into kv values ('sample')")
        specs = [dict(type="sqlite", db=str(db), query="select count(*) from kv"),
                 dict(type="kv_key", db=str(db), key="sample")]
        for spec in specs:
            with self.subTest(probe=spec["type"]):
                self.assertTrue(self.check(spec)["ok"])

    def test_model_sqlite_refuses_wal_database_without_touching_sidecars(self):
        db = self.allowed / "report.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("pragma journal_mode=wal")
            conn.execute("create table report (n integer)")
            conn.commit()
            before = {path.name: path.read_bytes() for path in self.allowed.iterdir()}
            result = self.check(dict(type="sqlite", db=str(db), query="select count(*) from report"))
            self.assertIn("rollback", result["error"] or "")
            self.assertEqual({path.name: path.read_bytes() for path in self.allowed.iterdir()}, before)
        after_close = {path.name: path.read_bytes() for path in self.allowed.iterdir()}
        self.assertEqual(set(after_close), {"report.txt", "report.db"})
        result = self.check(dict(type="sqlite", db=str(db), query="select n from report"))
        self.assertIn("rollback", result["error"] or "")
        self.assertEqual({path.name: path.read_bytes() for path in self.allowed.iterdir()}, after_close)

    def test_file_read_is_bound_to_the_open_object(self):
        path = self.allowed / "report.txt"
        original = PROBES["file"]

        def replace_then_read(spec):
            path.rename(path.with_suffix(".old"))
            path.write_text("changed")
            return original(spec)

        with patch.dict(PROBES, {"file": replace_then_read}):
            self.assertTrue(self.check(dict(type="file", path=str(path), contains="synthetic"))["ok"])

    def test_cron_template_can_only_scan_scripts_inside_profile_or_owner_roots(self):
        script = self.other / "job.sh"
        script.write_text("imsg send --chat-id 4\n")
        from expect.templates import armed_send
        result = {"output": "Next run: 2037-01-01T00:00:00+00:00"}
        self.assertEqual(armed_send("demo", str(script), result, 1, self.cfg), [])
        self.cfg["probe_roots"].append(str(self.other))
        self.assertEqual(len(armed_send("demo", str(script), result, 1, self.cfg)), 1)

    def test_every_model_selected_path_field_is_checked(self):
        path = str(self.other / "report.txt")
        for kind, field in (("file", "path"), ("sqlite", "db"), ("kv_key", "db"),
                            ("cron_output", "path"), ("log_block", "path"), ("fuzzy", "cron_output"),
                            ("cron_job", "jobs"), ("kanban", "db"), ("imsg_row", "db"), ("imsg_since", "db")):
            with self.subTest(probe=kind):
                self.assertIn("probe_roots", self.check({"type": kind, field: path})["error"])

    def test_remote_uses_its_own_roots(self):
        self.eng.remote_runner = lambda host, specs: [run_probe(spec) for spec in specs]
        self.cfg["hosts"] = {"peer": {"probe_roots": [str(self.other)]}}
        self.assertTrue(self.check(dict(type="file", path=str(self.other / "report.txt")), host="peer")["ok"])
        self.assertIn("probe_roots", self.check(dict(type="file", path=str(self.allowed / "report.txt")),
                                                host="peer")["error"])