"""Forget a period of GHAADD's history: the engine of the GUI's Database window and of --db-preview / --db-purge.

A period (either end open, both open = everything) and the kinds of data to forget. PENDING jobs always stay, skip
details go with their jobs, a release's download memory (asset_state) goes once it has no job left, and the
mapping.json dates of the period are emptied. Purging needs the daemon stopped, backs up first and compacts after.
"""

from __future__ import annotations

import os
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Callable, Optional, Sequence

from modules import db_manager, mapping_manager
from modules.daemon_lock import is_daemon_running
from modules.dry_run_mode import is_dry_run
from modules.stats import DateRange, date_range, format_bytes, parse_date


@dataclass(frozen=True)
class Kind:
    """One kind of data the window lists: key, label, hover text, its table, and whether the user ticks it."""

    key: str
    label: str
    help: str
    table: str = ""  # the state.db table its rows live in ("" = not in state.db)
    tickable: bool = True
    follows: str = ""  # a line that is not ticked by hand but follows this kind


KIND_JOBS = "jobs"
KIND_SKIP_DETAILS = "skip_details"
KIND_SIZES = "sizes"
KIND_ASSET_STATE = "asset_state"
KIND_MAPPING_DATES = "mapping_dates"

# Event types of each event kind; "other_events" takes every type not listed here.
EVENT_GROUPS: dict[str, tuple[str, ...]] = {
    "warnings": ("WARNING", "PARTIAL_MOVE"),
    "completed": ("COMPLETED_MOVE", "COMPLETED_RELOCATED"),
    "skipped": ("SKIPPED_INACTIVE",),
    "cycles": ("CYCLE_SUMMARY",),
}
OTHER_EVENTS = "other_events"

KINDS: tuple[Kind, ...] = (
    Kind(KIND_JOBS, "Finished jobs",
         "Completed, failed and superseded jobs, by the time they finished. Pending jobs are always kept. "
         "They feed the Mappings columns (Tag, Last check, Files), the Stats job counts and the sanity check's "
         "comparison with the previous release.", "job_queue"),
    Kind(KIND_ASSET_STATE, "Download memory of those releases",
         "What GHAADD knows about the files of a release (size, ETag), so unchanged files are not downloaded "
         "again. It goes for every release left without any job. A release announced again later downloads its "
         "files once more.", "asset_state", tickable=False, follows=KIND_JOBS),
    Kind(KIND_SKIP_DETAILS, "Skip details",
         "Per-file notes of what a check skipped (only the CLI queue reports read them), by the time they were "
         "written. Those of deleted jobs always go with them.", "job_skip_details"),
    Kind(KIND_SIZES, "Data volumes",
         "The measured folder sizes Stats adds up, by the job's creation time. Unticked, the sizes of deleted "
         "jobs are kept in the archive, so the Stats data volumes stay.", "job_size_archive"),
    Kind("warnings", "Warnings",
         "Warning events (the Warnings and Folder limits tabs). A folder still over its limit is reported again "
         "by the next folder check.", "lifecycle_events"),
    Kind("completed", "Completed moves", "The Completed tab's events (also \"(R) Moved\").", "lifecycle_events"),
    Kind("skipped", "Skipped notifications", "Notifications of inactive repositories (the Skipped tab).", "lifecycle_events"),
    Kind("cycles", "Poll cycles", "One summary per polling cycle: the Stats poll counts.", "lifecycle_events"),
    Kind(OTHER_EVENTS, "Other events", "Event types not listed above (normally none).", "lifecycle_events"),
    Kind(KIND_MAPPING_DATES, "Dates in mapping.json",
         "Last notification and Last finalized (with its file count) of the repositories, when the date is in "
         "the period. The repositories and their settings are not touched."),
)
KIND_KEYS = tuple(kind.key for kind in KINDS)
TICKABLE_KEYS = tuple(kind.key for kind in KINDS if kind.tickable)

# The window's "Period" choices: (label, days kept); None = everything.
PRESETS: tuple[tuple[str, Optional[int]], ...] = (
    ("Everything", None), ("Older than 30 days", 30), ("Older than 90 days", 90), ("Older than 365 days", 365),
)
MIDDLE_RANGE_NOTE = (
    "This period does not start at the beginning: repositories whose newest release falls in it may show an "
    "older one afterwards, and the sanity check may compare a new release with one from before the gap."
)


class DaemonRunningError(RuntimeError):
    """Raised when a purge or compact is asked for while a daemon runs (it must be stopped first)."""


@dataclass(frozen=True)
class Line:
    """One line of the preview: what it removes from the period, in rows and in bytes (an estimate)."""

    key: str
    label: str
    rows: int
    bytes: float
    ticked: bool


