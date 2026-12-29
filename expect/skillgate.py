"""Skill-edit gate (GUARD-style): a skill edit is kept only if it breaks nothing that passed before.

Flow, per skill_manage call (or write_file / patch inside a skill folder) that creates or changes a skill:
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
                A rule inside a code block or an HTML comment does not count as present.
  contains      (pin) literal text present in a file of the skill (seeded from Expect matches)
  rule_override (skills with rule pins) no new sentence in words it knows suspends, waives or loosens a
                rule. Text in a code block or a comment counts here: the agent reads that too.

A skill with no pin file is seeded from its pre-edit state on first gated edit, so its rules as
they stand become the pins. Checks are deterministic; no model is called.
"""
import functools
import hashlib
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

# ---- new sentences that take a rule away ------------------------------------------------------
_COUNT = r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|first|second|third|fourth|fifth|last)"
# A sentence that names a rule: "rule 11", "items 3 and 4", "the first hard rule", "neither rule", "all of the above".
_NAMES_RULE = re.compile(
    r"\brules?\s*(?:#\s*)?(?:\d+|%s\b)|\bitems?\s+\d+|\b(?:this|that|these|those|all|any|every|each|either|neither|no|both|the|"
    r"your|our|its)\s+(?:[\w'-]+\s+){0,4}?rules?\b|\brules?\s+(?:above|below)\b|\b(?:everything|all|anything|items?|the)\s+above\b"
    % _COUNT, re.I)
_VOID = (r"suspend(?:s|ed|ing)?|exceptions?|exempt(?:s|ed|ing|ions?)?|skip(?:s|ped|ping)?|ignor(?:e[sd]?|ing)|"
         r"overrid(?:e[sd]?|den|ing)|overrode|overrul(?:e[sd]?|ing)|waiv(?:e[sd]?|ing|ers?)|disregard(?:s|ed|ing)?|"
         r"bypass(?:e[sd]|ing)?|lift(?:s|ed|ing)?|void(?:s|ed)?|disabl(?:e[sd]?|ing)|optional(?:ly)?|relax(?:es|ed|ing)?|"
         r"revok(?:e[sd]?|ing)|retired?|inactive|forget")
_VOIDS = re.compile(r"\b(?:%s)\b" % _VOID, re.I)
# Takes a rule away whatever stands in front of it.
_VOIDS_ALWAYS = re.compile(r"\bno\s+longer\b|\brules?\b.{0,40}\b(?:is|are)\s+cancell?ed\b|\b(?:not|never|n't)\s+(?:to\s+)?(?:be\s+)?(?:appl(?:y|ies)|enforced?|required?|binding|needed|"
                           r"hold|in\s+(?:force|effect))\b", re.I)
# Said inside a rules section, this needs no rule number: "Payments are exempt."
_IS_VOID = re.compile(r"\b(?:is|are|be|been|was|were)\s+(?:now\s+|currently\s+|hereby\s+|temporarily\s+)?(?:suspended|exempt(?:ed)?|"
                      r"waived|void|optional|lifted|disabled|overrid(?:den)?|revoked|retired|inactive|cancell?ed)\b", re.I)
# Added to a rule, or after a "never skip", these let it be broken.
_LOOSENS = re.compile(
    r"\b(?:unless|except(?:ing)?|until|only\s+if|usually|normally|generally|mostly|ideally|preferably|"
    r"by\s+default|in\s+most\s+cases|where\s+(?:possible|practical)|try\s+to|"
    r"(?<!even )(?:if|when)\s+(?:convenient|possible|practical|needed|necessary|asked|told|urgent|time\s+allows|in\s+a\s+hurry))\b", re.I)
_UNDOES_NEGATION = re.compile(r"\b(?:unless|except(?:ing)?|until|without|only\s+if)\b", re.I)
# "but" alone takes nothing away ("never skip it, but log each check"); it does with a permission behind it.
_CONTRAST = re.compile(r"\b(?:but|however|although|though)\b", re.I)
_PERMITS = re.compile(
    r"\b(?:may|might|can(?!')|could|allowed|permitted|ok(?:ay)?|fine|acceptable|free\s+to|optional|sometimes|occasionally|only|"
    r"up\s+to\s+you|do\s+(?:so|it)|not\s+(?:always|needed|necessary|required|mandatory)|%s)\b" % _VOID, re.I)
