# GHAADD

GHAADD (GitHub Automatic Asset Downloader Daemon) watches a Gmail folder for GitHub release notifications and downloads the release assets. A CLI daemon (`main.py`), a Tkinter GUI (`main_gui.py`) and an optional read-only web viewer (`viewer/`).

> This file is versioned with the code (project memory for Claude Code and an architecture overview for contributors). Keep personal paths and secrets out of it.

## Docs: read the one you need

This file holds what applies to any task. Details live in `docs/dev/`; read the matching file before working in that area. The files are long, so searching them for the module or feature name is often enough.

| File | Read before working on |
| --- | --- |
| [docs/dev/gui.md](docs/dev/gui.md) | The window, tabs, dialogs, control bar, tray, notifications, theme, tooltips, credentials dialog |
| [docs/dev/daemon.md](docs/dev/daemon.md) | Daemon lifecycle, lock, pause/stop/poll-now, folder limit checks, log files, autostart, shortcuts, CLI |
| [docs/dev/downloads.md](docs/dev/downloads.md) | Mailbox, queue worker, downloader, retries, private repositories, Fetch |
| [docs/dev/data.md](docs/dev/data.md) | `config.json`, `mapping.json`, `state.db`, warnings, stats, backups, forgetting history |
| [docs/dev/viewer.md](docs/dev/viewer.md) | Viewer push, the web viewer, its tokens and Docker files |
| [docs/dev/ci-release.md](docs/dev/ci-release.md) | CI, tags, release notes, the release zip |
| [docs/dev/plans.md](docs/dev/plans.md) | Open work, performance baseline |

**Keeping docs current:** when behaviour changes, edit the matching doc in place so it describes how things work now, including why something is deliberately not done. No dated history, version stamps or "checked on" notes (git and the pull requests have that). Keep this file short: add here only what every task needs.

## Tech stack

- Python 3.11+ (3.11 is the declared minimum; developed on 3.14), SQLite in WAL mode, JSON configs, cross-platform file locks.
- Dependencies: `requests`, `python-dotenv`, `imapclient`, `filelock` (lower bounds in `requirements.txt`). `pystray`, `Pillow` and `tkcalendar` are optional (`requirements-optional.txt`); the app must work without them.
- The version is in `modules/app_info.py` only; do not copy the number elsewhere.
- Monolithic entry points orchestrating small, specific modules in `modules/`.

## Where the code is

| Path (in `modules/` unless it has a folder) | Holds |
| --- | --- |
| `main.py`, `cli_commands.py`, `doctor_checks.py`, `dry_run_mode.py` | Entry point and polling loop, CLI flags, `--doctor`, `--dry-run` |
| `daemon_lock.py`, `daemon_control.py`, `daemon_launcher.py` | Singleton and status file, control channel, detached start |
| `autostart.py`, `shortcuts.py`, `log_files.py` | Start at login, shortcuts, terminal log files |
| `mailbox_listener.py`, `queue_worker.py`, `asset_downloader.py`, `release_fetch.py` | Notifications, job processing, downloads and folder limits, fetch by link |
| `config_manager.py`, `mapping_manager.py`, `env_manager.py`, `connection_tests.py` | `config.json`, `mapping.json`, `.env`, Gmail/GitHub tests |
| `db_manager.py`, `lifecycle_logger.py`, `db_maintenance.py`, `backup_manager.py` | `state.db`, events and warnings, forgetting history, backups |
| `stats.py`, `queue_reports.py`, `repo_report.py`, `perf_report.py` | Reports |
| `main_gui.py` | All Tk widgets |
| `gui_forms.py`, `gui_data.py`, `repo_overview.py`, `status_tabs.py`, `log_tail.py`, `file_cache.py` | Toolkit-independent GUI logic |
| `gui_daemon.py`, `gui_doctor.py`, `gui_instance.py`, `gui_state.py`, `gui_theme.py`, `gui_tooltips.py`, `gui_tray.py`, `gui_viewer.py`, `work_folders.py`, `warning_types.py` | Control bar, dialogs' logic, window, theme, tooltips, tray, folder buttons |
| `viewer_push.py`, `viewer/ghaadd_viewer.py` | Viewer sender; the stdlib-only viewer |
| `app_info.py`, `payload_types.py` | Version, shared types |

## Rules

### Data

