import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from conftest import hermes_constants
from expect import cli, probes, skillgate, templates
from expect.engine import KanbanSurfacer, load_config
from test_catalog_board_surface import PLUGIN


class ProfilePaths(unittest.TestCase):
    def test_board_comment_inherits_the_profile_that_loaded_checker_config(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        a, b = root / "profile-a", root / "profile-b"
        with patch.object(hermes_constants, "get_hermes_home", return_value=a):
            surface = KanbanSurfacer(load_config(root / "no-settings.json"))
        with patch.object(hermes_constants, "get_hermes_home", return_value=b), patch(
                "expect.engine.subprocess.run", return_value=SimpleNamespace(returncode=0)) as child:
            self.assertEqual(surface("t_test", "synthetic notice"), "card:t_test")
        self.assertEqual(child.call_args.kwargs["env"]["HERMES_HOME"], str(a))

    def test_switching_home_changes_defaults_in_config_cli_and_live_plugin(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"EXPECT_SETTINGS": "", "HERMES_HOME": str(root / "unused")}))
        plugin = PLUGIN.Plugin(SimpleNamespace())
        for n in (1, 2):
            home = root / str(n)
            data = home / "plugin-data" / "expect"
            data.mkdir(parents=True)
            (data / "settings.json").write_text(json.dumps({"surface_card": str(n)}))
            (data / "events.jsonl").write_text('{"ts":1,"event":"checked","state":"match"}\n' * n)
            with patch.object(hermes_constants, "get_hermes_home", return_value=home):
                cfg = load_config()
                self.assertEqual(cfg["surface_card"], str(n))
                for key, path in {"store": data / "expect.db", "events": data / "events.jsonl",
                                  "jobs_path": home / "cron/jobs.json", "cron_output": home / "cron/output",
                                  "kanban_db": home / "kanban.db"}.items():
                    self.assertEqual(Path(cfg[key]), path)
                self.assertEqual(Path(skillgate.root({})), data / "skillgate")
                live = plugin.engine()
                self.addCleanup(live.store.con.close)
                self.assertEqual(Path(live.store.path), data / "expect.db")
                self.assertEqual(Path(skillgate.root(plugin.gate().cfg)), data / "skillgate")
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(["report", "--since-hours", "1000000"]), 0)
                self.assertEqual(json.loads(out.getvalue())["actions_checked"], n)

    def test_direct_cron_kanban_template_and_skill_defaults_follow_home(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for n in (1, 2):
            home = root / str(n)
            (home / "cron").mkdir(parents=True)
            (home / "cron/jobs.json").write_text(json.dumps({"jobs": [{"id": str(n), "enabled": True,
                                                                        "script": "run.sh"}]}))
            skill = home / "skills" / "sample"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").touch()
            with closing(sqlite3.connect(home / "kanban.db")) as db, db:
                db.execute("create table tasks (id text, status text)")
                db.execute("insert into tasks values (?, 'done')", (str(n),))
            with patch.object(hermes_constants, "get_hermes_home", return_value=home):
                self.assertTrue(probes.run_probe({"type": "cron_job", "job_id": str(n)})["ok"])
                self.assertTrue(probes.run_probe({"type": "kanban", "task_id": str(n)})["ok"])
                self.assertEqual(templates._script_path("run.sh"), str(home / "scripts/run.sh"))
                self.assertEqual(templates._newest_job_for_script("run.sh", {}), str(n))
                with patch.dict("sys.modules", {"tools.skill_manager_tool": None}):
                    self.assertEqual(skillgate.find_skill("sample", {}), str(skill))