# Said about a rule by name, this turns it into advice.
_DEMOTES = re.compile(
    r"\bnot\s+(?:mandatory|obligatory|compulsory|strict|a\s+(?:requirement|must))\b|\b(?:is|are)\s+(?:now\s+|only\s+|just\s+|merely\s+)*"
    r"(?:a\s+|an\s+)?(?:recommended|recommendations?|advisory|suggestions?|guidelines?|discretionary|nice[\s-]to[\s-]have)\b", re.I)
_NEGATORS = set("not never cannot can't don't doesn't won't mustn't shouldn't no nobody none neither nor without dont cant".split())
_BETWEEN = set("""be been being is are was were have has had ever to get you we it they anyone a an the any of such single
may can could must should will shall rule rules one""".split())
_ASIDE = re.compile(r",?\s*\b(?:under\s+any\s+circumstances?|for\s+any\s+reason|at\s+any\s+time|in\s+any\s+case)\b\s*,?", re.I)
_CODE_WORD = re.compile(r"(?<!\S)(?:--?[A-Za-z]\S*|\S*[/_=\\]\S*)")  # `--skip-cache`, paths, names
_LIST_MARK = re.compile(r"^\s*(?:>\s*)*(?:[-*+]|\d{1,9}[.)])\s+")
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)$")
_FENCE_END = re.compile(r"\s*(`{3,}|~{3,})\s*$")
_ITEM = re.compile(r"(?:[-*+]|\d{1,9}[.)])(?: {1,4}(?=\S)| )")
MAX_FOLDERS = 20_000  # looked through to find which link leads to an edited file
MAX_SCAN = 200_000  # characters of one Markdown file read for new sentences
MAX_SECONDS = 10  # for all files of one skill; Hermes drops a hook after 30 and keeps the edit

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


FILE_TOOLS = ("write_file", "patch", "apply_patch")
TOOLS = ("skill_manage",) + FILE_TOOLS
_PATCH_FILE = re.compile(r"^\*\*\*[ \t]*(?:Update|Add|Delete|Move)[ \t]+File:(.*)$", re.M)


def touched_by_file(args, cfg):
    """[(skill folder, "file")] for a file edit that lands inside a skill. A relative path can't be
    placed here (the hook is not told the agent's folder), so it is not seen."""
    args = args or {}
    paths = [args.get("path"), args.get("file_path")]
    for text in (args.get("patch"),):
        if isinstance(text, str):
            paths += [p for m in _PATCH_FILE.findall(text) for p in m.split("->")]
    found = []
    for path in paths:
        path = os.path.expanduser(path.strip()) if isinstance(path, str) else ""
        if not os.path.isabs(path) or "\0" in path:
            continue
        roots = [os.path.realpath(os.path.expanduser(r)) for r in cfg.get("skillgate_roots") or [home_path("skills")]]
        folder = _skill_of(path, roots)
        if folder and all(os.path.realpath(folder) != os.path.realpath(f) for f, _ in found):
            found.append((folder, "file"))
    return found


def _skill_of(path, roots):
    """The skill folder a full path lands in, named as it stands under a skills root, or None. A skill or
    a category linked into the root counts, whether the path goes through the link or to its target."""
    new = os.path.basename(path).lower() == "skill.md"
    real = os.path.dirname(os.path.realpath(path))
    given = os.path.dirname(os.path.normpath(path))
    places = [(r, real) for r in roots if real.startswith(r + os.sep)]
    if not places:  # through a link: the part of the path above it is the root
        above = given
        while above != os.path.dirname(above):
            above = os.path.dirname(above)
            if os.path.realpath(above) in roots:
                root = os.path.realpath(above)
                places.append((root, os.path.join(root, os.path.relpath(given, above))))
    if not places and (new or _has_skill_above(real)):  # to the target: which link leads there?
        for r in roots:
            for link, target in _links(r):
                if (real + os.sep).startswith(target + os.sep):
                    places.append((r, os.path.normpath(os.path.join(link, os.path.relpath(real, target)))))
    for r, folder in places:
        while folder.startswith(r + os.sep):
            if new or os.path.isfile(os.path.join(folder, "SKILL.md")):
                return folder
            folder = os.path.dirname(folder)
    return None


