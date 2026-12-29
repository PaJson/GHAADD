# Daemon

Process model, control channel, logging, autostart and the CLI.

## Process model

- The GUI does not own the daemon process (the daemon may run as a Windows/Linux service).

## GUI and daemon

- GUI is a read-only monitor plus a `mapping.json` editor; it reads `state.db`/`mapping.json`/`config.json` directly and uses `daemon_lock.is_daemon_running()` / `get_daemon_status()` for the running indicator.

## Idle mode

- Idle mode: the launchers (`daemon_launcher.build_start_command`, the systemd unit, the task, the LaunchAgent) run `main.py --daemon`, which is `--poll` except that `polling.enabled: false` makes the loop idle (`run_polling_loop(idle=True)`, `ControlWatcher.wait(idle=True)`: no countdown, one cycle per Poll now, status key `polling_idle`, control bar text "Polling is off: use Poll now").
- `--poll` and a plain `main.py` keep their old meaning for CLI users (`--poll` always polls; plain = single run when disabled).
- Entries installed before `--daemon` existed keep running `--poll` until reinstalled.

## Start

- Start button: enabled only when no daemon is running; launches `main.py --daemon` fully detached (`modules/daemon_launcher.py`, no console, own process group) so it survives GUI close.
- Its stdout is dropped (the terminal log mirrors it), stderr goes to `ghaadd.daemon.stderr.log` (gitignored) so a crash leaves a trace, and `PYTHONIOENCODING=utf-8` is set.
- `main._configure_output_encoding()` also forces UTF-8/`errors="replace"` on stdout/stderr: a redirected stdout used cp1252 and the first emoji print killed the daemon.
- The GUI reports a GUI-started daemon that exits by itself within 120 s.
- The terminal log file only starts for real run modes (`main()` starts it after the one-shot CLI commands have been handled), and the daemon publishes `log_active` in the status file so the "Terminal log" checkbox shows whether the file really opened (right after a click it shows what was asked for for ~2.5 s; the GUI reports it if the switch did not take).

## Stop

- Stop button: enabled only while a daemon is active; it only writes the graceful `request_stop()` (after a confirm dialog), never kills the process, and the GUI must never stop the daemon on its own close.

## Pause

- Pause: a global pause now exists (`daemon_control.set_paused()`, CLI `--pause`/`--resume`): the countdown freezes and nothing polls until resumed, except that Poll now still works: it runs ONE cycle to the end (`ControlWatcher.forced_while_paused`, `checkpoint` ignores the pause for that cycle; Stop still applies) and the daemon stays paused; cleared on daemon startup.
- It is no longer needed for `mapping.json` safety (writes are locked).
- A per-repo `active` flag (false = switched off) also exists in `mapping.json`.

## Poll now

- Poll now: `daemon_control.request_poll_now()` (CLI `--poll-now`) stores an epoch stamp; the daemon polls when the stamp differs from the last one it handled, then restarts its countdown. Every cycle starts by clearing `next_poll_at` in the status file, so the GUI and the viewer don't keep counting down to the old time while a forced poll runs.
- Pause takes effect at safe boundaries inside a running cycle (`should_pause=watcher.checkpoint` between emails and between jobs; a running job always finishes; leftover work stays PENDING/unread and runs right after resume).
- The daemon only reads the control row (except clearing `paused` at startup) and reports state via the status file.

## Live terminal log switch

- Terminal log switch: `daemon_control.set_log_override(True|False|None)` (CLI `--log-on`/`--log-off`) turns the `.log` mirror on/off in a running polling daemon (None = follow `terminal_log.enabled`).
- Session-only (cleared at daemon startup).
- Each switch-on opens a NEW `.log` file (no earlier output), switch-off closes it; the daemon applies it within ~1 s via `ControlWatcher(on_log_override=...)` and `main.TerminalLog`.
- The GUI toggle just calls `set_log_override`; the log tail follows the newest file.

## Poll one

- `--poll-one` (GUI "Poll one" button, tray "Poll one item") handles one notification and one queue item: `daemon_control.request_single_poll` sets the `single_request` column, `ControlWatcher.wait` returns "single" and `main.run_polling_loop` runs `queue_worker.run_single_cycle`.

## Terminal log settings

- `config.json` `terminal_log.enabled` only manages the stdout mirror, and is the startup default; a running daemon can be switched live.
- `terminal_log.max_file_mb` (default 10, 0 = no rollover) and `terminal_log.keep_files` (default 30, 0 = keep all) bound the log files.
- Rollover creates a newer-named file and never trims in place, so a tailing reader just switches to the newest file.

## Check folders and folder limits

