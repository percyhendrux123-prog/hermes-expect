import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from conftest import hermes_constants

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "expect_catalog_test", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
PLUGIN = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = PLUGIN
SPEC.loader.exec_module(PLUGIN)
from expect_catalog_test.expect import engine


class BoardSurfaceTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.events = Path(scratch) / "events.jsonl"
        self.outbox = Path(scratch) / "outbox.md"
        self.cfg = {"events": str(self.events), "hermes_bin": "test-hermes"}

    def test_skill_gate_keeps_notice_local_without_calling_host_tool(self):
        ctx = SimpleNamespace(dispatch_tool=Mock(return_value='{"ok":true}'))
        core = ModuleType("hermes_cli")
        core.kanban_db = SimpleNamespace(add_comment=Mock())
        core.kanban_db_connect = SimpleNamespace(connect_closing=Mock())
        with patch.dict(sys.modules, {"hermes_cli": core}), patch.object(engine.subprocess, "run") as child:
            plugin = PLUGIN.Plugin(ctx)
            plugin._cfg = lambda: self.cfg
            self.assertEqual(plugin.gate().surfacer("t_test", "Synthetic result"), "file:" + str(self.outbox))
        ctx.dispatch_tool.assert_not_called()
        core.kanban_db.add_comment.assert_not_called()
        child.assert_not_called()
        self.assertIn("Synthetic result", self.outbox.read_text())

    def test_hook_never_requires_a_dispatch_tool(self):
        for ctx in (SimpleNamespace(), SimpleNamespace(dispatch_tool=Mock(return_value='{"ok":false,"error":"refused"}')),
                    SimpleNamespace(dispatch_tool=Mock(side_effect=RuntimeError("refused")))):
            with self.subTest(ctx=ctx), patch.object(engine.subprocess, "run") as child:
                plugin = PLUGIN.Plugin(ctx)
                plugin._cfg = lambda: self.cfg
                self.assertEqual(plugin.gate().surfacer("t_test", "Held note"), "file:" + str(self.outbox))
                self.assertIn("Held note", self.outbox.read_text())
                self.outbox.unlink()
                child.assert_not_called()
                if hasattr(ctx, "dispatch_tool"):
                    ctx.dispatch_tool.assert_not_called()

    def test_standalone_monitor_uses_cli_without_direct_db(self):
        core = ModuleType("hermes_cli")
        core.kanban_db = SimpleNamespace(add_comment=Mock())
        core.kanban_db_connect = SimpleNamespace(connect_closing=Mock())
        with patch.dict(sys.modules, {"hermes_cli": core}), patch.object(engine.subprocess, "run",
                 return_value=SimpleNamespace(returncode=0)) as child:
            surfacer = engine.KanbanSurfacer(self.cfg)
            self.assertEqual(surfacer("t_test", "Synthetic result"), "card:t_test")
        core.kanban_db.add_comment.assert_not_called()
        child.assert_called_once_with(["test-hermes", "kanban", "comment", "t_test", "Synthetic result"],
                                      env=dict(os.environ, HERMES_HOME=str(hermes_constants.get_hermes_home())),
                                      capture_output=True, text=True, timeout=60)
        self.assertFalse(self.outbox.exists())

    def test_failed_cli_and_unwritable_log_still_leave_outbox_notice(self):
        self.events.mkdir()
        with patch.object(engine.subprocess, "run", return_value=SimpleNamespace(returncode=1, stderr="refused")):
            self.assertEqual(engine.KanbanSurfacer(self.cfg)("t_test", "Held notice"), "file:" + str(self.outbox))
        self.assertIn("Held notice", self.outbox.read_text())

    def test_rollback_keeps_notice_even_without_a_configured_card(self):
        skills = self.events.parent / "skills"
        skill = skills / "sample" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        before = "---\nname: sample\ndescription: Sample rule.\n---\n## Rules\n- Never remove synthetic anchors.\n"
        skill.write_text(before)
        ctx = SimpleNamespace(dispatch_tool=Mock())
        plugin = PLUGIN.Plugin(ctx)
        plugin._cfg = lambda: {**self.cfg, "store": str(self.events.parent / "expect.db"), "skillgate_roots": [str(skills)]}
        args = {"name": "sample", "action": "patch"}
        with patch.dict("os.environ", {"HERMES_KANBAN_TASK": ""}):
            plugin.on_pre_tool_call(tool_name="skill_manage", args=args, tool_call_id="synthetic")
            skill.write_text(before.replace("- Never remove synthetic anchors.\n", ""))
            report = plugin.on_transform_tool_result(tool_name="skill_manage", args=args, result='{"success":true}', tool_call_id="synthetic")
        self.assertFalse(json.loads(report)["success"])
        self.assertEqual(skill.read_text(), before)
        self.assertTrue(self.outbox.is_file())
        ctx.dispatch_tool.assert_not_called()


class StatedProbeTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = scratch / "expect.db"
        self.cfg = engine.load_config(overrides={"store": str(self.store), "events": str(scratch / "events.jsonl")})
        self.selectors = [{"type": "fuzzy", "command": ["ignored-judge"], "question": "demo"},
                          {"type": "axl", "gate_dir": "synthetic-module", "note": "demo"},
                          {"type": "git_pushed", "repo": "synthetic-repo", "remote": "synthetic-remote"}]

    def test_model_cannot_queue_executable_selectors(self):
        plugin = PLUGIN.Plugin(SimpleNamespace())
        plugin._cfg = lambda: self.cfg
        for probe in self.selectors:
            self.assertIn("error", json.loads(plugin.tool_expect({"action": "Test only", "probes": [probe]})))
        self.addCleanup(plugin.engine().store.con.close)
        self.assertEqual(plugin.engine().store.con.execute("SELECT count(*) FROM expectations").fetchone()[0], 0)

    def test_legacy_model_probes_with_executable_selectors_settle_unchecked(self):
        worker = engine.Engine(self.cfg)
        self.addCleanup(worker.store.con.close)
        for i, probe in enumerate(self.selectors):
            worker.store.add(f"fixture:{i}", "stated", "Test only", [probe], 0, source="agent", now=101)
        with patch.object(engine.P, "run_probe") as run_probe:
            result = worker.check_due(now=102)
        self.assertEqual(result["unchecked"], len(self.selectors))
        run_probe.assert_not_called()
