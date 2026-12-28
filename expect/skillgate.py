"""Skill-edit gate (GUARD-style): a skill edit is kept only if it breaks nothing that passed before.

Flow, per skill_manage call that creates or changes a skill:
  pre_tool_call         snapshot each named skill dir (outside the skills tree)
  transform_tool_result run the skill's check set on the snapshot (before) and the edited dir (after).
                        regressions = checks that passed before and fail now.
                        gains       = checks that failed before and pass now.
                        Any regression -> restore the snapshot, keep the rejected version aside,
                        one card comment naming the broken check, the tool result says rolled back.
                        No regression  -> keep. Every decision is one line in skillgate/log.jsonl.

Pinned rules are strict (GUARD pins mastered rules): gains never buy back a regression.

Check set = built-ins (every skill) + pins (plugin data: skillgate/pins/<skill>.json):
  size_cap      SKILL.md <= 25 KB, or (already over) did not grow      (hygiene rule 2)
  frontmatter   SKILL.md opens with --- and carries name: and description:
  refs_resolve  every references/ templates/ assets/ scripts/ path SKILL.md names exists
  rule          (pin) the rule's marker (never/always/only) and 2 of its 3 anchor words share one line
                (anchors prefer named things: Proper nouns, code, numbers), so a reworded rule passes
  contains      (pin) literal text present in a file of the skill (seeded from Expect matches)

A skill with no pin file is seeded from its pre-edit state on first gated edit, so its rules as
they stand become the pins. Checks are deterministic; no model is called.
"""
import json
import os
import re
import shutil
import tempfile
import time

from .probes import home_path

SIZE_CAP = 25 * 1024
_MARK = {"never": "NEG", "don't": "NEG", "dont": "NEG", "not": "NEG", "no": "NEG", "cannot": "NEG",
         "always": "MUST", "must": "MUST", "only": "ONLY"}
