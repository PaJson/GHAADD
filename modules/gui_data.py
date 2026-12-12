"""Read-only data loading for the GUI's Mappings table.

One call gathers mapping.json, the per-repo job summary from state.db and the
global recheck default, and returns display rows plus the raw entries (for the
edit form). The GUI never opens state.db itself.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from modules import config_manager, daemon_lock, db_manager, mapping_manager, repo_overview, status_tabs
from modules.file_cache import StatCache, file_signature


@dataclass
class RepoTable:
    """Everything the Mappings table needs: display rows, the raw mapping entries, default recheck and any db error."""
    rows: list[repo_overview.RepoRow] = field(default_factory=list)
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)  # keyed by owner/repo as stored
    default_recheck: list[int] = field(default_factory=list)
    db_error: Optional[str] = None  # set when job data could not be read (rows then show no runtime info)


def _recheck_step_count(entry: Mapping[str, Any], default_count: int) -> int:
    """Number of recheck steps for a repo: its own list when set, else the global default."""
    own = entry.get("recheck_intervals")
    if isinstance(own, list):
        valid = {int(v) for v in own if isinstance(v, int) and not isinstance(v, bool) and v > 0}
        if valid:
            return len(valid)
    return default_count


def _load_summaries() -> dict[str, Any]:
    """Read the per-repository job summaries from state.db (own short-lived connection)."""
    connection = db_manager.open_database()
    try:
        return db_manager.get_repo_job_summaries(connection)
    finally:
        connection.close()


def _load_limit_warned() -> frozenset[str]:
    """Read the set of repositories that have a stored folder-limit warning."""
    connection = db_manager.open_database()
    try:
        return frozenset(db_manager.get_repos_with_limit_warnings(connection))
    finally:
        connection.close()


def _load_folder_counts() -> dict[str, dict[str, Any]]:
    """Read the folder counts the daemon stored for each repository."""
    connection = db_manager.open_database()
    try:
        return db_manager.get_folder_counts(connection)
    finally:
        connection.close()


def _state_db_files() -> list[str]:
    """List state.db and its -wal file: the files whose change means new data."""
    path = db_manager.get_state_db_path()
    return [path, f"{path}-wal"]  # in WAL mode the daemon's commits land in the -wal file first


# The queue summary (the costly part of a refresh) only changes when the daemon writes to
# state.db, so it is recomputed only when the db or its WAL file changed (or after 30 s as a
# safety net). Rows are still rebuilt every time: Queued vs Waiting depends on the clock.
_summaries_cache: StatCache[dict[str, Any]] = StatCache(_state_db_files, _load_summaries, max_age=30.0)

_limit_cache: StatCache[frozenset[str]] = StatCache(_state_db_files, _load_limit_warned, max_age=30.0)
_counts_cache: StatCache[dict[str, dict[str, Any]]] = StatCache(_state_db_files, _load_folder_counts, max_age=30.0)


@dataclass(frozen=True)
class _PendingJob:
    """A pending job's due time plus the due times of its later re-check steps (for the queue figures)."""
    next_check: float  # when this job is due
    later_steps: tuple[float, ...]  # when the re-check steps AFTER this poll's step are due (created_at + interval)


def _load_pending_jobs() -> list[_PendingJob]:
    """Every pending job with the times of its remaining re-check steps, oldest check time first."""
    connection = db_manager.open_database()
    try:
        rows = db_manager.get_pending_jobs(connection)
    finally:
        connection.close()
    intervals_by_repo: dict[str, list[int]] = {}
    jobs = []
    for row in rows:
        repo = row["repo"]
        if repo not in intervals_by_repo:
            intervals_by_repo[repo] = mapping_manager.get_repository_recheck_intervals_minutes(repo)
        intervals = intervals_by_repo[repo]
        created = float(row["created_at"])
        # Processing a job at attempt N runs step N and schedules step N+1 at created_at + interval[N]; from attempt
        # len(intervals) on, the processing is the last one and nothing follows.
        later = tuple(created + minutes * 60 for minutes in intervals[int(row["attempt_count"]):])
        jobs.append(_PendingJob(float(row["next_check_time"]), later))
    jobs.sort(key=lambda job: job.next_check)
    return jobs


# One load per change of state.db (and at most 30 s old, which also picks up a changed mapping.json); what is due
# and what is behind depends on the clock, so that is worked out per call.
_pending_cache: StatCache[list[_PendingJob]] = StatCache(_state_db_files, _load_pending_jobs, max_age=30.0)


