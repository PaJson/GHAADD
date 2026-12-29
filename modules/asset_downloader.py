"""Download release assets into the destination folders from mapping.json, with duplicate guards and folder limits."""

import datetime
from contextlib import contextmanager
import json
import os
import re
import requests
import shutil
import time
from modules.db_manager import (
    delete_folder_counts,
    get_release_types_by_repo,
    load_release_state,
    open_database,
    prune_release_state,
    save_state_entry,
    set_folder_count,
    store_folder_counts,
)
from dotenv import load_dotenv
from modules.dry_run_mode import is_dry_run
from modules.config_manager import (
    get_all_download_dirs,
    get_default_download_dir,
    get_download_dir_for_release,
    get_folder_settings,
    is_state_persistence_disabled,
    load_config,
)
from email.utils import parsedate_tz, mktime_tz
from modules.lifecycle_logger import clear_limit_warnings, log_relocated_move, log_warning, repos_with_limit_warnings
from modules.mapping_manager import (
    build_default_folder,
    entry_limit_release_type_folders,
    get_repository_limit_release_type_folders,
    get_repository_mapping,
    load_mapping,
)
from modules.payload_types import DownloadReleaseResult, ReleaseAssetQueueItem, SkippedItemPayload
from requests.exceptions import ChunkedEncodingError, ConnectionError, HTTPError, Timeout
from typing import Any, cast, Dict, Iterator, Literal, Optional
from urllib.parse import quote, urljoin

# Load environment variables from .env.
load_dotenv()
GITHUB_TOKEN = os.getenv("GITHUB_PAT")


def _build_skipped_item_payload(
    item_key: Optional[str],
    file_name: Optional[str],
    reason: str,
) -> SkippedItemPayload:
    """Build a typed skipped-item payload."""
    return {
        "item_key": item_key,
        "file_name": file_name,
        "reason": reason,
    }


def _resolve_directory_name_collision(target_dir: str) -> str:
    """Return a unique directory path by appending a numeric suffix when needed."""
    if not os.path.exists(target_dir):
        return target_dir

    counter = 2
    while True:
        candidate = f"{target_dir} ({counter})"
        if not os.path.exists(candidate):
            return candidate
        counter += 1


def _build_staging_directories(base_download_dir: str) -> tuple[str, str]:
    """Return (processing_dir, complete_dir) under the configured staging root."""
    folder_settings = get_folder_settings()
    ghaadd_root = os.path.join(base_download_dir, folder_settings["ghaadd_root"])
    processing_dir = os.path.join(ghaadd_root, folder_settings["processing"])
    complete_dir = os.path.join(ghaadd_root, folder_settings["complete"])
    partial_dir = os.path.join(ghaadd_root, folder_settings["partial"])
    if not is_dry_run():
        os.makedirs(processing_dir, exist_ok=True)
        os.makedirs(complete_dir, exist_ok=True)
        os.makedirs(partial_dir, exist_ok=True)
    return processing_dir, complete_dir


def _build_repo_parent_folder(repo: str) -> str:
    """Return a safe parent folder name like 'repo (owner)' from 'owner/repo'."""
    if not repo:
        return "unknown (unknown)"

    owner, repo_name = (repo.split("/", 1) + [""])[:2]
    safe_owner = sanitize_folder_name(owner) or "unknown"
    safe_repo_name = sanitize_folder_name(repo_name or owner) or "unknown"
    return f"{safe_repo_name} ({safe_owner})"


def _sanitize_folder_path(folder: str) -> str:
    """Return a safe nested folder path from slash- or backslash-delimited input."""
    parts = re.split(r"[\\/]+", str(folder or "").strip())
    sanitized_parts = []

    for part in parts:
        if not part.strip():  # "@GitHub/" or "/@GitHub": an empty part is no folder (not "unknown")
            continue
        sanitized_part = sanitize_folder_name(part)
        if not sanitized_part or sanitized_part in {".", ".."}:
            continue
        sanitized_parts.append(sanitized_part)

    if not sanitized_parts:
        return ""

    return os.path.join(*sanitized_parts)


def _mapped_directories(repo: str, entry: dict[str, Any]) -> Optional[tuple[str, str]]:
    """Return (destination root, the repository's folder in it) from its mapping entry; None without a destination.

    Only builds the paths: the disk is not touched, so a sleeping or missing drive costs nothing.
    """
    destination = str(entry.get("destination") or "").strip()
    if not destination:
        return None
    destination_root = os.path.normpath(os.path.expanduser(os.path.expandvars(destination)))

    folder = str(entry.get("folder") or "").strip()
    if not folder:
        folder = build_default_folder(repo)
    folder = sanitize_folder_name(folder) or _build_repo_parent_folder(repo)
    base_dir = os.path.join(destination_root, folder)

    subfolder = str(entry.get("subfolder") or "").strip()
    if subfolder:
        sanitized_folder_path = _sanitize_folder_path(subfolder)
        if sanitized_folder_path:
            base_dir = os.path.join(base_dir, sanitized_folder_path)
    return destination_root, base_dir


def _resolve_finalized_base_directory(
    repo: Optional[str],
    default_complete_dir: str,
    entry: Optional[dict[str, Any]] = None,
) -> tuple[str, bool, Optional[str]]:
    """Return finalization base directory, mapping usage, and optional fallback warning.

    `entry` is the repository's mapping entry when the caller has it already (no new read of mapping.json).
    """
    normalized_repo = str(repo or "").strip()
    if not normalized_repo:
        return default_complete_dir, False, None

    mapping_entry = entry if entry is not None else get_repository_mapping(normalized_repo)
    if not isinstance(mapping_entry, dict):
        return default_complete_dir, False, None

    directories = _mapped_directories(normalized_repo, mapping_entry)
    if directories is None:
        return default_complete_dir, False, None

    destination_root, base_dir = directories
    if not os.path.isdir(destination_root):
        warning_text = (
            "Mapped destination root does not exist; "
            f"falling back to Complete for {normalized_repo}: {destination_root}"
        )
        return default_complete_dir, False, warning_text

    return base_dir, True, None


def _resolve_repository_limit(repo: Optional[str]) -> int:
    """Return repository folder-limit threshold (0 disables warning checks)."""
    normalized_repo = str(repo or "").strip()
    if not normalized_repo:
        return 0
    return _entry_limit(get_repository_mapping(normalized_repo))


def _entry_limit(mapping_entry: Optional[dict[str, Any]]) -> int:
    """Return the folder limit of a mapping entry already loaded (0 = none or not a positive whole number)."""
    if not isinstance(mapping_entry, dict):
        return 0
    limit_value = mapping_entry.get("limit")
    if isinstance(limit_value, int) and not isinstance(limit_value, bool) and limit_value > 0:
        return limit_value
    return 0


def _count_direct_subdirectories(path: str) -> int:
    """Return count of direct child directories for path."""
    try:
        with os.scandir(path) as entries:
            return sum(1 for entry in entries if entry.is_dir())
    except OSError:
        return 0


def _resolve_tracked_release_type_folders(repo: Optional[str]) -> set[str]:
    """Return normalized release-type folder names managed by GHAADD for one repository."""
    normalized_repo = str(repo or "").strip()
    if not normalized_repo:
        return _tracked_release_type_folders([], set())

    configured = get_repository_limit_release_type_folders(normalized_repo)
    if any(isinstance(name, str) and name.strip() for name in configured):
        return _tracked_release_type_folders(configured, set())
    return _tracked_release_type_folders([], _load_queued_release_types(normalized_repo).get(normalized_repo, set()))


def _tracked_release_type_folders(configured: list[str], queued_types: set[str]) -> set[str]:
    """Return the folders to count: the `limit_folders` override, else Release + Pre-release + the queued types."""
    configured_tracked_folders = {
        sanitize_folder_name(folder_name).lower()
        for folder_name in configured
        if isinstance(folder_name, str) and folder_name.strip()
    }
    if configured_tracked_folders:
        return configured_tracked_folders
    tracked_folders = {sanitize_folder_name("Release").lower(), sanitize_folder_name("Pre-release").lower()}
    for release_type in queued_types:
        folder_name = sanitize_folder_name(release_type)
        if folder_name:
            tracked_folders.add(folder_name.lower())
    return tracked_folders


