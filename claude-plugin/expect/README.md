# Expect for Claude Code

Expect is an observer, not a permission gate. **It never blocks, allows, rewrites, or retries a tool call, and it never sends anything.** It does not run observed Bash commands, write to the observed files, post comments, or use the network. Both hooks return an empty response; Claude Code and any other hooks still make their own permission decisions. Requires Claude Code 2.1.323+ and stdlib Python 3.9+ on macOS or Linux.

## Enable and check

The plugin is off by default. To opt in, enable `axiom-expect` in Claude Code and put this in `${CLAUDE_PLUGIN_DATA}/settings.json`:

```json
{"enabled": true, "shadow": true}
```

Shadow mode is the default when enabled: checks are recorded locally but there is no operator notice. With `"shadow": false`, the first instance of each distinct mismatch also goes to `${CLAUDE_PLUGIN_DATA}/surprises.md`; repeats are counted, not reprinted. Matches never get a notice. Counts are shared across shadow/non-shadow, so switching modes does not replay old gaps. Remove the settings file or set `"enabled": false` to stop both recording and checking. A disabled hook observes nothing: it only checks its configuration, does not read the tool payload, and creates no observer state.

`PreToolUse` timestamps eligible calls and records a receipt with hashes of the call identity and inputs. `PostToolUse` requires a matching session, call ID and same inputs, plus a recognized successful response, before queuing an expectation. Unpaired or rewritten calls, aborted/failed calls, payloads over 2 MiB, and unsupported actions can go unobserved. The hooks are synchronous with a two-second inner budget and three-second host ceilings. Slow or inaccessible local state or an observer launch failure can cause a missed observation, not a permission change.

Checking is outside the hooks. Run the following locally after the settle window (or invoke it from a periodic **local** scheduler with the same two paths):

```sh
CLAUDE_PLUGIN_DATA='/absolute/path/to/this/plugins/data' \
  python3 -I -B '/absolute/path/to/this/plugin/observe.py' tick
```

A tick checks up to 50 due expectations in a 15-second best-effort window. File checks normally start after 30 seconds, then recheck hard gaps up to 120 seconds. Tick does not install a scheduler and prints nothing on success. Only `surprises.md` is the notice channel; a successful tick does not mean every check matched.

## Coverage and data

- Native `Write`: verify resulting file SHA-256. Native `Edit`: verify the first line of the nonblank replacement. These use the public Hermes engine's file supersession semantics (a later write to the same path may satisfy the check). Deletion-only edits are not covered.
- `Bash` / `imsg`: acknowledgment capture only. Expect records the `sent` acknowledgment from a literal foreground `imsg send --chat-id <digits> --text <simple ASCII text> [--json]`. Expansions (including zsh glob qualifiers), other flags, aliases or wrappers expressed in the command text, shell lists, and redirection are out of scope. Expect never executes the command. **Messages readback is `unchecked` on a live Mac:** Expect skips `~/Library/Messages/chat.db` in WAL mode or with `-wal`, `-shm` or `-journal` sidecars and never creates or updates those files. A readable, sidecar-free rollback database can be queried in immutable read-only mode, as in the tests. An acknowledgment is not proof of delivery.
- The Claude adapter does not activate the Hermes skill-edit gate, generic Bash classifier, Git/deploy/HTTP/SSH probes, cron or board polling, fuzzy judge, or Hermes surfacer. It registers no tools, and does not read transcripts. Unsupported calls get no prediction. This is not a complete audit trail or a security boundary.
- Writes are confined to `${CLAUDE_PLUGIN_DATA}`: `observer.lock`, `expect.db` and its SQLite sidecars, `events.jsonl`, and (non-shadow only) `surprises.md`. The ledger stores receipts, probe specs/results and repeat counts. Raw events, command/message text, and full Write content are not retained. Expectation evidence can contain file paths, hashes, chat/message identifiers or counts, and the first line of an Edit replacement. Keep the data directory private; do not attach it to a report. Unmatched receipts and consumed call IDs are pruned after one hour on a subsequent eligible hook; expectations and notices are not automatically pruned. Notice appends are best effort: a storage error after a result is committed can leave the gap only in the ledger.

The `expect/` files here are byte-for-byte copies of the repository's canonical stdlib engine modules. The observer opens its own ledger without waiting on SQLite writers and restricts Messages probes to immutable readback. See the [repository README](https://github.com/percyhendrux123-prog/hermes-expect) for parity tests and native validation commands.
