# hermes-expect

A plugin for [Hermes Agent](https://hermes-agent.nousresearch.com) with two parts.

**What it does, in plain words:**

- **Expect** checks that what an agent said it did actually happened. When the agent sends a
  message, pushes code or schedules a job, Expect writes down what the world should look like
  afterwards. Later, a read-only checker looks. If the world matches, nothing happens. If it
  doesn't, you get one note saying what was expected and what was found.
- **The skill-edit gate** protects the agent's own playbook. Hermes agents edit their skills
  (their written procedures) as they learn. The gate keeps an edit only if it breaks no check
  that passed before the edit. An edit that deletes or flips an established rule, or pushes a
  skill over the size limit, is rolled back and the reason is recorded locally.

Stdlib-only Python. Expect's probes don't retry or change the action they check; the plugin
does write local evidence and can post a board comment. Expect is off by default and runs
in shadow mode when on. The skill-edit gate is on once the plugin is enabled in Hermes and
can restore a skill to its pre-edit snapshot. Set `"skillgate": false` to turn the gate off.

## Numbers so far

Real counts from one production install, not a benchmark:

- 61 unit tests, all passing.
- Message-send checks: shadow mode raised 15 false flags. After the settle-window fix in
  0.2.0, a replay of the same 15 commands raises 0: the 2 real sends now match exactly, and
  the 13 that were only reads of the send script no longer predict anything.
- Skill-edit gate, first live run: 2 real skill edits gated, 1 kept,
  1 rolled back (a deliberate test edit that deleted a pinned rule; the skill was restored
  byte for byte).

## Credit

The skill-edit gate is inspired by GUARD (arXiv 2611.23476, Zhang, Kang et al.): an edit to an
agent's own playbook is promoted only when it causes no regression, and mastered rules are
pinned. This is a production take on that idea for Hermes skills, not a reproduction of the
paper or its results.

# Expect

Every action predicts what the world should look like if it worked. A cheap, read-only
checker looks at the world at a deadline and speaks up only when the two differ.
A failure becomes a surprise by default, instead of something you have to go looking for.

Most checks ask the action "did you say it worked?". Expect asks the world "does it look
right?". A text can return "sent" and never leave the phone. A cron job can finish "ok" after
one of its steps crashed. A plugin can load fine and never write the record it exists to
write. In each case the action reported success and the world disagreed.

## How it works, in four steps

1. **Predict.** When a consequential action runs, Expect records an expectation: what was
   done, a list of probes (concrete, read-only checks), and a deadline.
   Most predictions come from built-in templates, so the agent spends no extra tokens.
   For anything the templates don't cover, the agent can state its own prediction with the
   `expect` tool.
2. **Check.** A scheduler pass (`python3 -m expect.cli tick`, run from a no-agent cron job)
   runs every probe whose deadline has passed. Deterministic probes run first and cost
   nothing. A small **local** model is used only for fuzzy questions ("does this report say
   the task was done?"), and only if you configure one. No hosted model is ever called.
3. **Stay quiet when it matches.** A match is logged and nothing else happens.
4. **Surprise when it doesn't.** A mismatch, or a probe that can't run, becomes one comment
   on a kanban card: what was expected, what was observed, and the evidence. The same
   surprise again (same check, same observation) is counted, not re-posted.

Expect never retries, resends or fixes anything. It only looks.

## What gets a prediction without any agent effort

| Action | Prediction (probes) |
|---|---|
| `write_file` outside scratch/temp | the file exists with the exact content written (a later write that replaced it on purpose is fine) |
| `patch` | the file contains the new text |
| `terminal`: `git push` | the remote branch head equals the local HEAD (`git ls-remote`) |
| `terminal`: `imsg send` / guarded send | every outgoing Messages row since the send is sent (`is_sent=1` and delivered or no error) |
| `terminal`: `netlify deploy --prod` | the production URL answers 200 |
| `terminal`: `hermes cron create/edit/resume`, `cronjob_manage` | the job exists and is enabled (or paused, if that was the action) |
| `kanban_complete` | the card is done, and its AXL note checks GREEN (uses the AXL done-gate's own checker, if installed) |
| every cron run (polled, local or remote host) | the run's output shows no failure, and any job-specific probe you register passes (for example: the job's own log block for that run has `rc=0` and no traceback) |
| every card completed by any process (polled) | same as `kanban_complete` |

Actions it doesn't recognise get no prediction. Silence, never a guess.

## Probe types

All probes are read-only. SQLite is opened `mode=ro` (or `immutable=1` when a file refuses
`mode=ro`), and probe SQL must be a single `SELECT`.

| Type | Checks |
|---|---|
| `sqlite` | a query result against an expected value (`==`, `!=`, `>=`, `in`, `contains`, `regex`, `truthy`) |
| `imsg_row` | one Messages row (by GUID or row id) left the machine |
| `imsg_since` | every outgoing Messages row in a time window is sent |
| `http` | GET returns a status and optionally contains a string |
| `file` | exists, sha256, contains, modified after |
| `cron_job` | a Hermes cron job exists, is enabled, ran after a time with a given status |
| `cron_output` | one cron run's output file: `loud` if the scheduler already recorded a failure, a surprise if a script's output contains a traceback or exception while the run counted as ok |
| `log_block` | a wrapper log of the form `<time> [step ]rc=<n> lines=<m>`: every block for this run has `rc=0` and no forbidden line; no block at all is also a mismatch |
| `process` | a process matching a pattern is (or isn't) running |
| `kanban` | a field on a card |
| `kv_key` | a key exists in a key/value table |
| `git_pushed` | local HEAD is on the remote |
| `axl` | an AXL/1 note checks GREEN with the AXL done-gate's checker |
| `fuzzy` | a yes/no question about a text, answered by a local model command |

A probe with `"host": "<name>"` runs on that machine over ssh: Expect sends this repo's own
`expect/probes.py` (stdlib only, no writes) to `python3 -` there and reads back the results.
Nothing is installed on the remote machine.

## States

| State | Meaning | Surfaced? |
|---|---|---|
| `match` | the world looks as predicted | no |
| `surprise` | a deterministic probe disagreed, or a probe couldn't run | once per distinct surprise |
| `loud` | the action already reported its own failure (e.g. cron says "script failed") | no, it was already reported |
| `fuzzy_flag` | only the local model disagreed | no (logged), unless `fuzzy_surfaces` is on |
| `unchecked` | could not be judged on purpose (e.g. no local model configured) | no |

## Shadow mode

On by default. Everything is logged; surprises go only to one card you name
(`surface_card`), never to the card that owns the action, and nothing else changes. The
`expect` tools are not registered unless `tools` is on, so the agent's tool list stays the
same. Use shadow mode to count false surprises before trusting it.

## Setup

    ln -s /path/to/hermes-expect ~/.hermes/plugins/expect
    hermes config set plugins.entries.expect.settings.enabled true
    hermes plugins enable expect

Kanban workers and new CLI sessions load it on their next start. Sessions inside an
already-running gateway load it only after a gateway restart.

Then schedule the checker as a no-agent cron job that runs every 10 minutes:

    python3 -m expect.cli tick        # from the repo directory; prints nothing, exits 0

Its first pass only records where each source is (baseline); history is never flagged.

Settings live in `~/.hermes/expect/settings.json` (see `examples/settings.example.json`):
`surface_card`, `shadow`, `hosts` (ssh target, python, cron output dir, per-job probes),
`job_probes` (per local cron job), `fuzzy_command` (argv of a local judge, e.g.
`contrib/mlx_judge.py`), `fuzzy_agent_runs`, `fuzzy_surfaces`, `axl_gate_dir`,
`axl_repo_roots`, `skip_prefixes`, `skip_jobs`.

Counts for any window:

    python3 -m expect.cli report --since-hours 48

## Replay

Feed it recorded actions and it tells you what it would have flagged:

    python3 -m expect.cli replay actions.jsonl --out results.jsonl

Each line is either an explicit expectation (`action_id`, `kind`, `summary`, `probes`,
optional `host` and `label`) or a recorded tool call (`tool`, `args`, `result`, `ts`). Replay
uses a temporary store and never surfaces anything. Keep replay fixtures out of this repo:
they describe real systems.

## How it fits with neighbouring plugins

- **AXL done-gate** (a separate plugin, not in this repo) refuses a card completion whose note doesn't check GREEN. Expect reuses
  its checker as the `axl` probe instead of re-implementing it, and also checks completions
  made by processes the gate doesn't see.
- **Front desk** decides how to tell a person. Expect only decides *that* something is
  worth telling. In shadow mode it writes to one card; a later version can hand surprises to
  the front desk.
- **Repeat-pause** holds identical cron notices after the first one. Expect does the same
  for surprises: one comment per distinct surprise; repeats are only counted.

## Disclosures

- **Reads and probes.** Reads settings, probe-named files and read-only SQLite databases
  (including Messages metadata and the Kanban database), Hermes cron metadata and output, and
  the skills it checks. The separate AXL checker, if configured, executes a local Python module
  you point it at. Model-stated probes cannot choose an executable judge or use AXL and Git
  probes; those checks come from templates and owner settings. Probe inputs and output can
  contain private data; don't use secrets in probes.
- **Network and subprocesses.** HTTP probes make GET requests to the named URLs. Git probes run
  local `git` and may contact configured remotes using `git ls-remote`; process probes run `pgrep`.
  Opt-in SSH checks send probe code and inputs to the configured host's Python. An optional local
  judge command receives its input on stdin. The plugin starts no persistent background worker;
  run the checker separately if you want scheduled checks. No built-in telemetry or credential store.
- **Writes.** Under `~/.hermes/expect/` by default: `expect.db` stores probes and results,
  `events.jsonl` logs checks, and `outbox.md` holds notices not posted to Kanban. Probe data and
  notices can include evidence excerpts; patch probes retain the first line of new text. The gate
  records decisions and pins and copies skills to snapshot/rejected directories. On regression it
  restores the pre-edit skill and can change the tool result to report the rollback.
- **Board comments.** The live skill gate writes only a local notice; it does not dispatch a
  board tool, spawn Hermes, or write the board database. Only the separately scheduled checker
  uses the documented `hermes kanban comment` CLI (argv, no shell, 60-second timeout), falling
  back to the local outbox on failure. It does not set a comment author.
- **Rule 9 compatibility note.** `expect/skillgate.py` imports the private
  `tools.skill_manager_tool._find_skill` to resolve the same skill Hermes edits. It does not
  replace or modify the resolver. If the import or call raises, it searches the local skills tree;
  an explicit `skillgate_roots` bypasses the private resolver. Changes to Hermes's private resolver
  or the cron/Kanban read-only data formats can affect these checks.

## Not covered

- A local 1.7B model (Qwen3-1.7B, 4-bit) did not judge free-text agent reports reliably in
  our own test (it doubted a successful post that mentioned one unconfirmed check, and
  answered "no" to "[SILENT]"). That is why fuzzy-only disagreement is logged and not
  surfaced by default, and why `[SILENT]` and empty reports count as done without asking.
- Templates are pattern-based. A send done by a script the patterns don't name gets no
  prediction unless the agent states one or a per-job probe is registered.
- Probes check state at the deadline. Something that went wrong and was then fixed before
  the deadline looks fine.
- An unreachable remote host is one surprise per distinct error, not a health monitor.

## Tests

    python3 -m unittest discover -s tests

Stdlib only. The tests build their own SQLite files and logs in a temp directory and never
touch a real Messages database, board or cron store.

## Claude Code port (`axiom-expect`)

The standalone [`claude-plugin/expect`](claude-plugin/expect/) directory is the catalog
`git-subdir` root. Expect is off by default and uses shadow mode when first enabled. It
never blocks, allows, rewrites, retries, or sends. See the [plugin README](claude-plugin/expect/README.md)
for setup, coverage, and what the observer retains.
For Claude Code, `imsg` coverage is acknowledgment capture only.
Messages readback is `unchecked` on a live Mac: Expect skips WAL databases and databases
with sidecars. This is not delivery verification. The Hermes plugin and its skill gate
behave as before.

## Grok Build port (`axiom-expect`)

The same directory contains an opt-in local observer for `search_replace`. It shares the
Claude port's receipt and probe code, but uses separate state. It does not check sends or
enforce skill edits. See [Grok setup and coverage](claude-plugin/expect/GROK.md).

### Port verification

```sh
python3 -W error::ResourceWarning -m unittest discover -s tests -p 'test_*_expect.py'
claude plugin validate --strict ./claude-plugin/expect
claude plugin validate --strict --profile directory ./claude-plugin/expect
```

The Python tests run hook launch commands from detached copies with synthetic inputs and
state. Native validation requires the Claude CLI; never send a real message to test the port.
If a canonical module or the license changes, refresh the vendored copies:

```sh
for file in __init__.py engine.py probes.py store.py templates.py; do
  cp "expect/$file" "claude-plugin/expect/expect/$file"
done
cp LICENSE claude-plugin/expect/LICENSE
```

# Skill-edit gate

A skill edit is kept only if it breaks nothing that passed before (after GUARD, see Credit above).

- `pre_tool_call` on `skill_manage` (create, patch, edit, write_file, remove_file): snapshot each
  named skill to `~/.hermes/expect/skillgate/snapshots/` (outside the skills tree; last 60 kept).
- `transform_tool_result`: run the check set on the snapshot and on the edited skill.
  A check that passed before and fails now is a **regression**; failed before and passes now is a
  **gain**. Any regression restores the snapshot (a batch call is rolled back as a whole), moves the
  rejected version to `skillgate/rejected/`, records the broken check in `outbox.md`, and the
  tool result says `success: false`.
  Gains never buy back a regression. Staged, failed or no-op calls log `no_change`. `delete` is
  not gated (the curator owns it).
- Check set: built-ins `size_cap` (SKILL.md over 25 KB fails unless it was already over and did not
  grow), `frontmatter`, `refs_resolve` (named references/ templates/ assets/ scripts/ files exist),
  plus pins in `skillgate/pins/<skill>.json`. Pins are seeded from the pre-edit skill on its first
  gated edit: each rule-shaped bullet (never/always/must/only, or any bullet under a rules/pitfalls
  heading) becomes a `rule` check (its marker plus 2 of 3 anchor words on one line, so rewording
  passes and deletion or a flipped rule fails), and each Expect `match` on a file in the skill
  becomes a `contains` check. Deterministic; no model call.
- Every decision is one line in `skillgate/log.jsonl`.

```
python3 -m expect.cli skillgate stats [--since-hours N]
python3 -m expect.cli skillgate check SKILL      # run the set on the skill as it is now
python3 -m expect.cli skillgate pins SKILL
python3 -m expect.cli skillgate seed SKILL       # re-seed from the current version
python3 -m expect.cli skillgate unpin SKILL CHECK_ID --reason "retired by the owner"
```

Off switch: `"skillgate": false` in `settings.json`. Independent of `enabled`.

## License

MIT

Built by Axiom.