_MARK_RE = {
    "NEG": r"\b(never|don'?t|do not|not|no|cannot|can't|won't)\b",
    "MUST": r"\b(always|must|required?)\b",
    "ONLY": r"\b(only|solely)\b",
}
_RULE_LINE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s.*\b(never|always|must|do not|don'?t|only)\b", re.I)
_RULE_HEAD = re.compile(r"^#{1,4}\s.*\b(hard rules?|rules|never|pitfalls?|non-negotiable|boundar)", re.I)
_REF = re.compile(r"(?<![\w/.~-])((?:references|templates|assets|scripts)/[\w./-]+\.[A-Za-z0-9]+)")
_STOP = set("""this that with from when then than they them their there these those into onto over under
only also each every which while where what your yours have been were will would should could about
after before again just like more most much such some same other another first last make made does
done doing very here skill skills agent agents use used using""".split())
_WORD = re.compile(r"[A-Za-z0-9$][A-Za-z0-9$_.%-]{0,100}[A-Za-z0-9%]|[A-Za-z0-9]")  # bounded: stays linear

_GATED = ("create", "patch", "edit", "write_file", "remove_file")


def _store_path(cfg):
    return os.path.expanduser(cfg.get("store") or home_path("plugin-data", "expect", "expect.db"))


def root(cfg):
    return os.path.expanduser(cfg.get("skillgate_dir") or os.path.join(os.path.dirname(
        _store_path(cfg)), "skillgate"))


def _now_stamp():
    return time.strftime("%Y%m%d-%H%M%S") + "-%03d" % int((time.time() % 1) * 1000)


# ---- which skills a call touches --------------------------------------------------------------

def touched(args):
    """[(name, action)] the call creates or changes; delete is left to the curator (not gated)."""
    args = args or {}
    ops = args.get("operations")
    out = []
    if isinstance(ops, list) and ops:
        for op in ops:
            if isinstance(op, dict) and op.get("name"):
                out.append((str(op["name"]), str(op.get("action") or "")))
            elif isinstance(op, dict) and args.get("name"):
                out.append((str(args["name"]), str(op.get("action") or "")))
    elif args.get("name"):
        out.append((str(args["name"]), str(args.get("action") or "")))
    seen, res = set(), []
    for n, a in out:
        if a in _GATED and n not in seen:
            seen.add(n)
            res.append((n, a))
    return res


def find_skill(name, cfg):
    """Skill dir for name (bare or category/name). Uses Hermes's own resolver when importable."""
    roots = cfg.get("skillgate_roots")
    if not roots:
        try:
            from tools.skill_manager_tool import _find_skill  # Hermes runtime
            hit = _find_skill(name)
            return str(hit["path"]) if hit else None
        except Exception:
            roots = [home_path("skills")]
    base = name.split("/")[-1]
    for r in roots:
        r = os.path.expanduser(r)
        if "/" in name and os.path.isfile(os.path.join(r, name, "SKILL.md")):
            return os.path.join(r, name)
        for dp, dns, fns in os.walk(r):
            dns[:] = [d for d in dns if not d.startswith(".")]
            if os.path.basename(dp) == base and "SKILL.md" in fns:
                return dp
            linked = os.path.join(dp, base)  # os.walk does not enter a linked skill folder
            if os.path.islink(linked) and os.path.isfile(os.path.join(linked, "SKILL.md")):
                return linked
    return None


# ---- checks -----------------------------------------------------------------------------------

def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _words(line):
    return [w.lower() for w in _WORD.findall(line)]


def seed_rules(text, cap=30):
    """Pinned rule checks from a SKILL.md: rule-shaped bullets (never/always/must/only), and every
    bullet under a rules/pitfalls/never heading. Anchors = the rule's marker class + its 3 rarest
    content words in this file, so a reworded rule passes and a deleted one fails."""
    lines = text.splitlines()
    freq = {}
    for ln in lines:
        for w in set(_words(ln)):
            freq[w] = freq.get(w, 0) + 1
    in_rules, picked = False, []
    for i, ln in enumerate(lines):
        if ln.startswith("#"):
            in_rules = bool(_RULE_HEAD.match(ln))
            continue
        bullet = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+", ln)
        if not bullet:
            continue
        if not (_RULE_LINE.match(ln) or in_rules):
            continue
        ws = _words(ln)
        mark = next((_MARK[w] for w in ws if w in _MARK), None)
        cands = [w for w in dict.fromkeys(ws) if (len(w) >= 4 or re.search(r"\d|\$", w))
                 and w not in _STOP and w not in _MARK]
        if len(cands) < 2:
            continue
        special = _specials(ln)
        cands.sort(key=lambda w: (w not in special, freq.get(w, 0), -len(w), ws.index(w)))
        anchors = sorted(cands[:3], key=ws.index)
        picked.append({"id": "rule:" + "-".join(re.sub(r"[^a-z0-9$%]", "", a) for a in anchors)[:60],
                       "type": "rule", "mark": mark, "anchors": anchors, "line": ln.strip()[:160],
                       "source": "hard_rule"})
        if len(picked) >= cap:
            break
    uniq = {}
    for c in picked:
        uniq.setdefault(c["id"], c)
    return list(uniq.values())


def _specials(line):
    """Words that name a thing (Proper nouns past the first word, code spans, digits, $, hyphenated):
    the part of a rule that survives a rewording."""
    out = set()
    for m in re.finditer(r"`([^`]+)`", line):
        out.update(_words(m.group(1)))
    body = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+\S+", "", line)  # drop the bullet and first word
    for w in _WORD.findall(body):
        if w[0].isupper() or re.search(r"\d|\$|-", w):
            out.add(w.lower())
    return out


def _need(n):
    """Anchors that must co-occur: all of 2, else 2 of 3 (a reworded rule keeps most of its words)."""
    return n if n <= 2 else n - 1


def seed_from_expect(skill_dir, store_path):
    """contains-pins from Expect file probes that MATCHED on a file inside this skill."""
    import sqlite3
    out = []
    sd = os.path.realpath(skill_dir)
    try:
        con = sqlite3.connect("file:%s?mode=ro" % os.path.expanduser(store_path), uri=True)
        rows = con.execute("select id, probes from expectations where state='match' and probes like '%/skills/%'"
                           ).fetchall()
        con.close()
    except Exception:
        return out
    for eid, probes in rows:
        for p in json.loads(probes):
            if p.get("type") != "file" or not p.get("contains"):
                continue
            path = os.path.realpath(os.path.expanduser(p["path"]))
            if not path.startswith(sd + os.sep):
                continue
            rel = os.path.relpath(path, sd)
            body = _read(path) or ""
            if p["contains"] in body:  # pin only what still holds
                out.append({"id": "expect:%s" % eid, "type": "contains", "path": rel,
                            "text": p["contains"], "source": "expect_match"})
    return out


def builtins():
    return [{"id": "size_cap", "type": "size_cap", "source": "builtin"},
            {"id": "frontmatter", "type": "frontmatter", "source": "builtin"},
            {"id": "refs_resolve", "type": "refs_resolve", "source": "builtin"}]


def run_check(check, skill_dir, before_size=None):
    """(passed: bool|None, detail). None = not applicable (skill dir missing)."""
    if not skill_dir or not os.path.isdir(skill_dir):
        return None, "no skill dir"
    md = _read(os.path.join(skill_dir, "SKILL.md"))
    t = check["type"]
    if md is None:
        return False, "SKILL.md missing"
    if t == "size_cap":
        n = len(md.encode("utf-8"))
        if n <= SIZE_CAP:
            return True, "%d bytes" % n
        if before_size is not None and before_size > SIZE_CAP and n <= before_size:
            return True, "%d bytes (over cap, not grown)" % n
        return False, "SKILL.md %d bytes > %d cap" % (n, SIZE_CAP)
    if t == "frontmatter":
        m = re.match(r"^---[^\S\n]*\n(.*?)\n---", md, re.S)
        ok = bool(m) and re.search(r"^name:\s*\S", m.group(1), re.M) and re.search(
            r"^description:\s*\S", m.group(1), re.M)
        return bool(ok), "ok" if ok else "frontmatter missing name/description"
    if t == "refs_resolve":
        missing = sorted({r for r in _REF.findall(md) if not os.path.exists(os.path.join(skill_dir, r))
                          and "<" not in r and "*" not in r})
        return (not missing), ("ok" if not missing else "missing: " + ", ".join(missing[:5]))
    if t == "rule":
        pats = [r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(a) for a in check["anchors"]]
        mark = _MARK_RE.get(check.get("mark") or "")
        need = _need(len(pats))
        for ln in md.splitlines():
            if sum(1 for p in pats if re.search(p, ln, re.I)) >= need and (not mark or re.search(mark, ln, re.I)):
                return True, "ok"
        return False, "rule gone: " + check.get("line", " ".join(check["anchors"]))[:120]
    if t == "contains":
        body = _read(os.path.join(skill_dir, check["path"]))
        ok = body is not None and check["text"] in body
        return ok, "ok" if ok else "text gone from " + check["path"]
    return None, "unknown check type"


# ---- pins -------------------------------------------------------------------------------------

def pins_path(cfg, name):
    return os.path.join(root(cfg), "pins", re.sub(r"[^\w.-]", "_", name.split("/")[-1]) + ".json")


def load_pins(cfg, name):
    p = pins_path(cfg, name)
    if not os.path.exists(p):
        return None
    with open(p) as f:
        return json.load(f).get("checks", [])


def save_pins(cfg, name, checks, note=""):
    p = pins_path(cfg, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"skill": name.split("/")[-1], "updated": round(time.time(), 3), "note": note,
                   "checks": checks}, f, indent=1)
    os.replace(tmp, p)
    return p


