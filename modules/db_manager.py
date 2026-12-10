"""The only module that talks to state.db (SQLite, WAL mode): job queue, lifecycle events, release state, folder counts."""

import re
import os
import sqlite3
import time
from typing import Any, Iterable, List, Mapping, Optional, Sequence

STATE_DB_NAME = "state.db"


def get_state_db_path() -> str:
    """Return the SQLite state database path beside the app files."""
    app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(app_dir, STATE_DB_NAME)


def purge_state_database() -> bool:
    """Delete the local state database if it exists."""
    state_db_path = get_state_db_path()
    if not os.path.exists(state_db_path):
        return False

    os.remove(state_db_path)
    return True


def backup_database(destination_path: str) -> None:
    """Write a consistent copy of state.db to `destination_path` (SQLite online backup, safe while the daemon runs)."""
    source = open_database()
    try:
        target = sqlite3.connect(destination_path)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def open_database() -> sqlite3.Connection:
    """Open the SQLite database, enable WAL mode, and ensure the schema exists."""
    connection = sqlite3.connect(get_state_db_path())
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON;")
    
    # Enable Write-Ahead Logging for daemon and GUI concurrency.
    connection.execute("PRAGMA journal_mode=WAL;")
    
    # Store persistent metadata used for duplicate file prevention.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS asset_state (
            release_key TEXT NOT NULL,
            item_key TEXT NOT NULL,
            file_name TEXT,
            file_path TEXT NOT NULL,
            size INTEGER,
            last_modified REAL,
            etag TEXT,
            expected_signature TEXT,
            local_size INTEGER,
            local_mtime REAL,
            PRIMARY KEY (release_key, item_key)
        )
        """
    )
    
    # Sizes of purged jobs, so the Stats data volumes survive --purge-jobs (see purge_job_queue_rows).
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS job_size_archive (
            repo TEXT NOT NULL,
            tag TEXT NOT NULL,
            created_at REAL NOT NULL,
            folder_bytes INTEGER NOT NULL,
            folder_files INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    # Store queued jobs for re-checks and retries.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS job_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL,
            tag TEXT NOT NULL,
            release_type TEXT,
            status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'COMPLETED', 'FAILED', 'SUPERSEDED')),
            attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
            next_check_time REAL NOT NULL,          -- Unix timestamp
            expected_commit TEXT,                   -- 7-char hash to detect overwrites
            downloaded_count INTEGER NOT NULL DEFAULT 0,
            skipped_count INTEGER NOT NULL DEFAULT 0,
            total_items INTEGER NOT NULL DEFAULT 0,
            working_dir TEXT,
            last_result TEXT,
            created_at REAL NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS REAL)),
            updated_at REAL NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS REAL)),
            completed_at REAL
        )
        """
    )

    # Store per-job skipped item details for queue observability/reporting.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS job_skip_details (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER NOT NULL,
            attempt_count INTEGER NOT NULL CHECK (attempt_count >= 1),
            item_key TEXT,
            file_name TEXT,
            reason TEXT NOT NULL,
            recorded_at REAL NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS REAL)),
            FOREIGN KEY (job_id) REFERENCES job_queue(id) ON DELETE CASCADE
        )
        """
    )

    # Store lifecycle events (completed/partial moves, typed warnings, cycle
    # summaries) so CLI and GUI share one structured source instead of parsing
    # text log files. event_type is intentionally unconstrained (no CHECK) so
    # new event types can be added later without a table rebuild; the set of
    # valid values is governed by lifecycle_logger.py alone.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS lifecycle_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            category TEXT,
            repo TEXT,
            tag TEXT,
            commit_hash TEXT,
            destination_path TEXT,
            message TEXT NOT NULL,
            created_at REAL NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS REAL))
        )
        """
    )

    # Migrate away from the original restrictive event_type CHECK constraint
    # (SQLite can't ALTER a CHECK constraint in place, so rebuild the table).
    lifecycle_events_table_def = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='lifecycle_events'"
    ).fetchone()
    if lifecycle_events_table_def and "CHECK" in (lifecycle_events_table_def["sql"] or ""):
        connection.execute("ALTER TABLE lifecycle_events RENAME TO lifecycle_events_old")
        connection.execute(
            """
            CREATE TABLE lifecycle_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                category TEXT,
                repo TEXT,
                tag TEXT,
                commit_hash TEXT,
                destination_path TEXT,
                message TEXT NOT NULL,
                created_at REAL NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS REAL))
            )
            """
        )
        connection.execute(
            """
            INSERT INTO lifecycle_events (
                id, event_type, category, repo, tag, commit_hash, destination_path, message, created_at
            )
            SELECT id, event_type, category, repo, tag, commit_hash, destination_path, message, created_at
            FROM lifecycle_events_old
            """
        )
        connection.execute("DROP TABLE lifecycle_events_old")

    # Files of the release a completed move is about (NULL = unknown: other events, and rows from before this column).
    event_columns = {row["name"] for row in connection.execute("PRAGMA table_info(lifecycle_events)").fetchall()}
    if "file_count" not in event_columns:
        connection.execute("ALTER TABLE lifecycle_events ADD COLUMN file_count INTEGER")

    # Indexes for queue polling and reporting performance.
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_job_queue_status_next_check_time
        ON job_queue(status, next_check_time)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_job_queue_created_at
        ON job_queue(created_at)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_job_queue_status_created_at
        ON job_queue(status, created_at)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_job_skip_details_job_id
        ON job_skip_details(job_id)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_job_skip_details_reason
        ON job_skip_details(reason)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_lifecycle_events_created_at
        ON lifecycle_events(created_at)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_lifecycle_events_event_type
        ON lifecycle_events(event_type)
        """
    )

    # Apply backward-compatible schema migrations for existing databases.
    existing_columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(job_queue)").fetchall()
    }
    if "downloaded_count" not in existing_columns:
        connection.execute(
            "ALTER TABLE job_queue ADD COLUMN downloaded_count INTEGER NOT NULL DEFAULT 0"
        )
    if "skipped_count" not in existing_columns:
        connection.execute(
            "ALTER TABLE job_queue ADD COLUMN skipped_count INTEGER NOT NULL DEFAULT 0"
        )
    if "total_items" not in existing_columns:
        connection.execute(
            "ALTER TABLE job_queue ADD COLUMN total_items INTEGER NOT NULL DEFAULT 0"
        )
    if "last_result" not in existing_columns:
        connection.execute(
            "ALTER TABLE job_queue ADD COLUMN last_result TEXT"
        )
    if "working_dir" not in existing_columns:
        connection.execute(
            "ALTER TABLE job_queue ADD COLUMN working_dir TEXT"
        )
    if "created_at" not in existing_columns:
        connection.execute(
            "ALTER TABLE job_queue ADD COLUMN created_at REAL"
        )
    if "updated_at" not in existing_columns:
        connection.execute(
            "ALTER TABLE job_queue ADD COLUMN updated_at REAL"
        )
    if "completed_at" not in existing_columns:
        connection.execute(
            "ALTER TABLE job_queue ADD COLUMN completed_at REAL"
        )
    # Size of the job's finished folder (NULL = not measured, e.g. jobs from before this column existed).
    if "folder_bytes" not in existing_columns:
        connection.execute("ALTER TABLE job_queue ADD COLUMN folder_bytes INTEGER")
    if "folder_files" not in existing_columns:
        connection.execute("ALTER TABLE job_queue ADD COLUMN folder_files INTEGER")

    # Backfill timestamps for rows created before timestamp columns existed.
    connection.execute(
        """
        UPDATE job_queue
        SET created_at = COALESCE(created_at, next_check_time, CAST(strftime('%s', 'now') AS REAL))
        WHERE created_at IS NULL
        """
    )
    connection.execute(
        """
        UPDATE job_queue
        SET updated_at = COALESCE(updated_at, created_at, next_check_time, CAST(strftime('%s', 'now') AS REAL))
        WHERE updated_at IS NULL
        """
    )

    # Single-row control channel for the running polling daemon (pause and
    # forced polls). Written by the GUI/CLI, read by the daemon; see
    # daemon_control.py for the semantics.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS daemon_control (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            paused INTEGER NOT NULL DEFAULT 0,
            poll_now_request REAL
        )
        """
    )
    # Session override for terminal log mirroring: NULL = follow config.json,
    # 1 = force on, 0 = force off. Added in v1.1.1.
    control_columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(daemon_control)").fetchall()
    }
    if "log_override" not in control_columns:
        connection.execute("ALTER TABLE daemon_control ADD COLUMN log_override INTEGER")
    # Epoch stamp of the latest graceful-stop request (GUI/CLI --stop).
    if "stop_request" not in control_columns:
        connection.execute("ALTER TABLE daemon_control ADD COLUMN stop_request REAL")
    # Epoch stamp of the latest "check folders now" request (GUI button / CLI --check-folders).
    if "check_folders_request" not in control_columns:
        connection.execute("ALTER TABLE daemon_control ADD COLUMN check_folders_request REAL")
    # Epoch stamp of the latest "poll one item" request (GUI button / CLI --poll-one).
    if "single_request" not in control_columns:
        connection.execute("ALTER TABLE daemon_control ADD COLUMN single_request REAL")
    # Session override for pushing snapshots to the web viewer: NULL = follow config.json, 1 = force on, 0 = force off.
    if "push_override" not in control_columns:
        connection.execute("ALTER TABLE daemon_control ADD COLUMN push_override INTEGER")

    # Latest folder count per repository (written by the daemon's limit checks, read by the GUI).
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS folder_counts (
            repo_key TEXT PRIMARY KEY,
            repo TEXT NOT NULL,
            folder_count INTEGER NOT NULL,
            counted_at REAL NOT NULL
        )
        """
    )

    connection.commit()
    return connection


def set_folder_count(connection: sqlite3.Connection, repo: str, folder_count: int, counted_at: float) -> None:
    """Remember how many release folders a repository had when they were last counted."""
    connection.execute(
        """
        INSERT INTO folder_counts (repo_key, repo, folder_count, counted_at) VALUES (?, ?, ?, ?)
        ON CONFLICT(repo_key) DO UPDATE SET
            repo = excluded.repo, folder_count = excluded.folder_count, counted_at = excluded.counted_at
        """,
        (str(repo).strip().lower(), str(repo).strip(), int(folder_count), float(counted_at)),
    )
    connection.commit()


def store_folder_counts(connection: sqlite3.Connection, counts: Mapping[str, Optional[int]], counted_at: float) -> None:
    """Store (or, for None, delete) the folder counts of many repositories in one transaction."""
    for repo, folder_count in counts.items():
        key = str(repo).strip().lower()
        if folder_count is None:
            connection.execute("DELETE FROM folder_counts WHERE repo_key = ?", (key,))
        else:
            connection.execute(
                """
                INSERT INTO folder_counts (repo_key, repo, folder_count, counted_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(repo_key) DO UPDATE SET
                    repo = excluded.repo, folder_count = excluded.folder_count, counted_at = excluded.counted_at
                """,
                (key, str(repo).strip(), int(folder_count), float(counted_at)),
            )
    connection.commit()


def get_release_types_by_repo(connection: sqlite3.Connection, repo: Optional[str] = None) -> dict[str, set[str]]:
    """{repo: release types its jobs had} from job_queue (read-only); `repo` limits it to that exact name."""
    query = "SELECT DISTINCT repo, release_type FROM job_queue WHERE release_type IS NOT NULL AND TRIM(release_type) <> ''"
    rows = (
        connection.execute(query + " AND repo = ?", (repo,)).fetchall()
        if repo is not None
        else connection.execute(query).fetchall()
    )
    found: dict[str, set[str]] = {}
    for row in rows:
        found.setdefault(str(row[0]), set()).add(str(row[1]))
    return found


def delete_folder_counts(connection: sqlite3.Connection, keep_repos: Optional[Iterable[str]] = None, repo: Optional[str] = None) -> int:
    """Delete one repository's count, or every count except those of `keep_repos` (names, any case)."""
    if repo is not None:
        cursor = connection.execute("DELETE FROM folder_counts WHERE repo_key = ?", (str(repo).strip().lower(),))
    else:
        keep = sorted({str(name).strip().lower() for name in (keep_repos or [])})
        if keep:
            cursor = connection.execute(
                f"DELETE FROM folder_counts WHERE repo_key NOT IN ({','.join('?' * len(keep))})", keep
            )
        else:
            cursor = connection.execute("DELETE FROM folder_counts")
    connection.commit()
    return cursor.rowcount


def get_folder_counts(connection: sqlite3.Connection) -> dict[Any, dict[str, Any]]:
    """{lower-cased repo: {"folder_count": int, "counted_at": float}} (read-only)."""
    rows = connection.execute("SELECT repo_key, folder_count, counted_at FROM folder_counts").fetchall()
    return {row[0]: {"folder_count": row[1], "counted_at": row[2]} for row in rows}


# Asset state helpers.

def load_release_state(connection: sqlite3.Connection, release_key: str) -> dict[Any, Any]:
    """Return stored asset state for a release key."""
    rows = connection.execute(
        """
        SELECT item_key, file_name, file_path, size, last_modified, etag,
               expected_signature, local_size, local_mtime
        FROM asset_state
        WHERE release_key = ?
        """,
        (release_key,),
    ).fetchall()

    state = {}
    for row in rows:
        state[row["item_key"]] = {
            "file_name": row["file_name"],
            "file_path": row["file_path"],
            "size": row["size"],
            "last_modified": row["last_modified"],
            "etag": row["etag"],
            "expected_signature": row["expected_signature"],
            "local_size": row["local_size"],
            "local_mtime": row["local_mtime"],
        }
    return state


def save_state_entry(connection: sqlite3.Connection, release_key: str, item_key: str, file_name: str, rel_file_path: Optional[str], expected_signature: Optional[str], remote_size: Any, remote_last_modified: Any, remote_etag: Any, base_dir: str) -> None:
    """Insert or update one asset-state record using a relative path."""
    # Reconstruct the absolute path for local filesystem checks
    try:
        if rel_file_path is None:
            raise OSError("no file path")
        abs_path = os.path.join(base_dir, rel_file_path)
        local_size = os.path.getsize(abs_path)
        local_mtime = os.path.getmtime(abs_path)
    except OSError:
        local_size = None
        local_mtime = None

    connection.execute(
        """
        INSERT INTO asset_state (
            release_key, item_key, file_name, file_path, size, last_modified,
            etag, expected_signature, local_size, local_mtime
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(release_key, item_key) DO UPDATE SET
            file_name = excluded.file_name,
            file_path = excluded.file_path,
            size = excluded.size,
            last_modified = excluded.last_modified,
            etag = excluded.etag,
            expected_signature = excluded.expected_signature,
            local_size = excluded.local_size,
            local_mtime = excluded.local_mtime
        """,
        (release_key, item_key, file_name, rel_file_path, remote_size, remote_last_modified, remote_etag, expected_signature, local_size, local_mtime),
    )
    connection.commit()


def prune_release_state(connection: sqlite3.Connection, release_key: str, valid_item_keys: Iterable[str], base_dir: str) -> None:
    """Delete stale asset-state rows using dynamically constructed absolute paths."""
    rows = connection.execute("SELECT item_key, file_path FROM asset_state WHERE release_key = ?", (release_key,)).fetchall()
    
    stale_keys = []
    for row in rows:
        item_key = row["item_key"]
        rel_path = row["file_path"]
        
        if not rel_path:
            stale_keys.append(item_key)
            continue
            
        abs_path = os.path.join(base_dir, rel_path)
        if item_key not in valid_item_keys or not os.path.exists(abs_path):
            stale_keys.append(item_key)

    if stale_keys:
        connection.executemany(
            "DELETE FROM asset_state WHERE release_key = ? AND item_key = ?",
            [(release_key, item_key) for item_key in stale_keys],
        )
        connection.commit()


# Queue state helpers.

def enqueue_job(connection: sqlite3.Connection, repo: str, tag: str, release_type: Optional[str] = None, next_check_time: Optional[float] = None, expected_commit: Optional[str] = None) -> int:
    """Insert a new queued job row and return its row id."""
    if next_check_time is None:
        next_check_time = 0.0

    cursor = connection.execute(
        """
        INSERT INTO job_queue (
            repo,
            tag,
            release_type,
            status,
            attempt_count,
            next_check_time,
            expected_commit,
            downloaded_count,
            skipped_count,
            total_items,
            working_dir,
            last_result,
            created_at,
            updated_at,
            completed_at
        )
        VALUES (?, ?, ?, 'PENDING', 0, ?, ?, 0, 0, 0, NULL, NULL, CAST(strftime('%s', 'now') AS REAL), CAST(strftime('%s', 'now') AS REAL), NULL)
        """,
        (repo, tag, release_type, float(next_check_time), expected_commit),
    )
    connection.commit()
    job_id = cursor.lastrowid
    if job_id is None:  # cannot happen after a successful INSERT; says so instead of returning None as an id
        raise RuntimeError("SQLite did not report a row id for the new job")
    return job_id


def get_pending_job_for_release(connection: sqlite3.Connection, repo: str, tag: str, release_type: Optional[str] = None, expected_commit: Optional[str] = None, exclude_job_id: Optional[int] = None) -> Any:
    """Return one pending job for the same release identity, optionally matching commit."""
    conditions = [
        "status = 'PENDING'",
        "repo = ?",
        "tag = ?",
        "(release_type = ? OR (release_type IS NULL AND ? IS NULL))",
    ]
    params = [repo, tag, release_type, release_type]

    if expected_commit is not None:
        conditions.append("expected_commit = ?")
        params.append(expected_commit)

    if exclude_job_id is not None:
        conditions.append("id <> ?")
        params.append(int(exclude_job_id))

    query = f"""
        SELECT
            id,
            repo,
            tag,
            release_type,
            status,
            attempt_count,
            next_check_time,
            created_at,
            expected_commit,
            downloaded_count,
            skipped_count,
            total_items,
            working_dir,
            last_result
        FROM job_queue
        WHERE {' AND '.join(conditions)}
        ORDER BY created_at ASC, id ASC
        LIMIT 1
    """

    return connection.execute(query, tuple(params)).fetchone()


def get_pending_jobs_for_release(connection: sqlite3.Connection, repo: str, tag: str, release_type: Optional[str] = None) -> list[Any]:
    """Return pending jobs for one release identity ordered by creation time."""
    return connection.execute(
        """
        SELECT
            id,
            repo,
            tag,
            release_type,
            status,
            attempt_count,
            next_check_time,
            created_at,
            expected_commit,
            downloaded_count,
            skipped_count,
            total_items,
            working_dir,
            last_result
        FROM job_queue
        WHERE status = 'PENDING'
          AND repo = ?
          AND tag = ?
          AND (
                release_type = ?
                OR (release_type IS NULL AND ? IS NULL)
              )
        ORDER BY created_at ASC, id ASC
        """,
        (repo, tag, release_type, release_type),
    ).fetchall()


def supersede_pending_jobs_for_release(
    connection: sqlite3.Connection,
    repo: str,
    tag: str,
    release_type: Optional[str] = None,
    replacement_expected_commit: Optional[str] = None,
    last_result: str = "SUPERSEDED_REPLACED_BY_NEW_NOTIFICATION",
) -> int:
    """Supersede pending jobs for a release identity and return affected row count."""
    cursor = connection.execute(
        """
        UPDATE job_queue
        SET status = 'SUPERSEDED',
            expected_commit = COALESCE(?, expected_commit),
            last_result = ?,
            updated_at = CAST(strftime('%s', 'now') AS REAL),
            completed_at = CAST(strftime('%s', 'now') AS REAL)
        WHERE status = 'PENDING'
          AND repo = ?
          AND tag = ?
          AND (
                release_type = ?
                OR (release_type IS NULL AND ? IS NULL)
              )
        """,
        (
            replacement_expected_commit,
            last_result,
            repo,
            tag,
            release_type,
            release_type,
        ),
    )
    connection.commit()
    return int(cursor.rowcount or 0)


def get_due_jobs(connection: sqlite3.Connection, now_timestamp: float, limit: Optional[int] = None) -> list[Any]:
    """Return jobs that are ready to run, sorted by schedule time then id."""
    if limit is not None:
        return connection.execute(
            """
            SELECT
                id,
                repo,
                tag,
                release_type,
                status,
                attempt_count,
                next_check_time,
                created_at,
                expected_commit,
                downloaded_count,
                skipped_count,
                total_items,
                working_dir,
                last_result
            FROM job_queue
            WHERE status = 'PENDING' AND next_check_time <= ?
            ORDER BY next_check_time ASC, id ASC
            LIMIT ?
            """,
            (float(now_timestamp), int(limit)),
        ).fetchall()

    return connection.execute(
        """
        SELECT
            id,
            repo,
            tag,
            release_type,
            status,
            attempt_count,
            next_check_time,
            created_at,
            expected_commit,
            downloaded_count,
            skipped_count,
            total_items,
            working_dir,
            last_result
        FROM job_queue
        WHERE status = 'PENDING' AND next_check_time <= ?
        ORDER BY next_check_time ASC, id ASC
        """,
        (float(now_timestamp),),
    ).fetchall()


def get_pending_jobs(connection: sqlite3.Connection) -> list[Any]:
    """Return all pending queue jobs ordered by creation time."""
    return connection.execute(
        """
        SELECT
            id,
            repo,
            tag,
            release_type,
            status,
            attempt_count,
            next_check_time,
            created_at,
            expected_commit,
            downloaded_count,
            skipped_count,
            total_items,
            working_dir,
            last_result
        FROM job_queue
        WHERE status = 'PENDING'
        ORDER BY created_at ASC, id ASC
        """
    ).fetchall()


def get_next_pending_job(connection: sqlite3.Connection) -> Any:
    """Return the next scheduled pending job, or None when queue is empty."""
    return connection.execute(
        """
        SELECT
            id,
            repo,
            tag,
            release_type,
            status,
            attempt_count,
            next_check_time,
            created_at,
            expected_commit,
            downloaded_count,
            skipped_count,
            total_items,
            working_dir,
            last_result
        FROM job_queue
        WHERE status = 'PENDING'
        ORDER BY next_check_time ASC, id ASC
        LIMIT 1
        """
    ).fetchone()


_LIMIT_WARNING_REPO = re.compile(r"Folder limit warning: (\S+) currently has ")


def purge_limit_warnings_for_repo(connection: sqlite3.Connection, repo: str, dry_run: bool = False) -> int:
    """Delete the folder-limit warnings written for one repository; returns the count.

    Matched on the `repo` column (case-insensitive); rows from before 2.17 have none and are matched on the
    message's fixed start instead (no LIKE: repo names contain "_", a wildcard there).
    """
    prefix = f"Folder limit warning: {repo} currently has "
    where = (
        "category = 'LIMIT' AND (LOWER(repo) = LOWER(?) "
        "OR (repo IS NULL AND LOWER(SUBSTR(message, 1, ?)) = LOWER(?)))"
    )
    params = (repo, len(prefix), prefix)
    if dry_run:
        return int(connection.execute(f"SELECT COUNT(*) FROM lifecycle_events WHERE {where}", params).fetchone()[0])
    cursor = connection.execute(f"DELETE FROM lifecycle_events WHERE {where}", params)
    connection.commit()
    return cursor.rowcount


def get_repos_with_limit_warnings(connection: sqlite3.Connection) -> set[Any]:
    """Lower-cased owner/repo names that have at least one folder-limit warning stored (read-only).

    Read from the `repo` column; rows from before 2.17 have none, and their repository is read from the text
    ("Folder limit warning: owner/repo currently has ...").
    """
    found = {
        str(repo).lower()
        for (repo,) in connection.execute(
            "SELECT DISTINCT repo FROM lifecycle_events WHERE category = 'LIMIT' AND repo IS NOT NULL"
        ).fetchall()
    }
    for (message,) in connection.execute(
        "SELECT DISTINCT message FROM lifecycle_events WHERE category = 'LIMIT' AND repo IS NULL AND message IS NOT NULL"
    ).fetchall():
        match = _LIMIT_WARNING_REPO.match(message)
        if match:
            found.add(match.group(1).lower())
    return found


def get_failed_jobs_since(connection: sqlite3.Connection, since_epoch: float) -> list[dict[Any, Any]]:
    """Return jobs that ended FAILED at or after `since_epoch` (read-only), oldest first, for the GUI's notifications.

    Times have whole-second resolution, so the caller drops the ids it has already reported at the boundary.
    """
    rows = connection.execute(
        """
        SELECT id, repo, tag, completed_at
        FROM job_queue
        WHERE status = 'FAILED' AND completed_at >= ?
        ORDER BY completed_at, id
        """,
        (float(since_epoch),),
    ).fetchall()
    return [dict(row) for row in rows]


def get_repo_job_summaries(connection: sqlite3.Connection) -> dict[Any, Any]:
    """Return one read-only job_queue summary per repo, keyed by lower-cased owner/repo (GUI Mappings table).

    latest_* come from the newest non-SUPERSEDED job (None if only superseded ones exist); pending_next_check and
    pending_attempts from the earliest PENDING job (None if nothing is pending); last_activity is the newest
    updated_at of any job.
    """
    summaries = {}

    rows = connection.execute(
        """
        SELECT repo, MAX(updated_at) AS last_activity
        FROM job_queue
        GROUP BY repo
        """
    ).fetchall()
    for row in rows:
        summaries[row["repo"].lower()] = {
            "last_activity": row["last_activity"],
            "latest_tag": None,
            "latest_release_type": None,
            "latest_status": None,
            "latest_updated_at": None,
            "latest_downloaded": 0,
            "latest_skipped": 0,
            "latest_total": 0,
            "pending_next_check": None,
            "pending_attempts": 0,
            "pending_count": 0,  # how many PENDING jobs the repo has (several builds/releases can wait at once)
            "pending_jobs": [],  # those jobs, earliest check time first: {"tag", "release_type", "attempts", "next_check"}
        }

    latest_rows = connection.execute(
        """
        SELECT repo, tag, release_type, status, updated_at, downloaded_count, skipped_count, total_items
        FROM job_queue
        WHERE id IN (
            SELECT MAX(id) FROM job_queue WHERE status != 'SUPERSEDED' GROUP BY repo
        )
        """
    ).fetchall()
    for row in latest_rows:
        summary = summaries[row["repo"].lower()]
        summary["latest_tag"] = row["tag"]
        summary["latest_release_type"] = row["release_type"]
        summary["latest_status"] = row["status"]
        summary["latest_updated_at"] = row["updated_at"]
        summary["latest_downloaded"] = row["downloaded_count"]
        summary["latest_skipped"] = row["skipped_count"]
        summary["latest_total"] = row["total_items"]

    pending_rows = connection.execute(
        """
        SELECT repo, tag, release_type, next_check_time, attempt_count
        FROM job_queue
        WHERE status = 'PENDING'
        ORDER BY next_check_time DESC, id DESC
        """
    ).fetchall()
    # Ordered descending so the earliest pending job per repo is written last and wins.
    for row in pending_rows:
        summary = summaries[row["repo"].lower()]
        summary["pending_next_check"] = row["next_check_time"]
        summary["pending_attempts"] = row["attempt_count"]
        summary["pending_count"] += 1
        summary["pending_jobs"].append(
            {
                "tag": row["tag"],
                "release_type": row["release_type"],
                "attempts": row["attempt_count"],
                "next_check": row["next_check_time"],
            }
        )
    for summary in summaries.values():
        summary["pending_jobs"].reverse()  # earliest check time first, the one the row's Step cells describe

    # The newest notification of a repository that was switched off (no job exists for it); repos that have
    # never had a job get a summary of their own so the table can show what they announced.
    skipped_rows = connection.execute(
        """
        SELECT repo, tag, category, created_at
        FROM lifecycle_events
        WHERE id IN (
            SELECT MAX(id) FROM lifecycle_events WHERE event_type = 'SKIPPED_INACTIVE' GROUP BY LOWER(repo)
        )
        """
    ).fetchall()
    for row in skipped_rows:
        if not row["repo"]:
            continue
        summary = summaries.setdefault(
            row["repo"].lower(),
            {
                "last_activity": row["created_at"],
                "latest_tag": None,
                "latest_release_type": None,
                "latest_status": None,
                "latest_updated_at": None,
                "latest_downloaded": 0,
                "latest_skipped": 0,
                "latest_total": 0,
                "pending_next_check": None,
                "pending_attempts": 0,
                "pending_count": 0,
                "pending_jobs": [],
            },
        )
        summary["skipped_tag"] = row["tag"]
        summary["skipped_release_type"] = row["category"]
        summary["skipped_at"] = row["created_at"]

    return summaries


def get_jobs_by_ids(connection: sqlite3.Connection, job_ids: Iterable[int]) -> list[Any]:
    """Return queue jobs for the provided IDs."""
    normalized_ids = sorted({int(job_id) for job_id in job_ids})
    if not normalized_ids:
        return []

    placeholders = ",".join(["?"] * len(normalized_ids))
    return connection.execute(
        f"""
        SELECT
            id,
            repo,
            tag,
            release_type,
            status,
            attempt_count,
            next_check_time,
            created_at,
            expected_commit,
            downloaded_count,
            skipped_count,
            total_items,
            working_dir,
            last_result
        FROM job_queue
        WHERE id IN ({placeholders})
        ORDER BY id ASC
        """,
        tuple(normalized_ids),
    ).fetchall()


def supersede_pending_jobs_by_ids(
    connection: sqlite3.Connection,
    job_ids: Iterable[int],
    last_result: str = "SUPERSEDED_MANUAL_REMOVE",
) -> list[Any]:
    """Mark specific pending jobs as SUPERSEDED and return removed rows."""
    normalized_ids = sorted({int(job_id) for job_id in job_ids})
    if not normalized_ids:
        return []

    placeholders = ",".join(["?"] * len(normalized_ids))
    pending_rows = connection.execute(
        f"""
        SELECT
            id,
            repo,
            tag,
            release_type,
            status,
            attempt_count,
            expected_commit,
                        downloaded_count,
                        skipped_count,
                        total_items,
                        working_dir,
            last_result,
            next_check_time
        FROM job_queue
        WHERE status = 'PENDING'
          AND id IN ({placeholders})
        ORDER BY id ASC
        """,
        tuple(normalized_ids),
    ).fetchall()

    if not pending_rows:
        return []

    removable_ids = [int(row["id"]) for row in pending_rows]
    remove_placeholders = ",".join(["?"] * len(removable_ids))
    connection.execute(
        f"""
        UPDATE job_queue
        SET status = 'SUPERSEDED',
            last_result = ?,
            updated_at = CAST(strftime('%s', 'now') AS REAL),
            completed_at = CAST(strftime('%s', 'now') AS REAL)
        WHERE status = 'PENDING'
          AND id IN ({remove_placeholders})
        """,
        (last_result, *removable_ids),
    )
    connection.commit()
    return pending_rows


def supersede_duplicate_pending_jobs(connection: sqlite3.Connection) -> int:
    """Mark duplicate pending jobs as SUPERSEDED, keeping the oldest per release+commit."""
    pending_rows = connection.execute(
        """
        SELECT
            id,
            repo,
            tag,
            release_type,
            expected_commit,
            attempt_count,
            downloaded_count,
            skipped_count,
            total_items
        FROM job_queue
        WHERE status = 'PENDING'
        ORDER BY created_at ASC, id ASC
        """
    ).fetchall()

    seen_release_keys = set()
    duplicate_rows = []

    for row in pending_rows:
        release_key = (
            row["repo"],
            row["tag"],
            row["release_type"],
            row["expected_commit"],
        )
        if release_key in seen_release_keys:
            duplicate_rows.append(row)
            continue
        seen_release_keys.add(release_key)

    if not duplicate_rows:
        return 0

    for row in duplicate_rows:
        connection.execute(
            """
            UPDATE job_queue
            SET status = 'SUPERSEDED',
                attempt_count = ?,
                expected_commit = ?,
                downloaded_count = ?,
                skipped_count = ?,
                total_items = ?,
                last_result = 'SUPERSEDED_DUPLICATE_PENDING',
                updated_at = CAST(strftime('%s', 'now') AS REAL),
                completed_at = CAST(strftime('%s', 'now') AS REAL)
            WHERE id = ?
            """,
            (
                int(row["attempt_count"] or 0),
                row["expected_commit"],
                int(row["downloaded_count"] or 0),
                int(row["skipped_count"] or 0),
                int(row["total_items"] or 0),
                int(row["id"]),
            ),
        )

    connection.commit()
    return len(duplicate_rows)


def mark_job_completed(
    connection: sqlite3.Connection,
    job_id: int,
    attempt_count: Optional[int] = None,
    downloaded_count: int = 0,
    skipped_count: int = 0,
    total_items: int = 0,
    last_result: str = "SUCCESS",
) -> None:
    """Mark a queued job as completed."""
    if attempt_count is None:
        connection.execute(
            """
            UPDATE job_queue
            SET status = 'COMPLETED',
                downloaded_count = ?,
                skipped_count = ?,
                total_items = ?,
                last_result = ?,
                updated_at = CAST(strftime('%s', 'now') AS REAL),
                completed_at = CAST(strftime('%s', 'now') AS REAL)
            WHERE id = ?
            """,
            (int(downloaded_count), int(skipped_count), int(total_items), last_result, job_id),
        )
    else:
        connection.execute(
            """
            UPDATE job_queue
            SET status = 'COMPLETED',
                attempt_count = ?,
                downloaded_count = ?,
                skipped_count = ?,
                total_items = ?,
                last_result = ?,
                updated_at = CAST(strftime('%s', 'now') AS REAL),
                completed_at = CAST(strftime('%s', 'now') AS REAL)
            WHERE id = ?
            """,
            (
                int(attempt_count),
                int(downloaded_count),
                int(skipped_count),
                int(total_items),
                last_result,
                job_id,
            ),
        )
    connection.commit()


def mark_job_failed(
    connection: sqlite3.Connection,
    job_id: int,
    attempt_count: Optional[int] = None,
    expected_commit: Optional[str] = None,
    downloaded_count: int = 0,
    skipped_count: int = 0,
    total_items: int = 0,
    last_result: str = "FAILED",
) -> None:
    """Mark a queued job as failed (no remaining retry intervals)."""
    if attempt_count is None:
        connection.execute(
            """
            UPDATE job_queue
            SET status = 'FAILED',
                expected_commit = ?,
                downloaded_count = ?,
                skipped_count = ?,
                total_items = ?,
                last_result = ?,
                updated_at = CAST(strftime('%s', 'now') AS REAL),
                completed_at = CAST(strftime('%s', 'now') AS REAL)
            WHERE id = ?
            """,
            (
                expected_commit,
                int(downloaded_count),
                int(skipped_count),
                int(total_items),
                last_result,
                job_id,
            ),
        )
    else:
        connection.execute(
            """
            UPDATE job_queue
            SET status = 'FAILED',
                attempt_count = ?,
                expected_commit = ?,
                downloaded_count = ?,
                skipped_count = ?,
                total_items = ?,
                last_result = ?,
                updated_at = CAST(strftime('%s', 'now') AS REAL),
                completed_at = CAST(strftime('%s', 'now') AS REAL)
            WHERE id = ?
            """,
            (
                int(attempt_count),
                expected_commit,
                int(downloaded_count),
                int(skipped_count),
                int(total_items),
                last_result,
                job_id,
            ),
        )
    connection.commit()


def mark_job_superseded(
    connection: sqlite3.Connection,
    job_id: int,
    attempt_count: Optional[int] = None,
    expected_commit: Optional[str] = None,
    downloaded_count: int = 0,
    skipped_count: int = 0,
    total_items: int = 0,
    last_result: str = "SUPERSEDED",
) -> None:
    """Mark a queued job as superseded by a newer commit/job."""
    if attempt_count is None:
        connection.execute(
            """
            UPDATE job_queue
            SET status = 'SUPERSEDED',
                expected_commit = ?,
                downloaded_count = ?,
                skipped_count = ?,
                total_items = ?,
                last_result = ?,
                updated_at = CAST(strftime('%s', 'now') AS REAL),
                completed_at = CAST(strftime('%s', 'now') AS REAL)
            WHERE id = ?
            """,
            (
                expected_commit,
                int(downloaded_count),
                int(skipped_count),
                int(total_items),
                last_result,
                job_id,
            ),
        )
    else:
        connection.execute(
            """
            UPDATE job_queue
            SET status = 'SUPERSEDED',
                attempt_count = ?,
                expected_commit = ?,
                downloaded_count = ?,
                skipped_count = ?,
                total_items = ?,
                last_result = ?,
                updated_at = CAST(strftime('%s', 'now') AS REAL),
                completed_at = CAST(strftime('%s', 'now') AS REAL)
            WHERE id = ?
            """,
            (
                int(attempt_count),
                expected_commit,
                int(downloaded_count),
                int(skipped_count),
                int(total_items),
                last_result,
                job_id,
            ),
        )
    connection.commit()


def reschedule_job(
    connection: sqlite3.Connection,
    job_id: int,
    next_check_time: float,
    attempt_count: int,
    expected_commit: Optional[str] = None,
    downloaded_count: int = 0,
    skipped_count: int = 0,
    total_items: int = 0,
    working_dir: Optional[str] = None,
    last_result: str = "RETRY",
) -> None:
    """Update a queued job with a new schedule and attempt counter."""
    connection.execute(
        """
        UPDATE job_queue
        SET status = 'PENDING',
            next_check_time = ?,
            attempt_count = ?,
            expected_commit = ?,
            downloaded_count = ?,
            skipped_count = ?,
            total_items = ?,
            working_dir = COALESCE(?, working_dir),
            last_result = ?,
            updated_at = CAST(strftime('%s', 'now') AS REAL),
            completed_at = NULL
        WHERE id = ?
        """,
        (
            float(next_check_time),
            int(attempt_count),
            expected_commit,
            int(downloaded_count),
            int(skipped_count),
            int(total_items),
            working_dir,
            last_result,
            job_id,
        ),
    )
    connection.commit()


def get_pending_jobs_for_repo(connection: sqlite3.Connection, repo: str) -> list[Any]:
    """Return one repository's PENDING jobs (any capitalisation of owner/repo), newest job first."""
    return connection.execute(
        """
        SELECT id, repo, tag, release_type, attempt_count, next_check_time, created_at
        FROM job_queue
        WHERE status = 'PENDING' AND LOWER(repo) = LOWER(?)
        ORDER BY id DESC
        """,
        (repo,),
    ).fetchall()


def finish_job_now(connection: sqlite3.Connection, job_id: int, steps: int, now: Optional[float] = None) -> bool:
    """Skip a PENDING job's remaining re-check waits: put it on its last step and make it due now.

    The worker finalizes a job when `attempt_count + 1` passes the number of re-check steps, so the next poll runs
    one more real check (downloads what is missing) and then finalizes it through the normal path. Returns False
    when the job is not PENDING any more. Never lowers an attempt count or postpones a check.
    """
    due = time.time() if now is None else float(now)
    cursor = connection.execute(
        """
        UPDATE job_queue
        SET attempt_count = MAX(attempt_count, ?),
            next_check_time = MIN(next_check_time, ?),
            updated_at = CAST(strftime('%s', 'now') AS REAL)
        WHERE id = ? AND status = 'PENDING'
        """,
        (int(steps), due, int(job_id)),
    )
    connection.commit()
    return cursor.rowcount > 0


def update_job_for_manual_check(
    connection: sqlite3.Connection,
    job_id: int,
    expected_commit: Optional[str] = None,
    downloaded_count: int = 0,
    skipped_count: int = 0,
    total_items: int = 0,
    working_dir: Optional[str] = None,
    last_result: str = "MANUAL_CHECK",
) -> None:
    """Update a pending job's counters and result without changing its retry schedule."""
    connection.execute(
        """
        UPDATE job_queue
        SET status = 'PENDING',
            expected_commit = ?,
            downloaded_count = ?,
            skipped_count = ?,
            total_items = ?,
            working_dir = COALESCE(?, working_dir),
            last_result = ?,
            updated_at = CAST(strftime('%s', 'now') AS REAL),
            completed_at = NULL
        WHERE id = ?
        """,
        (
            expected_commit,
            int(downloaded_count),
            int(skipped_count),
            int(total_items),
            working_dir,
            last_result,
            job_id,
        ),
    )
    connection.commit()


def save_job_skip_details(connection: sqlite3.Connection, job_id: int, attempt_count: int, skipped_items: Any) -> None:
    """Persist skipped item details for a queue job attempt."""
    if not skipped_items:
        return

    rows = []
    for item in skipped_items:
        if not isinstance(item, dict):
            continue
        rows.append(
            (
                int(job_id),
                int(attempt_count),
                item.get("item_key"),
                item.get("file_name"),
                item.get("reason") or "unknown",
            )
        )

    if not rows:
        return

    connection.executemany(
        """
        INSERT INTO job_skip_details (
            job_id,
            attempt_count,
            item_key,
            file_name,
            reason
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        rows,
    )
    connection.commit()


def get_previous_successful_completed_job(
    connection: sqlite3.Connection, repo: str, tag: str, release_type: Optional[str], exclude_job_id: int, match_tag: bool = True, finished_before: Optional[float] = None
) -> Any:
    """Return the previous successful completed job for the same repo and release_type.

    match_tag=True also requires the same tag; False accepts the newest earlier success of the repository.
    `finished_before` (a completed_at stamp) limits the search to jobs finished before it, so a report about an
    old job is not compared with a newer one.
    """
    tag_condition = "AND (tag = ? OR (tag IS NULL AND ? IS NULL))" if match_tag else ""
    params = [int(exclude_job_id), repo]
    if match_tag:
        params += [tag, tag]
    params += [release_type, release_type]
    time_condition = ""
    if finished_before is not None:
        # Jobs finishing in the same second are told apart by id (a later job has a higher id).
        time_condition = "AND (completed_at < ? OR (completed_at = ? AND id < ?))"
        params += [float(finished_before), float(finished_before), int(exclude_job_id)]
    return connection.execute(
        f"""
        SELECT
            id,
            repo,
            tag,
            release_type,
            total_items,
            downloaded_count,
            skipped_count,
            completed_at
        FROM job_queue
        WHERE id <> ?
          AND status = 'COMPLETED'
          AND last_result = 'SUCCESS'
          AND repo = ?
          {tag_condition}
          AND (
                release_type = ?
                OR (release_type IS NULL AND ? IS NULL)
              )
          {time_condition}
        ORDER BY completed_at DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()


# Lifecycle event helpers.

def insert_lifecycle_event(
    connection: sqlite3.Connection,
    event_type: str,
    message: str,
    category: Optional[str] = None,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    commit_hash: Optional[str] = None,
    destination_path: Optional[str] = None,
    file_count: Optional[int] = None,
) -> int:
    """Insert one lifecycle event row and return its row id."""
    cursor = connection.execute(
        """
        INSERT INTO lifecycle_events (
            event_type, category, repo, tag, commit_hash, destination_path, message, file_count, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, CAST(strftime('%s', 'now') AS REAL))
        """,
        (event_type, category, repo, tag, commit_hash, destination_path, message, file_count),
    )
    connection.commit()
    event_id = cursor.lastrowid
    if event_id is None:  # cannot happen after a successful INSERT; says so instead of returning None as an id
        raise RuntimeError("SQLite did not report a row id for the new event")
    return event_id


def get_lifecycle_events(connection: sqlite3.Connection, limit: Optional[int] = 20, event_type: Optional[str] = None, repo_filter: Optional[str] = None) -> list[Any]:
    """Return recent lifecycle events, newest first, optionally filtered."""
    conditions = []
    params: list = []

    if event_type:
        conditions.append("event_type = ?")
        params.append(event_type)

    if repo_filter:
        conditions.append("LOWER(repo) LIKE ?")
        params.append(f"%{repo_filter.lower()}%")

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    limit_clause = "" if limit is None else "LIMIT ?"
    if limit is not None:
        params.append(int(limit))

    query = f"""
        SELECT id, event_type, category, repo, tag, commit_hash, destination_path, message, created_at
        FROM lifecycle_events
        {where_clause}
        ORDER BY created_at DESC, id DESC
        {limit_clause}
    """
    return connection.execute(query, params).fetchall()


def get_existing_event_ids(connection: sqlite3.Connection, ids: Iterable[int]) -> set[Any]:
    """The subset of `ids` that still exists in lifecycle_events (read-only primary-key lookup)."""
    ids = [int(i) for i in ids]
    found = set()
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        rows = connection.execute(
            f"SELECT id FROM lifecycle_events WHERE id IN ({','.join('?' * len(chunk))})", chunk
        ).fetchall()
        found.update(row[0] for row in rows)
    return found


def _tab_event_filter(event_types: Sequence[str], categories: Optional[Sequence[str]], exclude_categories: Sequence[str]) -> tuple[list[str], List[Any]]:
    """WHERE conditions and params selecting the events of one GUI status tab."""
    conditions = [f"event_type IN ({','.join('?' * len(event_types))})"]
    params: List[Any] = list(event_types)
    if categories:
        conditions.append(f"category IN ({','.join('?' * len(categories))})")
        params.extend(categories)
    if exclude_categories:
        conditions.append(f"(category IS NULL OR category NOT IN ({','.join('?' * len(exclude_categories))}))")
        params.extend(exclude_categories)
    return conditions, params


def purge_events_for_tab(connection: sqlite3.Connection, event_types: Sequence[str], categories: Optional[Sequence[str]] = None, exclude_categories: Sequence[str] = (), dry_run: bool = False) -> int:
    """Delete exactly the events a GUI status tab lists (same filter as get_events_for_tab); returns the count.

    With dry_run=True nothing is deleted and the number of matching events is returned.
    """
    conditions, params = _tab_event_filter(event_types, categories, exclude_categories)
    where = " AND ".join(conditions)
    if dry_run:
        return int(connection.execute(f"SELECT COUNT(*) FROM lifecycle_events WHERE {where}", params).fetchone()[0])
    cursor = connection.execute(f"DELETE FROM lifecycle_events WHERE {where}", params)
    connection.commit()
    return cursor.rowcount


def get_events_for_tab(
    connection: sqlite3.Connection,
    event_types: Sequence[str],
    categories: Optional[Sequence[str]] = None,
    exclude_categories: Sequence[str] = (),
    after_id: Optional[int] = None,
    limit: int = 500,
) -> list[dict[Any, Any]]:
    """Return lifecycle events for one GUI status tab, newest first (read-only).

    event_types/categories are allow-lists (categories=None means any), exclude_categories drops
    events of those categories (events without a category are kept), after_id returns only events
    with a larger id, so a poll that finds nothing new is a cheap indexed query.
    """
    conditions, params = _tab_event_filter(event_types, categories, exclude_categories)
    if after_id is not None:
        conditions.append("id > ?")
        params.append(int(after_id))
    params.append(int(limit))
    rows = connection.execute(
        f"""
        SELECT id, event_type, category, repo, tag, destination_path, message, file_count, created_at
        FROM lifecycle_events
        WHERE {' AND '.join(conditions)}
        ORDER BY id DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [dict(row) for row in rows]


def get_storage_stats(connection: sqlite3.Connection) -> dict[str, Any]:
    """Return read-only size and growth figures for state.db (used by the --perf-report diagnostics)."""
    def scalar(sql: str, params: Sequence[Any] = ()) -> Any:
        """Run a query and return its single value, or None when there is no row or the value is NULL."""
        row = connection.execute(sql, params).fetchone()
        return None if row is None or row[0] is None else row[0]

    def grouped(sql: str) -> dict[str, int]:
        """Run a two-column query and return it as {first column as text: second column as int}."""
        return {str(row[0]): int(row[1]) for row in connection.execute(sql).fetchall()}

    week_ago = scalar("SELECT CAST(strftime('%s', 'now') AS REAL) - 7 * 86400")
    return {
        "tables": {
            name: int(scalar(f"SELECT COUNT(*) FROM {name}") or 0)
            for name in ("job_queue", "job_skip_details", "lifecycle_events", "asset_state")
        },
        "jobs_by_status": grouped("SELECT status, COUNT(*) FROM job_queue GROUP BY status"),
        "events_by_type": grouped("SELECT event_type, COUNT(*) FROM lifecycle_events GROUP BY event_type"),
        "oldest_job_at": scalar("SELECT MIN(created_at) FROM job_queue"),
        "oldest_event_at": scalar("SELECT MIN(created_at) FROM lifecycle_events"),
        "jobs_last_7_days": int(scalar("SELECT COUNT(*) FROM job_queue WHERE created_at >= ?", (week_ago,)) or 0),
        "events_last_7_days": int(scalar("SELECT COUNT(*) FROM lifecycle_events WHERE created_at >= ?", (week_ago,)) or 0),
        "page_size": int(scalar("PRAGMA page_size") or 0),
        "page_count": int(scalar("PRAGMA page_count") or 0),
        "freelist_pages": int(scalar("PRAGMA freelist_count") or 0),
        "indexes": sorted(
            f"{row['tbl_name']}.{row['name']}"
            for row in connection.execute(
                "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_autoindex%'"
            ).fetchall()
        ),
    }


def get_job_history(connection: sqlite3.Connection) -> list[tuple[Any, Any, Any, float]]:
    """Every job as (repo, tag, status, created_at), oldest first (read-only; feeds the --stats figures)."""
    rows = connection.execute("SELECT repo, tag, status, created_at FROM job_queue ORDER BY created_at, id").fetchall()
    return [(row[0], row[1], row[2], float(row[3])) for row in rows]


def get_latest_completed_jobs(connection: sqlite3.Connection) -> list[tuple[Any, Any, str, Optional[int], Optional[int]]]:
    """Newest COMPLETED job per repository and release type as (repo, tag, type, folder_bytes, folder_files).

    "Newest" is by creation time, not by version. A job without a release type counts as a Release; the sizes are
    None for a job from before folder sizes were measured (read-only; feeds the Stats "Latest per repository" line).
    """
    rows = connection.execute(
        """
        SELECT repo, tag, release_type, folder_bytes, folder_files FROM job_queue
        WHERE status = 'COMPLETED' ORDER BY created_at, id
        """
    ).fetchall()
    newest: dict[tuple[str, str], tuple[Any, Any, str, Optional[int], Optional[int]]] = {}
    for repo, tag, release_type, folder_bytes, folder_files in rows:
        kind = "Pre-release" if release_type == "Pre-release" else "Release"
        newest[(str(repo).lower(), kind)] = (repo, tag, kind, folder_bytes, folder_files)
    return list(newest.values())


def add_job_folder_size(connection: sqlite3.Connection, job_id: int, folder_bytes: int, folder_files: int) -> None:
    """Add the size of one of a job's folders (finished, or quarantined in Partial) to what the job brought in."""
    connection.execute(
        """
        UPDATE job_queue
        SET folder_bytes = COALESCE(folder_bytes, 0) + ?, folder_files = COALESCE(folder_files, 0) + ?
        WHERE id = ?
        """,
        (int(folder_bytes), int(folder_files), int(job_id)),
    )
    connection.commit()


def get_job_folder_sizes(connection: sqlite3.Connection) -> list[tuple[Any, Any, float, int, int]]:
    """Every job with a measured folder as (repo, tag, created_at, bytes, files), oldest first (read-only).

    Includes the sizes archived when their jobs were purged, so purging history does not shrink the data volumes.
    """
    rows = connection.execute(
        """
        SELECT repo, tag, created_at, folder_bytes, folder_files FROM job_queue WHERE folder_bytes IS NOT NULL
        UNION ALL
        SELECT repo, tag, created_at, folder_bytes, folder_files FROM job_size_archive
        ORDER BY created_at
        """
    ).fetchall()
    return [(row[0], row[1], float(row[2]), int(row[3]), int(row[4] or 0)) for row in rows]


def get_cycle_times(connection: sqlite3.Connection) -> list[float]:
    """Creation times of the CYCLE_SUMMARY events (one per polling cycle), oldest first (read-only)."""
    rows = connection.execute(
        "SELECT created_at FROM lifecycle_events WHERE event_type = 'CYCLE_SUMMARY' ORDER BY created_at"
    ).fetchall()
    return [float(row[0]) for row in rows]


def get_release_sizes(connection: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """{"owner/repo|tag": {"bytes": int, "files": int, "newest": epoch}} from asset_state (read-only).

    Uses the size of the local file, else the size the server reported (source archives may lack one).
    `newest` is the time of the release's newest file (0 when unknown): a rolling tag such as "latest" keeps only
    its newest build here, so stats date the release by it rather than by the first job ever seen for the tag.
    """
    rows = connection.execute(
        """
        SELECT release_key, COALESCE(SUM(COALESCE(local_size, size, 0)), 0), COUNT(*),
               COALESCE(MAX(COALESCE(local_mtime, last_modified)), 0)
        FROM asset_state
        GROUP BY release_key
        """
    ).fetchall()
    return {
        str(row[0]): {"bytes": int(row[1]), "files": int(row[2]), "newest": int(row[3])} for row in rows
    }


def get_max_event_id(connection: sqlite3.Connection) -> int:
    """Return the newest lifecycle event id (0 when there are no events)."""
    row = connection.execute("SELECT MAX(id) FROM lifecycle_events").fetchone()
    return int(row[0] or 0)


def purge_lifecycle_events(connection: sqlite3.Connection, event_type: Optional[str] = None, repo_filter: Optional[str] = None, min_age_days: Optional[int] = None, dry_run: bool = False) -> int:
    """Delete lifecycle events matching the filters and return the number removed.

    min_age_days=0 means no age floor; larger values only match events at least that many days old.
    With dry_run=True nothing is deleted and the matching count (SELECT COUNT(*)) is returned.
    """
    conditions = []
    params: list = []

    if event_type:
        conditions.append("event_type = ?")
        params.append(event_type)

    if repo_filter:
        conditions.append("LOWER(repo) LIKE ?")
        params.append(f"%{repo_filter.lower()}%")

    if min_age_days is not None:
        conditions.append("created_at <= CAST(strftime('%s', 'now') AS REAL) - ?")
        params.append(float(min_age_days) * 86400)

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    if dry_run:
        row = connection.execute(
            f"SELECT COUNT(*) AS matched_count FROM lifecycle_events {where_clause}", params
        ).fetchone()
        return int(row["matched_count"])

    cursor = connection.execute(f"DELETE FROM lifecycle_events {where_clause}", params)
    connection.commit()
    return cursor.rowcount


def purge_job_queue_rows(connection: sqlite3.Connection, status: Optional[str] = None, repo_filter: Optional[str] = None, min_age_days: Optional[int] = None, oldest_count: Optional[int] = None, dry_run: bool = False) -> int:
    """Delete terminal (non-PENDING) job_queue rows matching the filters; return the number removed.

    PENDING jobs are never purged. The delete cascades to job_skip_details. The caller gives min_age_days (0 = all
    terminal jobs) or oldest_count (the N oldest rows, whatever their age). With dry_run=True only the count returns.
    """
    conditions = ["status != 'PENDING'"]
    params: list = []

    if status:
        conditions.append("status = ?")
        params.append(status)

    if repo_filter:
        conditions.append("LOWER(repo) LIKE ?")
        params.append(f"%{repo_filter.lower()}%")

    if min_age_days is not None:
        conditions.append("COALESCE(completed_at, updated_at, created_at) <= CAST(strftime('%s', 'now') AS REAL) - ?")
        params.append(float(min_age_days) * 86400)

    where_clause = f"WHERE {' AND '.join(conditions)}"

    if oldest_count is not None:
        oldest_ids_query = (
            f"SELECT id FROM job_queue {where_clause} "
            "ORDER BY COALESCE(completed_at, updated_at, created_at) ASC, id ASC LIMIT ?"
        )
        oldest_params = params + [int(oldest_count)]
        if dry_run:
            row = connection.execute(
                f"SELECT COUNT(*) AS matched_count FROM ({oldest_ids_query})", oldest_params
            ).fetchone()
            return int(row["matched_count"])

        _archive_job_sizes(connection, f"WHERE id IN ({oldest_ids_query})", oldest_params)
        cursor = connection.execute(f"DELETE FROM job_queue WHERE id IN ({oldest_ids_query})", oldest_params)
        connection.commit()
        return cursor.rowcount

    if dry_run:
        row = connection.execute(
            f"SELECT COUNT(*) AS matched_count FROM job_queue {where_clause}", params
        ).fetchone()
        return int(row["matched_count"])

    _archive_job_sizes(connection, where_clause, params)
    cursor = connection.execute(f"DELETE FROM job_queue {where_clause}", params)
    connection.commit()
    return cursor.rowcount


def _archive_job_sizes(connection: sqlite3.Connection, where_clause: str, params: Sequence[Any]) -> None:
    """Copy the measured folder sizes of the jobs a purge is about to delete into job_size_archive."""
    connection.execute(
        f"""
        INSERT INTO job_size_archive (repo, tag, created_at, folder_bytes, folder_files)
        SELECT repo, tag, created_at, folder_bytes, COALESCE(folder_files, 0)
        FROM job_queue {where_clause} {'AND' if where_clause else 'WHERE'} folder_bytes IS NOT NULL
        """,
        params,
    )


# ----- database maintenance: forget a period (the Database window and --db-purge, see db_maintenance) -----

_JOB_DATE = "COALESCE(completed_at, updated_at, created_at)"  # when a finished job counts as "happened"
MAINTENANCE_TABLES = ("job_queue", "job_skip_details", "lifecycle_events", "asset_state", "job_size_archive")


def _range_condition(column: str, start: Optional[float], end: Optional[float]) -> tuple[str, list[Any]]:
    """SQL for "column within [start, end)" (None = open on that side) and its parameters."""
    parts, params = [], []
    if start is not None:
        parts.append(f"{column} >= ?")
        params.append(float(start))
    if end is not None:
        parts.append(f"{column} < ?")
        params.append(float(end))
    return (" AND ".join(parts) or "1 = 1"), params


def _event_condition(include: Optional[Sequence[str]], exclude: Sequence[str]) -> tuple[str, list[Any]]:
    """SQL for the event types of one group: `include` (None = any type) minus `exclude`."""
    parts, params = [], []
    if include is not None:
        parts.append(f"event_type IN ({','.join('?' * len(include))})")
        params.extend(include)
    if exclude:
        parts.append(f"event_type NOT IN ({','.join('?' * len(exclude))})")
        params.extend(exclude)
    return (" AND ".join(parts) or "1 = 1"), params


def run_maintenance(
    connection: sqlite3.Connection,
    start: Optional[float],
    end: Optional[float],
    *,
    jobs: bool,
    skip_details: bool,
    sizes: bool,
    event_groups: Mapping[str, tuple[Optional[Sequence[str]], Sequence[str]]],
    execute: bool,
) -> dict[str, int]:
    """Count (execute False) or delete (True, one transaction) what forgetting the period [start, end) removes.

    Finished jobs go by their finish time, PENDING jobs never; their skip details go with them, and so does the
    download memory (asset_state) of every release left without any job. Unticked `sizes` keeps the deleted jobs'
    measured sizes in job_size_archive. Keys: jobs, skip_details, sizes, asset_state and each event group's key.
    """
    job_range, job_range_params = _range_condition(_JOB_DATE, start, end)
    jobs_where = f"status != 'PENDING' AND {job_range}"
    counts: dict[str, int] = {}

    def scalar(sql: str, params: Sequence[Any]) -> int:
        """Run a COUNT query and return its number."""
        return int(connection.execute(sql, params).fetchone()[0] or 0)

    # Skip details: those recorded in the period (when ticked) and those of the deleted jobs.
    detail_parts, detail_params = [], []
    if skip_details:
        recorded, recorded_params = _range_condition("recorded_at", start, end)
        # A pending job keeps everything it has, its details included.
        detail_parts.append(f"({recorded} AND job_id NOT IN (SELECT id FROM job_queue WHERE status = 'PENDING'))")
        detail_params += recorded_params
    if jobs:
        detail_parts.append(f"job_id IN (SELECT id FROM job_queue WHERE {jobs_where})")
        detail_params += job_range_params
    detail_where = " OR ".join(detail_parts)

    # Releases that lose their last job, plus releases with no job at all whose newest file is in the period.
    job_key = "LOWER(repo) || '|' || LOWER(tag)"
    newest_file, newest_params = _range_condition("MAX(COALESCE(local_mtime, last_modified, 0))", start, end)
    released_keys = f"""
        SELECT {job_key} FROM job_queue WHERE {jobs_where}
        EXCEPT
        SELECT {job_key} FROM job_queue WHERE NOT ({jobs_where})
        UNION
        SELECT LOWER(release_key) FROM asset_state GROUP BY LOWER(release_key)
        HAVING {newest_file} AND LOWER(release_key) NOT IN (SELECT {job_key} FROM job_queue)
    """
    released_params = job_range_params + job_range_params + newest_params
    asset_where = f"LOWER(release_key) IN ({released_keys})"

    # Data volumes: the archive rows of the period and the sizes measured on the jobs of the period (by creation).
    archive_range, archive_params = _range_condition("created_at", start, end)
    job_sizes_where = f"folder_bytes IS NOT NULL AND {archive_range}"

    counts["jobs"] = scalar(f"SELECT COUNT(*) FROM job_queue WHERE {jobs_where}", job_range_params) if jobs else 0
    counts["skip_details"] = (
        scalar(f"SELECT COUNT(*) FROM job_skip_details WHERE {detail_where}", detail_params) if detail_parts else 0
    )
    counts["asset_state"] = (
        scalar(f"SELECT COUNT(*) FROM asset_state WHERE {asset_where}", released_params) if jobs else 0
    )
    counts["sizes"] = (
        scalar(f"SELECT COUNT(*) FROM job_size_archive WHERE {archive_range}", archive_params)
        + scalar(f"SELECT COUNT(*) FROM job_queue WHERE {job_sizes_where}", archive_params)
        if sizes else 0
    )
    event_range, event_range_params = _range_condition("created_at", start, end)
    event_wheres: dict[str, tuple[str, list[Any]]] = {}
    for key, (include, exclude) in event_groups.items():
        types, type_params = _event_condition(include, exclude)
        event_wheres[key] = (f"{types} AND {event_range}", type_params + event_range_params)
        counts[key] = scalar(f"SELECT COUNT(*) FROM lifecycle_events WHERE {event_wheres[key][0]}", event_wheres[key][1])
    if not execute:
        return counts

    try:
        connection.execute("BEGIN IMMEDIATE")
        if jobs:
            connection.execute(f"DELETE FROM asset_state WHERE {asset_where}", released_params)
        if detail_parts:
            connection.execute(f"DELETE FROM job_skip_details WHERE {detail_where}", detail_params)
        if sizes:
            connection.execute(f"DELETE FROM job_size_archive WHERE {archive_range}", archive_params)
            connection.execute(
                f"UPDATE job_queue SET folder_bytes = NULL, folder_files = NULL WHERE {job_sizes_where}", archive_params
            )
        elif jobs:
            _archive_job_sizes(connection, f"WHERE {jobs_where}", job_range_params)
        if jobs:
            connection.execute(f"DELETE FROM job_queue WHERE {jobs_where}", job_range_params)
        for where, params in event_wheres.values():
            connection.execute(f"DELETE FROM lifecycle_events WHERE {where}", params)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return counts


def get_maintenance_row_bytes(connection: sqlite3.Connection) -> dict[str, float]:
    """Estimate how many bytes of state.db one row of each maintained table takes, indexes included (read-only).

    SQLite here has no dbstat table, so it sums the length of every value per table, then scales all tables
    together to the pages in use: good for "about X MB", not exact. Empty tables get 0.
    """
    raw: dict[str, tuple[int, float]] = {}
    for table in MAINTENANCE_TABLES:
        columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()]
        lengths = " + ".join(f"COALESCE(LENGTH({column}), 0)" for column in columns) or "0"
        row = connection.execute(f"SELECT COUNT(*), COALESCE(SUM({lengths}), 0) FROM {table}").fetchone()
        rows = int(row[0] or 0)
        raw[table] = (rows, float(row[1] or 0) + rows * 8)  # 8: a row's own header and id, roughly
    page_size = int(connection.execute("PRAGMA page_size").fetchone()[0] or 0)
    pages = int(connection.execute("PRAGMA page_count").fetchone()[0] or 0)
    free = int(connection.execute("PRAGMA freelist_count").fetchone()[0] or 0)
    total_raw = sum(size for _rows, size in raw.values())
    factor = (pages - free) * page_size / total_raw if total_raw else 0.0
    return {table: (size / rows * factor if rows else 0.0) for table, (rows, size) in raw.items()}


def compact_database(connection: sqlite3.Connection) -> None:
    """Rebuild state.db without its free pages (VACUUM) and empty the WAL file, so the file really shrinks.

    Needs the database to itself: no other connection may be writing (the caller makes sure the daemon is stopped).
    """
    connection.commit()
    connection.execute("VACUUM")
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")


# Daemon control helpers (single row, id = 1).
def get_daemon_control(connection: sqlite3.Connection) -> tuple[bool, Any, Optional[bool]]:
    """Return (paused, poll_now_request, log_override); defaults when the row doesn't exist yet.

    log_override is None (follow config.json), True (force on) or False (force off).
    """
    row = connection.execute(
        "SELECT paused, poll_now_request, log_override FROM daemon_control WHERE id = 1"
    ).fetchone()
    if row is None:
        return False, None, None
    log_override = row["log_override"]
    return bool(row["paused"]), row["poll_now_request"], None if log_override is None else bool(log_override)


def set_daemon_log_override(connection: sqlite3.Connection, override: Optional[bool]) -> None:
    """Set the terminal-log override (None = follow config.json), leaving the rest untouched."""
    connection.execute(
        """
        INSERT INTO daemon_control (id, log_override) VALUES (1, ?)
        ON CONFLICT(id) DO UPDATE SET log_override = excluded.log_override
        """,
        (None if override is None else int(override),),
    )
    connection.commit()


def get_daemon_push_override(connection: sqlite3.Connection) -> Optional[bool]:
    """Return the viewer-push override: None (follow config.json), True (force on) or False (force off)."""
    row = connection.execute("SELECT push_override FROM daemon_control WHERE id = 1").fetchone()
    if row is None or row["push_override"] is None:
        return None
    return bool(row["push_override"])


def set_daemon_push_override(connection: sqlite3.Connection, override: Optional[bool]) -> None:
    """Set the viewer-push override (None = follow config.json), leaving the rest untouched."""
    connection.execute(
        """
        INSERT INTO daemon_control (id, push_override) VALUES (1, ?)
        ON CONFLICT(id) DO UPDATE SET push_override = excluded.push_override
        """,
        (None if override is None else int(override),),
    )
    connection.commit()


def set_daemon_paused(connection: sqlite3.Connection, paused: bool) -> None:
    """Set the pause flag, leaving any pending poll-now request untouched."""
    connection.execute(
        """
        INSERT INTO daemon_control (id, paused) VALUES (1, ?)
        ON CONFLICT(id) DO UPDATE SET paused = excluded.paused
        """,
        (1 if paused else 0,),
    )
    connection.commit()


def set_daemon_poll_now_request(connection: sqlite3.Connection, stamp: float) -> float:
    """Store a poll-now request stamp, guaranteed to differ from the previous one.

    Returns the stamp actually stored.
    """
    connection.execute("INSERT OR IGNORE INTO daemon_control (id) VALUES (1)")
    connection.execute(
        """
        UPDATE daemon_control
        SET poll_now_request = CASE
            WHEN poll_now_request = ? THEN ? + 0.000001
            ELSE ?
        END
        WHERE id = 1
        """,
        (stamp, stamp, stamp),
    )
    stored = connection.execute(
        "SELECT poll_now_request FROM daemon_control WHERE id = 1"
    ).fetchone()[0]
    connection.commit()
    return stored


def get_daemon_check_folders_request(connection: sqlite3.Connection) -> Any | None:
    """Return the epoch stamp of the latest check-folders request, or None when never requested."""
    row = connection.execute("SELECT check_folders_request FROM daemon_control WHERE id = 1").fetchone()
    return None if row is None else row["check_folders_request"]


def set_daemon_check_folders_request(connection: sqlite3.Connection, stamp: float) -> float:
    """Store a check-folders request stamp, guaranteed to differ from the previous one. Returns the stored stamp."""
    connection.execute("INSERT OR IGNORE INTO daemon_control (id) VALUES (1)")
    connection.execute(
        """
        UPDATE daemon_control
        SET check_folders_request = CASE
            WHEN check_folders_request = ? THEN ? + 0.000001
            ELSE ?
        END
        WHERE id = 1
        """,
        (stamp, stamp, stamp),
    )
    stored = connection.execute("SELECT check_folders_request FROM daemon_control WHERE id = 1").fetchone()[0]
    connection.commit()
    return stored


def get_daemon_single_request(connection: sqlite3.Connection) -> Any | None:
    """Return the epoch stamp of the latest poll-one-item request, or None when never requested."""
    row = connection.execute("SELECT single_request FROM daemon_control WHERE id = 1").fetchone()
    return None if row is None else row["single_request"]


def set_daemon_single_request(connection: sqlite3.Connection, stamp: float) -> float:
    """Store a poll-one-item request stamp, guaranteed to differ from the previous one. Returns the stored stamp."""
    connection.execute("INSERT OR IGNORE INTO daemon_control (id) VALUES (1)")
    connection.execute(
        """
        UPDATE daemon_control
        SET single_request = CASE
            WHEN single_request = ? THEN ? + 0.000001
            ELSE ?
        END
        WHERE id = 1
        """,
        (stamp, stamp, stamp),
    )
    stored = connection.execute("SELECT single_request FROM daemon_control WHERE id = 1").fetchone()[0]
    connection.commit()
    return stored


def get_daemon_stop_request(connection: sqlite3.Connection) -> Any | None:
    """Return the epoch stamp of the latest graceful-stop request, or None when never requested."""
    row = connection.execute("SELECT stop_request FROM daemon_control WHERE id = 1").fetchone()
    return None if row is None else row["stop_request"]


def set_daemon_stop_request(connection: sqlite3.Connection, stamp: float) -> float:
    """Store a stop request stamp, guaranteed to differ from the previous one. Returns the stored stamp."""
    connection.execute("INSERT OR IGNORE INTO daemon_control (id) VALUES (1)")
    connection.execute(
        """
        UPDATE daemon_control
        SET stop_request = CASE
            WHEN stop_request = ? THEN ? + 0.000001
            ELSE ?
        END
        WHERE id = 1
        """,
        (stamp, stamp, stamp),
    )
    stored = connection.execute("SELECT stop_request FROM daemon_control WHERE id = 1").fetchone()[0]
    connection.commit()
    return stored
