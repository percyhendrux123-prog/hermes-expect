"""hermes-expect: every consequential action predicts its end state; a cheap read-only
checker compares the world to that prediction at a deadline and surfaces only the gaps.

Hooks: post_tool_call (record an expectation from a built-in template).
Tools: expect (the agent states its own prediction), expect_status (counts).
Checking runs outside the agent loop (`python3 -m expect.cli tick` from a no-agent cron),
so a slow probe never slows a turn. Shadow mode (default) only logs and comments on one card.
"""
import json
import logging
import os

from .expect.engine import Engine, load_config
from .expect.probes import home_path

log = logging.getLogger(__name__)

EXPECT_SCHEMA = {
    "name": "expect",
    "description": ("State what the world should look like if an action you just took worked. "
                    "A read-only checker runs your probes at the deadline and comments on the card only "
                    "if reality differs. Probe types: sqlite {db, query (SELECT only), expect:{op,value}}, "
                    "http {url, status, contains}, file {path, exists, sha256, contains}, cron_job {job_id}, "
                    "process {pattern}, kanban {task_id, field, expect}, kv_key {db, key}, "
                    "fuzzy {question, text} (local model only). Use for actions the built-in templates "
                    "don't cover; never put secrets or message text in a probe."),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": "One line: what you did (no message text, no secrets)."},
            "probes": {"type": "array", "items": {"type": "object"}, "description": "Read-only probe specs."},
            "deadline_s": {"type": "integer", "description": "Seconds from now (or from fire_at) to first check. Default 120."},
            "max_wait_s": {"type": "integer", "description": "Latest check. A failing probe is rechecked until then "
                                                             "before it counts as a surprise (delayed writes). Default = deadline_s."},
            "fire_at": {"type": "number", "description": "Unix time a scheduled action fires; nothing is judged before it."},
            "host": {"type": "string", "description": "Optional configured remote host name for ssh probes."},
        },
        "required": ["action", "probes"],
    },
}

STATUS_SCHEMA = {
    "name": "expect_status",
    "description": "Counts of expectations by state (pending, armed, match, surprise, loud, unchecked) in the last N hours.",
    "parameters": {"type": "object", "properties": {"hours": {"type": "number"}}},
}


GATED_TOOLS = ("skill_manage", "write_file", "patch", "apply_patch")


class Plugin:
    def __init__(self, ctx):
        self.ctx = ctx
        self._engines = {}
        self._gates = {}

    def _cfg(self):
        over = {}
        get = getattr(self.ctx, "get_config", None)
        if callable(get):
            for k in ("enabled", "shadow", "surface_card", "tools", "skillgate", "settings_path"):
                v = get(k, None)
                if v is not None:
                    over[k] = v
        try:
            cfg = load_config(over.get("settings_path"))
        except (OSError, ValueError, TypeError) as exc:
            # A broken settings file must not unload the plugin or switch the gate off.
            log.warning("expect: settings file unusable, using defaults: %s", type(exc).__name__)
            cfg = load_config(os.path.join(os.devnull, "none"))
        cfg.update({k: v for k, v in over.items() if k != "settings_path"})
        env = os.environ.get("EXPECT_ENABLED")
        if env is not None:
            cfg["enabled"] = env.strip().lower() in ("1", "true", "yes", "on")
        return cfg

    def engine(self):
        home = home_path()
        if home not in self._engines:
            self._engines[home] = Engine(self._cfg())
        return self._engines[home]

    def gate(self):
        home = home_path()
        if home not in self._gates:
            from .expect.engine import KanbanSurfacer
            from .expect.skillgate import Gate
            cfg = self._cfg()
            self._gates[home] = Gate(cfg, surfacer=KanbanSurfacer(cfg, allow_board=False))
        return self._gates[home]

    # Skill-edit gate. Independent of `enabled`; off only with "skillgate": false.
    def on_pre_tool_call(self, tool_name=None, args=None, **kw):
        if tool_name not in GATED_TOOLS:
            return None
        try:
            if self._cfg().get("skillgate", True) is False:
                return None
            self.gate().pre(tool_name, args or {}, **kw)
        except Exception as exc:  # no snapshot means no rollback, so refuse the edit
            log.warning("expect.skillgate: snapshot failed: %s", exc)
            return {"action": "block", "message": (
                "skillgate could not take a snapshot of this skill (%s), so the edit was not run. "
                "Fix the cause, or set \"skillgate\": false to edit without the gate." % type(exc).__name__)}
        return None

    def on_transform_tool_result(self, tool_name=None, args=None, result=None, **kw):
        if tool_name not in GATED_TOOLS:
            return None
        try:
            if self._cfg().get("skillgate", True) is False:
                return None
            return self.gate().post(tool_name, args or {}, result, **kw)
        except Exception as exc:
            log.warning("expect.skillgate: gate failed: %s", exc)
            return None

    def on_post_tool_call(self, tool_name=None, args=None, result=None, tool_call_id=None, task_id=None,
                          duration_ms=None, **_):
        try:
            import time
            cfg = self._cfg()
            if not cfg.get("enabled"):
                return None
            if tool_name in ("expect", "expect_status"):
                return None
            now = time.time()
            # Anchor windows on the call's start, not its return.
            started = now - float(duration_ms) / 1000.0 if duration_ms else None
            self.engine().record_tool_call(tool_name, args or {}, result, tool_call_id,
                                           task_id=os.environ.get("HERMES_KANBAN_TASK") or None,
                                           now=now, started_at=started)
        except Exception as exc:  # recording must never break a turn
            log.debug("expect: record failed: %s", exc)
        return None

    def tool_expect(self, args, **_):
        try:
            probes = args.get("probes") or []
            if not isinstance(probes, list) or not probes:
                return json.dumps({"error": "probes must be a non-empty list"})
            eid = self.engine().record_stated(str(args.get("action", ""))[:300], probes,
                                              int(args.get("deadline_s") or 120),
                                              owner_task=os.environ.get("HERMES_KANBAN_TASK") or None,
                                              host=args.get("host"),
                                              max_wait_s=args.get("max_wait_s"), fire_at=args.get("fire_at"))
            return json.dumps({"ok": True, "expectation": eid or "duplicate"})
        except Exception as exc:
            return json.dumps({"error": str(exc)[:200]})

    def tool_status(self, args, **_):
        import time
        hours = float((args or {}).get("hours") or 48)
        return json.dumps(self.engine().store.counts(time.time() - hours * 3600))


def register(ctx):
    p = Plugin(ctx)
    ctx.register_hook("post_tool_call", p.on_post_tool_call)
    ctx.register_hook("pre_tool_call", p.on_pre_tool_call)
    ctx.register_hook("transform_tool_result", p.on_transform_tool_result)
    # Tools are opt-in so shadow mode adds nothing to the agent's tool list.
    if p._cfg().get("tools"):
        ctx.register_tool(name="expect", toolset="expect", schema=EXPECT_SCHEMA, handler=p.tool_expect)
        ctx.register_tool(name="expect_status", toolset="expect", schema=STATUS_SCHEMA, handler=p.tool_status)