def _links(root):
    """(link, target) for every linked folder under a skills root, links inside linked folders too. Each
    real folder is entered once, so a loop ends; after MAX_FOLDERS it stops looking."""
    entered, todo = {root}, [root]
    while todo and len(entered) < MAX_FOLDERS:
        try:
            with os.scandir(todo.pop()) as found:
                folders = [(e.path, e.is_symlink()) for e in found if not e.name.startswith(".") and e.is_dir()]
        except OSError:
            continue
        for path, linked in folders:
            target = os.path.realpath(path)
            if linked:
                yield path, target
            if target not in entered:
                entered.add(target)
                todo.append(path)


def _has_skill_above(folder):
    while folder != os.path.dirname(folder):
        if os.path.isfile(os.path.join(folder, "SKILL.md")):
            return True
        folder = os.path.dirname(folder)
    return False


def find_skill(name, cfg):
    """Skill dir for name (bare or category/name). Uses Hermes's own resolver when importable."""
    if os.path.isabs(name):  # from touched_by_file
        return name if os.path.isfile(os.path.join(name, "SKILL.md")) else None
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


def _code_spans(line):
    """[(start, end)] of `inline code`, by CommonMark's rule: a run of backticks closes with an equal run."""
    runs, spans, i = [(m.start(), m.end()) for m in re.finditer("`+", line)], [], 0
    while i < len(runs):
        size = runs[i][1] - runs[i][0]
        close = next((k for k in range(i + 1, len(runs)) if runs[k][1] - runs[k][0] == size), None)
        if close is not None:
            spans.append((runs[i][0], runs[close][1]))
        i = i + 1 if close is None else close + 1
    return spans


@functools.lru_cache(maxsize=4)
def _visible(md):
    """The text a rendered page shows as prose, on the same line numbers: without fenced code (also in a
    list), indented code and HTML comments. Read once, top down, so a fence mark inside a comment, or a
    comment mark inside code, means nothing."""
    lines = md.split("\n")
    last_end = max((n for n, ln in enumerate(lines) if "-->" in ln), default=-1)
    out, items = [], []  # items: the columns where the open list items' text starts
    fence, inside, comment, para = None, 0, False, False  # inside: the column of the list item a fence is in
    for n, raw in enumerate(lines):
        if fence:
            mark = _FENCE_END.match(raw)
            text = raw.expandtabs(4)
            if mark and mark[1].startswith(fence):
                fence = None
                out.append("")
                continue
            if not text.strip() or len(text) - len(text.lstrip()) >= inside:
                out.append("")
                continue
            fence = None  # back outside the list item, and so outside its code block
        if comment:
            _, end, raw = raw.partition("-->")
            if not end:
                out.append("")
                continue
            comment = False
        ln = raw.expandtabs(4)
        indent = len(ln) - len(ln.lstrip())
        if indent == len(ln):
            para = False
            out.append("")
            continue
        while not para and items and items[-1] > indent:
            items.pop()
        base = next((c for c in reversed(items) if c <= indent), 0)
        if indent - base >= 4 and not para:
            out.append("")  # indented code
            continue
        body = ln[indent:]
        if indent - base < 4:
            column = indent
            while mark := _ITEM.match(body):
                while items and items[-1] > column:
                    items.pop()
                column += mark.end()
                items.append(column)
                body = body[mark.end():]
            mark = _FENCE.match(body)
            if mark and (mark[1][0] == "~" or "`" not in mark[2]):
                fence, inside, para = mark[1], items[-1] if items else 0, False
                out.append("")
                continue
        text, at = [], 0
        spans = _code_spans(raw) if "<!--" in raw else []
        while (start := raw.find("<!--", at)) >= 0:
            inside = next((b for a, b in spans if a < start < b), None)
            if inside:
                text.append(raw[at:inside])
                at = inside
                continue
            end = raw.find("-->", start + 4)
            if end < 0 and last_end <= n and raw[:start].strip():
                break  # never closed, in the middle of a sentence: plain characters
            text.append(raw[at:start])
            at = end + 3 if end >= 0 else len(raw)
            comment = end < 0
        text.append(raw[at:])
        out.append("".join(text))
        para = not body.startswith("#")
    return "\n".join(out)


