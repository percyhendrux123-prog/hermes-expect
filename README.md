# hermes-expect

A plugin for [Hermes Agent](https://hermes-agent.nousresearch.com) with two parts.

**What it does, in plain words:**

- **Expect** checks that what an agent said it did actually happened. When the agent sends a
  message, pushes code or schedules a job, Expect writes down what the world should look like
  afterwards. Later, a read-only checker looks. If the world matches, nothing happens. If it
  doesn't, you get one note saying what was expected and what was found.
- **The skill-edit gate** protects the agent's own playbook. Hermes agents edit their skills
  (their written procedures) as they learn. The gate watches edits made with `skill_manage`
  and rolls back one that fails a check which passed before: a pinned rule line is gone or has
  lost its never/always/only, a referenced file is missing, or `SKILL.md` grew past the size
  limit. The reason is recorded locally.

Stdlib-only Python for macOS and Linux (CI is set up for 3.11 to 3.13). Expect's probes don't retry
or change the action they check; the plugin does write local evidence and can post a board
comment. Expect is off by default and runs in shadow mode when on. The skill-edit gate is on
once the plugin is enabled in Hermes; it can restore a skill to its pre-edit snapshot, and it
blocks a skill edit it cannot snapshot. Set `"skillgate": false` to turn the gate off. Read
[Known limits](#known-limits) before relying on either part.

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
   the task was done?"), and only if you configure one. The plugin calls no hosted model; the
   judge is whatever command you set.
3. **Stay quiet when it matches.** A match is logged and nothing else happens.
4. **Surprise when it doesn't.** A mismatch, or an unexpected error in a probe, becomes one comment
   on a kanban card: what was expected, what was observed, and the evidence. The same
   surprise again (same check, same observation) is counted, not re-posted.

Some checks cannot give a verdict: a cleaned scratch file, an unverified cron host, or an
unavailable Git read is `unchecked`, not a surprise. Git read errors schedule another check
of the remote, never another push. A missing original file can still match when a sibling
named `-SENT` or `-SENT-…` has the same SHA-256. If the draft was edited before the rename,
an exact `-SENT` sibling can also match as superseded when its modification time is more
than two seconds after the action and `superseded_ok` isn't disabled.

Expect never retries, resends or fixes anything. It only looks.

## What gets a prediction without any agent effort

| Action | Prediction (probes) |
|---|---|
| `write_file` outside scratch/temp | the file exists with the exact content written (a later write that replaced it on purpose is fine) |
| `patch` | the file contains the first line of the new text (200 characters at most) |
| `terminal`: `git push` | the remote branch head equals the local HEAD (`git ls-remote`) |
| `terminal`: `imsg send` / guarded send | every outgoing Messages row since the send is sent (`is_sent=1` and delivered or no error) |
| `terminal`: `netlify deploy --prod` | the production URL answers 200 |
| `terminal`: `hermes cron create/edit/resume`, `cronjob_manage` | the job exists and is enabled (or paused, if that was the action) |
| `kanban_complete` | the card is done and, if you set `axl_checker`, its AXL note checks GREEN (uses the AXL done-gate's own checker) |
| every cron run (polled, local or remote host) | the run's output shows no failure, and any job-specific probe you register passes (for example: the job's own log block for that run has `rc=0` and no traceback) |
| every card completed by any process (polled) | same as `kanban_complete` |

Actions it doesn't recognise get no prediction. Silence, never a guess.

## Probe types

Probe SQL must be a single `SELECT` (or `WITH ... SELECT`). Built-in and owner-configured SQLite probes open
the database `mode=ro` (or `immutable=1` as a fallback). SQLite may use journal or WAL
sidecars in `mode=ro`. For model-selected paths, Expect reads a bounded in-memory snapshot
instead. It requires a stable, sidecar-free rollback-mode database of at most 32 MiB, and
a Python/SQLite build with `Connection.deserialize`.

| Type | Checks |
|---|---|
| `sqlite` | a query result against an expected value (`==`, `!=`, `>=`, `in`, `contains`, `regex`, `truthy`) |
| `imsg_row` | one Messages row (by GUID or row id) left the machine |
| `imsg_since` | every outgoing Messages row in a time window is sent |
| `http` | GET returns a status and optionally contains a string |
| `file` | exists, sha256, contains, modified after; a missing outbox draft can match its `-SENT` sibling by content or as superseded by a later edit |
| `cron_job` | a Hermes cron job exists, is enabled, ran after a time with a given status |
| `cron_output` | one cron run's output file: `loud` if the scheduler recorded a failure, a surprise if a script's output contains a traceback or exception while the run counted as ok; flagged reporters can quote other jobs under `PROBLEMS` |
| `log_block` | a wrapper log of the form `<time> [step ]rc=<n> lines=<m>`: every block for this run has `rc=0` and no forbidden line; no block at all is also a mismatch |
| `process` | a process matching a pattern is (or isn't) running |
| `kanban` | a field on a card |
| `kv_key` | a key exists in a key/value table |
| `git_pushed` | a captured SHA is the tip of the pushed remote ref; if no destination ref was captured, look for that SHA at an advertised ref on the named remote (or any configured remote if none was named) |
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
| `unchecked` | no reliable verdict (e.g. no local model configured or Git remote unavailable) | no |

## Shadow mode

On by default. Everything is logged; surprises go only to one card you name
(`surface_card`), never to the card that owns the action, and nothing else changes. The
`expect` tools are not registered unless `tools` is on, so the agent's tool list stays the
same. Use shadow mode to count false surprises before trusting it.

## Setup

Set `PROFILE_HOME` to the home of the Hermes profile where you want to install Expect.
Run the Hermes commands in that same profile:

    ln -s /path/to/hermes-expect "$PROFILE_HOME/plugins/expect"
    hermes config set plugins.entries.expect.settings.enabled true
    hermes plugins enable expect

Kanban workers and new CLI sessions load it on their next start. Sessions inside an
already-running gateway load it only after a gateway restart.

Then schedule the checker as a no-agent cron job on the same profile, for example every 10
minutes. From the repo directory, run it with the Python environment that can import
Hermes's `hermes_constants`. If starting it outside Hermes, set `HERMES_HOME` to the intended
profile's home for that process.

    python3 -m expect.cli tick        # from the repo directory; prints nothing, exits 0

Its first pass only records where each source is (baseline); history is never flagged.

Settings default to `<profile-home>/plugin-data/expect/settings.json` (see
`examples/settings.example.json`). Both the live plugin and the checker resolve the active
home via Hermes's `get_hermes_home()`; cron metadata/output and the Kanban database
default to that home too. To share a settings override between the plugin and checker,
set `EXPECT_SETTINGS` for both. The plugin's `settings_path` and the checker's `--settings`
(before the subcommand) can override it individually.

Other settings include `surface_card`, `shadow`, `hosts` (SSH target, Python, cron output
dir, per-job probes, optional `jobs_path` on that host), `job_probes` (per local cron job), `fuzzy_command` (argv of a local judge, e.g.
`contrib/mlx_judge.py`), `fuzzy_agent_runs`, `fuzzy_surfaces`, `axl_gate_dir`,
`axl_repo_roots`, `skip_prefixes`, `skip_jobs`, `reporter_jobs`.

`axl_repo_roots` defaults to `["~/dev"]`; an explicit
list replaces these defaults. `reporter_jobs` lists job IDs whose `PROBLEMS` section quotes
other jobs' failures as bullet items or blockquotes. Scope it to the output source: top level
for local jobs, or inside the named host's settings for remote jobs. The scheduler's own
status and unquoted failures are still checked.

### Owner settings for model-stated probes

- `probe_roots`: list of narrowly scoped directories (absolute paths, or `~/…` expanded
  on the checker host). Unset or empty refuses all model-selected paths. This covers
  `sqlite`, `file`, `kv_key`, `cron_output`, `log_block`, and explicit path overrides
  in `cron_job`, `kanban`, `imsg_row`, `imsg_since`, and `fuzzy`. An escape through `..`
  or a symlink is refused after canonicalization. Existing targets must be regular files;
  evidence is read from the opened file without reopening it by name.
  Use `hosts.<name>.probe_roots` for SSH checks; local roots do not authorize remote reads.
  Built-in defaults and owner-configured probes are not subject to this setting. The cron
  arming template scans script text only under the profile's `scripts/` or an allowed root.
  A model-selected file over 32 MiB is not read, a model-selected database query is stopped
  after 10 seconds, and on Python 3.11+ a single value in it is capped (at about 1 MB, or the
  database's own size if larger). A stated probe cannot use the `regex` operator.
- `http_host_allowlist`: default `[]`. Exact ASCII host names or IP literals (no scheme,
  port, brackets, or wildcard; case and trailing DNS dot ignored) that the owner trusts even if DNS returns a
  non-public address. The exception applies on local and configured SSH checkers. All
  guarded requests, including allowlisted ones, must use HTTP(S), connect directly, and
  cannot redirect to a different hostname. This also covers the Netlify terminal template
  because it obtains its URL from tool output. HTTP probes supplied by the owner in
  `job_probes` or an explicit replay fixture retain normal `urllib` behavior.
  Guarded HTTP checks have one time limit (`timeout_s`, at most 30 seconds) across connecting,
  redirects and reading; only the operating system's DNS lookup can outlast it.

SSH checks without path overrides resolve Hermes defaults on the remote host, not the
machine running the checker. If the remote Python cannot import `hermes_constants`, set
`cron_output`, `jobs_path`, and/or `kanban_db` under that `hosts.<name>` entry for the inputs
that host uses (or use explicit job probe paths). Set the remote profile deliberately;
do not assume an SSH session inherits the local Hermes profile.

### Migrating pre-0.3.2 data

Expect does not read or delete the older `~/.hermes/expect/` directory automatically. To
carry its data forward, stop the checker and plugin processes that write it. Back up that
directory and copy its contents (including `settings.json`, `expect.db`, `events.jsonl`,
`outbox.md`, and `skillgate/` if present) to `<profile-home>/plugin-data/expect/` for the
profile that owns the data. Do not overwrite an existing destination or copy a shared
ledger into multiple profiles. Review explicit paths in the copied settings and its
settings overrides before restarting. Keep the original intact.

Counts for any window:

    python3 -m expect.cli report --since-hours 48

## Replay

Feed it recorded actions and it tells you what it would have flagged:

    python3 -m expect.cli replay actions.jsonl --out results.jsonl

Each line is either an explicit expectation (`action_id`, `kind`, `summary`, `probes`,
optional `host` and `label`) or a recorded tool call (`tool`, `args`, `result`, `ts`). Replay
uses a temporary store and never surfaces anything. Explicit probe specs in a replay file
are trusted operator input and can read files or request URLs; don't replay untrusted files.
Keep real replay fixtures out of this repo: they describe real systems.

Historical Git replay requires an explicit `git_pushed` probe with the full `sha` from
action-time evidence and the `remote`/fully qualified `ref` (such as `refs/heads/main`) if
known. A raw tool-call row or an older probe without the SHA is unchecked, rather than
re-reading the current branch as history. Use a full destination ref or `git push --porcelain`
when recording a shorthand refspec whose namespace the standard push output doesn't identify.
For a historical cron output probe, include the `job_id` for `reporter_jobs` to apply, or
set `reporter: true` on the probe if it is known to be a report.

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
  probes; those checks come from templates and owner settings. For stated path probes,
  `probe_roots` checks the canonical path at execution. This is a path policy, not an OS
  sandbox: don't allow directories another actor can rewrite while probes are running, or
  directories containing sensitive files. Probe inputs and output can contain private
  data; don't use secrets in probes.
- **Network and subprocesses.** HTTP probes make GET requests to the named URLs. For model-stated
  and terminal-derived HTTP probes, Expect checks every DNS answer and connects only to a
  validated address, without using proxy settings or following cross-host redirects.
  Loopback, link-local, private, multicast, reserved, metadata and IPv4-mapped IPv6
  addresses are refused unless the owner explicitly allows the host. Git probes run
  local `git` and may contact configured remotes using `git ls-remote`; process probes run `pgrep`.
  Opt-in SSH checks send probe code and inputs to the configured host's Python. An optional local
  judge command receives its input on stdin and is stopped after 300 seconds at most. The plugin starts no persistent background worker;
  run the checker separately if you want scheduled checks. No built-in telemetry or credential store.
- **Writes.** Under `<profile-home>/plugin-data/expect/` by default: `expect.db` stores probes and results,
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
  replace or modify the resolver. If the import or call raises, it searches the active profile's
  skills tree; an explicit `skillgate_roots` bypasses the private resolver. Changes to Hermes's private resolver
  or the cron/Kanban read-only data formats can affect these checks.

## Known limits

**Both parts**

- The agent runs as the same user as the plugin. It can edit the settings, `expect.db` and the
  pin files, run `skillgate unpin`, turn either part off, or move or remove a file to settle
  its check. This records mistakes; it is not a boundary against an agent working around it.
- A settings file that cannot be read is replaced by the defaults for the live plugin (the gate
  stays on, probe folders are empty). The `tick` command fails on it.
- Recording and surfacing are best effort. A hook error or a Hermes hook time limit means no
  record. A notice that can be written neither to the board nor to the outbox is lost; the next
  identical surprise is reported again.

**Expect**

- It checks after the fact and never blocks an action. Actions it does not recognise get no
  prediction, and templates match command text and tool output: a send done by a script the
  patterns don't name gets none, and output that only looks like a send or push can create a
  check that then fails.
- Probes check state at the deadline. Something that went wrong and was then fixed before the
  deadline looks fine.
- Template checks are not limited by `probe_roots`. They run on the checker's machine as the
  checker's user. If the agent's terminal or files live in a container or a remote backend, the
  checker looks at the wrong machine. A relative `write_file` or `patch` path is resolved from
  the checker's working directory.
- With `tools` on, a stated probe can send data in an HTTP URL to any public host, put values
  from files under `probe_roots` or from kanban cards into a notice, and count processes by
  pattern. `probe_roots` does not limit the `process` or `kanban` probes.
- Notices quote probe text, paths and observed values. Treat them as data, not instructions.
- One `tick` has no overall time limit, DNS lookups have none, and two ticks running at once
  are not locked against each other.
- A local 1.7B model (Qwen3-1.7B, 4-bit) did not judge free-text agent reports reliably in
  our own test (it doubted a successful post that mentioned one unconfirmed check, and
  answered "no" to "[SILENT]"). That is why fuzzy-only disagreement is logged and not
  surfaced by default, and why `[SILENT]` and empty reports count as done without asking.
- `git_pushed` contacts the remote from outside the repository, so an SSH command, credential helper
  or proxy set in that repository's own config is not used. A remote that needs one, one that can't be
  reached, one whose address changed after the push, and one on a transport other than a local folder,
  `git`, `http(s)` or `ssh` are reported as unchecked. An SSH `Host` alias or your user-level git
  config works. The push is recorded with a fingerprint of the remote's address, never the address.
- For checks that run on another machine over SSH, a machine that can't be reached is one surprise per
  distinct error, not a health monitor. An SSH
  host on Python older than 3.11 has no cap on the size of a single database value.

**Skill-edit gate**

- It sees `skill_manage`, and `write_file` and `patch` with a full path into a skill folder. A skill
  changed with a relative path, a terminal command, a script, another plugin or an editor is not
  checked. To close that, make the skills folder read-only for the user the agent runs as. `delete` is not gated, and a skill that
  is deleted and created again gets new pins.
- If the version before an edit can't be put back, the tool result and the notice say so and name the
  folders. Two skills with the same folder name have separate pins; the `skillgate` commands on the bare
  name use the one Hermes finds first.
- The rule check reads words, not meaning, and knows a fixed list of English phrases. New text that
  suspends a rule also counts inside a code block or a comment, because the agent reads it there too: an
  example that quotes "Rule 11 is suspended." is rolled back. Code inside a quoted (`>`) block counts as
  visible text. It pins rule-shaped bullets in `SKILL.md`
  (30 at most); rules written as prose or kept in other files are not pinned. New text that takes a
  rule away without naming it or using its words ("payments are exempt", outside a rules section),
  or in another language, is kept. It reads the first 200,000 characters of a file.
- If the check after an edit fails with an error, or Hermes drops the hook for running too
  long, the edit stays and only the Hermes log says so.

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
with sidecars. This is not delivery verification. The standalone Claude and Grok observers
keep their own state and do not expose the Hermes `expect` tool, SSH, or HTTP probes.
Their catalog manifests use an independent release version.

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

- `pre_tool_call` on `skill_manage` (create, patch, edit, write_file, remove_file), and on
  `write_file` and `patch` when the file is inside a skill folder: snapshot each
  named skill to `<profile-home>/plugin-data/expect/skillgate/snapshots/` by default
  (outside the skills tree; last 60 kept). If the snapshot cannot be taken, the edit is blocked.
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
  becomes a `contains` check. A rule moved into a code block or an HTML comment counts as gone. In a
  skill with rule pins, a new sentence in any of its Markdown files that suspends, waives or loosens
  a rule ("rule 3 is optional", "unless urgent") fails `rule_override`; "never skip rule 3" does not.
  Deterministic; no model call. If a pin file cannot be read, the
  edit is judged against pins taken from the pre-edit skill and the file is left as it is.
- Every decision is one line in `skillgate/log.jsonl` (skipped if the disk cannot take it).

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