- Never touch `state.db` outside `db_manager.py`. Mutating work needs proper connection blocks to avoid lockouts.
- Emails are read and deleted on ingest; all pending state lives in the `job_queue` table.
- Log through `lifecycle_logger` (structured SQL records), not plain-text log files. A new `log_warning` type needs a line in `warning_types.WARNING_TYPES`.
- Never write `mapping.json` directly: use `mapping_manager.update_mapping(mutator)` or the helpers on top of it. The GUI never sets the daemon-owned `last_notification` / `last_finalized` / `last_finalized_file_count`.
- Never write `config.json` directly: use `config_manager.update_config` / `set_config_values`. `.env` is written only by `env_manager`.
- Per-repository settings, such as re-check schedules (`recheck_intervals`), belong in `mapping.json`.

### Processes

- The GUI does not own the daemon. It reads files and `state.db`, talks to the daemon through `daemon_control`, never kills it and never stops it when closing.

### Code

- **Layers:** logic goes in toolkit-independent modules; widgets stay a thin view layer. GUI tooltip texts go in `gui_tooltips.py`.
- **Type annotations:** every function, nested ones and tests included, has a type on each parameter (Pyright `reportMissingParameterType`) and a return type (`tests/test_annotations.py`). `Any` is fine for test fakes and sqlite rows, not for new production code.
- **Comment style:** every module, class and function (nested helpers too) gets a `"""docstring"""`: one imperative summary line, then at most 3-4 lines of why/how/gotchas, 5 lines in total, at most 120 characters wide, no Args/Returns sections. Inside function bodies use `# comments`, never bare strings; longer rationale goes in a `#` comment at the code. Avoid backslashes in docstrings. Exceptions: `@overload` stubs, Protocol methods with a `...` body, and tests.
- **Line endings:** LF everywhere, on Windows too.
- **Editing:** use the Edit/Write tools, not `sed` or heredoc one-liners containing `\n`, quotes or non-ASCII, and re-read the diff of large edits.

### Tests

- Fake GitHub, IMAP, pystray and Tk instead of using the network or real widgets.
- Never touch real files or services. A test that runs `main.run_polling_loop` must patch `main.get_viewer_settings`, and a `ViewerPusher` in a test needs `post=` (`tests/test_test_isolation.py`).

## Verification (end of every change)

Run all three and only then report the work as done; say plainly if any is red or was not run. A change that only touches docs or comments needs none of them.

```sh
python -m unittest discover -s tests -t .
python -m pyright          # must report 0 errors
python -m ruff check .
```

- Add or update tests for new behaviour.
- GUI changes also get a quick real-Tk smoke check against a temporary config/`.env`/mapping, never the real files, because the unit tests do not draw widgets: look for event loops (a `<Configure>` handler that changes its own size), blocked threads and Tk callback exceptions.
- No Pyright exclusions: do not loosen `pyrightconfig.json`; fix the type, or use a one-line `# pyright: ignore[rule]` with a reason.

## Workflow

- Claude works on a branch, never on `main`. For a release it bumps `modules/app_info.py` and writes `GHAADD_RELEASE_NOTES.md` (gitignored), commits, pushes, opens the pull request (`gh`, or `C:\Program Files\GitHub CLI\gh.exe`) and hands over the link.
- The maintainer waits for a green CI, squash-merges and deletes the branch. Claude then pulls `main`, runs `git tag -a vX.Y -F GHAADD_RELEASE_NOTES.md --cleanup=verbatim`, pushes the tag without asking again and deletes the local branch.
- A new file the app needs at run time must be added to the "Build the zip" step of `.github/workflows/release.yml`.
- Commit messages and release notes are Markdown: short imperative subject, body with bullet lists and `code` names.

## Commands

```sh
python main.py                          # daemon
python main_gui.py                      # GUI
python main.py --doctor                 # health check (--json)
python main.py --single --dry-run       # simulate one item
python main.py --single                 # 1 ingest, 1 queue item
python main.py --drain-queue
python main.py --queue-status           # also --queue-report, --queue-report-csv
python main.py --lifecycle-log
python main.py --purge ...              # --purge-age, --purge-oldest, --purge-jobs
python main.py --stats                  # --repo-overview, --perf-report (all read-only)
python main.py --mapping-validate
python main.py --smoke-test
python main.py --pause                  # --resume, --poll-now, --poll-one, --check-folders, --stop
python main.py --log-on                 # --log-off, --push-on, --push-off
python main.py --db-preview             # --db-purge --db-kinds K|all, --db-compact (daemon stopped)
```