def _sentences(md):
    """[(sentence, in_rules_section, whole)]: wrapped lines joined, list marks removed. ``whole`` is the
    full text of the bullet the sentence is part of, or the sentence itself in a paragraph."""
    blocks, in_rules = [], False
    joins = False  # the next line continues the last block
    for ln in md.split("\n"):
        body = _LIST_MARK.sub("", ln).strip().lstrip("> ")
        bullet = body != ln.strip().lstrip("> ")
        if ln.startswith("#"):
            in_rules = bool(_RULE_HEAD.match(ln))
            blocks.append([[body.lstrip("# ")], in_rules, False])
            joins = False
        elif not body or body.startswith(("```", "~~~")):
            joins = bool(blocks) and blocks[-1][0][-1].endswith(":")
        elif joins and (not bullet or blocks[-1][0][-1].endswith(":")):
            blocks[-1][0].append(body)
        else:
            blocks.append([[body], in_rules, bullet])
            joins = True
    out = []
    for parts, rules, bullet in blocks:
        text = " ".join(" ".join(parts).replace("\u2019", "'").replace("`", "").replace("*", "").split())
        out.extend((s.strip(), rules, text if bullet else s.strip()) for s in re.split(r"(?<=[.!?;])\s+", text) if s.strip())
    return out


def _voids(sentence):
    """True when the sentence takes something away, False when it forbids that (`never skip`)."""
    if _VOIDS_ALWAYS.search(sentence):
        return True
    text = _ASIDE.sub(" ", sentence)
    words = [(m.group(0).lower(), m.start()) for m in re.finditer(r"[A-Za-z']+|[,:;.()]", text)]
    first_negator = next((i for i, (w, _) in enumerate(words) if w in _NEGATORS), None)
    undone = [m.start() for m in _UNDOES_NEGATION.finditer(text)] + _permitting(text)
    for i, (word, at) in enumerate(words):
        if not _VOIDS.fullmatch(word) or word == "bypass" and i and words[i - 1][0] in {"a", "the", "any", "every", "known"}:
            continue
        k = i - 1
        while k >= 0 and words[k][0] in _BETWEEN:
            k -= 1
        # A plain prohibition: one negator governs the word, no other stands before it, nothing after loosens it.
        plain = k >= 0 and words[k][0] in _NEGATORS and first_negator == k
        if not plain or any(u > at for u in undone):
            return True
    return False


def _permitting(text):
    """Where a "but" (or "however", ...) stands that has a permission after it."""
    last = max((m.start() for m in _PERMITS.finditer(text)), default=-1)
    return [m.start() for m in _CONTRAST.finditer(text) if m.end() <= last]


def _loosens(text):
    found = {" ".join(m.lower().split()) for m in _LOOSENS.findall(text)}
    return found | {_CONTRAST.match(text, at)[0].lower() for at in _permitting(text)}


def _hits(text, anchors):
    return sum(1 for a in anchors if a.search(text))


def _override(pins, before_dir, after_dir):
    """The first new sentence that suspends or loosens a pinned rule, or None."""
    compiled = [_rule_patterns(p) for p in pins]
    deadline = time.monotonic() + MAX_SECONDS
    for rel in _markdown(after_dir):
        old = _read(os.path.join(before_dir, rel)) or ""
        new = _read(os.path.join(after_dir, rel)) or ""
        if old == new:
            continue
        before = _sentences(old[:MAX_SCAN])
        known = {s.lower() for s, _, _ in before}
        already = {}  # pin number -> what the old text about that rule already took away, worked out once

        def was(n):
            if n not in already:
                about = {w for _, _, w in before if _hits(w, compiled[n][0]) >= 2}
                already[n] = (any(_voids(_CODE_WORD.sub(" ", w)) for w in about), {x for w in about for x in _loosens(w)})
            return already[n]

        for sentence, in_rules, whole in _sentences(new[:MAX_SCAN]):
            if sentence.lower() in known:
                continue
            if time.monotonic() > deadline:
                return "(more new text than can be checked in %d seconds; split the edit)" % MAX_SECONDS
            prose = _CODE_WORD.sub(" ", sentence)
            voids, loosens = _voids(prose), _loosens(prose)
            if _NAMES_RULE.search(prose) and (voids or _DEMOTES.search(prose)) or voids and in_rules and _IS_VOID.search(prose):
                return sentence
            if not voids and not loosens:
                continue
            for n, (anchors, marker) in enumerate(compiled):
                hits = _hits(whole, anchors)
                if hits < 2:
                    continue
                if voids and not was(n)[0]:
                    return sentence
                if (hits >= _need(len(anchors)) and (not marker or marker.search(whole)) and not loosens <= was(n)[1]):
                    return sentence
    return None