def _load_queued_release_types(repo: Optional[str] = None) -> dict[str, set[str]]:
    """Return {repo: release types seen in job_queue} for one repository or (None) all; {} when state.db fails."""
    state_db = None
    try:
        state_db = open_database()
        return get_release_types_by_repo(state_db, repo)
    except Exception:
        return {}
    finally:
        if state_db is not None:
            state_db.close()


class _FolderLimitBatch:
    """One folder-limit check over many repositories: mapping.json is read once by the caller, state.db once.

    Without it every repository read mapping.json four times and opened state.db twice (about 3 s for 213
    repositories). The release types are loaded on first use; the counts are written by `save()`.
    """

    def __init__(self, entries: list[dict[str, Any]]) -> None:
        """Keep the mapping entries the caller loaded (by lower-cased name)."""
        self.entries = {str(entry.get("repository") or "").strip().lower(): entry for entry in entries}
        self._queued_types: Optional[dict[str, set[str]]] = None
        self.counts: dict[str, Optional[int]] = {}

    def entry(self, repo: str) -> Optional[dict[str, Any]]:
        """Return the mapping entry of a repository (None when it is not mapped)."""
        return self.entries.get(repo.strip().lower())

    def limit(self, repo: str) -> int:
        """Return the repository's folder limit (0 = none)."""
        return _entry_limit(self.entry(repo))

    def tracked(self, repo: str) -> set[str]:
        """Return the release-type folders to count for a repository (job_queue read once for all of them)."""
        configured = entry_limit_release_type_folders(self.entry(repo))
        if any(isinstance(name, str) and name.strip() for name in configured):
            return _tracked_release_type_folders(configured, set())
        if self._queued_types is None:
            self._queued_types = _load_queued_release_types()
        return _tracked_release_type_folders([], self._queued_types.get(repo.strip(), set()))

    def record(self, repo: Optional[str], count: Optional[int]) -> None:
        """Remember a count (None removes it) for `save()`."""
        if repo:
            self.counts[repo] = count

    def save(self) -> None:
        """Write every remembered count in one transaction; never raises, no dry-run writes."""
        if not self.counts or is_dry_run():
            return
        connection = None
        try:
            connection = open_database()
            store_folder_counts(connection, self.counts, time.time())
        except Exception:
            return
        finally:
            if connection is not None:
                connection.close()


def _count_repository_release_folders(
    repo_destination_root: str,
    tracked_release_type_folders: Optional[set[str]] = None,
) -> int:
    """Return count of release folders kept under managed release-type directories only."""
    if not os.path.isdir(repo_destination_root):
        return 0

    normalized_tracked = {
        name.strip().lower()
        for name in (tracked_release_type_folders or set())
        if isinstance(name, str) and name.strip()
    }

    release_type_dirs: list[str] = []
    try:
        with os.scandir(repo_destination_root) as entries:
            for entry in entries:
                if not entry.is_dir():
                    continue

                if normalized_tracked and entry.name.strip().lower() not in normalized_tracked:
                    continue

                release_type_dirs.append(entry.path)
    except OSError:
        return 0

    if not release_type_dirs:
        return 0

    total = 0
    for release_type_dir in release_type_dirs:
        release_count = _count_direct_subdirectories(release_type_dir)
        total += release_count if release_count > 0 else 1

    return total


def _format_bytes(num_bytes: int) -> str:
    """Return a human-readable size string (e.g. '12.3 GB') for a byte count."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _compute_directory_size_bytes(path: str) -> int:
    """Return total size in bytes of all files under a directory tree."""
    total_size = 0
    for current_dir, _dirnames, filenames in os.walk(path):
        for filename in filenames:
            try:
                total_size += os.path.getsize(os.path.join(current_dir, filename))
            except OSError:
                continue
    return total_size


def _clear_resolved_limit_warnings(repo: Optional[str], reason: str) -> None:
    """Drop the stored folder-limit warnings of a repository that is no longer over its limit."""
    if not repo:
        return
    removed = clear_limit_warnings(repo)
    if removed:
        print(f"   ✅ {repo} is within its folder limit again ({reason}); cleared {removed} old warning(s).")


def _drop_limit_warnings(repo: str, reason: str) -> int:
    """Delete a repository's stored folder-limit warnings for a reason other than "back under the limit"."""
    removed = clear_limit_warnings(repo)
    if removed:
        print(f"   ✅ {repo}: {reason}; cleared {removed} old folder-limit warning(s).")
    return removed


def _drop_warnings_of_unmapped_repositories(warned: set[str], entries: list[dict[str, Any]]) -> int:
    """Delete the folder-limit warnings of repositories that are no longer in mapping.json."""
    mapped = {str(entry.get("repository") or "").strip().lower() for entry in entries}
    return sum(_drop_limit_warnings(repo, "it is no longer in mapping.json") for repo in sorted(warned - mapped))


def clear_all_resolved_limit_warnings() -> int:
    """Re-check every repository that has folder-limit warnings on record and clear the resolved ones.

    Called once per poll cycle, so cleaning a folder up clears its warning without waiting for the
    repository's next release. Warnings of a repository that left mapping.json, or whose folder cannot be
    found, are dropped too (a later check raises them again if the folder returns and is still over).
    """
    warned = repos_with_limit_warnings()
    if not warned:
        return 0
    entries = load_mapping().get("repositories", [])
    batch = _FolderLimitBatch(entries)
    cleared = _drop_warnings_of_unmapped_repositories(warned, entries)
    for entry in entries:
        repo = str(entry.get("repository") or "").strip()
        if not repo or repo.lower() not in warned:
            continue
        folder_limit = batch.limit(repo)
        if folder_limit > 0:
            base_dir, uses_mapping, _warning = _resolve_finalized_base_directory(repo, "", entry=entry)
            if not uses_mapping or not os.path.isdir(base_dir):
                cleared += _drop_limit_warnings(repo, "its folder cannot be found")
                continue
            count = _count_repository_release_folders(base_dir, batch.tracked(repo))
            batch.record(repo, count)
            if count > folder_limit:
                continue
            reason = f"{count} folder(s), limit {folder_limit}"
        else:
            reason = "its limit is switched off"
        before = clear_limit_warnings(repo)
        if before:
            cleared += before
            print(f"   ✅ {repo} is within its folder limit again ({reason}); cleared {before} old warning(s).")
    batch.save()
    return cleared


def _record_folder_count(repo: Optional[str], count: Optional[int]) -> None:
    """Store the latest folder count for the GUI's "12 / 15" (None removes it); never raises, no dry-run writes."""
    if not repo or is_dry_run():
        return
    connection = None
    try:
        connection = open_database()
        if count is None:
            delete_folder_counts(connection, repo=repo)
        else:
            set_folder_count(connection, repo, count, time.time())
    except Exception:
        return
    finally:
        if connection is not None:
            connection.close()


def _refresh_shared_folder_counts(repo: Optional[str], repo_destination_root: str) -> None:
    """Recount for the other repositories that use the folder `repo` just got a release in; never raises.

    Matches on the folder path, not on `shared_destination`. Counts only: a warning per sharing repository for
    one release would be noise, so theirs are left to the full check.
    """
    try:
        entries = load_mapping().get("repositories", [])
        batch = _FolderLimitBatch(entries)
        own_name = str(repo or "").strip().lower()
        shared_path = os.path.normcase(os.path.normpath(repo_destination_root))
        for entry in entries:
            name = str(entry.get("repository") or "").strip()
            if not name or name.lower() == own_name or batch.limit(name) <= 0:
                continue
            directories = _mapped_directories(name, entry)
            if directories is None or os.path.normcase(os.path.normpath(directories[1])) != shared_path:
                continue
            # Counted per repository: `limit_folders` and the queued release types can differ between them.
            batch.record(name, _count_repository_release_folders(repo_destination_root, batch.tracked(name)))
        batch.save()
    except Exception as exc:  # only the Limit column: the finished move must not fail because of it
        print(f"   ⚠️ Could not refresh the folder counts of repositories sharing this folder: {exc}")