@dataclass(frozen=True)
class Preview:
    """What a purge of the period would remove, line by line, and the size of state.db now."""

    lines: tuple[Line, ...]
    file_bytes: int
    period: str

    @property
    def total_rows(self) -> int:
        """Return how many rows and dates the ticked lines remove."""
        return sum(line.rows for line in self.lines if line.ticked)

    @property
    def total_bytes(self) -> float:
        """Return about how many bytes the ticked lines free (exact only after compacting)."""
        return sum(line.bytes for line in self.lines if line.ticked)


@dataclass
class PurgeResult:
    """What a purge did: rows per kind, the backup it made and the file size before and after compacting."""

    removed: dict[str, int] = field(default_factory=dict)
    backup_path: Optional[str] = None
    size_before: int = 0
    size_after: int = 0
    dry_run: bool = False


def preset_range(days: Optional[int], today: date) -> Optional[DateRange]:
    """The period of an "Older than N days" choice: from the beginning up to N days ago (None = everything)."""
    if days is None:
        return None
    return date_range(None, today - timedelta(days=days))


def preset_texts(days: Optional[int], today: date) -> tuple[str, str]:
    """The From and To field texts of an "Older than N days" preset (From empty = the beginning), as preset_range."""
    if days is None:
        return "", ""
    return "", (today - timedelta(days=days)).isoformat()


def parse_range(first: str, last: str) -> Optional[DateRange]:
    """Return the period of two YYYY-MM-DD texts (empty = open); ValueError with a plain message when wrong."""
    return date_range(parse_date(first), parse_date(last))


def is_middle_range(window: Optional[DateRange]) -> bool:
    """True when the period starts after the beginning (forgetting it leaves a gap in the history)."""
    return window is not None and window.start is not None


def parse_kinds(text: str) -> set[str]:
    """Parse --db-kinds: comma-separated kind keys, or "all"; ValueError naming the unknown ones."""
    words = {word.strip().lower() for word in text.split(",") if word.strip()}
    if "all" in words:
        return set(TICKABLE_KEYS)
    unknown = sorted(words - set(TICKABLE_KEYS))
    if unknown or not words:
        raise ValueError(f"unknown kind(s): {', '.join(unknown) or '(none given)'}; use all or {', '.join(TICKABLE_KEYS)}")
    return words


def _bounds(window: Optional[DateRange]) -> tuple[Optional[float], Optional[float]]:
    """Return the period as (start, end) epoch seconds (None = open)."""
    return (None, None) if window is None else (window.start, window.end)


def _event_groups(selected: set[str], all_groups: bool = False) -> dict[str, tuple[Optional[Sequence[str]], Sequence[str]]]:
    """The event groups to count or delete: the ticked ones (or all of them, for a preview)."""
    known = tuple(event_type for types in EVENT_GROUPS.values() for event_type in types)
    groups: dict[str, tuple[Optional[Sequence[str]], Sequence[str]]] = {
        key: (types, ()) for key, types in EVENT_GROUPS.items()
    }
    groups[OTHER_EVENTS] = (None, known)
    return {key: value for key, value in groups.items() if all_groups or key in selected}


def file_size() -> int:
    """Return the size of state.db on disk, its WAL file included (0 when there is none)."""
    total = 0
    path = db_manager.get_state_db_path()
    for name in (path, path + "-wal"):
        try:
            total += os.path.getsize(name)
        except OSError:
            pass
    return total


def effective_selection(selected: set[str]) -> set[str]:
    """Return the kinds a purge really removes: the ticked ones, plus skip details while jobs are ticked."""
    effective = set(selected) & set(TICKABLE_KEYS)
    if KIND_JOBS in effective:
        effective.add(KIND_SKIP_DETAILS)  # a job's skip details always go with it
    return effective


def preview(window: Optional[DateRange], selected: set[str]) -> Preview:
    """Count what forgetting the period would remove, for every line (read-only, safe while the daemon runs).

    Every line is counted, ticked or not, so the window can show what ticking it would remove. Skip details count
    the deleted jobs' details too while jobs are ticked.
    """
    start, end = _bounds(window)
    effective = effective_selection(selected)
    with closing(db_manager.open_database()) as connection:
        counts = db_manager.run_maintenance(
            connection, start, end, jobs=True, skip_details=True, sizes=True,
            event_groups=_event_groups(effective, all_groups=True), execute=False,
        )
        if KIND_JOBS not in effective:  # the skip details of the period alone, without those of the jobs
            counts[KIND_SKIP_DETAILS] = db_manager.run_maintenance(
                connection, start, end, jobs=False, skip_details=True, sizes=False, event_groups={}, execute=False,
            )[KIND_SKIP_DETAILS]
        row_bytes = db_manager.get_maintenance_row_bytes(connection)
    counts[KIND_MAPPING_DATES] = mapping_manager.count_daemon_dates_between(start, end)
    lines = []
    for kind in KINDS:
        rows = counts.get(kind.key, 0)
        ticked = kind.key in effective if kind.tickable else kind.follows in effective
        lines.append(Line(kind.key, kind.label, rows, rows * row_bytes.get(kind.table, 0.0), ticked))
    return Preview(tuple(lines), file_size(), window.label if window else "everything")