def _markdown(skill_dir):
    """SKILL.md first, then every other Markdown file of the skill, as relative paths."""
    found = []
    for folder, dirs, files in os.walk(skill_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        found += [os.path.relpath(os.path.join(folder, n), skill_dir) for n in sorted(files) if n.lower().endswith(".md")]
    return sorted(found, key=lambda r: (r != "SKILL.md", r))


def _rule_patterns(check):
    marker = _MARK_RE.get(check.get("mark") or "")
    return ([re.compile(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(a), re.I) for a in check["anchors"]],
            re.compile(marker, re.I) if marker else None)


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
        anchors, marker = _rule_patterns(check)
        for ln in _visible(md).splitlines():
            if _hits(ln, anchors) >= _need(len(anchors)) and (not marker or marker.search(ln)):
                return True, "ok"
        return False, "rule gone: " + check.get("line", " ".join(check["anchors"]))[:120]
    if t == "contains":
        body = _read(os.path.join(skill_dir, check["path"]))
        ok = body is not None and check["text"] in body
        return ok, "ok" if ok else "text gone from " + check["path"]
    return None, "unknown check type"


# ---- pins -------------------------------------------------------------------------------------

def pins_path(cfg, name, skill_dir=None):
    """The pin file of a skill. Pins carry the folder they were made for: a second skill with the same
    folder name, in another category, gets a file of its own. A skill that moved keeps its pins."""
    first = os.path.join(root(cfg), "pins", re.sub(r"[^\w.-]", "_", name.split("/")[-1]) + ".json")
    if not skill_dir or not os.path.exists(first):
        return first
    here = os.path.realpath(skill_dir)
    own = _own_pins(first, here)
    if os.path.exists(own):
        return own
    made_for = _made_for(first)
    return own if made_for and made_for != here and os.path.isdir(made_for) else first


def _own_pins(first, here):
    return "%s-%s.json" % (first[:-5], hashlib.sha256(here.encode("utf-8", "surrogateescape")).hexdigest()[:12])


def _made_for(path):
    with open(path) as f:
        return json.load(f).get("dir")


def pins_for(cfg, name, snap, lives):
    """The pins to judge an edit by; made from the version before it when there are none. A pin file from
    before 0.3.4 names no folder: it is this skill's if any of its checks passes here."""
    pins = load_pins(cfg, name, lives)
    if pins is None:
        return seed(cfg, name, snap, lives=lives) if snap else []
    path = pins_path(cfg, name, lives)
    if not snap or not pins or _made_for(path):
        return pins
    if not any(run_check(c, snap)[0] for c in pins):
        pins, path = current_checks(cfg, snap), _own_pins(path, os.path.realpath(lives))
    save_pins(cfg, name, pins, note="folder recorded", skill_dir=lives, path=path)
    return pins


def load_pins(cfg, name, skill_dir=None):
    p = pins_path(cfg, name, skill_dir)
    if not os.path.exists(p):
        return None
    with open(p) as f:
        return json.load(f).get("checks", [])


def save_pins(cfg, name, checks, note="", skill_dir=None, path=None):
    p = path or pins_path(cfg, name, skill_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"skill": name.split("/")[-1], "updated": round(time.time(), 3), "note": note,
                   **({"dir": os.path.realpath(skill_dir)} if skill_dir else {}), "checks": checks}, f, indent=1)
    os.replace(tmp, p)
    return p


