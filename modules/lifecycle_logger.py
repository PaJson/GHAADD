"""Writes structured lifecycle events and per-cycle summaries to state.db (replaces the old plain-text logs)."""

from datetime import datetime
from typing import Optional

from modules.db_manager import (
    get_lifecycle_events,
    insert_lifecycle_event,
    open_database,
    get_repos_with_limit_warnings,
    purge_lifecycle_events as _purge_lifecycle_events,
    purge_limit_warnings_for_repo,
)
from modules.dry_run_mode import is_dry_run
from modules.payload_types import IngestCycleStats, QueueCycleStats

# A release moved later from Complete to its destination (the small move button); the Completed tab shows it too.
RELOCATED_EVENT_TYPE = "COMPLETED_RELOCATED"


# A notification of a repository switched off (active false) that was not queued; the Mappings table shows its tag.
SKIPPED_INACTIVE_EVENT_TYPE = "SKIPPED_INACTIVE"


def _record_lifecycle_event(
    event_type: str,
    message: str,
    category: Optional[str] = None,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    commit_hash: Optional[str] = None,
    destination_path: Optional[str] = None,
    file_count: Optional[int] = None,
) -> None:
    """Insert one lifecycle event using a short-lived connection.

    Never raises, so a logging failure can never break queue processing.
    Skipped entirely in dry-run mode so it leaves no trace in state.db.
    """
    if is_dry_run():
        return

    connection = None
    try:
        connection = open_database()
        insert_lifecycle_event(
            connection,
            event_type,
            message,
            category=category,
            repo=repo,
            tag=tag,
            commit_hash=commit_hash,
            destination_path=destination_path,
            file_count=file_count,
        )
    except Exception:
        return
    finally:
        if connection is not None:
            connection.close()


def clear_limit_warnings(repo: str) -> int:
    """Delete one repository's folder-limit warnings (it is back under its limit); never raises."""
    if is_dry_run():
        return 0
    connection = None
    try:
        connection = open_database()
        return purge_limit_warnings_for_repo(connection, repo)
    except Exception:
        return 0
    finally:
        if connection is not None:
            connection.close()


def repos_with_limit_warnings() -> set[str]:
    """Lower-cased names of the repositories that have folder-limit warnings on record; never raises."""
    connection = None
    try:
        connection = open_database()
        return get_repos_with_limit_warnings(connection)
    except Exception:
        return set()
    finally:
        if connection is not None:
            connection.close()


def log_completed_move(
    repo: str,
    tag: str,
    commit: Optional[str],
    destination_path: str,
    file_count: Optional[int] = None,
) -> None:
    """Record a completed-move lifecycle event (`file_count` is the release's file count, when known)."""
    commit_label = (commit or "unknown")[:7]
    message = f"Completed [{repo} {tag} ({commit_label})] moved to [{destination_path}]"
    _record_lifecycle_event(
        "COMPLETED_MOVE",
        message,
        repo=repo,
        tag=tag,
        commit_hash=commit,
        destination_path=destination_path,
        file_count=file_count,
    )


def log_relocated_move(repo: str, release_folder: str, destination_path: str) -> None:
    """Record that a finished release waiting in Complete was moved to its repository's destination."""
    message = f"Moved from Complete [{repo} {release_folder}] to [{destination_path}]"
    _record_lifecycle_event(
        RELOCATED_EVENT_TYPE,
        message,
        repo=repo,
        destination_path=destination_path,
    )


def log_inactive_skip(repo: str, tag: str, release_type: Optional[str]) -> None:
    """Record that a notification of an inactive repository was not queued (the release type goes in `category`)."""
    label = release_type or "Release"
    _record_lifecycle_event(
        SKIPPED_INACTIVE_EVENT_TYPE,
        f"Skipped [{repo} {tag} ({label})]: the repository is inactive",
        category=label,
        repo=repo,
        tag=tag,
    )


def log_partial_move(
    repo: str,
    tag: str,
    commit: Optional[str],
    destination_path: str,
) -> None:
    """Record a superseded-partial-move lifecycle event."""
    commit_label = (commit or "unknown")[:7]
    message = f"Superseded [{repo} {tag} ({commit_label})] moved to [{destination_path}]"
    _record_lifecycle_event(
        "PARTIAL_MOVE",
        message,
        repo=repo,
        tag=tag,
        commit_hash=commit,
        destination_path=destination_path,
    )


