# Node maintenance in 1.1.0

Sign in as an administrator and select the gear on the dashboard or open `/maintenance`. Refresh the counters with the circular arrow. The version link opens the component checker.

The page shows the log filesystem, database size and session count. Limits cover only session JSONL files. Database history, HLS, Nginx and journald are separate.

- Each session retains the current file and one previous file, 50 MiB each by default. Rotation replaces the previous file even during an active session.
- After 24 hours of uptime and daily thereafter, or after another MiB of writes or rotation, cleanup removes inactive files older than 14 days by modification time. When the total exceeds 1024 MiB, the oldest eligible files go next. Active sessions are protected from cleanup, so the total can temporarily exceed the target.
- For manual cleanup, save the policy and review the file count and bytes before confirming. Refresh if the selection changed. Back up important logs beforehand. Removal is permanent.
- The viewer searches up to 32 MiB from the end of each file. Rare filters can return fewer rows than requested.

Routine HLS output opens are suppressed. Repeated warnings and errors are summarized roughly once per minute after the first occurrence. Verbose mode disables filtering for the selected stream including journal output. Turn it off after diagnostics. Rotation still applies.

Each stream supports disabled, finite and unlimited retries. After a running stream fails, the default is 15 retries at 5, 10, 20, 40 then 60 seconds plus monitoring and startup time. The counter resets after 120 seconds of continuous media progress, on manual start or stop and when the backend restarts. A failed stream with no retries left ends in ERROR. Fix the source and start it manually. A policy change takes effect on the next retry decision. Startup recovery of running sessions is separate.

Follow [UPGRADE.md](UPGRADE.md) between events. Back up the database, configuration, frontend build and any logs you need before installing. Deploy the backend and rebuild the frontend from the same commit. There are no new dependencies or migrations. The backend reads the release from backend/pyproject.toml even on hosts with a legacy APP_VERSION. Run a single backend process per node. The service user needs write access to var. Back up `var/maintenance.json`, which stores node policy and stream policies keyed by UUID. To roll back, restore the previous code and frontend build and restart the backend. Old versions ignore the settings. Rollback cannot recover removed files.

The one-off pre-upgrade script runs as the service user from backend via `.venv/bin/python - < ../deploy/clean-old-sessions.py` when available. It previews removal of regular UUID.jsonl files older than 30 days in the default directory. Use `- --apply` to remove them. Active sessions block deletion.