- Check folders: `daemon_control.request_check_folders()` (CLI `--check-folders`, GUI "Check folders" button in the Folder limits tab) stores a stamp like poll-now; `ControlWatcher.wait(on_check_folders=...)` runs `main.run_folder_checks` (destinations present, `check_folder_limits`) once per new stamp without touching the countdown, paused or not.
- `check_folder_limits` and the per-poll `clear_all_resolved_limit_warnings` delete the stored limit warnings of a repository that is back under its limit, has its limit switched off, whose folder cannot be found (destination missing: nothing to count) or that is no longer in mapping.json; a missing-folder warning is raised again by a later check/release if the folder returns and is still over.
- The same checks also run at daemon start and every `destination_check_every_n_polls` polls (0 = no automatic checks).
- One check over all repositories reads mapping.json once and state.db a fixed number of times (`asset_downloader._FolderLimitBatch`: entries passed along, `db_manager.get_release_types_by_repo` once, counts written in one transaction by `db_manager.store_folder_counts`; repositories with no warning on record are not "cleared"): 213 repositories went from 4.1 s to 60 ms.
- After every poll (only while the automatic checks are on) `asset_downloader.check_changed_folder_limits(tracker)` rechecks only the entries whose `LIMIT_SETTING_KEYS` (destination, folder, subfolder, limit, limit_folders) differ from the last full check (`FolderLimitTracker`, one per daemon in `main.run_polling_loop`, shared with `run_folder_checks`; about 1 ms when nothing changed); folders changed by hand still wait for the full check.
- After a release is moved to its destination (finalized, or moved later from Complete), `asset_downloader._refresh_shared_folder_counts` also recounts the other repositories with the same destination folder (matched on the resolved path, not on `shared_destination`), so their Limit cells agree. Counts only, on purpose: their own limit warnings wait for the full check, otherwise one release could raise a warning per sharing repository.
- The Check folders button deliberately always checks every repository (it is cheap now, and a repository with no warning yet can only be found that way).
- Tests `tests/test_folder_limit_batch.py`.

## Singleton lock and status file

- `modules/daemon_lock.py`: Handles singleton execution guarantees via the `filelock` dependency.
- Exposes `is_daemon_running()` / `get_daemon_status()` (running, pid, started_at, paused, next_poll_at, last_forced_poll_handled) for status probes; the daemon publishes poll state with `update_daemon_status()`.

## Control channel

- `modules/daemon_control.py`: Control channel for a running polling daemon, stored in the single-row `daemon_control` table of `state.db` (via `db_manager`).
- Writers (GUI/CLI) use `set_paused()` / `request_poll_now()` / `set_log_override()` / `set_push_override()` / `request_stop()` (graceful stop: the job in progress finishes, then the polling loop exits); the polling loop waits via `ControlWatcher.wait()`.

## Launcher

- `modules/daemon_launcher.py`, `modules/gui_daemon.py`: detached daemon start and the control bar's status/actions (see Process model above).

## Log files

- `modules/log_files.py`: Terminal log files: naming (`YYYYMMDD_HHMMSS[_n].log`), `RollingLogFile` (size rollover at a line boundary, used as the TeeStream's file) and retention pruning.
- Also the place for the GUI log-tail helper's file discovery (`list_log_files`).

## Autostart

- `modules/autostart.py`: start the daemon at login.
- Linux: systemd *user* unit `~/.config/systemd/user/ghaadd.service` (`Restart=on-failure`, so a clean Stop stays stopped; `ExecStart` runs `main.py --poll`); Windows: `--autostart-mode auto` (default) = the task below, falling back to the Run key; `runkey` = per-user Run-key value `GHAADD` running `pythonw main.py --daemon-detached` (no admin, no window, no crash restart); `--autostart-mode task [--task-trigger logon|manual]` = Task Scheduler task `GHAADD` created from generated XML (`task_xml`; runs `pythonw main.py --poll` itself so `RestartOnFailure` works, InteractiveToken = no admin/password; manual = no trigger).
- Uninstall/status cover both.
- `main._ensure_standard_streams()` gives a console-less run real stdout/stderr (stderr -> `ghaadd.daemon.stderr.log`). macOS: LaunchAgent `~/Library/LaunchAgents/com.ghaadd.daemon.plist` (`KeepAlive` `SuccessfulExit: false`; untested on a real Mac).
- The GUI Settings dialog has a "Start the daemon when I log in" checkbox (`autostart.set_autostart`, applied on Save).
- CLI: `--install-autostart`, `--uninstall-autostart`, `--autostart-status`, `--daemon-detached` (starts a detached daemon via `daemon_launcher.start_daemon()` unless one runs).
- Runner/registry/platform are parameters so tests (`tests/test_autostart.py`) never touch the real system.

## Shortcuts

- `modules/shortcuts.py`: `--create-shortcuts` / `--remove-shortcuts` / `--shortcut-dir`.
- Windows: `GHAADD.lnk` (pythonw main_gui.py, icon, AppUserModelID `app_info.APP_USER_MODEL_ID` set through a small PowerShell/C# IPropertyStore helper so Windows names the app GHAADD in notifications and the taskbar) and `GHAADD daemon.lnk` (`main.py --daemon-detached`); `create_shortcuts(options=shortcuts.gui_options(minimized, start_daemon))` appends `--minimized` / `--start-daemon` to the GUI shortcut only (the Settings button passes the boxes as ticked right now, saved or not; CLI `--shortcut-minimized` / `--shortcut-start-daemon`) in the per-user Start menu or `--shortcut-dir`; Linux: `~/.local/share/applications/ghaadd.desktop`.
- The runner is a parameter (tests: `tests/test_shortcuts.py`).

## Entry point

- `main.py`: Core CLI entry point and background daemon lifecycle coordinator.
- Features text-based console logging tees per run.
- Hosts the internal smoke tests (`--smoke-test`).

## CLI commands

- `modules/cli_commands.py`: Argument parsing and dispatch for all CLI flags (queue, purge, report, doctor, lifecycle-log, etc.).

## Doctor checks

- `modules/doctor_checks.py`: Evaluates system variables and environment path validations via the `--doctor` execution flag.

## Dry run

- `modules/dry_run_mode.py`: System-wide modifier (`--dry-run`) providing read-only simulations at critical system write barriers.