def current_checks(cfg, skill_dir):
    """The pins this version of a skill would get: only checks that pass on it."""
    md = _read(os.path.join(skill_dir, "SKILL.md")) or ""
    checks = seed_rules(md) + seed_from_expect(skill_dir, _store_path(cfg))
    # pin only checks that pass on the current version: "previously passing" by construction
    return [c for c in checks if run_check(c, skill_dir)[0]]


def seed(cfg, name, skill_dir):
    checks = current_checks(cfg, skill_dir)
    save_pins(cfg, name, checks, note="seeded from %s" % skill_dir)
    _log(cfg, event="seed", skill=name.split("/")[-1], pins=len(checks))
    return checks


def unpin(cfg, name, check_id, reason=""):
    checks = load_pins(cfg, name) or []
    kept = [c for c in checks if c["id"] != check_id]
    if len(kept) == len(checks):
        return False
    save_pins(cfg, name, kept, note="unpinned %s: %s" % (check_id, reason))
    _log(cfg, event="unpin", skill=name.split("/")[-1], check=check_id, reason=reason[:200])
    return True


# ---- gate -------------------------------------------------------------------------------------

def _log(cfg, **row):
    """Best effort: a full disk must not undo or hide a gate decision."""
    path = os.path.join(root(cfg), "log.jsonl")
    row["ts"] = round(time.time(), 3)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps(row, default=str) + "\n")
    except OSError:
        pass