def _prune_folder_counts(keep_repos: list[str]) -> None:
    """Forget the counts of repositories that are no longer in mapping.json."""
    if is_dry_run():
        return
    connection = None
    try:
        connection = open_database()
        delete_folder_counts(connection, keep_repos=keep_repos)
    except Exception:
        return
    finally:
        if connection is not None:
            connection.close()


# The mapping fields that decide a repository's folder count and limit; a change to any of them is rechecked
# after the next poll (FolderLimitTracker) instead of at the next full check.
LIMIT_SETTING_KEYS = ("destination", "folder", "subfolder", "limit", "limit_folders")


def limit_settings(entries: list[dict[str, Any]]) -> dict[str, str]:
    """Return {lower-cased repo: its LIMIT_SETTING_KEYS values as JSON text} for comparing two moments."""
    return {
        str(entry.get("repository") or "").strip().lower(): json.dumps(
            [entry.get(key) for key in LIMIT_SETTING_KEYS], sort_keys=True, default=str
        )
        for entry in entries
        if str(entry.get("repository") or "").strip()
    }


class FolderLimitTracker:
    """Remember the limit settings of every repository at the last check, so a poll rechecks only what changed.

    A lowered limit, a new destination or a new repository then shows up after one poll instead of at the next
    full check. Folders added or removed by hand still need the full check: nothing in mapping.json changes then.
    """

    def __init__(self) -> None:
        """Start with nothing remembered: `changed()` finds nothing until the first full check."""
        self._seen: Optional[dict[str, str]] = None

    def remember(self, entries: list[dict[str, Any]]) -> None:
        """Take the settings the check just used as the new reference."""
        self._seen = limit_settings(entries)

    def changed(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return the entries whose limit settings differ from the last check (new ones included)."""
        if self._seen is None:
            return []
        seen = self._seen
        current = limit_settings(entries)
        return [
            entry for entry in entries
            if (name := str(entry.get("repository") or "").strip().lower()) and seen.get(name) != current[name]
        ]


def check_folder_limits(tracker: Optional[FolderLimitTracker] = None) -> int:
    """Periodic check: warn about repositories over their folder limit that have no warning on record yet.

    Catches a limit that was set or lowered, or folders added by hand, without waiting for the
    repository's next release. A repository that already has a warning is skipped (no repeats until
    it is cleared); returns the number of new warnings. `tracker` remembers the settings checked.
    """
    warned = repos_with_limit_warnings()
    entries = load_mapping().get("repositories", [])
    _prune_folder_counts([str(entry.get("repository") or "") for entry in entries])
    _drop_warnings_of_unmapped_repositories(warned, entries)
    raised = _check_entries(entries, entries, warned)
    if tracker is not None:
        tracker.remember(entries)
    return raised


def check_changed_folder_limits(tracker: FolderLimitTracker) -> int:
    """Recheck only the repositories whose limit settings changed since the last check; return the new warnings.

    Run after every poll; reads mapping.json once and touches no folder when nothing changed.
    """
    entries = load_mapping().get("repositories", [])
    changed = tracker.changed(entries)
    if not changed:
        return 0
    names = [str(entry.get("repository") or "").strip() for entry in changed]
    shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    print(f"🔎 Folder limit settings changed: rechecking {shown}.")
    raised = _check_entries(changed, entries, repos_with_limit_warnings())
    tracker.remember(entries)
    return raised


def _check_entries(selected: list[dict[str, Any]], entries: list[dict[str, Any]], warned: set[str]) -> int:
    """Count and warn for the `selected` entries, with state.db read once and the counts written once."""
    batch = _FolderLimitBatch(entries)
    raised = 0
    for entry in selected:
        repo = str(entry.get("repository") or "").strip()
        if not repo:
            continue
        folder_limit = batch.limit(repo)
        if folder_limit <= 0:
            batch.record(repo, None)
            if repo.lower() in warned:
                _clear_resolved_limit_warnings(repo, "its limit is switched off")
            continue
        base_dir, uses_mapping, _warning = _resolve_finalized_base_directory(repo, "", entry=entry)
        if not uses_mapping or not os.path.isdir(base_dir):
            if repo.lower() in warned:  # nothing to count: the warning returns when the folder does and is still over
                _drop_limit_warnings(repo, "its folder cannot be found")
            continue
        if repo.lower() in warned:  # already on record: no second warning, but refresh the count / clear it
            count = _count_repository_release_folders(base_dir, batch.tracked(repo))
            batch.record(repo, count)
            if count <= folder_limit:
                _clear_resolved_limit_warnings(repo, f"{count} folder(s), limit {folder_limit}")
        else:
            raised += _warn_if_destination_limit_exceeded(repo, base_dir, batch=batch)  # also records the count
    batch.save()
    return raised


def _warn_if_destination_limit_exceeded(
    repo: Optional[str], repo_destination_root: str, batch: Optional[_FolderLimitBatch] = None,
) -> int:
    """Emit warning when repository destination exceeds configured folder limit (returns 1 if it did).

    With `batch` (a check over many repositories) the settings come from it and the count is written by it;
    the caller then knows the repository has no warning on record, so there is nothing to clear.
    """
    folder_limit = batch.limit(repo or "") if batch is not None else _resolve_repository_limit(repo)
    record = batch.record if batch is not None else _record_folder_count
    if folder_limit <= 0:
        record(repo, None)
        if batch is None:
            _clear_resolved_limit_warnings(repo, "its limit is switched off")
        return 0

    tracked_release_type_folders = (
        batch.tracked(repo or "") if batch is not None else _resolve_tracked_release_type_folders(repo)
    )
    release_folder_count = _count_repository_release_folders(
        repo_destination_root,
        tracked_release_type_folders,
    )
    record(repo, release_folder_count)
    if release_folder_count <= folder_limit:
        if batch is None:
            _clear_resolved_limit_warnings(repo, f"{release_folder_count} folder(s), limit {folder_limit}")
        return 0

    repo_label = str(repo or "unknown")
    used_space_label = _format_bytes(_compute_directory_size_bytes(repo_destination_root))
    warning_message = (
        "Folder limit warning: "
        f"{repo_label} currently has {release_folder_count} folder(s) "
        f"in '{repo_destination_root}' (limit={folder_limit}, used space={used_space_label})."
    )
    print(f"   ⚠️ {warning_message}")
    log_warning("LIMIT", warning_message, repo=repo)
    return 1


def _move_complete_repo_tree(
    source_repo_dir: str,
    target_repo_root: str,
    moved_to: Optional[list[str]] = None,
) -> int:
    """Move one repository subtree from Complete into mapped destination root.

    Every new path is appended to `moved_to` when given (the caller logs one event per release).
    """
    moved_release_folders = 0
    os.makedirs(target_repo_root, exist_ok=True)

    try:
        with os.scandir(source_repo_dir) as entries:
            top_level_entries = list(entries)
    except OSError:
        return 0

    for entry in top_level_entries:
        source_path = entry.path

        if entry.is_dir():
            target_release_type_dir = os.path.join(target_repo_root, entry.name)
            os.makedirs(target_release_type_dir, exist_ok=True)

            try:
                with os.scandir(source_path) as release_entries:
                    for release_entry in release_entries:
                        target_path = os.path.join(target_release_type_dir, release_entry.name)
                        target_path = _resolve_directory_name_collision(target_path)
                        shutil.move(release_entry.path, target_path)
                        moved_release_folders += 1
                        if moved_to is not None:
                            moved_to.append(target_path)
            except OSError:
                continue

            try:
                os.rmdir(source_path)
            except OSError:
                pass
            continue

        target_path = os.path.join(target_repo_root, entry.name)
        target_path = _resolve_directory_name_collision(target_path)
        shutil.move(source_path, target_path)
        moved_release_folders += 1
        if moved_to is not None:
            moved_to.append(target_path)

    try:
        os.rmdir(source_repo_dir)
    except OSError:
        pass

    return moved_release_folders


def count_movable_complete_repos() -> int:
    """Return how many repositories wait in Complete and could be moved now (read-only; the small move button).

    Same test as the mover: the repository has a destination that exists and a folder under Complete.
    """
    try:
        config = load_config()
        folder_settings = get_folder_settings(config)
        repositories = load_mapping().get("repositories", [])
        download_roots = get_all_download_dirs(config)
    except Exception:  # a broken config or mapping file means "nothing to offer", never an error in the GUI
        return 0

    waiting = 0
    for download_root in download_roots:
        complete_root = os.path.join(download_root, folder_settings["ghaadd_root"], folder_settings["complete"])
        if not os.path.isdir(complete_root):
            continue
        for entry in repositories:
            if not isinstance(entry, dict):
                continue
            repo_name = str(entry.get("repository") or "").strip()
            if not repo_name or not str(entry.get("destination") or "").strip():
                continue
            if not os.path.isdir(os.path.join(complete_root, _build_repo_parent_folder(repo_name))):
                continue
            _target, uses_mapping_destination, fallback_warning = _resolve_finalized_base_directory(
                repo_name, complete_root
            )
            if uses_mapping_destination and not fallback_warning:
                waiting += 1
    return waiting


def move_complete_folders_to_mapped_destinations() -> dict[str, int]:
    """Move eligible repository folders from Complete to configured mapping destinations."""
    config = load_config()
    download_roots = get_all_download_dirs(config)
    folder_settings = get_folder_settings(config)
    mapping_payload = load_mapping()
    repositories = mapping_payload.get("repositories", [])

    scanned_repo_roots = 0
    moved_release_folders = 0
    moved_repositories = 0
    missing_destination_warnings = 0
    skipped_without_destination = 0

    if not download_roots:
        print("No configured download roots found; nothing to migrate.")
        return {
            "scanned_repo_roots": scanned_repo_roots,
            "moved_release_folders": moved_release_folders,
            "moved_repositories": moved_repositories,
            "missing_destination_warnings": missing_destination_warnings,
            "skipped_without_destination": skipped_without_destination,
        }

    for download_root in download_roots:
        complete_root = os.path.join(
            download_root,
            folder_settings["ghaadd_root"],
            folder_settings["complete"],
        )
        if not os.path.isdir(complete_root):
            continue

        for entry in repositories:
            if not isinstance(entry, dict):
                continue

            repo_name = str(entry.get("repository") or "").strip()
            if not repo_name:
                continue

            repo_parent_folder = _build_repo_parent_folder(repo_name)
            source_repo_dir = os.path.join(complete_root, repo_parent_folder)
            if not os.path.isdir(source_repo_dir):
                continue

            scanned_repo_roots += 1

            destination_value = str(entry.get("destination") or "").strip()
            if not destination_value:
                skipped_without_destination += 1
                continue

            target_repo_root, uses_mapping_destination, fallback_warning = _resolve_finalized_base_directory(
                repo_name,
                complete_root,
            )
            if fallback_warning:
                missing_destination_warnings += 1
                print(f"⚠️ {fallback_warning}")
                log_warning("DESTINATION", fallback_warning, repo=repo_name)
                continue

            if not uses_mapping_destination:
                skipped_without_destination += 1
                continue

            moved_to: list[str] = []
            moved_now = _move_complete_repo_tree(source_repo_dir, target_repo_root, moved_to)
            for new_path in moved_to:
                log_relocated_move(repo_name, os.path.basename(new_path), new_path)
            if moved_now > 0:
                moved_release_folders += moved_now
                moved_repositories += 1
                print(
                    "✅ Deferred move completed for "
                    f"{repo_name}: moved {moved_now} item(s) to '{target_repo_root}'."
                )
                _warn_if_destination_limit_exceeded(repo_name, target_repo_root)
                _refresh_shared_folder_counts(repo_name, target_repo_root)

    print(
        "Deferred Complete->Destination move summary: "
        f"scanned_repo_roots={scanned_repo_roots}, "
        f"moved_release_folders={moved_release_folders}, "
        f"missing_destination_warnings={missing_destination_warnings}, "
        f"skipped_without_destination={skipped_without_destination}"
    )

    return {
        "scanned_repo_roots": scanned_repo_roots,
        "moved_release_folders": moved_release_folders,
        "moved_repositories": moved_repositories,
        "missing_destination_warnings": missing_destination_warnings,
        "skipped_without_destination": skipped_without_destination,
    }


def measure_folder(path: str) -> tuple[int, int]:
    """Return (bytes, files) of everything below a folder; a file that vanishes or cannot be read counts as 0 bytes."""
    total_bytes = total_files = 0
    for current, _dirs, names in os.walk(path):
        for name in names:
            total_files += 1
            try:
                total_bytes += os.path.getsize(os.path.join(current, name))
            except OSError:
                pass
    return total_bytes, total_files


def move_processing_folder_to_complete(working_dir: str, repo: Optional[str] = None) -> Optional[str]:
    """Move a finished release folder from Processing to final destination."""
    if not working_dir:
        return None

    normalized_working_dir = os.path.normpath(working_dir)
    if not os.path.isdir(normalized_working_dir):
        return None

    folder_settings = get_folder_settings()
    processing_folder_lower = folder_settings["processing"].lower()

    processing_root = normalized_working_dir
    while True:
        parent_dir = os.path.dirname(processing_root)
        if parent_dir == processing_root:
            processing_root = ""
            break
        if os.path.basename(parent_dir).lower() == processing_folder_lower:
            processing_root = parent_dir
            break
        processing_root = parent_dir

    if not processing_root:
        return None

    ghaadd_root = os.path.dirname(processing_root)
    complete_dir = os.path.join(ghaadd_root, folder_settings["complete"])
    relative_path = os.path.relpath(normalized_working_dir, processing_root)

    base_destination, uses_mapping_destination, fallback_warning = _resolve_finalized_base_directory(
        repo,
        complete_dir,
    )
    if fallback_warning:
        print(f"   ⚠️ {fallback_warning}")
        log_warning("DESTINATION", fallback_warning, repo=repo)
    os.makedirs(base_destination, exist_ok=True)

    target_relative_path = relative_path
    relative_parts = [part for part in os.path.normpath(relative_path).split(os.sep) if part and part != "."]
    if uses_mapping_destination:
        if len(relative_parts) > 1:
            target_relative_path = os.path.join(*relative_parts[1:])

    target_dir = os.path.normpath(os.path.join(base_destination, target_relative_path))
    target_dir = _resolve_directory_name_collision(target_dir)

    if is_dry_run():
        print(f"   🧪 [DRY-RUN] Would move '{normalized_working_dir}' to '{target_dir}'.")
        return target_dir

    os.makedirs(os.path.dirname(target_dir), exist_ok=True)
    shutil.move(normalized_working_dir, target_dir)

    repo_destination_root = base_destination
    if not uses_mapping_destination and relative_parts:
        repo_destination_root = os.path.join(base_destination, relative_parts[0])

    _warn_if_destination_limit_exceeded(repo, repo_destination_root)
    if uses_mapping_destination:
        _refresh_shared_folder_counts(repo, repo_destination_root)

    _remove_empty_processing_parents(
        start_dir=os.path.dirname(normalized_working_dir),
        processing_root=processing_root,
    )
    return target_dir


def move_processing_folder_to_partial(working_dir: str) -> Optional[str]:
    """Move an incomplete superseded release folder from Processing to Partial."""
    if not working_dir:
        return None

    normalized_working_dir = os.path.normpath(working_dir)
    if not os.path.isdir(normalized_working_dir):
        return None

    folder_settings = get_folder_settings()
    processing_folder_lower = folder_settings["processing"].lower()

    processing_root = normalized_working_dir
    while True:
        parent_dir = os.path.dirname(processing_root)
        if parent_dir == processing_root:
            processing_root = ""
            break
        if os.path.basename(parent_dir).lower() == processing_folder_lower:
            processing_root = parent_dir
            break
        processing_root = parent_dir

    if not processing_root:
        return None

    ghaadd_root = os.path.dirname(processing_root)
    partial_dir = os.path.join(ghaadd_root, folder_settings["partial"])

    relative_path = os.path.relpath(normalized_working_dir, processing_root)
    target_dir = os.path.normpath(os.path.join(partial_dir, relative_path))
    target_dir = _resolve_directory_name_collision(target_dir)

    if is_dry_run():
        print(f"   🧪 [DRY-RUN] Would move '{normalized_working_dir}' to '{target_dir}'.")
        return target_dir

    os.makedirs(partial_dir, exist_ok=True)
    os.makedirs(os.path.dirname(target_dir), exist_ok=True)
    shutil.move(normalized_working_dir, target_dir)

    _remove_empty_processing_parents(
        start_dir=os.path.dirname(normalized_working_dir),
        processing_root=processing_root,
    )
    return target_dir


def _remove_empty_processing_parents(start_dir: str, processing_root: str) -> None:
    """Remove empty parent directories under Processing after a move.

    This prunes only the branch that contained the moved folder and stops
    before removing the Processing root itself.
    """
    current_dir = os.path.normpath(start_dir)
    stop_dir = os.path.normpath(processing_root)

    while os.path.normcase(current_dir) != os.path.normcase(stop_dir):
        if not os.path.isdir(current_dir):
            parent_dir = os.path.dirname(current_dir)
            if parent_dir == current_dir:
                break
            current_dir = parent_dir
            continue

        try:
            os.rmdir(current_dir)
        except OSError:
            # Stop as soon as we hit a non-empty or non-removable directory.
            break

        parent_dir = os.path.dirname(current_dir)
        if parent_dir == current_dir:
            break
        current_dir = parent_dir


def _is_source_item(item_key: str) -> bool:
    """Return True when a queue item represents GitHub source archives."""
    return item_key.startswith("source:")


def _insert_source_marker(file_name: str) -> str:
    """Insert ' (source)' before known source suffixes (.zip/.tar.gz)."""
    lower_name = file_name.lower()

    if lower_name.endswith(".tar.gz"):
        split_index = len(file_name) - len(".tar.gz")
        return f"{file_name[:split_index]} (source){file_name[split_index:]}"

    if lower_name.endswith(".zip"):
        split_index = len(file_name) - len(".zip")
        return f"{file_name[:split_index]} (source){file_name[split_index:]}"

    return f"{file_name} (source)"


def _resolve_source_file_name(file_name: str) -> str:
    """Return the deterministic source filename with marker."""
    return _insert_source_marker(file_name)


def _github_archive_name(repo_name: str, tag: str, extension: str) -> str:
    """Return the name GitHub gives a tag archive: the repository and the tag, a slash as a dash, no leading "v"."""
    version = re.sub(r"^v(?=\d)", "", tag).replace("/", "-")
    return f"{repo_name}-{version}.{extension}"


def _probe_archive_name(session: requests.Session, repo: str, tag: str, extension: str, fallback: str) -> str:
    """Return the file name GitHub sends for the release page's own archive link, else the fallback."""
    url = f"https://github.com/{repo}/archive/refs/tags/{quote(tag, safe='/')}.{extension}"
    try:
        response = session.head(url, allow_redirects=True, timeout=(10, 30))
        if response.status_code >= 400:
            return fallback
        found = re.findall(r'filename="?([^";]+)"?', response.headers.get("Content-Disposition", ""))
    except requests.RequestException:
        return fallback
    name = sanitize_folder_name(os.path.basename(found[0].strip())) if found else ""
    return name if name and name != "unknown" else fallback


