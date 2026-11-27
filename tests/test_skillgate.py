"""Skill-edit gate (A687): good edit kept, pinned rule deleted -> rolled back, oversized -> fails."""
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from expect import skillgate as G  # noqa: E402

SKILL = """---
name: demo-skill
description: Use when testing the gate. Keeps rules.
---
# Demo

## Hard rules
- Never complete a live Stripe payment; verify checkout session creation only.
- Always read the PERMISSION-GATE before any send.

## Steps
1. Open the board.
2. Details live in references/detail.md.
"""


class GateTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="skillgate-test-")
        self.skills = os.path.join(self.d, "skills")
        self.sk = os.path.join(self.skills, "ops", "demo-skill")
        os.makedirs(os.path.join(self.sk, "references"))
        self.write(SKILL)
        with open(os.path.join(self.sk, "references", "detail.md"), "w") as f:
            f.write("detail\n")
        self.cfg = {"skillgate_dir": os.path.join(self.d, "sg"), "skillgate_roots": [self.skills],
                    "store": os.path.join(self.d, "none.db"), "surface_card": "t_test"}
        self.comments = []
        self.gate = G.Gate(self.cfg, surfacer=lambda tid, body: self.comments.append((tid, body)) or "card:" + tid)
        os.environ.pop("HERMES_KANBAN_TASK", None)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def write(self, text, path="SKILL.md"):
        with open(os.path.join(self.sk, path), "w") as f:
            f.write(text)

    def read(self):
        with open(os.path.join(self.sk, "SKILL.md")) as f:
            return f.read()

    def edit(self, new_text, call="c1", args=None):
        args = args or {"action": "patch", "name": "demo-skill", "old_string": "x", "new_string": "y"}
        self.gate.pre("skill_manage", args, tool_call_id=call)
        self.write(new_text)
        return self.gate.post("skill_manage", args, json.dumps({"success": True}), tool_call_id=call)

    def log(self):
        with open(os.path.join(self.cfg["skillgate_dir"], "log.jsonl")) as f:
            return [json.loads(x) for x in f if '"gate"' in x]

    def test_seed_pins_hard_rules(self):
        pins = G.seed(self.cfg, "demo-skill", self.sk)
        self.assertEqual(len([p for p in pins if p["type"] == "rule"]), 2)
        self.assertTrue(all(G.run_check(p, self.sk)[0] for p in pins))

    def test_good_edit_kept(self):
        out = self.edit(SKILL.replace("2. Details", "2. Check the card.\n3. Details"))
        self.assertIsNone(out)
        self.assertIn("Check the card", self.read())
        row = self.log()[-1]
        self.assertEqual(row["decision"], "kept")
        self.assertEqual(row["regressions"], [])
        self.assertEqual(self.comments, [])

    def test_reworded_rule_kept(self):
        out = self.edit(SKILL.replace("Never complete a live Stripe payment; verify checkout session creation only.",
                                      "Never finish a live Stripe payment yourself; only confirm the checkout session."))
        self.assertIsNone(out, out)
        self.assertEqual(self.log()[-1]["decision"], "kept")

    def test_deleting_pinned_rule_rolled_back(self):
        out = self.edit(SKILL.replace("- Never complete a live Stripe payment; verify checkout session creation only.\n", ""))
        res = json.loads(out)
        self.assertFalse(res["success"])
        self.assertIn("rule:", res["error"])
        self.assertEqual(self.read(), SKILL)  # restored
        row = self.log()[-1]
        self.assertEqual(row["decision"], "rolled_back")
        self.assertTrue(os.path.exists(os.path.join(row["rejected_copy"], "SKILL.md")))
        self.assertEqual(len(self.comments), 1)
        self.assertEqual(self.comments[0][0], "t_test")
        self.assertIn("rule gone", self.comments[0][1])

    def test_rule_flip_rolled_back(self):
        out = self.edit(SKILL.replace("Never complete a live Stripe payment", "Complete the live Stripe payment"))
        self.assertIsNotNone(out)
        self.assertEqual(self.read(), SKILL)

    def test_oversized_edit_fails(self):
        out = self.edit(SKILL + "\n" + ("filler line for size. " * 1300))
        res = json.loads(out)
        self.assertIn("size_cap", res["error"])
        self.assertEqual(self.read(), SKILL)

    def test_already_over_cap_shrinking_kept(self):
        big = SKILL + "\n" + ("filler line for size. " * 1300)
        self.write(big)
        out = self.edit(big[:-200])
        self.assertIsNone(out)
        self.assertEqual(self.log()[-1]["decision"], "kept")

    def test_broken_reference_and_gain(self):
        # removing the referenced file is a regression of refs_resolve
        args = {"action": "remove_file", "name": "demo-skill", "file_path": "references/detail.md"}
        self.gate.pre("skill_manage", args, tool_call_id="r1")
        os.remove(os.path.join(self.sk, "references", "detail.md"))
        out = self.gate.post("skill_manage", args, "{}", tool_call_id="r1")
        self.assertIn("refs_resolve", json.loads(out)["error"])
        self.assertTrue(os.path.exists(os.path.join(self.sk, "references", "detail.md")))

    def test_gain_counted(self):
        self.write(SKILL.replace("references/detail.md", "references/missing.md"))
        G.seed(self.cfg, "demo-skill", self.sk)
        out = self.edit(SKILL)  # fixes the dangling link
        self.assertIsNone(out)
        self.assertEqual(self.log()[-1]["gains"], ["refs_resolve"])

    def test_no_change_when_staged(self):
        args = {"action": "patch", "name": "demo-skill"}
        self.gate.pre("skill_manage", args, tool_call_id="s1")
        out = self.gate.post("skill_manage", args, '{"staged": true}', tool_call_id="s1")
        self.assertIsNone(out)
        self.assertEqual(self.log()[-1]["decision"], "no_change")

    def test_new_skill_without_frontmatter_rejected(self):
        args = {"action": "create", "name": "fresh", "content": "no frontmatter"}
        self.gate.pre("skill_manage", args, tool_call_id="n1")
        nd = os.path.join(self.skills, "fresh")
        os.makedirs(nd)
        with open(os.path.join(nd, "SKILL.md"), "w") as f:
            f.write("no frontmatter\n")
        out = self.gate.post("skill_manage", args, "{}", tool_call_id="n1")
        self.assertIn("frontmatter", json.loads(out)["error"])
        self.assertFalse(os.path.exists(nd))

    def test_new_skill_good_kept_and_pinned(self):
        args = {"action": "create", "name": "fresh2"}
        self.gate.pre("skill_manage", args, tool_call_id="n2")
        nd = os.path.join(self.skills, "fresh2")
        os.makedirs(nd)
        with open(os.path.join(nd, "SKILL.md"), "w") as f:
            f.write(SKILL.replace("demo-skill", "fresh2").replace("2. Details live in references/detail.md.", ""))
        self.assertIsNone(self.gate.post("skill_manage", args, "{}", tool_call_id="n2"))
        self.assertTrue(G.load_pins(self.cfg, "fresh2"))

    def test_batch_rolls_back_all(self):
        other = os.path.join(self.skills, "other")
        os.makedirs(other)
        with open(os.path.join(other, "SKILL.md"), "w") as f:
            f.write(SKILL.replace("demo-skill", "other"))
        args = {"operations": [{"action": "patch", "name": "other"}, {"action": "patch", "name": "demo-skill"}]}
        self.gate.pre("skill_manage", args, tool_call_id="b1")
        with open(os.path.join(other, "SKILL.md"), "a") as f:
            f.write("- a fine new line\n")
        self.write(SKILL.replace("- Always read the PERMISSION-GATE before any send.\n", ""))
        out = self.gate.post("skill_manage", args, "{}", tool_call_id="b1")
        self.assertIsNotNone(out)
        self.assertEqual(self.read(), SKILL)
        with open(os.path.join(other, "SKILL.md")) as f:
            self.assertNotIn("a fine new line", f.read())
        self.assertEqual({r["decision"] for r in self.log()}, {"rolled_back"})

    def test_unpin_allows_retiring_rule(self):
        pins = G.seed(self.cfg, "demo-skill", self.sk)
        rid = [p["id"] for p in pins if "Stripe" in p.get("line", "")][0]
        self.assertTrue(G.unpin(self.cfg, "demo-skill", rid, "retired by the owner"))
        out = self.edit(SKILL.replace("- Never complete a live Stripe payment; verify checkout session creation only.\n", ""))
        self.assertIsNone(out)

    def test_delete_not_gated_and_other_tools_ignored(self):
        self.assertIsNone(self.gate.pre("skill_manage", {"action": "delete", "name": "demo-skill"}, tool_call_id="d"))
        self.assertEqual(self.gate.pending, {})
        self.assertIsNone(self.gate.post("write_file", {}, "{}", tool_call_id="d"))

    def test_stats(self):
        self.edit(SKILL + "\n- ok line\n", call="a")
        self.edit(SKILL.replace("- Always read the PERMISSION-GATE before any send.\n", ""), call="b")
        s = G.stats(self.cfg)
        self.assertEqual((s["gated"], s["kept"], s["rolled_back"]), (2, 1, 1))


class PluginHookTest(unittest.TestCase):
    def test_register_wires_gate_hooks(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("hermes_expect_pkg", os.path.join(ROOT, "__init__.py"),
                                                      submodule_search_locations=[ROOT])
        mod = importlib.util.module_from_spec(spec)
        sys.modules["hermes_expect_pkg"] = mod
        spec.loader.exec_module(mod)
        hooks = {}

        class Ctx:
            def register_hook(self, name, fn):
                hooks[name] = fn

            def register_tool(self, **kw):
                pass

            def get_config(self, k, d=None):
                return False if k == "tools" else None
        mod.register(Ctx())
        self.assertIn("pre_tool_call", hooks)
        self.assertIn("transform_tool_result", hooks)
        self.assertIsNone(hooks["transform_tool_result"](tool_name="terminal", args={}, result="x"))


if __name__ == "__main__":
    unittest.main()