def evaluate(checks, before_dir, after_dir):
    before_md = _read(os.path.join(before_dir, "SKILL.md")) if before_dir else None
    bsize = len(before_md.encode("utf-8")) if before_md is not None else None
    rows = []
    for c in checks:
        b, _ = run_check(c, before_dir, None) if before_dir else (None, "new skill")
        a, detail = run_check(c, after_dir, bsize)
        rows.append({"id": c["id"], "before": b, "after": a, "detail": detail})
    regress = [r for r in rows if r["before"] and r["after"] is False]
    gains = [r for r in rows if r["before"] is False and r["after"]]
    # a new skill has no "before": a failing built-in still fails the gate (size, frontmatter, refs)
    if before_dir is None:
        regress = [r for r in rows if r["after"] is False]
    # size guard is absolute: an edit that ends over the cap and grew fails even if it was already over
    for r in rows:
        if r["id"] == "size_cap" and r["after"] is False and r not in regress:
            regress.append(r)
    return rows, regress, gains


class Gate:
    def __init__(self, cfg, surfacer=None):
        self.cfg = cfg
        self.surfacer = surfacer
        self.pending = {}  # key -> {"snaps": {name: (skill_dir|None, snap_dir|None)}, "t": ts}

    def _key(self, kw):
        return kw.get("tool_call_id") or "anon"

    def pre(self, tool_name, args, **kw):
        if tool_name != "skill_manage":
            return None
        names = touched(args)
        if not names:
            return None
        base = os.path.join(root(self.cfg), "snapshots", _now_stamp() + "-" + re.sub(r"\W", "", self._key(kw))[:24])
        snaps = {}
        for name, action in names:
            sd = find_skill(name, self.cfg)
            snap = None
            if sd and os.path.isdir(sd):
                snap = os.path.join(base, os.path.basename(sd))
                shutil.copytree(sd, snap, symlinks=True)
            snaps[name] = (sd, snap, action)
        self.pending[self._key(kw)] = {"snaps": snaps, "t": time.time(), "base": base}
        return None

    def post(self, tool_name, args, result, **kw):
        """Returns a replacement result string when the edit was rolled back, else None."""
        if tool_name != "skill_manage":
            return None
        st = self.pending.pop(self._key(kw), None)
        if st is None:
            return None
        decisions, rolled = [], []
        for name, (sd, snap, action) in st["snaps"].items():
            after = sd if sd and os.path.isdir(sd) else find_skill(name, self.cfg)
            d = self._decide(name, action, sd, snap, after, kw)
            decisions.append(d)
            if d["regressions"]:
                rolled.append(d)
        if rolled:  # batch edits are atomic: one regression rolls back every skill in the call
            rej = os.path.join(root(self.cfg), "rejected", os.path.basename(st["base"]))
            for d in decisions:
                if d["decision"] in ("kept", "rolled_back"):
                    sd, snap, _ = st["snaps"][d["skill_arg"]]
                    self._restore(d["after_dir"], snap, os.path.join(rej, d["skill"]))
                    d["decision"] = "rolled_back"
                    d["rejected_copy"] = os.path.join(rej, d["skill"])
        for d in decisions:
            d.pop("after_dir", None)
            _log(self.cfg, event="gate", **d)
        self._prune()
        if not rolled:
            return None
        body = self._comment(rolled)
        where = None
        tid = os.environ.get("HERMES_KANBAN_TASK") or self.cfg.get("surface_card")
        if self.surfacer:
            try:
                where = self.surfacer(tid, body)
            except Exception as exc:
                where = "error: %s" % exc
        _log(self.cfg, event="comment", card=tid, where=where)
        broken = ["%s/%s" % (d["skill"], r["id"]) for d in rolled for r in d["regressions"]]
        return json.dumps({"success": False,
                           "error": "skillgate rolled back this skill edit: it broke pinned check(s) "
                                    + ", ".join(broken) + ". The skill is restored to its pre-edit state.",
                           "skillgate": [{k: d[k] for k in ("skill", "decision", "regressions", "gains",
                                                             "rejected_copy") if k in d} for d in decisions],
                           "fix": "Keep the rule in the new text (reworded is fine; its anchor words must stay on one "
                                  "line), shrink SKILL.md under 25 KB, or, if the rule is truly retired, run "
                                  "`python3 -m expect.cli skillgate unpin <skill> <check_id> --reason ...` and redo the edit.",
                           "original_result": _maybe_json(result)})

    def _decide(self, name, action, sd, snap, after, kw):
        skill = os.path.basename(after or sd or name)
        d = {"skill": skill, "skill_arg": name, "action": action, "tool_call_id": kw.get("tool_call_id") or None,
             "task": os.environ.get("HERMES_KANBAN_TASK") or None, "snapshot": snap, "after_dir": after,
             "regressions": [], "gains": []}
        if not after or not os.path.isdir(after):
            d["decision"] = "no_change"
            return d
        if snap and _same_tree(snap, after):
            d["decision"] = "no_change"  # failed, staged for approval, or a no-op
            return d
        try:
            pins = load_pins(self.cfg, name)
            if pins is None:
                pins = seed(self.cfg, name, snap) if snap else []
            checks = builtins() + pins
            rows, regress, gains = evaluate(checks, snap, after)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # Unreadable or unsaveable pins: judge this edit by the pre-edit skill, leave the file alone.
            _log(self.cfg, event="pins_unusable", skill=skill, error=type(exc).__name__)
            checks = builtins() + (current_checks(self.cfg, snap) if snap else [])
            rows, regress, gains = evaluate(checks, snap, after)
        d.update(checks=len(checks), passed_before=sum(1 for r in rows if r["before"]),
                 passed_after=sum(1 for r in rows if r["after"]),
                 regressions=[{"id": r["id"], "detail": r["detail"]} for r in regress],
                 gains=[r["id"] for r in gains],
                 size_before=_size(snap), size_after=_size(after),
                 decision="rolled_back" if regress else "kept")
        if not snap and not regress:  # a new skill: pin its rules as created
            try:
                seed(self.cfg, name, after)
            except OSError as exc:
                _log(self.cfg, event="pins_unusable", skill=skill, error=type(exc).__name__)
        return d

    def _restore(self, after, snap, rejected):
        os.makedirs(os.path.dirname(rejected), exist_ok=True)
        if after:
            after = os.path.realpath(after)  # a linked skill folder is restored where it lives
        staged = None
        try:
            if snap and after:  # copy first: if the copy fails, the skill folder is still there
                staged = tempfile.mkdtemp(prefix=".skillgate-", dir=os.path.dirname(after))
                shutil.copytree(snap, staged, symlinks=True, dirs_exist_ok=True)
            if after and os.path.isdir(after):
                shutil.move(after, rejected)
            if staged:
                os.rename(staged, after)
        finally:
            if staged and os.path.isdir(staged):
                shutil.rmtree(staged, ignore_errors=True)

    def _comment(self, rolled):
        lines = ["**skillgate: skill edit rolled back** (pinned checks are strict)", ""]
        for d in rolled:
            lines.append("- `%s` (%s): broke %s. Gains this edit had: %s. Checks %s/%s passed before, %s after."
                         % (d["skill"], d["action"], ", ".join("`%s` (%s)" % (r["id"], r["detail"])
                                                               for r in d["regressions"]),
                            ", ".join(d["gains"]) or "none", d.get("passed_before"), d.get("checks"),
                            d.get("passed_after")))
        lines += ["", "Restored from snapshot; the rejected version is kept under `%s`."
                  % os.path.join(root(self.cfg), "rejected")]
        return "\n".join(lines)

    def _prune(self, keep=60):
        for sub in ("snapshots",):
            d = os.path.join(root(self.cfg), sub)
            if not os.path.isdir(d):
                continue
            entries = sorted(os.listdir(d))
            for e in entries[:-keep]:
                shutil.rmtree(os.path.join(d, e), ignore_errors=True)
        cut = time.time() - 3600
        for k in [k for k, v in self.pending.items() if v["t"] < cut]:
            self.pending.pop(k, None)