def log_warning(
    warning_type: Optional[str], message: str, repo: Optional[str] = None, tag: Optional[str] = None,
) -> None:
    """Record a typed warning lifecycle event, with the repository and tag it is about when there is one.

    Before 2.17 warnings were stored without `repo`/`tag`; readers still fall back to the message text for those.
    """
    normalized_type = str(warning_type or "GENERAL").strip().upper() or "GENERAL"
    _record_lifecycle_event(
        "WARNING", message, category=normalized_type, repo=(repo or None), tag=(tag or None),
    )


def list_lifecycle_events(
    limit: Optional[int] = 20,
    event_type: Optional[str] = None,
    repo_filter: Optional[str] = None,
) -> list[dict]:
    """Return recent lifecycle events as plain dicts, newest first."""
    connection = None
    try:
        connection = open_database()
        rows = get_lifecycle_events(
            connection,
            limit=limit,
            event_type=event_type,
            repo_filter=repo_filter,
        )
    finally:
        if connection is not None:
            connection.close()

    events = []
    for row in rows:
        created_at = float(row["created_at"])
        events.append(
            {
                "id": int(row["id"]),
                "event_type": row["event_type"],
                "category": row["category"],
                "repo": row["repo"],
                "tag": row["tag"],
                "commit_hash": row["commit_hash"],
                "destination_path": row["destination_path"],
                "message": row["message"],
                "created_at": created_at,
                "created_at_readable": datetime.fromtimestamp(created_at).strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
    return events


def purge_lifecycle_events(
    event_type: Optional[str] = None,
    repo_filter: Optional[str] = None,
    min_age_days: Optional[int] = None,
    dry_run: bool = False,
) -> int:
    """Delete lifecycle events matching the given filters and return the count removed.

    When dry_run is True, no rows are deleted - the matching count is
    returned instead.
    """
    connection = None
    try:
        connection = open_database()
        return _purge_lifecycle_events(
            connection,
            event_type=event_type,
            repo_filter=repo_filter,
            min_age_days=min_age_days,
            dry_run=dry_run,
        )
    finally:
        if connection is not None:
            connection.close()


def log_cycle_summary(
    ingest_stats: Optional[IngestCycleStats] = None,
    queue_stats: Optional[QueueCycleStats] = None,
) -> str:
    """Record a one-line summary for one ingest/process cycle and return it."""
    ingest_values: dict = dict(ingest_stats or {})
    queue_values: dict = dict(queue_stats or {})

    notifications_part = (
        "notifications: found={found} queued={queued} "
        "(malformed={malformed}, inactive={inactive}, skiplist={skiplist}, "
        "errors={errors}, duplicates_collapsed={duplicates})"
    ).format(
        found=ingest_values.get("notifications_found", 0),
        queued=ingest_values.get("notifications_queued", 0),
        malformed=ingest_values.get("notifications_skipped_malformed", 0),
        inactive=ingest_values.get("notifications_skipped_inactive", 0),
        skiplist=ingest_values.get("notifications_skipped_skiplist", 0),
        errors=ingest_values.get("notifications_errors", 0),
        duplicates=ingest_values.get("notifications_collapsed_duplicates", 0),
    )

    queue_part = (
        "queue: due={due} completed={completed} failed={failed} "
        "retried={retried} superseded={superseded} "
        "files(downloaded={downloaded}, skipped={skipped})"
    ).format(
        due=queue_values.get("due_jobs", 0),
        completed=queue_values.get("completed", 0),
        failed=queue_values.get("failed", 0),
        retried=queue_values.get("retried", 0),
        superseded=queue_values.get("superseded", 0),
        downloaded=queue_values.get("downloaded_files", 0),
        skipped=queue_values.get("skipped_files", 0),
    )

    message = f"Cycle summary - {notifications_part} | {queue_part}"
    _record_lifecycle_event("CYCLE_SUMMARY", message)
    return message


