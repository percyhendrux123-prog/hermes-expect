# Changelog

## 0.3.3

- Fewer false surprises: cron checks know which host a job runs on, a job that quotes other jobs' failures (`reporter_jobs`) is judged on its own status, a push that cannot reach the remote is checked again instead of reported, and a removed scratch folder reads as cleanup.
- A draft that was edited and renamed to `-SENT` still counts as written. A path chosen by the model never gets this: its check reads that file and nothing beside it.
- `axl_repo_roots` defaults to `["~/dev"]`.

## 0.3.2

- Model-stated probes are limited to the owner's folders and public web addresses. Settings and data live under the active Hermes home.