def _size(d):
    md = _read(os.path.join(d, "SKILL.md")) if d else None
    return len(md.encode("utf-8")) if md is not None else None


def _same_tree(a, b):
    import filecmp

    def walk(x, y):
        c = filecmp.dircmp(x, y, ignore=["__pycache__", ".DS_Store"])
        if c.left_only or c.right_only or c.funny_files:
            return False
        _, mism, errs = filecmp.cmpfiles(x, y, c.common_files, shallow=False)
        if mism or errs:
            return False
        return all(walk(os.path.join(x, s), os.path.join(y, s)) for s in c.common_dirs)
    return walk(a, b)


def _maybe_json(result):
    if isinstance(result, str):
        try:
            return json.loads(result)
        except ValueError:
            return result[:2000]
    return result


def stats(cfg, since=None):
    path = os.path.join(root(cfg), "log.jsonl")
    out = {"gated": 0, "kept": 0, "rolled_back": 0, "no_change": 0, "regressions": 0, "gains": 0}
    if not os.path.exists(path):
        return out
    with open(path) as f:
        lines = f.readlines()
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("event") != "gate" or (since and r.get("ts", 0) < since):
            continue
        dec = r.get("decision")
        out[dec] = out.get(dec, 0) + 1
        if dec in ("kept", "rolled_back"):
            out["gated"] += 1
            out["regressions"] += len(r.get("regressions") or [])
            out["gains"] += len(r.get("gains") or [])
    return out