def sanitize_folder_name(text: Optional[str]) -> str:
    """Return a Windows-safe folder name using JS-compatible rules."""
    if not text:
        return "unknown"
    text = text.replace(':', '-')
    text = re.sub(r'[\\/<>\"|?*]', '_', text)
    return text.strip()


def get_short_commit_hash(repo: str, tag: str, headers: Dict[str, str]) -> Any | Literal['unknown-commit']:
    """Return the 7-character commit hash for a specific tag."""
    url = f"https://api.github.com/repos/{repo}/commits/{tag}"
    response = requests.get(url, headers=headers)
    if response.status_code == 200:
        return response.json().get("sha", "unknown")[:7]
    return "unknown-commit"


def build_folder_name(repo: str, release_data: Dict[str, Any], headers: Dict[str, str], raw_name: str) -> str:
    """Build a release folder name from a specific display name."""
    pub_time_str = release_data.get("published_at", "")
    if pub_time_str:
        pub_time_str = pub_time_str.replace("Z", "+00:00")
        pub_date = datetime.datetime.fromisoformat(pub_time_str)
        formatted_date = pub_date.strftime("%Y-%m-%d_%H-%M")
    else:
        formatted_date = "unknown-date"

    raw_tag = release_data.get("tag_name", "unknown-tag")
    raw_commit = get_short_commit_hash(repo, raw_tag, headers)

    safe_name = sanitize_folder_name(raw_name)
    safe_tag = sanitize_folder_name(raw_tag)
    safe_commit = sanitize_folder_name(raw_commit)

    return f"{formatted_date}, {safe_name}, {safe_tag}, {safe_commit}"