@dataclass(frozen=True)
class QueueCounts:
    """Queue figures for the footer: pending, due, behind and the polls needed to catch up."""
    pending: int  # jobs waiting in the queue
    due: int  # of those, the ones whose check time has come (the next poll processes every one of them, once)
    behind: int = 0  # of the due ones: after this poll's step the next step is already past too, so they are due again
    catch_up_polls: int = 0  # polls until no due job is behind any more (0 when nothing is due)


def load_queue_counts(now: Optional[float] = None) -> QueueCounts:
    """Count the pending jobs, those due now (what "Processing N due queue job(s)" reports) and those lagging behind."""
    now = time.time() if now is None else now
    jobs = _pending_cache.get()
    due = [job for job in jobs if job.next_check <= now]
    behind = sum(1 for job in due if job.later_steps and job.later_steps[0] <= now)
    # a job with k steps already past takes k + 1 polls: one for the step it is on and one for each missed step
    catch_up = max((sum(1 for step in job.later_steps if step <= now) + 1 for job in due), default=0)
    return QueueCounts(pending=len(jobs), due=len(due), behind=behind, catch_up_polls=catch_up)


def queue_text(counts: Optional[QueueCounts]) -> str:
    """The footer's queue text; empty when the counts are unknown."""
    if counts is None:
        return ""
    if counts.pending == 0:
        return "Queue: nothing pending"
    later = counts.pending - counts.due
    behind = f" ({counts.behind} behind schedule)" if counts.behind else ""
    return f"Queue: {counts.due} due now{behind}, {later} due later"


def queue_tip(counts: Optional[QueueCounts], base: str) -> str:
    """The hover text: the general explanation (`base`), plus what "behind schedule" means right now."""
    if counts is None or not counts.behind:
        return base
    polls = counts.catch_up_polls
    return (
        f"{base}\n\n"
        f"{counts.behind} of the {counts.due} due jobs are behind schedule: their next re-check time has already "
        "passed as well, so after this poll's step they are due again straight away. Every poll gives each due job "
        f"one step, so the last of them needs {polls} poll{'s' if polls != 1 else ''} to catch up."
    )


def load_repo_table(now: Optional[float] = None) -> RepoTable:
    """Load rows for the Mappings table, most recently worked-on repository first."""
    now = time.time() if now is None else now
    mapping = mapping_manager.load_mapping()
    default_recheck = config_manager.get_recheck_intervals_minutes()

    summaries: dict[str, Any] = {}
    db_error: Optional[str] = None
    try:
        summaries = _summaries_cache.get()
    except Exception as exc:  # a locked/corrupt db must not blank the mapping list
        db_error = f"state.db unavailable: {exc}"

    limit_warned: frozenset[str] = frozenset()
    try:
        limit_warned = _limit_cache.get()
    except Exception:  # only the warning marker is lost
        pass

    folder_counts: dict[str, dict[str, Any]] = {}
    try:
        folder_counts = _counts_cache.get()
    except Exception:  # the counts are optional decoration
        pass

    running_repo: Optional[str] = None
    try:
        current_job = daemon_lock.get_daemon_status()["current_job"]
        running_repo = current_job.get("repo") if isinstance(current_job, dict) else None
    except Exception:  # a status hiccup must not blank the mapping list
        pass

    entries = {str(e.get("repository") or "").strip(): e for e in mapping["repositories"] if e.get("repository")}
    rows = repo_overview.build_rows(
        list(entries.values()),
        summaries,
        now,
        lambda entry: _recheck_step_count(entry, len(default_recheck)),
        running_repo=running_repo,
        limit_warned=limit_warned,
        folder_counts=folder_counts,
    )
    return RepoTable(rows=rows, entries=entries, default_recheck=default_recheck, db_error=db_error)


