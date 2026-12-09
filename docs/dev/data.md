# Data

config.json, mapping.json, state.db and everything that reports on or maintains them.

## Configuration

- `modules/config_manager.py`: Loads and validates `config.json` (including `terminal_log` settings).
- Writes go through `update_config(mutator)` / `set_config_values({"a.b": v})` (file lock + fresh re-read + atomic write; never write config.json directly).
- The daemon reads config once at startup, so saved changes apply on its next start.

## Mapping

- `modules/mapping_manager.py`: Owns `mapping.json` read/write/validation (`repository`, `folder`, `subfolder`, `destination`, `skiplist`, `recheck_intervals`, `limit`, `limit_folders`, `shared_destination` (true = this repository shares its destination folder on purpose; silences the shared-folder notice of `--mapping-validate`/Doctor once every repository of the group is marked), `sanity_check` (any_tag default / same_tag / off: which earlier release the SANITY_CHECK file-count warning in `queue_worker` compares with; `get_repository_sanity_check_mode`), `last_notification`, `last_finalized`, `last_finalized_file_count` (the release's file count, `job_queue.total_items`, written by `mark_repository_finalized(repo, file_count=)` together with `last_finalized` from `queue_worker._finalize_staged_release_folder(total_items=)`; 0 = not known, a missing/non-positive count never overwrites a known one; daemon-owned like the two before it; shown read-only as "Last finalized file count" in the GUI editor via `repo_overview.format_file_count`, and the Mappings "Files" column stays the live figure of the newest release), `active` (true = download; false = switched off, shown as "Inactive")).
- Key names changed in 2.0 (name/foldername/recheck_intervals_minutes/limit_release_type_folders/last_notification_seen/paused->active inverted): a file with the old names is understood in memory (`_upgrade_legacy_entry`), rewritten with a `mapping.json.v1.bak` backup by `migrate_mapping_file()` (GUI start, `ensure_mapping_file`, first write), and the upgrade waits while a daemon without `mapping_format` (older than 2.0, see `app_info.MAPPING_FORMAT` in the status file) runs.
- `mapping.example.json` shows the format.
- New entries get their `subfolder` and `limit` from `config.json` (`paths.default_subfolder`, default empty = no subfolder ("@GitHub" is the maintainer's personal choice, kept in his config.json); `processing.default_limit`, default 10; `config_manager.get_default_subfolder` / `get_default_repository_limit`, read at the moment the entry is created, Settings dialog fields).
- The GUI must go through this module.

## Writing mapping.json

- All writes to `mapping.json` (daemon, CLI, GUI) go through `mapping_manager.update_mapping(mutator)` (file lock + fresh re-read + atomic write).
- The GUI edits via `update_repository_fields(repo, changes)`, `add_repository(repo, fields)` and `remove_repository(repo)` (all validated; catch `MappingValidationError`) and never sets the daemon-owned `last_notification` / `last_finalized`.
- Never write `mapping.json` directly.

## Renamed GitHub repositories

- **Renamed GitHub repos:** there is no rename operation.
- Add a new entry and remove the old one.
- The `repository` field (`owner/repo`) is the entry's identity and is read-only in the GUI.
- `job_queue.repo` / `lifecycle_events.repo` hold the same string as plain text, so old rows stay valid history.

## Database

- `modules/db_manager.py`: Structural manager for `state.db`.
- Controls the `job_queue` and the `lifecycle_events` logging tables.

## Lifecycle events and warnings

- `modules/lifecycle_logger.py`: Writes queryable, structured event and cycle summary metrics directly to `state.db`.
- Warnings: `log_warning(type, message, repo=, tag=)` fills the `repo`/`tag` columns wherever a warning is about one release or repository (empty = NULL); before 2.17 warnings had them only in the text, so readers keep a fallback for those rows: `status_tabs.find_repo` (the Repository column; a stored repo wins and gets the mapping's spelling, a removed repository keeps its name) and the limit-warning queries `db_manager.purge_limit_warnings_for_repo` / `get_repos_with_limit_warnings` (column first, message prefix only where `repo IS NULL`).
- The CLI's repository filters (`--lifecycle-log`, `--purge`) see new warnings too.
- The message wording was deliberately left unchanged (old rows, CLI/viewer/tray/Copy text show the message alone).
- A notification of an inactive repository (`active: false`) is not queued but is recorded as a `SKIPPED_INACTIVE` event (`log_inactive_skip`; one row per notification, no de-duplication; the release type is in `category`); `db_manager.get_repo_job_summaries` adds `skipped_tag`/`skipped_release_type`/`skipped_at`, and `repo_overview.build_rows` shows the newest one in the Tag/Last check cells as "(P) tag (skipped)" when it is newer than any job (Files "-").
- Unmapped (`status_tabs.unmapped_rows`, tray dot) ignores inactive repositories.
- In the Mappings editor an empty Destination is only a warning (`gui_forms.NO_DESTINATION_WARNING`; files then stay in Completed) and an empty Name (folder) is the only blocking error.

## Statistics

- `modules/stats.py` (the Activity table's Files/Data are everything DOWNLOADED, every build of a reused tag counted (`ACTIVITY_HEADING`); the overview line "Latest per repository: N releases + M pre-releases, files, size" (`report["latest"]`, `latest_per_repository`, `db_manager.get_latest_completed_jobs`) is the newest COMPLETED job of each type per repository, by creation time, sized from its measured folder with `asset_state` as the fallback before 2.4; it ignores the period window; `report["tracked"]` (newest build per TAG from `asset_state`) stays in `--json` only; none of these is what is on disk: GHAADD cannot know that, and a disk scan was declined): the read-only `--stats` figures and the GUI's Stats window: `collect()` reads mapping.json and state.db (`db_manager.get_job_history`, `get_cycle_times`, `get_release_sizes`, `get_folder_counts`) and `build()` turns plain data into the report dict (mapping counts; jobs/polls/files/data per period 24 h/7/30/365 days/lifetime; 30-day daily series; top 10 busiest repositories, top 10 biggest repositories and releases; reliability; history age).
- `format_report()` is the CLI text, `period_rows`/`busiest_rows`/`biggest_rows`/`release_rows`/`summary_lines` feed both the CLI and `main_gui.StatsDialog` (Tools -> Stats; tabs Overview/Busiest/Biggest/Per day; collected in a thread).
- The CLI keeps the top 10 (`build(top=...)`, `None` = all); the dialog collects with `top=None` and a "Show" drop-down (`TOP_CHOICES`: Top 10/25/50/All) on the Busiest and Biggest tabs re-cuts the loaded report with `stats.limited()` without a new query (Copy as text gives what is shown); `list_titles()` words the headings ("Top 10 ..." / "All 143 ...") from `report["totals"]`.
- A Period bar (`PRESETS` + From/To fields; `main_gui.PeriodBar`, shared with the Database window: presets, `texts(days, today)` = `stats.preset_texts` / `db_maintenance.preset_texts`, `on_change`, `select`, `reapply`, `close_calendar` for Escape; typed dates equal to a preset show its name) narrows Busiest, Biggest and Per day to a `stats.DateRange` (`parse_date`, `date_range`, `preset_range`; last day inclusive; `build(date_range=...)` adds a "range" row to the periods; sizes come from the measured folder of each job (`db_manager.get_job_folder_sizes`, passed to `build(job_sizes=...)`, dated by the job, each build its own row in Biggest releases via `MEASURED_MARK` keys): a reused tag such as "latest"/"continuous" has hundreds of jobs but `asset_state` holds only its newest build, so that alone undercounts; a release with no measured job (everything before the folder sizes were recorded) falls back to `asset_state`, dated by its first job or by its newest file (`get_release_sizes` `newest`) when that is later; purged releases only count in All time): the dialog calls `stats.load()` once and `stats.report_from()` on every change.
- The dialog is built withdrawn and shown by `StatsDialog._reveal` only when the data is in (`main_gui.reveal_window`: first mapped off screen beyond the desktop's right edge, laid out there, then moved into place in one step; the first map of a window otherwise lands at the screen corner. Do NOT use `-alpha` for this: Windows 11 still draws the frame of a transparent window, seen as an empty outline in the corner), so it opens once, filled and fitted, with no visible resizing.
- The optional `tkcalendar` (`requirements-optional.txt`; `main_gui.calendar_module()` is None without it) only adds a calendar button beside each date field that opens `DatePicker`, a panel drawn INSIDE the dialog (a `place()`d frame, not a window: a separate pop-up window was first placed by Windows at the screen corner and flickered; the dialog closes it on an outside click, Escape or a second click on the arrow); the typed fields always work.
- The CLI has the same controls: `--stats --stats-top N|all --stats-from YYYY-MM-DD --stats-to YYYY-MM-DD` (`cli_commands._stats_top` / `_stats_date`, listed in `MODIFIER_COMMANDS`; `collect(top=, date_range=)`).
- Data sizes (2.4+): the daemon measures each job's folder when it moves it (Complete and Partial, `queue_worker._record_folder_size`) and stores `job_queue.folder_bytes`/`folder_files`; Stats sums those per job, dated by the job's `created_at`, and `--purge-jobs` first copies them into `job_size_archive` (repo, tag, created_at, bytes, files) so a purge does not lose them.
- Why not `asset_state` alone: it is keyed by release (repo|tag) and keeps only the newest build, so a reused tag ("latest", "continuous", "nightly": hundreds of jobs on one key) undercounts, and `job_queue.downloaded_count`/`skipped_count` are the LAST check's figures (a later re-check overwrites them with 0 downloaded).
- `asset_state` stays only as the fallback for releases with no measured job (everything before 2.4); jobs before 2.4 are deliberately not backfilled.
- Known limit: after a purge the archive keeps sizes but not job counts or status.
- `--json` works with `--stats`.
- Tests: `tests/test_stats.py`.

## Repository overview

- `modules/repo_report.py`: the read-only `--repo-overview [--overview-filter TEXT] [--json]` command: the GUI's Mappings table as an aligned text table or JSON, built from `gui_data.load_repo_table()` (so the CLI and the GUI always agree; lazily imported like `perf_report`) plus `last_finalized` / `last_finalized_file_count` from the mapping entries (None in JSON / "-" in text when not known).
- Tests `tests/test_repo_report.py`, `ReportCommandTests` in `tests/test_cli_dispatch.py`.

## Performance report

- `modules/perf_report.py`: the read-only `--perf-report` diagnostics (sizes, growth, timings of the routine queries and probes; nothing is written).
- `main.py` skips its startup banner when `--json` is given so JSON output stays pure.

## Forgetting history

- `modules/db_maintenance.py`: forget a period of history.
- GUI Settings -> "Database…" (`main_gui.DatabaseDialog`, after Viewer…; the Stats window's `PeriodBar` with its own presets, "Older than N days" = from the beginning to N days ago) and CLI `--db-preview` / `--db-purge --db-kinds K|all` / `--db-compact` with `--db-from` / `--db-to` / `--db-no-backup` (`cli_commands._handle_database_command`).
- A period is `stats.DateRange` (None = everything; a cut-off = open start; a middle period shows `MIDDLE_RANGE_NOTE`: Mappings may show an older release, the sanity check may compare across the gap).
- Kinds (`KINDS`): jobs (finished, by `COALESCE(completed_at, updated_at, created_at)`), skip_details (by `recorded_at`; forced on while jobs is ticked, `effective_selection`), sizes (archive rows + `folder_bytes` on jobs, by `created_at`; unticked, deleted jobs' sizes are archived like `--purge-jobs`), the event groups (`EVENT_GROUPS` + other_events), mapping_dates (`mapping_manager.clear_daemon_dates_between`: Last notification, Last finalized + file count), and asset_state, not tickable, following jobs (releases left without any job, plus job-less releases whose newest file is in the period).
- PENDING jobs and their skip details are never touched; `folder_counts`/`daemon_control` are not history.
- SQL in `db_manager.run_maintenance(execute=False|True)` (one `BEGIN IMMEDIATE` transaction), `get_maintenance_row_bytes` (size estimate: this Python's SQLite has no dbstat, so value lengths scaled to the used pages) and `compact_database` (VACUUM + WAL checkpoint).
- `purge()` refuses while a daemon runs (`DaemonRunningError`), backs up first (a failed backup deletes nothing), compacts, and a dry run only counts.
- Measured on the real 45.8 MB state.db: skip details are about 25 MB of it.
- Tests `tests/test_db_maintenance.py`, `DatabaseCommandTests` in `tests/test_cli_dispatch.py`.

## Backups

- `modules/backup_manager.py`: backups of `state.db` + `config.json` + `mapping.json` (+ `.env` when `backup.include_env`) as one zip `ghaadd_backup_YYYYMMDD_HHMMSS.zip` (written under a `.tmp` name, then renamed; `db_manager.backup_database` = SQLite online backup, the only state.db access).
- `create_backup(settings)` (manual: GUI `main_gui.BackupDialog` via Settings -> "Backup…", own Save/Cancel, "Back up now" in a thread; CLI `--backup`), `is_backup_due` / `run_scheduled_backup` (the daemon: `main.run_backup_check` at start and after every cycle, settings read afresh so no restart; a failure is a `BACKUP` warning), `prune_backups` (`backup.keep_files`), `list_backups`.
- Settings: `backup.*` in config.json (`config_manager.get_backup_settings`, `gui_forms.build_backup_changes`); default ON (daily, keep 14), folder `backups/` beside the app (gitignored).
- No restore command on purpose (documented as unzip over the originals).
- Tests: `tests/test_backup_manager.py`.