def generate_folder_name(repo: str, release_data: Dict[str, Any], headers: Dict[str, str]) -> str:
    """Generate the default folder name based on the release title."""
    release_name = release_data.get("name") or release_data.get("tag_name", "unknown-name")
    return build_folder_name(repo, release_data, headers, release_name)


def is_state_persistence_enabled() -> bool:
    """Return whether persistent duplicate-detection state is enabled."""
    return not is_state_persistence_disabled()


def build_expected_signature(item: ReleaseAssetQueueItem) -> Optional[str]:
    """Build a stable signature for queue items with trusted upstream metadata."""
    signature_parts = [item.get("key")]
    for field in ("name", "expected_size", "expected_updated_at"):
        value = item.get(field)
        if value is not None:
            signature_parts.append(str(value))

    if len(signature_parts) == 1:
        return None

    return "|".join(signature_parts)


class ReleaseLookupError(Exception):
    """GitHub could not be asked (server error, timeout, refusal): not the same as "the release does not exist"."""


def _get_with_retries(url: str, headers: Dict[str, str], what: str) -> Any:
    """GET a GitHub page; retry a dropped connection, a timeout and HTTP 429/5xx, else return the response.

    Raises ReleaseLookupError once the tries (HTTP_RETRY_DELAYS plus the first) are used up. Any other status,
    404 included, is returned for the caller to judge.
    """
    tries = len(HTTP_RETRY_DELAYS) + 1
    for attempt in range(1, tries + 1):
        response = None
        try:
            response = requests.get(url, headers=headers, timeout=API_TIMEOUT)
        except (ChunkedEncodingError, ConnectionError, Timeout) as error:
            problem = f"{type(error).__name__}: {error}"
        else:
            if response.status_code not in RETRY_HTTP_STATUS_CODES:
                return response
            problem = f"HTTP {response.status_code}"
        if attempt == tries:
            raise ReleaseLookupError(f"GitHub did not answer the {what} after {tries} tries ({problem}).")
        delay = _http_retry_delay(response, attempt)
        print(f"   ⚠️ {what.capitalize()}: {problem} (attempt {attempt}/{tries}). Retrying in {delay:g}s...")
        time.sleep(delay)
    raise AssertionError("unreachable")  # the loop returns or raises on its last try


def get_release_data(repo: str, tag: str) -> Any | None:
    """Return release JSON for a repository tag, or None when GitHub says it does not exist (404).

    Raises ReleaseLookupError when GitHub cannot be asked (server error, timeout, rate limit): the release may well
    exist, so the caller must not treat that as "not found".
    """
    url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"
    }

    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"

    response = _get_with_retries(url, headers, f"lookup of release {tag}")

    if response.status_code == 200:
        return response.json()
    if response.status_code == 404:
        print(f"   ⚠️ Release tag {tag} not found on GitHub.")
        return None

    print(f"   ❌ API Error ({response.status_code}): {response.text[:300]}")
    raise ReleaseLookupError(f"GitHub answered the lookup of release {tag} with HTTP {response.status_code}.")


API_ASSET_HEADERS = {"Accept": "application/octet-stream"}  # asks the API address for the file, not its JSON
API_FALLBACK_NOTE = "   🔐 github.com answered 404 (a private repository?): using the GitHub API address for this file."


