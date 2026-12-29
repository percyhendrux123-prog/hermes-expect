# Changelog

## 0.3.4

- A guarded HTTP check now ends at its time limit even when the server sends its answer a few bytes at a time.
- Model-stated probes have limits: files over 32 MiB are not read, a database query stops after 10 seconds, and the `regex` operator is refused. File content checks need a regular file.
- A long run of blanks or similar text in a command, a cron report or a skill file no longer takes seconds to minutes to scan.
- Skill-edit gate: an edit it cannot snapshot is blocked; a failed restore no longer removes the skill folder, and the result says that the edit is still in place; unreadable pins, a full disk or a broken settings file no longer leave an edit unchecked; linked skill folders are found and restored in place.
- Skill-edit gate: new text that says in known words that a pinned rule is suspended, waived, optional or loosened is rolled back, and so is a rule hidden in a code block or an HTML comment. `write_file` and `patch` inside a skill folder are judged too, through a link as well. A long file is read in one pass. Two skills with the same folder name no longer share a snapshot or pins.
- The push check runs no program that the checked repository names in its own git settings, and gives no verdict when the remote's address changed after the push.
- A notice that could not be written is not counted as already sent.
- Added SECURITY.md, a Known limits section and a test workflow for Linux and macOS. The Claude Code and Grok ports are 0.1.1.

## 0.3.3

- Fewer false surprises: cron checks know which host a job runs on, a job that quotes other jobs' failures (`reporter_jobs`) is judged on its own status, a push that cannot reach the remote is checked again instead of reported, and a removed scratch folder reads as cleanup.
- A draft that was edited and renamed to `-SENT` still counts as written. A check the agent states itself never gets this: it reads that file and nothing beside it.
- `axl_repo_roots` defaults to `["~/dev"]`.

## 0.3.2

- Model-stated probes are limited to the owner's folders and public web addresses. Settings and data live under the active Hermes home.
