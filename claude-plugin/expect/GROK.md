# Expect on Grok Build (Terminal UI)

On Grok: Expect observes `search_replace` only, using the same local observer, receipt store, engine and tick as the Claude port. The native `PreToolUse` and `PostToolUse` hooks emit no decision and never block or modify a tool call. The pre-hook records a receipt with the host timestamp; the post-hook queues a check only when the same session, call ID and exact inputs have a later, complete `EditsApplied` result for the same path. Stale, malformed, truncated, backgrounded and unsupported events are ignored. An empty old string is a whole-file write and later checks the expected hash; a nonblank replacement with an exact old string uses the existing first-line check, not a proof of every occurrence. File supersession applies only at the original path; a file renamed to a `-SENT` sibling is not matched. The adapter rejects paths outside the reported workspace at observation time, not a filesystem sandbox. Python 3.9+ on macOS or Linux.

## Opt in

In a private `grok-expect/` subdirectory of the plugin's writable `GROK_PLUGIN_DATA`, create `settings.json` containing `{"enabled": true, "shadow": true}`. The observer leaves an unconfigured installation inactive, with no state created. Shadow is the default; set `shadow` to `false` to add local `surprises.md` notices. Use a separate state directory from Claude. The adapter falls back to the legacy root/data environment aliases but still requires its own `grok-expect/` subdirectory, not a symlink to another directory.

Checks run only when you invoke a local tick (or configure your own local scheduler):

```sh
GROK_PLUGIN_DATA='/absolute/path/to/plugin-data' \
  python3 -I -B '/absolute/path/to/plugin-root/grok_observe.py' tick
```

A tick uses a 15-second budget and resolves up to 50 due expectations with the existing file probes. It does not repeat the underlying tool call. Receipts and evidence live in the private state directory (`observer.lock`, `expect.db` and its SQLite sidecars, `events.jsonl`, and optional `surprises.md`). Raw tool events and full write payloads are not saved by the observer; evidence can include file paths, hashes and the first line of an Edit replacement. A miss can be unobserved or unchecked, not necessarily matched. Turn off `enabled` or remove the dedicated settings file to stop.

Grok's native shell output does not provide the separate successful stdout acknowledgment used by the Claude adapter. Grok Expect does not observe shell, sends or Messages, post to Kanban, check cron/HTTP, or enforce the Hermes skill-edit gate. It makes no network or subprocess calls from the engine. The hook launcher starts only the local Python observer. Verify the exact Grok version and active tool preset: other tool names, outputs and clients may be out of scope.