def _api_asset_fallback(api_asset_urls: Dict[str, str], item_key: str, current_url: str) -> Optional[str]:
    """Return the API address to retry an asset with after a 404, or None when there is no use in trying.

    A private repository's github.com download address answers 404 even to a valid token; the API address of the
    asset (asked for the raw file) accepts it. Needs a token, and is tried only once per file.
    """
    api_url = api_asset_urls.get(item_key)
    if GITHUB_TOKEN and api_url and api_url != current_url:
        return api_url
    return None


ATTESTATION_UNREACHABLE_NOTE = (
    "   ℹ️ No attestation lookup: github.com answered 404 (a private repository? its release page does not accept "
    "a token). Continuing without it."
)
ATTESTATION_NOT_FOUND_NOTE = "   ℹ️ No attestation lookup: the release page answered 404. Continuing without it."


def get_release_attestation_url(release_data: Dict[str, Any], headers: Dict[str, str]) -> str | None:
    """Return the release attestation download URL from the expanded assets page.

    GitHub exposes this link in expanded-assets HTML, not in release JSON. That is a github.com web page, which
    does not accept a token: for a private repository it answers 404 (not an error, just not reachable), so that
    case is a note and returns None instead of a failed lookup.
    """
    release_page_url = release_data.get("html_url")
    if not release_page_url:
        return None

    expanded_assets_url = release_page_url.replace("/releases/tag/", "/releases/expanded_assets/")
    response = _get_with_retries(expanded_assets_url, headers, "lookup of the attestation")
    if response.status_code == 404:
        print(ATTESTATION_UNREACHABLE_NOTE if GITHUB_TOKEN else ATTESTATION_NOT_FOUND_NOTE)
        return None
    response.raise_for_status()

    match = re.search(r'href="([^"]+/attestations/[^"]+/download)"', response.text)
    if match:
        return urljoin("https://github.com", match.group(1))

    return None


# A busy or briefly broken GitHub answers a download with one of these; they usually clear within a minute.
RETRY_HTTP_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
HTTP_RETRY_DELAYS = (5, 15, 30)  # seconds before the 2nd, 3rd and 4th try of one file
MAX_RETRY_AFTER_SECONDS = 60  # a longer Retry-After from the server is cut to this
API_TIMEOUT = 30  # seconds, for the release and attestation lookups
STOP_AFTER_FAILED_FILES = 2  # this many files in a row that used up their retries end the attempt


@contextmanager
def short_retry_pauses(seconds: int = 1, lookup_timeout: int = 10) -> Iterator[None]:
    """Shorten the pauses between retries and the lookup timeout inside the block (the smoke test, live GitHub).

    The tries stay the same; only the waiting shrinks, so a busy GitHub cannot stretch a check into minutes.
    """
    global HTTP_RETRY_DELAYS, MAX_RETRY_AFTER_SECONDS, API_TIMEOUT
    saved = (HTTP_RETRY_DELAYS, MAX_RETRY_AFTER_SECONDS, API_TIMEOUT)
    HTTP_RETRY_DELAYS, MAX_RETRY_AFTER_SECONDS, API_TIMEOUT = (seconds,) * len(saved[0]), seconds, lookup_timeout
    try:
        yield
    finally:
        HTTP_RETRY_DELAYS, MAX_RETRY_AFTER_SECONDS, API_TIMEOUT = saved


def _retryable_http_status(error: HTTPError) -> Optional[int]:
    """Return the status code of an HTTP error worth retrying, or None (404, 403 and so on never get better)."""
    status = getattr(error.response, "status_code", None)
    return status if status in RETRY_HTTP_STATUS_CODES else None


def _http_retry_delay(response: Any, attempt: int) -> float:
    """Return the seconds to wait after failed try number `attempt`: the server's Retry-After, else the schedule."""
    delay: float = HTTP_RETRY_DELAYS[min(attempt, len(HTTP_RETRY_DELAYS)) - 1]
    headers = getattr(response, "headers", None) or {}
    retry_after = str(headers.get("Retry-After", "")).strip()
    if retry_after.isdigit():  # the date form of the header is rare on downloads and falls back to the schedule
        delay = max(delay, min(int(retry_after), MAX_RETRY_AFTER_SECONDS))
    return delay


def _build_download_result(
    status: Literal["SUCCESS", "SKIP", "FAILED"],
    downloaded_count: int,
    skipped_count: int,
    total_items: int,
    include_stats: bool,
    skipped_items: Optional[list[SkippedItemPayload]] = None,
    working_dir: Optional[str] = None,
    skip_reason: Optional[str] = None,
) -> DownloadReleaseResult:
    """Return either legacy status values or a detailed result payload."""
    if skipped_items is None:
        skipped_items = []

    if include_stats:
        return {
            "status": status,
            "downloaded_count": int(downloaded_count),
            "skipped_count": int(skipped_count),
            "total_items": int(total_items),
            "skipped_items": skipped_items,
            "working_dir": working_dir,
            "skip_reason": skip_reason,
        }

    if status == "SUCCESS":
        return True
    if status == "SKIP":
        return "SKIP"
    return False


def download_release(
    repo: str,
    tag: str,
    release_type: Optional[str] = None,
    include_stats: bool = False,
) -> DownloadReleaseResult:
    """Download a GitHub release and all assets using config-driven routing."""
    config = load_config()

    # Always ensure default staging roots exist at download start.
    # This recovers from accidental folder deletion.
    default_download_dir = get_default_download_dir(config)
    _build_staging_directories(default_download_dir)

    download_dir = cast(str, get_download_dir_for_release(repo, release_type, config=config))
    return download_all_assets(repo, tag, download_dir, include_stats=include_stats, release_type=release_type)