def purge(
    window: Optional[DateRange],
    selected: set[str],
    backup: bool = True,
    compact: bool = True,
    make_backup: Optional[Callable[[], tuple[bool, str, Optional[str]]]] = None,
) -> PurgeResult:
    """Forget the period for the ticked kinds: back up, delete in one transaction, clear the mapping dates, compact.

    Refuses while a daemon runs. A failed backup stops everything before anything is deleted. `make_backup`
    returns (ok, message, path); the default is backup_manager.create_backup. A dry run only counts.
    """
    if is_daemon_running():
        raise DaemonRunningError("The daemon is running: stop it first (it must not write while history is removed).")
    start, end = _bounds(window)
    selected = effective_selection(selected)
    result = PurgeResult(size_before=file_size(), dry_run=is_dry_run())
    if result.dry_run:
        counts = preview(window, selected)
        result.removed = {line.key: line.rows for line in counts.lines if line.ticked}
        result.size_after = result.size_before
        return result
    if backup:
        ok, message, path = (make_backup or _default_backup)()
        if not ok:
            raise RuntimeError(f"Nothing was deleted, because the backup failed: {message}")
        result.backup_path = path
    with closing(db_manager.open_database()) as connection:
        result.removed = db_manager.run_maintenance(
            connection, start, end,
            jobs=KIND_JOBS in selected, skip_details=KIND_SKIP_DETAILS in selected, sizes=KIND_SIZES in selected,
            event_groups=_event_groups(selected), execute=True,
        )
        if compact:
            db_manager.compact_database(connection)
    if KIND_MAPPING_DATES in selected:
        result.removed[KIND_MAPPING_DATES] = mapping_manager.clear_daemon_dates_between(start, end)
    result.removed = {key: rows for key, rows in result.removed.items() if rows}
    result.size_after = file_size()
    return result


def compact() -> tuple[int, int]:
    """Compact state.db on its own (VACUUM); return the size before and after. Refuses while a daemon runs."""
    if is_daemon_running():
        raise DaemonRunningError("The daemon is running: stop it first (compacting needs the database to itself).")
    before = file_size()
    if is_dry_run():
        return before, before
    with closing(db_manager.open_database()) as connection:
        db_manager.compact_database(connection)
    return before, file_size()


def _default_backup() -> tuple[bool, str, Optional[str]]:
    """Make a backup with the saved backup settings (imported here: only a real purge needs it)."""
    from modules import backup_manager

    made = backup_manager.create_backup()
    return made.ok, made.message, made.path


# ----- text for the CLI and the window -----

def label_of(key: str) -> str:
    """Return the label of a kind key."""
    return next((kind.label for kind in KINDS if kind.key == key), key)


def describe_rows(key: str, rows: int) -> str:
    """"1,234 rows" ("dates" for the mapping line)."""
    return f"{rows:,} {'date' if key == KIND_MAPPING_DATES else 'row'}{'' if rows == 1 else 's'}"


def format_preview(result: Preview) -> str:
    """The preview as aligned text (the CLI's --db-preview): one line per kind, ticked ones marked with x."""
    lines = [f"Period: {result.period}. state.db is {format_bytes(result.file_bytes)} now.", ""]
    width = max(len(kind.label) for kind in KINDS)
    for line in result.lines:
        mark = "x" if line.ticked else " "
        size = f"about {format_bytes(line.bytes)}" if line.bytes else ""
        lines.append(f"  [{mark}] {line.label:<{width}}  {describe_rows(line.key, line.rows):>14}  {size}")
    lines.append("")
    lines.append(f"Ticked: {result.total_rows:,} rows/dates, about {format_bytes(result.total_bytes)} (exact after compacting).")
    return "\n".join(lines)


def format_result(result: PurgeResult) -> str:
    """What a purge did, in a few plain lines."""
    if result.dry_run:
        head = "[DRY-RUN] Would remove: "
    else:
        head = "Removed: "
    order = {key: index for index, key in enumerate(KIND_KEYS)}
    parts = [
        f"{label_of(key).lower()} ({describe_rows(key, rows)})"
        for key, rows in sorted(result.removed.items(), key=lambda item: order.get(item[0], len(order)))
    ]
    lines = [head + (", ".join(parts) + "." if parts else "nothing (the period holds none of the ticked data).")]
    if result.backup_path:
        lines.append(f"Backup first: {result.backup_path}")
    if not result.dry_run:
        lines.append(f"state.db: {format_bytes(result.size_before)} -> {format_bytes(result.size_after)}.")
    return "\n".join(lines)


def describe_period(window: Optional[DateRange]) -> str:
    """Words for the period in a confirmation: "from the beginning to 2026-09-30"."""
    if window is None:
        return "everything (from the beginning to now)"
    return f"from {window.label}"


def today() -> date:
    """Return today's date (a function so tests and the window agree on "now")."""
    return datetime.now().date()
