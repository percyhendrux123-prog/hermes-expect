"""Command line: tick (scheduler pass), replay (recorded actions), report (counts).

    python3 -m expect.cli tick [--settings FILE]
    python3 -m expect.cli replay ACTIONS.jsonl [--settings FILE] [--out RESULTS.jsonl]
    python3 -m expect.cli report [--since-hours 48]
    python3 -m expect.cli skillgate stats|seed SKILL|pins SKILL|check SKILL|unpin SKILL CHECK_ID --reason TEXT

Replay input, one JSON object per line, either an explicit expectation
    {"action_id", "kind", "summary", "probes": [...], "host"?, "label"?}
or a recorded tool call that the built-in templates turn into expectations
    {"tool", "args", "result"?, "ts", "label"?}
"label" (optional) is carried to the output so a replay can be scored against known truth.
Replay never surfaces anything: surprises are collected in the output only.
"""
import argparse
import json
import os
import sys
import tempfile
import time
from contextlib import closing

from .engine import Engine, load_config, tick


def _replay(args):
    cfg = load_config(args.settings)
    surfaced = []
    with tempfile.TemporaryDirectory(prefix="expect-replay-") as tmp:
        cfg.update(store=os.path.join(tmp, "replay.db"), events=os.path.join(tmp, "events.jsonl"), shadow=True)
        eng = Engine(cfg, surfacer=lambda tid, body: surfaced.append(body) or "replay")
        with closing(eng.store.con), open(args.actions) as actions:
            return _replay_rows(args, eng, actions, surfaced)


def _replay_rows(args, eng, actions, surfaced):
    labels = {}
    n = 0
    for line in actions:
        line = line.strip()
        if not line:
            continue
        a = json.loads(line)
        if "probes" in a:
            # A legacy git probe cannot establish the historical SHA from today's HEAD.
            specs = [{"sha": None, **p} if p.get("type") == "git_pushed" else p for p in a["probes"]]
            eid = eng.store.add(a["action_id"], a.get("kind", "replay"), a.get("summary", a["action_id"]),
                                specs, 0, source="replay", host=a.get("host"), now=a.get("ts"))
            if eid:
                labels[eid] = a.get("label")
                n += 1
        else:
            before = set(r[0] for r in eng.store.con.execute("select id from expectations"))
            eng.record_tool_call(a["tool"], a.get("args") or {}, a.get("result"), a.get("tool_call_id"),
                                 now=a.get("ts"), started_at=a.get("started_ts"), replay=True)
            for (eid,) in eng.store.con.execute("select id from expectations"):
                if eid not in before:
                    labels[eid] = a.get("label")
                    n += 1
    # Replay judges each action once, as at the end of its window (final), against today's world.
    # Armed actions that have not fired yet stay pending (reported as "armed").
    now = time.time()
    eng.store.con.execute("update expectations set deadline=0, max_wait=0, next_check=null"
                          " where fire_at is null or fire_at<=?", (now,))
    eng.store.con.commit()
    stats = eng.check_due(now=now, recheck_unavailable=False)
    rows = []
    for eid, aid, kind, summary, state, results, fire in eng.store.con.execute(
            "select id, action_id, kind, summary, state, results, fire_at from expectations order by created_at, id"):
        if state == "pending" and fire and fire > now:
            state = "armed"
        rows.append({"id": eid, "action_id": aid, "kind": kind, "summary": summary, "state": state,
                     "label": labels.get(eid), "fire_at": fire, "results": json.loads(results or "[]")})
    stats["armed"] = sum(1 for r in rows if r["state"] == "armed")
    out = open(args.out, "w") if args.out else None
    for r in rows:
        if out:
            out.write(json.dumps(r, default=str) + "\n")
    if out:
        out.close()
    print(json.dumps({"actions": n, "stats": stats, "surfaced_notices": len(surfaced)}))
    return 0


def _tick(args):
    eng = Engine(load_config(args.settings))
    found, stats, errors = tick(eng)
    if args.verbose:
        print(json.dumps({"found": found, "stats": stats, "errors": errors}))
    return 0  # shadow mode: never fail the cron, never print (silent cron = no delivery)


def _report(args):
    cfg = load_config(args.settings)
    since = time.time() - args.since_hours * 3600
    actions, probes, by_state, surfaced, held, rechecks = 0, 0, {}, 0, 0, 0
    path = os.path.expanduser(cfg["events"])
    for line in open(path) if os.path.exists(path) else []:
        e = json.loads(line)
        if e.get("ts", 0) < since:
            continue
        if e.get("event") == "checked":
            actions += 1
            by_state[e["state"]] = by_state.get(e["state"], 0) + 1
        elif e.get("event") == "tick":
            probes += e.get("stats", {}).get("probes", 0)
        elif e.get("event") == "surfaced":
            surfaced += 1
        elif e.get("event") == "repeat_held":
            held += 1
        elif e.get("event") == "recheck":
            rechecks += 1
    print(json.dumps({"since_hours": args.since_hours, "actions_checked": actions, "probes_run": probes,
                      "by_state": by_state, "surprises_surfaced": surfaced, "repeats_held": held,
                      "rechecks": rechecks}))
    return 0


def _skillgate(args):
    from . import skillgate as G
    cfg = load_config(args.settings)
    if args.sg == "stats":
        print(json.dumps(G.stats(cfg, time.time() - args.since_hours * 3600 if args.since_hours else None)))
        return 0
    if not args.skill:
        print("skill name required", file=sys.stderr)
        return 2
    d = G.find_skill(args.skill, cfg)
    if args.sg == "seed":
        if not d:
            print("skill not found", file=sys.stderr)
            return 1
        print(json.dumps({"skill": args.skill, "pins": len(G.seed(cfg, args.skill, d)),
                          "file": G.pins_path(cfg, args.skill, d)}))
    elif args.sg == "pins":
        print(json.dumps(G.load_pins(cfg, args.skill, d), indent=1))
    elif args.sg == "check":
        checks = G.builtins() + (G.load_pins(cfg, args.skill, d) or [])
        rows = [dict(id=c["id"], passed=G.run_check(c, d)[0], detail=G.run_check(c, d)[1]) for c in checks]
        print(json.dumps({"skill": args.skill, "dir": d, "passed": sum(1 for r in rows if r["passed"]),
                          "checks": len(rows), "failing": [r for r in rows if not r["passed"]]}, indent=1))
    elif args.sg == "unpin":
        if not args.check_id or not args.reason:
            print("unpin needs CHECK_ID and --reason", file=sys.stderr)
            return 2
        ok = G.unpin(cfg, args.skill, args.check_id, args.reason, d)
        print(json.dumps({"unpinned": ok}))
        return 0 if ok else 1
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="expect")
    ap.add_argument("--settings")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tick")
    t.add_argument("-v", "--verbose", action="store_true")
    r = sub.add_parser("replay")
    r.add_argument("actions")
    r.add_argument("--out")
    rp = sub.add_parser("report")
    rp.add_argument("--since-hours", type=float, default=48)
    sg = sub.add_parser("skillgate")
    sg.add_argument("sg", choices=["stats", "seed", "pins", "check", "unpin"])
    sg.add_argument("skill", nargs="?")
    sg.add_argument("check_id", nargs="?")
    sg.add_argument("--reason", default="")
    sg.add_argument("--since-hours", type=float, default=0)
    args = ap.parse_args(argv)
    return {"tick": _tick, "replay": _replay, "report": _report, "skillgate": _skillgate}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