def load_settings_form() -> dict[str, Any]:
    """Current config.json values as the strings/bool the Settings dialog shows.

    The download dir is shown as written in config.json (not the normalized
    "D:\\" form) so saving an untouched dialog does not rewrite it.
    """
    config = config_manager.load_config()
    polling = config_manager.get_polling_settings(config)
    terminal_log = config_manager.get_terminal_log_settings(config)
    paths = config.get("paths")
    raw_dir = paths.get("default_download_dir") if isinstance(paths, dict) else None
    download_dir = raw_dir if isinstance(raw_dir, str) and raw_dir.strip() else config_manager.get_default_download_dir(config)
    return {
        "recheck": ", ".join(str(m) for m in config_manager.get_recheck_intervals_minutes(config)),
        "max_emails": str(config_manager.get_max_emails_to_process(config)),
        "dest_check": str(config_manager.get_destination_check_every_n_polls(config)),
        "default_limit": str(config_manager.get_default_repository_limit(config)),
        "default_subfolder": config_manager.get_default_subfolder(config),
        "polling_enabled": bool(polling["enabled"]),
        "interval": str(polling["interval_seconds"]),
        "jitter_min": str(polling["jitter_min_seconds"]),
        "jitter_max": str(polling["jitter_max_seconds"]),
        "download_dir": download_dir,
        "log_enabled": terminal_log["enabled"],
        "log_max_mb": str(terminal_log["max_file_mb"]),
        "log_keep": str(terminal_log["keep_files"]),
        "terminal_log_lines": str(config_manager.get_gui_terminal_log_lines(config)),
        "start_minimized": config_manager.get_gui_start_minimized(config),
        "start_daemon": config_manager.get_gui_start_daemon(config),
        "tray": config_manager.get_gui_tray_enabled(config),
        "notifications": config_manager.get_gui_notifications_enabled(config),
        "minimize_to_tray": config_manager.get_gui_minimize_to_tray(config),
        "close_to_tray": config_manager.get_gui_close_to_tray(config),
        "silenced_warning_types": config_manager.get_gui_silenced_warning_types(config),  # a list, not a field
    }


# ----- status tabs (Warnings / Completed / Folder limits / Unmapped) -----

STATUS_SEEN_SECTION = "gui.status_tabs"
STATUS_CLEARED_SECTION = "gui.status_tabs_cleared"  # the "Clear view" marks: events up to this id are hidden
STATUS_REFRESH_MAX_AGE_SECONDS = 30.0


class ConfigSeenStore:
    """Per-tab event ids kept in config.json (GUI-side only): the read marks, or with a section the Clear view marks."""

    def __init__(self, section: str = STATUS_SEEN_SECTION, read_only: bool = False) -> None:
        """Use the given "gui.<name>" section of config.json; a read-only store never writes it."""
        self._section = section
        self._read_only = read_only

    def load(self) -> dict[str, int]:
        """Return the remembered event id per tab from config.json (empty when none)."""
        gui = config_manager.load_config().get("gui")
        tabs = gui.get(self._section.split(".", 1)[1]) if isinstance(gui, dict) else None
        if not isinstance(tabs, dict):
            return {}
        return {str(key): value for key, value in tabs.items() if isinstance(value, int) and not isinstance(value, bool)}

    def save(self, seen: dict[str, int]) -> None:
        """Store the ids in config.json; a failure only means the marks are forgotten."""
        if self._read_only:
            return
        try:
            config_manager.set_config_values({f"{self._section}.{key}": value for key, value in seen.items()})
        except (config_manager.ConfigLockTimeout, config_manager.ConfigUnreadableError, OSError):
            pass  # the read marks just are not remembered this time; never break the GUI over it


