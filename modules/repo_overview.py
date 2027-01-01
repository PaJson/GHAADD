"""Toolkit-independent rows for the GUI's Mappings table.

Combines mapping.json entries with a per-repo summary of job_queue (see
db_manager.get_repo_job_summaries) into display rows, derives each repo's
status and orders the list most-recently-worked-on first. Pure functions: the
caller supplies the data and the current time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Collection, Mapping, Optional, Sequence

from modules import gui_tooltips

STATUS_QUEUED = "Queued"
STATUS_WAITING = "Waiting"
STATUS_IDLE = "Idle"
STATUS_INACTIVE = "Inactive"
STATUS_FAILED = "Failed"
# "Running" needs a signal that is not in job_queue (the daemon does not record
# the job in progress); the daemon publishes it in its status file (daemon_lock.publishing_current_job).
STATUS_RUNNING = "Running"
# The order of the statuses when the table is sorted by its status icon: what is going on first.
STATUS_ORDER = (STATUS_RUNNING, STATUS_QUEUED, STATUS_WAITING, STATUS_FAILED, STATUS_IDLE, STATUS_INACTIVE)

NO_VALUE = "-"
SKIPPED_MARK = "(skipped)"  # after the tag of a notification that was not downloaded because the repo is inactive


@dataclass(frozen=True)
class RepoRow:
    """One Mappings table row: the display texts plus the hover notes and flags the table needs."""
    repo: str  # owner/repo, also the row id
    folder: str
    destination: str
    status: str
    tag: str
    last_check: str
    step: str
    next_check: str
    files: str  # files held for the latest release: downloaded + already-present; "n / total" while incomplete
    limit: str
    last_activity: float  # epoch seconds; 0 = never worked on
    limit_warning: bool = False  # over its limit, or a folder-limit warning is on record
    limit_note: str = ""  # hover text for the Limit cell ("12 of 15 allowed folders, counted ...")
    pending_count: int = 0  # PENDING jobs of this repository (the Step cell reads "2 / 5 (+2)" for 3 of them)
    pending_note: str = ""  # hover text for the Step cell: every pending job, when there is more than one
    has_skiplist: bool = False  # the entry names release types to ignore
    has_custom_recheck: bool = False  # the entry has its own recheck minutes instead of the global ones
    shared_folder: bool = False  # the entry is marked as sharing its destination folder on purpose
    failed_tag: str = ""  # the tag of the latest job while the row reads "Failed" (what "Fetch again" fetches)


# The Mappings tab's "Show" drop-down, in order; show_matches() holds the rule of each choice.
SHOW_FILTERS = (
    "All", "Pending", "Active", "Inactive", "Recheck", "Skiplist", "Shared folder",
)


def show_matches(row: RepoRow, show: str) -> bool:
    """True when the row passes the Show choice (an unknown choice lets everything through)."""
    if show == "Active":
        return row.status != STATUS_INACTIVE
    if show == "Inactive":
        return row.status == STATUS_INACTIVE
    if show == "Pending":
        return row.status in (STATUS_QUEUED, STATUS_WAITING, STATUS_RUNNING)
    if show == "Skiplist":
        return row.has_skiplist
    if show == "Recheck":
        return row.has_custom_recheck
    if show == "Shared folder":
        return row.shared_folder
    return True


def has_entries(value: Any) -> bool:
    """True for a list with at least one non-blank item (an empty list, blanks and non-lists are 'not set')."""
    return isinstance(value, list) and any(str(item).strip() for item in value if not isinstance(item, bool))


def has_custom_intervals(value: Any) -> bool:
    """True when the list holds at least one usable recheck minute count (the same test as the daemon's fallback)."""
    if not isinstance(value, list):
        return False
    for item in value:
        if isinstance(item, bool):
            continue
        try:
            if int(item) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def release_marker(release_type: Any) -> str:
    """"(P)" for a Pre-release, "(R)" for a Release, "" when the type is unknown."""
    text = str(release_type or "").strip().lower().replace("_", "-")
    if text in ("pre-release", "prerelease"):
        return "(P)"
    if text == "release":
        return "(R)"
    return ""


def format_tag(tag: Any, release_type: Any) -> str:
    """The tag with its release marker in front, e.g. "(P) nightly"."""
    marker = release_marker(release_type)
    return f"{marker} {tag}" if marker and tag else str(tag or "")


def format_timestamp(epoch: Optional[float]) -> str:
    """Local "YYYY-MM-DD HH:MM:SS", or "-" when unset."""
    if not epoch:
        return NO_VALUE
    return datetime.fromtimestamp(float(epoch)).strftime("%Y-%m-%d %H:%M:%S")


def format_limit(limit: Any, counted: Optional[Mapping[str, Any]]) -> tuple[str, bool, str]:
    """(cell text, over the limit, hover note): "12 / 15" once the daemon has counted the folders, else just "15"."""
    text = "" if limit is None else str(limit)
    if limit is None:
        return text, False, ""
    try:
        allowed = int(limit)
    except (TypeError, ValueError):
        return text, False, ""
    if allowed <= 0 or not counted:
        return text, False, ""
    count = int(counted.get("folder_count") or 0)
    when = format_timestamp(counted.get("counted_at"))
    return f"{count} / {allowed}", count > allowed, gui_tooltips.LIMIT_NOTE.format(count=count, allowed=allowed, when=when)


def format_limit_cell(text: str, warning: bool) -> str:
    """The Limit cell as the tables show it: with a warning sign while a folder-limit warning is on record."""
    return f"\u26a0 {text}".rstrip() if warning else text


def format_files(summary: Optional[Mapping[str, Any]]) -> str:
    """Files held for the latest release, e.g. "17", or "8 / 16" while some are still missing.

    "Skipped" in job_queue means the file is already on disk and matches, so
    downloaded + skipped is stable across rechecks (a recheck that downloads
    nothing still shows 17).
    """
    if not summary or summary.get("latest_tag") is None:
        return NO_VALUE
    total = int(summary.get("latest_total") or 0)
    if total <= 0:
        return NO_VALUE
    accounted = int(summary.get("latest_downloaded") or 0) + int(summary.get("latest_skipped") or 0)
    return str(accounted) if accounted >= total else f"{accounted} / {total}"


def format_file_count(value: Any) -> str:
    """The stored file count of the last finalized release (mapping.json), or "-" when it is not known."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return NO_VALUE
    return str(value)


def format_step(attempts: Any, steps: int, pending_count: int) -> str:
    """"2 / 5", with " (+2)" when two more jobs of the same repository are waiting too."""
    text = f"{int(attempts or 0)} / {steps}"
    return f"{text} (+{pending_count - 1})" if pending_count > 1 else text


def format_pending_note(jobs: Sequence[Mapping[str, Any]], steps: int, now: float) -> str:
    """Hover text listing every pending job (earliest check first); empty for none or a single job.

    The Step and Next check cells describe the first job of this list; the Tag, Last check and Files cells
    describe the newest job, which is why a row can seem to mix two.
    """
    if len(jobs) < 2:
        return ""
    lines = [
        f"{len(jobs)} jobs of this repository are waiting. The Step and Next check cells show the first one; "
        "the Tag, Last check and Files cells show the newest release."
    ]
    for job in jobs:
        due = float(job.get("next_check") or 0)
        when = f"{format_timestamp(due)} (due now)" if due <= now else format_timestamp(due)
        lines.append(
            f"• {format_tag(job.get('tag'), job.get('release_type')) or NO_VALUE}: "
            f"step {int(job.get('attempts') or 0)} / {steps}, next check {when}"
        )
    return "\n".join(lines)


def derive_status(
    inactive: bool, summary: Optional[Mapping[str, Any]], now: float, running: bool = False
) -> str:
    """Running (job in progress) wins, then Inactive (active: false); else Queued/Waiting from a pending job,
    Failed from the latest job, else Idle."""
    if running:
        return STATUS_RUNNING
    if inactive:
        return STATUS_INACTIVE
    if summary:
        if summary.get("pending_next_check") is not None:
            return STATUS_QUEUED if float(summary["pending_next_check"]) <= now else STATUS_WAITING
        if summary.get("latest_status") == "FAILED":
            return STATUS_FAILED
    return STATUS_IDLE


def build_rows(
    mapping_entries: Sequence[Mapping[str, Any]],
    summaries: Mapping[str, Mapping[str, Any]],
    now: float,
    intervals_for: Callable[[Mapping[str, Any]], int],
    running_repo: Optional[str] = None,
    limit_warned: Collection[str] = frozenset(),
    folder_counts: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> list[RepoRow]:
    """Return table rows, most recently worked-on first, then by folder name.

    `summaries` is keyed by lower-cased owner/repo; `intervals_for(entry)` gives the repo's number of recheck steps.
    `running_repo` is the repo the daemon is processing now. `limit_warned` names repos with a stored limit warning;
    `folder_counts` holds the latest counted folders (the Limit column then reads "12 / 15").
    """
    running_key = running_repo.lower() if running_repo else None
    rows: list[RepoRow] = []
    for entry in mapping_entries:
        repo = str(entry.get("repository") or "").strip()
        if not repo:
            continue
        summary = summaries.get(repo.lower())
        inactive = entry.get("active") is False
        status = derive_status(inactive, summary, now, running=repo.lower() == running_key)

        pending_check = summary.get("pending_next_check") if summary else None
        steps = intervals_for(entry)
        pending_count = int(summary.get("pending_count") or 0) if summary else 0
        pending_jobs = summary.get("pending_jobs") or [] if summary else []
        if summary and pending_check is not None:
            step = format_step(summary.get("pending_attempts"), steps, pending_count)
        else:
            step = NO_VALUE

        files = format_files(summary)

        # A skipped notification (the repository was inactive) is shown when it is newer than any job of the repo:
        # the tag it announced, marked "(skipped)", and when the daemon saw it. No files were fetched for it.
        skipped_tag = summary.get("skipped_tag") if summary else None
        show_skipped = bool(
            summary and skipped_tag
            and (summary.get("latest_tag") is None or float(summary.get("skipped_at") or 0) > float(summary.get("latest_updated_at") or 0))
        )
        if show_skipped and summary:
            tag_text = f"{format_tag(skipped_tag, summary.get('skipped_release_type'))} {SKIPPED_MARK}"
            last_check_text = format_timestamp(summary.get("skipped_at"))
            files = NO_VALUE
        elif summary:
            tag_text = format_tag(summary.get("latest_tag"), summary.get("latest_release_type")) or NO_VALUE
            last_check_text = format_timestamp(summary.get("latest_updated_at"))
        else:
            tag_text, last_check_text = NO_VALUE, NO_VALUE
        last_activity = max(float(summary.get("last_activity") or 0), float(summary.get("skipped_at") or 0)) if summary else 0.0

        folder = str(entry.get("folder") or "").strip() or repo
        limit_text, over, limit_note = format_limit(entry.get("limit"), (folder_counts or {}).get(repo.lower()))
        rows.append(
            RepoRow(
                repo=repo,
                folder=folder,
                destination=str(entry.get("destination") or ""),
                status=status,
                tag=tag_text,
                last_check=last_check_text,
                step=step,
                next_check=format_timestamp(pending_check),
                files=files,
                limit=limit_text,
                last_activity=last_activity,
                limit_warning=over or repo.lower() in limit_warned,
                limit_note=limit_note,
                pending_count=pending_count,
                pending_note=format_pending_note(pending_jobs, steps, now),
                has_skiplist=has_entries(entry.get("skiplist")),
                has_custom_recheck=has_custom_intervals(entry.get("recheck_intervals")),
                shared_folder=entry.get("shared_destination") is True,
                failed_tag=str(summary.get("latest_tag") or "") if summary and status == STATUS_FAILED else "",
            )
        )

    rows.sort(key=lambda row: row.folder.casefold())
    rows.sort(key=lambda row: row.last_activity, reverse=True)  # stable: ties stay by name
    return rows