def download_all_assets(
    repo: str,
    tag: str,
    download_dir: str,
    include_stats: bool = False,
    release_type: Optional[str] = None,
) -> DownloadReleaseResult:
    """Download all release items with retries and preserved timestamps."""
    max_retries = 1
    retry_delay = 10
    release_data = None
    downloaded_count = 0
    skipped_count = 0
    skipped_items: list[SkippedItemPayload] = []
    final_download_dir: Optional[str] = None

    for attempt in range(max_retries):
        print(f"🔍 Checking GitHub API for {repo} ({tag})...")
        try:
            release_data = get_release_data(repo, tag)
        except ReleaseLookupError as error:
            # Not "release no longer exists": the job fails this attempt and is retried (or ends FAILED at the end).
            print(f"   ❌ {error}")
            return _build_download_result("FAILED", downloaded_count, skipped_count, 0, include_stats, skipped_items)

        if release_data:
            assets = release_data.get("assets", [])
            has_source = "zipball_url" in release_data or "tarball_url" in release_data

            if len(assets) == 0 and not has_source:
                print(f"   ⏳ No assets or source code found. Attempt {attempt + 1}/{max_retries}. Waiting {retry_delay}s...")
                time.sleep(retry_delay)
                continue
            break

        print(f"   ⏭️ Skipping {repo} ({tag}): GitHub has no release for this tag.")
        return _build_download_result(
            "SKIP",
            downloaded_count,
            skipped_count,
            0,
            include_stats,
            skipped_items,
            skip_reason="release_not_found",
        )
    else:
        print(f"   ❌ Timed out waiting for assets to populate for {repo}.")
        return _build_download_result("FAILED", downloaded_count, skipped_count, 0, include_stats, skipped_items)

    headers_api = {"Accept": "application/vnd.github+json"}
    if GITHUB_TOKEN:
        headers_api["Authorization"] = f"Bearer {GITHUB_TOKEN}"

    repo_name = repo.split('/')[-1]
    download_queue: list[ReleaseAssetQueueItem] = []
    api_asset_urls: Dict[str, str] = {}  # item key -> API address of the asset, the way in for a private repository
    for asset in release_data.get("assets", []):
        if asset.get("url"):
            api_asset_urls[f"asset:{asset['id']}"] = asset["url"]
        download_queue.append({
            "key": f"asset:{asset['id']}",
            "name": asset["name"],
            "url": asset["browser_download_url"],
            "expected_size": asset.get("size"),
            "expected_updated_at": asset.get("updated_at"),
        })

    if "zipball_url" in release_data:
        download_queue.append({
            "key": "source:zipball",
            "name": _github_archive_name(repo_name, tag, "zip"),
            "url": release_data["zipball_url"],
            "expected_size": None,
            "expected_updated_at": release_data.get("target_commitish"),
        })
    if "tarball_url" in release_data:
        download_queue.append({
            "key": "source:tarball",
            "name": _github_archive_name(repo_name, tag, "tar.gz"),
            "url": release_data["tarball_url"],
            "expected_size": None,
            "expected_updated_at": release_data.get("target_commitish"),
        })

    try:
        attestation_url = get_release_attestation_url(release_data, headers_api)
    except (ReleaseLookupError, requests.RequestException) as error:
        # The attestation is optional: go on without it rather than failing the whole release.
        print(f"   ⚠️ Attestation lookup failed, continuing without it: {error}")
        attestation_url = None
    if attestation_url:
        download_queue.append({
            "key": f"attestation:{attestation_url}",
            "name": None,
            "url": attestation_url,
            "expected_size": None,
            "expected_updated_at": release_data.get("published_at"),
        })

    print(f"📦 Found {len(download_queue)} total items to download (including source code and attestations).")

    non_source_items = [item for item in download_queue if not _is_source_item(item["key"])]
    source_items = [item for item in download_queue if _is_source_item(item["key"])]
    ordered_download_queue = non_source_items + source_items

    custom_folder = generate_folder_name(repo, release_data, headers_api)
    repo_parent_folder = _build_repo_parent_folder(repo)
    # Trust the live GitHub API over the release_type inferred from the notification email,
    # since the email only reflects the release's state at the time it was sent.
    effective_release_type = "Pre-release" if release_data.get("prerelease") else "Release"
    release_type_folder = sanitize_folder_name(effective_release_type) or "Release"
    processing_download_dir, _ = _build_staging_directories(download_dir)
    final_download_dir = os.path.join(
        processing_download_dir,
        repo_parent_folder,
        release_type_folder,
        custom_folder,
    )
    if not is_dry_run():
        os.makedirs(final_download_dir, exist_ok=True)

    release_key = f"{repo}|{tag}"
    state_enabled = is_state_persistence_enabled()
    state_db = open_database() if state_enabled else None
    if state_db is not None:
        if not is_dry_run():
            prune_release_state(state_db, release_key, {item["key"] for item in download_queue}, download_dir)
        release_state = load_release_state(state_db, release_key)
    else:
        release_state = {}

    print(f"📁 Target Folder: {custom_folder}")

    fallback_time = release_data.get("published_at")
    if fallback_time:
        fallback_time = fallback_time.replace("Z", "+00:00")
        fallback_timestamp = datetime.datetime.fromisoformat(fallback_time).timestamp()
    else:
        fallback_timestamp = time.time()

    # Source archives carry no Last-Modified: the release's creation time (when its tag's commit existed, and
    # what the release page shows) suits them better than the time it was published.
    source_created = release_data.get("created_at")
    if source_created:
        source_fallback_timestamp = datetime.datetime.fromisoformat(source_created.replace("Z", "+00:00")).timestamp()
    else:
        source_fallback_timestamp = fallback_timestamp

    total_files = len(ordered_download_queue)
    per_file_retries = 3  # tries for a dropped connection or a timeout
    per_file_retry_delay = 2
    max_file_tries = max(per_file_retries, len(HTTP_RETRY_DELAYS) + 1)  # the most tries any one kind of error gets
    failed_files = 0
    gave_up_in_a_row = 0  # files in a row that used up their retries
    normal_downloaded_count = 0

    def refresh_release_state() -> None:
        """Reload the stored state of this release from state.db into the enclosing function's variable."""
        nonlocal release_state
        if state_db is not None:
            release_state = load_release_state(state_db, release_key)

    def should_skip_existing_file(file_path: Optional[str], item_key: str, expected_signature: Optional[str], remote_size: Any, remote_last_modified: Any, remote_etag: Any) -> bool:
        """Return True when the local file can be treated as up to date."""
        if file_path is None or not os.path.exists(file_path):
            return False

        state_entry = release_state.get(item_key, {})

        try:
            local_size = os.path.getsize(file_path)
        except OSError:
            return False

        if expected_signature and state_entry.get("expected_signature") == expected_signature:
            recorded_size = state_entry.get("local_size")
            if recorded_size is None or recorded_size == local_size:
                return True

        if remote_etag and state_entry.get("etag") == remote_etag:
            recorded_size = state_entry.get("size")
            if remote_size is None or recorded_size == remote_size == local_size:
                return True

        if remote_size is not None and remote_last_modified is not None:
            try:
                local_mtime = os.path.getmtime(file_path)
                if local_size == remote_size and local_mtime >= remote_last_modified:
                    return True
            except OSError:
                return False

        return False

    try:
        with requests.Session() as session:
            session.headers.update(headers_api)

            for i, item in enumerate(ordered_download_queue, 1):
                item_key = item["key"]
                is_source_item = _is_source_item(item_key)
                expected_signature = build_expected_signature(item)
                file_name = item["name"]
                download_url = item["url"]
                file_headers: Optional[Dict[str, str]] = None  # only set once the API address is used for this file

                if file_name is not None and is_source_item:
                    # The name GitHub gives the archive of the release page; the queue's name is the fallback.
                    file_name = _probe_archive_name(
                        session, repo, tag, "zip" if file_name.endswith(".zip") else "tar.gz", file_name)
                    resolved_source_name = _resolve_source_file_name(file_name)
                    if resolved_source_name != file_name:
                        print(
                            f"   ℹ️ Source filename adjusted. "
                            f"Using '{resolved_source_name}' instead of '{file_name}'."
                        )
                    file_name = resolved_source_name

                file_path: Optional[str] = None
                rel_file_path: Optional[str] = None
                force_redownload_source = False
                if file_name is not None:
                    file_path = os.path.join(final_download_dir, file_name)
                    rel_file_path = os.path.relpath(file_path, download_dir)
                    if is_source_item and os.path.exists(file_path):
                        if normal_downloaded_count == 0:
                            print(
                                f"   ⏭️ Skipping ({i}/{total_files}): {file_name} "
                                "because no normal assets changed in this run."
                            )
                            skipped_count += 1
                            skipped_items.append(_build_skipped_item_payload(item_key, file_name, "source_unchanged_no_asset_changes"))
                            continue

                        force_redownload_source = True
                        print(
                            f"   🔁 Refreshing ({i}/{total_files}): {file_name} "
                            "because normal assets changed in this run."
                        )

                if file_name is not None:
                    try:
                        head_response = session.head(download_url, allow_redirects=True, timeout=(10, 30))
                        api_url = _api_asset_fallback(api_asset_urls, item_key, download_url) if (
                            head_response.status_code == 404) else None
                        if api_url:
                            download_url, file_headers = api_url, dict(API_ASSET_HEADERS)
                            print(API_FALLBACK_NOTE)
                            head_response = session.head(
                                download_url, allow_redirects=True, timeout=(10, 30), headers=file_headers)
                        head_response.raise_for_status()

                        remote_size = None
                        content_length = head_response.headers.get('Content-Length')
                        if content_length and content_length.isdigit():
                            remote_size = int(content_length)

                        remote_last_modified = None
                        head_last_modified = head_response.headers.get('Last-Modified')
                        if head_last_modified:
                            parsed_date = parsedate_tz(head_last_modified)
                            if parsed_date:
                                remote_last_modified = mktime_tz(parsed_date)

                        remote_etag = head_response.headers.get('ETag')

                        if not force_redownload_source and should_skip_existing_file(
                            file_path,
                            item_key,
                            expected_signature,
                            remote_size,
                            remote_last_modified,
                            remote_etag,
                        ):
                            if state_db is not None and not is_dry_run():
                                save_state_entry(
                                    state_db,
                                    release_key,
                                    item_key,
                                    file_name,
                                    rel_file_path,
                                    expected_signature,
                                    remote_size,
                                    remote_last_modified,
                                    remote_etag,
                                    download_dir,
                                )
                                refresh_release_state()
                            print(f"   ⏭️ Skipping ({i}/{total_files}): {file_name} already exists and matches remote metadata.")
                            skipped_count += 1
                            skipped_items.append(_build_skipped_item_payload(item_key, file_name, "metadata_match"))
                            continue
                    except requests.RequestException:
                        pass

                print(f"   📥 Downloading ({i}/{total_files}): {file_name or 'attestation'}")

                if is_dry_run():
                    print(f"   🧪 [DRY-RUN] Would download ({i}/{total_files}): {file_name or 'attestation'} (no bytes fetched, no state written).")
                    downloaded_count += 1
                    if not is_source_item:
                        normal_downloaded_count += 1
                    continue

                file_saved = False
                gave_up = False  # the retries ran out (a server that does not answer), as opposed to a refusal
                write_failed = False
                for download_attempt in range(1, max_file_tries + 1):
                    temp_file_path = None
                    try:
                        with session.get(
                                download_url, stream=True, timeout=(10, 60), headers=file_headers) as response:
                            response.raise_for_status()

                            if file_name is None:
                                content_disposition = response.headers.get('Content-Disposition', '')
                                if 'filename=' in content_disposition:
                                    extracted_name = re.findall(r'filename="?([^"]+)"?', content_disposition)
                                    if extracted_name:
                                        file_name = extracted_name[0]
                                    else:
                                        file_name = f"attestation-{i}.json"
                                else:
                                    file_name = f"attestation-{i}.json"

                            file_path = os.path.join(final_download_dir, file_name)
                            rel_file_path = os.path.relpath(file_path, download_dir)
                            temp_file_path = f"{file_path}.part"

                            remote_size = None
                            content_length = response.headers.get('Content-Length')
                            if content_length and content_length.isdigit():
                                remote_size = int(content_length)

                            remote_last_modified = None
                            stream_last_modified = response.headers.get('Last-Modified')
                            if stream_last_modified:
                                parsed_date = parsedate_tz(stream_last_modified)
                                if parsed_date:
                                    remote_last_modified = mktime_tz(parsed_date)

                            remote_etag = response.headers.get('ETag')

                            if not force_redownload_source and should_skip_existing_file(
                                file_path,
                                item_key,
                                expected_signature,
                                remote_size,
                                remote_last_modified,
                                remote_etag,
                            ):
                                if state_db is not None:
                                    save_state_entry(
                                        state_db,
                                        release_key,
                                        item_key,
                                        file_name,
                                        rel_file_path,
                                        expected_signature,
                                        remote_size,
                                        remote_last_modified,
                                        remote_etag,
                                        download_dir,
                                    )
                                    refresh_release_state()
                                print(f"   ⏭️ Skipping ({i}/{total_files}): {file_name} already exists and matches remote metadata.")
                                skipped_count += 1
                                skipped_items.append(_build_skipped_item_payload(item_key, file_name, "metadata_match"))
                                file_saved = True
                                break

                            with open(temp_file_path, 'wb') as file_handle:
                                for chunk in response.iter_content(chunk_size=8192):
                                    if chunk:
                                        file_handle.write(chunk)

                            os.replace(temp_file_path, file_path)

                            item_fallback = source_fallback_timestamp if is_source_item else fallback_timestamp
                            if 'Last-Modified' in response.headers:
                                last_modified_str = response.headers['Last-Modified']
                                parsed_date = parsedate_tz(last_modified_str)
                                if parsed_date:
                                    timestamp = mktime_tz(parsed_date)
                                    os.utime(file_path, (timestamp, timestamp))
                                else:
                                    os.utime(file_path, (item_fallback, item_fallback))
                            else:
                                os.utime(file_path, (item_fallback, item_fallback))

                            if state_db is not None:
                                save_state_entry(
                                    state_db,
                                    release_key,
                                    item_key,
                                    file_name,
                                    rel_file_path,
                                    expected_signature,
                                    remote_size,
                                    remote_last_modified,
                                    remote_etag,
                                    download_dir,
                                )
                                refresh_release_state()

                            print("   ✅ Saved & timestamp preserved.")
                            downloaded_count += 1
                            if not is_source_item:
                                normal_downloaded_count += 1
                            file_saved = True
                            break
                    except (ChunkedEncodingError, ConnectionError, Timeout) as error:
                        if temp_file_path and os.path.exists(temp_file_path):
                            os.remove(temp_file_path)

                        if download_attempt < per_file_retries:
                            sleep_seconds = per_file_retry_delay * download_attempt
                            print(
                                f"   ⚠️ Network error while downloading {file_name or 'attestation'} "
                                f"(attempt {download_attempt}/{per_file_retries}): {error}. "
                                f"Retrying in {sleep_seconds}s..."
                            )
                            time.sleep(sleep_seconds)
                        else:
                            print(
                                f"   ❌ Failed to download {file_name or 'attestation'} after "
                                f"{per_file_retries} attempts: {error}"
                            )
                            gave_up = True
                            break
                    except HTTPError as error:
                        if temp_file_path and os.path.exists(temp_file_path):
                            os.remove(temp_file_path)
                        api_url = _api_asset_fallback(api_asset_urls, item_key, download_url) if (
                            error.response is not None and error.response.status_code == 404) else None
                        if api_url:
                            # A private repository: github.com answers 404 to the token, the API address does not.
                            download_url, file_headers = api_url, dict(API_ASSET_HEADERS)
                            print(API_FALLBACK_NOTE)
                            continue
                        status = _retryable_http_status(error)
                        if status is None:
                            print(f"   ❌ Request error while downloading {file_name or 'attestation'}: {error}")
                            break
                        if download_attempt <= len(HTTP_RETRY_DELAYS):
                            sleep_seconds = _http_retry_delay(error.response, download_attempt)
                            print(
                                f"   ⚠️ Server error {status} while downloading {file_name or 'attestation'} "
                                f"(attempt {download_attempt}/{len(HTTP_RETRY_DELAYS) + 1}). "
                                f"Retrying in {sleep_seconds:g}s..."
                            )
                            time.sleep(sleep_seconds)
                        else:
                            print(
                                f"   ❌ Request error while downloading {file_name or 'attestation'} after "
                                f"{download_attempt} attempts: {error}"
                            )
                            gave_up = True
                            break
                    except requests.RequestException as error:
                        if temp_file_path and os.path.exists(temp_file_path):
                            os.remove(temp_file_path)
                        print(f"   ❌ Request error while downloading {file_name or 'attestation'}: {error}")
                        break
                    except OSError as error:
                        if temp_file_path and os.path.exists(temp_file_path):
                            os.remove(temp_file_path)
                        print(f"   ❌ File write error for {file_name or 'attestation'}: {error}")
                        write_failed = True
                        break

                if file_saved:
                    gave_up_in_a_row = 0
                    continue
                # A failed file does not end the attempt: the others still get their chance, and the job is
                # FAILED at the end. A write error (disk full, bad path) would hit every file, so it stops here.
                failed_files += 1
                if write_failed:
                    break
                gave_up_in_a_row = gave_up_in_a_row + 1 if gave_up else 0
                if gave_up_in_a_row >= STOP_AFTER_FAILED_FILES:
                    print(
                        f"   ⏹️ {gave_up_in_a_row} files in a row could not be downloaded; "
                        "GitHub looks unavailable, so the remaining files wait for the next attempt."
                    )
                    break

        if failed_files:
            print(f"   ⚠️ {failed_files} file(s) could not be downloaded.")
            return _build_download_result(
                "FAILED",
                downloaded_count,
                skipped_count,
                total_files,
                include_stats,
                skipped_items,
                working_dir=final_download_dir,
            )
    finally:
        if state_db is not None:
            state_db.close()

    if is_dry_run():
        print(f"   🧪 [DRY-RUN] Would stage under: {final_download_dir} (folder not created).")

    return _build_download_result(
        "SUCCESS",
        downloaded_count,
        skipped_count,
        total_files,
        include_stats,
        skipped_items,
        working_dir=final_download_dir,
    )

# Run this file directly for manual release-download testing.
if __name__ == "__main__":
    test_repo = "cli/cli"
    test_tag = "v2.30.0"
    test_download_dir = cast(str, get_download_dir_for_release(test_repo, "release"))
    print(f"Base download directory set to: {test_download_dir}")
    download_all_assets(test_repo, test_tag, test_download_dir)