class StatusFeed:
    """Loads the status tabs' data cheaply enough to poll every few seconds.

    The event tabs only look at state.db when it (or its WAL file) changed, plus a safety refresh
    every 30 s; the Unmapped list only re-reads mapping.json when that file changed.
    """

    def __init__(
        self,
        defs: tuple[status_tabs.TabDef, ...] = status_tabs.TAB_DEFS,
        store: Optional[status_tabs.SeenStore] = None,
        clock: Callable[[], float] = time.monotonic,
        cleared_store: Optional[status_tabs.SeenStore] = None,
        follow_marks: bool = False,
    ) -> None:
        """Set up the status tabs feed: tab definitions, the read-mark store and the mapping cache.

        `cleared_store` keeps the Clear view marks. `follow_marks` is for the web viewer: it takes over marks the
        GUI sets later, so a changed config.json counts as a change too.
        """
        self._clock = clock
        self._mapping_cache: StatCache[dict[str, list[dict[str, Any]]]] = StatCache(
            lambda: [mapping_manager._mapping_file_path()], mapping_manager.load_mapping, clock=clock
        )
        self._connection: Any = None
        self._failed_cursor = time.time()  # only jobs that fail from now on are news
        self._new_failed: list[dict[str, Any]] = []
        self._failed_reported: set[int] = set()  # ids already reported at exactly the cursor time
        self._signature: Optional[tuple[Any, ...]] = None
        self._refreshed_at = 0.0
        self.model = status_tabs.StatusTabsModel(
            defs, self._fetch, self._max_id, store if store is not None else ConfigSeenStore(),
            known_repos=self._known_repos,
            existing_ids=self._existing_ids,
            cleared_store=cleared_store,
            follow_marks=follow_marks,
        )
        self._follow_marks = follow_marks
        self.defs = defs

    def refresh(self) -> set[str]:
        """Update the event rows if the database changed; returns the keys of tabs that got new rows."""
        files = _state_db_files()
        if self._follow_marks:
            files = [*files, config_manager._config_file_path()]
        signature = file_signature(files)
        now = self._clock()
        if (
            self._signature is not None
            and signature == self._signature
            and now - self._refreshed_at < STATUS_REFRESH_MAX_AGE_SECONDS
        ):
            return set()
        self._connection = db_manager.open_database()
        try:
            changed = self.model.refresh()
            self._collect_failed_jobs()
        finally:
            self._connection.close()
            self._connection = None
        self._signature, self._refreshed_at = signature, now
        return changed

    def _collect_failed_jobs(self) -> None:
        """Remember jobs that failed since the last look, once each, for the tray notices."""
        try:
            failed = db_manager.get_failed_jobs_since(self._connection, self._failed_cursor)
        except Exception:  # an old database layout or a hiccup: notifications are optional
            return
        failed = [job for job in failed if int(job["id"]) not in self._failed_reported]
        if failed:
            self._failed_cursor = max(float(job["completed_at"]) for job in failed)
            self._failed_reported = {int(job["id"]) for job in failed if float(job["completed_at"]) == self._failed_cursor}
            self._new_failed.extend(failed)

    def take_failed_jobs(self) -> list[dict[str, Any]]:
        """Jobs that failed since the last call (empty most of the time)."""
        failed, self._new_failed = self._new_failed, []
        return failed

    def hide_tab(self, key: str) -> int:
        """Clear a tab's view: hide its rows, delete nothing; returns how many rows were hidden."""
        return self.model.hide_rows(key)

    def show_cleared(self, key: str) -> bool:
        """Bring back the rows Clear view hid in a tab; False when nothing was hidden."""
        if not self.model.show_cleared(key):
            return False
        self._signature = None  # the next refresh looks at the database again
        return True

    def limit_cells(self) -> dict[str, str]:
        """{lower-cased repo: Limit cell} as the Mappings table shows it, for the Folder limits tab's rows."""
        try:
            counts = _counts_cache.get()
        except Exception:  # without the counts the cell is just the limit
            counts = {}
        cells = {}
        for entry in self._mapping_cache.get()["repositories"]:
            key = str(entry.get("repository") or "").strip().lower()
            text = repo_overview.format_limit(entry.get("limit"), counts.get(key))[0]
            cells[key] = repo_overview.format_limit_cell(text, True)  # every row of that tab is a warning
        return cells

    def unmapped(self) -> list[status_tabs.UnmappedRow]:
        """Return the repositories that still have no destination (mapping.json only)."""
        return status_tabs.unmapped_rows(self._mapping_cache.get()["repositories"])

    # ----- callbacks for the model -----

    def _fetch(self, tab: status_tabs.TabDef, after_id: Optional[int], limit: int) -> list[dict[str, Any]]:
        """Query the events of one tab newer than `after_id`, at most `limit`."""
        return db_manager.get_events_for_tab(
            self._connection, tab.event_types, tab.categories, tab.exclude_categories, after_id, limit
        )

    def _existing_ids(self, ids: list[int]) -> set[int]:
        """Return which of the given event ids still exist (rows may have been purged)."""
        return db_manager.get_existing_event_ids(self._connection, ids)

    def _max_id(self) -> int:
        """Return the highest event id in the database."""
        return db_manager.get_max_event_id(self._connection)

    def _known_repos(self) -> dict[str, str]:
        """Return {lower-case name: name as mapped} for the repositories in mapping.json."""
        entries = self._mapping_cache.get()["repositories"]
        return {str(e["repository"]).strip().lower(): str(e["repository"]).strip() for e in entries if e.get("repository")}