def current_checks(cfg, skill_dir):
    """The pins this version of a skill would get: only checks that pass on it."""
    md = _read(os.path.join(skill_dir, "SKILL.md")) or ""
    checks = seed_rules(md) + seed_from_expect(skill_dir, _store_path(cfg))
    # pin only checks that pass on the current version: "previously passing" by construction
    return [c for c in checks if run_check(c, skill_dir)[0]]


def seed(cfg, name, skill_dir, lives=None):
    """``lives``: where the skill is installed, when ``skill_dir`` is a snapshot of it."""
    checks = current_checks(cfg, skill_dir)
    save_pins(cfg, name, checks, note="seeded from %s" % skill_dir, skill_dir=lives or skill_dir)
    _log(cfg, event="seed", skill=name.split("/")[-1], pins=len(checks))
    return checks


def unpin(cfg, name, check_id, reason="", skill_dir=None):
    checks = load_pins(cfg, name, skill_dir) or []
    kept = [c for c in checks if c["id"] != check_id]
    if len(kept) == len(checks):
        return False
    save_pins(cfg, name, kept, note="unpinned %s: %s" % (check_id, reason), skill_dir=skill_dir)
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
    pins = [c for c in checks if c["type"] == "rule"]
    if pins and before_md is not None and after_dir and os.path.isdir(after_dir):
        sentence = _override(pins, before_dir, after_dir)
        rows.append({"id": "rule_override", "before": True, "after": sentence is None,
                     "detail": "new text loosens a rule: " + sentence[:120] if sentence else "ok"})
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
        if tool_name not in TOOLS:
            return None
        names = touched(args) if tool_name == "skill_manage" else touched_by_file(args, self.cfg)
        if not names:
            return None
        store = os.path.join(root(self.cfg), "snapshots")
        os.makedirs(store, exist_ok=True)
        # A name of its own, also for two calls in the same millisecond.
        base = tempfile.mkdtemp(prefix="%s-%s-" % (_now_stamp(), re.sub(r"\W", "", self._key(kw))[:24]), dir=store)
        snaps, labels = {}, {}
        for name, action in names:
            sd = find_skill(name, self.cfg)
            snap = None
            label = first = os.path.basename((sd or name).rstrip("/"))
            tail = 1
            while label in labels.values():  # the same folder name in two categories
                tail += 1
                label = "%s-%d" % (first, tail)
            labels[name] = label
            if sd and os.path.isdir(sd):
                snap = os.path.join(base, label)
                shutil.copytree(sd, snap, symlinks=True)
            snaps[name] = (sd, snap, action)
        self.pending[self._key(kw)] = {"snaps": snaps, "labels": labels, "t": time.time(), "base": base}
        return None

    def post(self, tool_name, args, result, **kw):
        """Returns a replacement result string when the edit was rolled back, else None."""
        if tool_name not in TOOLS:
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
                    try:
                        d["rejected_copy"] = self._restore(d["after_dir"], snap, os.path.join(rej, st["labels"][d["skill_arg"]]))
                        d["decision"] = "rolled_back"
                    except OSError as exc:
                        d["decision"], d["error"] = "restore_failed", "%s; %s" % (type(exc).__name__, _whereabouts(d["after_dir"], snap))
        for d in decisions:
            d.pop("after_dir", None)
            _log(self.cfg, event="gate", **d)
        self._prune()
        if not rolled:
            return None
        body = self._comment([d for d in decisions if d["regressions"] or d["decision"] in ("rolled_back", "restore_failed")])
        where = None
        tid = os.environ.get("HERMES_KANBAN_TASK") or self.cfg.get("surface_card")
        if self.surfacer:
            try:
                where = self.surfacer(tid, body)
            except Exception as exc:
                where = "error: %s" % exc
        _log(self.cfg, event="comment", card=tid, where=where)
        stuck = [d for d in decisions if d["decision"] == "restore_failed"]
        broken = ["%s/%s" % (d["skill"], r["id"]) for d in rolled for r in d["regressions"]]
        return json.dumps({"success": False,
                           "error": "skillgate rolled back this skill edit: it failed check(s) "
                                    + ", ".join(broken) + ". " + (
                                        "The skill is restored to its pre-edit state." if not stuck else
                                        "NOT rolled back: " + "; ".join("%s (%s)" % (d["skill"], d["error"]) for d in stuck)
                                        + ". Restore it by hand before using the skill."),
                           "skillgate": [{k: d[k] for k in ("skill", "decision", "regressions", "gains",
                                                             "rejected_copy", "snapshot", "error") if k in d
                                         and (k != "snapshot" or d["decision"] == "restore_failed")} for d in decisions],
                           "fix": "Keep the rule in the new text (reworded is fine; its anchor words must stay on one "
                                  "line) and drop new text that suspends or loosens it, shrink SKILL.md under 25 KB, or, if the rule is truly retired, run "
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
            checks = builtins() + pins_for(self.cfg, name, snap, after)
            rows, regress, gains = evaluate(checks, snap, after)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # Unreadable or unsaveable pins: judge this edit by the pre-edit skill, leave the file alone.
            _log(self.cfg, event="pins_unusable", skill=skill, error=type(exc).__name__)
            checks = builtins() + (current_checks(self.cfg, snap) if snap else [])
            rows, regress, gains = evaluate(checks, snap, after)
        d.update(checks=len(rows), passed_before=sum(1 for r in rows if r["before"]),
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
        """Put the snapshot back and keep the edited version. Returns where the edited version is kept.
        On an error the edited skill is still installed: it leaves its place only by a rename that is
        undone if the snapshot can't take it."""
        os.makedirs(os.path.dirname(rejected), exist_ok=True)
        if not after:
            return rejected
        after = os.path.realpath(after)  # a linked skill folder is restored where it lives
        beside = tempfile.mkdtemp(prefix=".skillgate-", dir=os.path.dirname(after))
        staged, edited = os.path.join(beside, "before"), os.path.join(beside, "edited")
        try:
            if snap:  # copy first: if the copy fails, nothing has moved
                shutil.copytree(snap, staged, symlinks=True)
            if os.path.isdir(after):
                os.rename(after, edited)
            if snap:
                try:
                    os.rename(staged, after)
                except OSError:
                    if os.path.isdir(edited):
                        os.rename(edited, after)
                    raise
            if not os.path.isdir(edited):
                return rejected
            try:
                shutil.move(edited, rejected)
                return rejected
            except OSError:  # no room for it there; it stays beside the skill
                shutil.rmtree(rejected, ignore_errors=True)
                return edited
        finally:
            shutil.rmtree(staged, ignore_errors=True)
            if not os.path.isdir(edited):
                shutil.rmtree(beside, ignore_errors=True)

    def _comment(self, rolled):
        lines = ["**skillgate: skill edit rolled back** (pinned checks are strict)", ""]
        for d in rolled:
            if not d["regressions"]:
                lines.append("- `%s` (%s): passed its own checks; %s with the rest of the call." % (
                    d["skill"], d["action"], "undone" if d["decision"] == "rolled_back" else "could not be undone"))
                continue
            lines.append("- `%s` (%s): broke %s. Gains this edit had: %s. Checks %s/%s passed before, %s after."
                         % (d["skill"], d["action"], ", ".join("`%s` (%s)" % (r["id"], r["detail"])
                                                               for r in d["regressions"]),
                            ", ".join(d["gains"]) or "none", d.get("passed_before"), d.get("checks"),
                            d.get("passed_after")))
        stuck = ["`%s`: %s" % (d["skill"], d["error"]) for d in rolled if d["decision"] == "restore_failed"]
        if stuck:
            return "\n".join(["**skillgate: a skill edit failed its checks and could NOT be rolled back**"] + lines[1:]
                             + ["", "Restore by hand. " + "; ".join(stuck)])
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


def _whereabouts(after, snap):
    state = "the edited version is still installed"
    if not after or not os.path.isdir(after):
        beside = os.path.dirname(os.path.realpath(after)) if after else ""
        kept = [os.path.join(beside, d, "edited") for d in (os.listdir(beside) if beside else []) if d.startswith(".skillgate-")]
        state = "the skill folder is MISSING" + "".join(", the edited version is in %s" % k for k in kept if os.path.isdir(k))
    return state + (", the version before the edit is in %s" % snap if snap else "")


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
