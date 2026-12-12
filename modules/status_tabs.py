"""Toolkit-independent model for the GUI's status tabs (Warnings, Completed, Folder limits, Unmapped).

The tabs are *queries over structured data*, never parsed log text: the event tabs
read `lifecycle_events` (filtered by event type/category), the Unmapped tab lists
`mapping.json` entries that have no destination yet.

Unread counters: a tab title shows "Warnings (3)" while it holds events newer than
the tab's last-seen event id, and plain "Warnings" when everything is read. The
last-seen ids are GUI-side state (kept in config.json under gui.status_tabs by
`gui_data`), never written to state.db or mapping.json. The first time a tab is
seen, everything that already exists counts as read, so a fresh GUI does not open
with "Completed (1230)".

"Clear view" hides a tab's rows without deleting anything (2.20.0): the tab remembers the newest event id it
hid (config.json gui.status_tabs_cleared) and from then on lists only newer events; "Show cleared" forgets
the mark. The events stay in state.db for the CLI and later look-ups. The web viewer's model follows both kinds
of mark (`follow_marks`): it re-reads them at every refresh and never writes them.

Nothing here touches Tk, SQLite or files: the data comes in through injected
callables, which keeps it testable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol, Sequence

from modules.repo_overview import format_file_count, format_tag
from modules.warning_types import OWN_TAB_TYPES

DEFAULT_ROW_LIMIT = 500

# lifecycle_logger.RELOCATED_EVENT_TYPE (a test keeps the two equal): this module must not import the database layer.
RELOCATED_EVENT_TYPE = "COMPLETED_RELOCATED"
# lifecycle_logger.SKIPPED_INACTIVE_EVENT_TYPE (kept equal by a test), same reason.
SKIPPED_EVENT_TYPE = "SKIPPED_INACTIVE"

KIND_EVENTS = "events"
KIND_UNMAPPED = "unmapped"

# What the "Type" column shows for an event row.
TYPE_CATEGORY = "category"
TYPE_TAG = "tag"
TYPE_FIXED = "fixed"
TYPE_TAG_CATEGORY = "tag_category"  # the event's tag with its release type, which is stored in the category


@dataclass(frozen=True)
class TabDef:
    """Definition of one status tab: key, title and which events (types, categories) it shows.

    Adding a tab means adding a TabDef.
    """
    key: str
    title: str
    kind: str = KIND_EVENTS
    event_types: tuple[str, ...] = ()
    categories: Optional[tuple[str, ...]] = None  # None = any category
    exclude_categories: tuple[str, ...] = ()
    counter: bool = True  # show an unread count in the title
    count_rows: bool = False  # the title shows how many rows the tab holds (not how many are unread)
    type_source: str = TYPE_CATEGORY
    type_text: str = ""  # used when type_source == TYPE_FIXED
    latest_per_repo: bool = False  # one row per repository (the newest), older ones are only counted


# Adding a tab is adding a definition here.
TAB_DEFS: tuple[TabDef, ...] = (
    TabDef(
        key="warnings",
        title="Warnings",
        event_types=("WARNING", "PARTIAL_MOVE"),
        exclude_categories=OWN_TAB_TYPES,  # those have their own tab (LIMIT, UNMAPPED)
    ),
    TabDef(
        key="completed",
        title="Completed",
        event_types=("COMPLETED_MOVE", RELOCATED_EVENT_TYPE),
        type_source=TYPE_TAG,
    ),
    TabDef(
        key="skipped",
        title="Skipped",
        event_types=(SKIPPED_EVENT_TYPE,),  # notifications of inactive repositories: nothing was downloaded
        type_source=TYPE_TAG_CATEGORY,
    ),
    TabDef(
        key="limits",
        title="Folder limits",
        event_types=("WARNING",),
        categories=("LIMIT",),
        counter=False,  # repeats while a folder stays over its limit: a list to consult, not an inbox
        count_rows=True,  # so the title says how many repositories are over their limit right now
        latest_per_repo=True,  # only the newest warning per repository says anything new
        type_source=TYPE_FIXED,
        type_text="Limit",
    ),
    TabDef(key="unmapped", title="Unmapped", kind=KIND_UNMAPPED),
)


@dataclass(frozen=True)
class StatusRow:
    """One row of a status tab, ready to display (id, time, repository, kind and message)."""
    id: int
    time: str
    repo: str
    kind: str
    message: str
    earlier: int = 0  # older rows of the same repository folded into this one
    tag: str = ""  # the event's stored tag ("" for warnings before 2.17 and those about no release)
    files: str = ""  # files of the completed release ("-" = the event does not say)


@dataclass(frozen=True)
class UnmappedRow:
    """One repository that still has no destination (for the Unmapped tab)."""
    repo: str
    folder: str
    first_seen: str


class SeenStore(Protocol):
    """Where the per-tab last-seen event ids are remembered (config.json in the GUI)."""

    def load(self) -> dict[str, int]: ...

    def save(self, seen: dict[str, int]) -> None: ...


# fetch(tab, after_id, limit) -> raw event dicts, newest first, only those with id > after_id
FetchEvents = Callable[[TabDef, Optional[int], int], Sequence[Mapping[str, Any]]]

_REPO_IN_TEXT = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def format_title(title: str, unread: int) -> str:
    """"Warnings (3)" while there is something unread, plain "Warnings" otherwise."""
    return f"{title} ({unread})" if unread > 0 else title


def format_event_time(epoch: Any) -> str:
    """Format an event's epoch time as "YYYY-MM-DD HH:MM:SS", or "" when it is not a valid time."""
    try:
        return datetime.fromtimestamp(float(epoch)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


# ".../@GitHub/Pre-release/2026-10-06_13-24, ..." : the release type is the folder above the dated one.
_RELEASE_FOLDER = re.compile(r"[\\/](Pre-release|Release)[\\/]\d{4}-\d{2}-\d{2}_", re.IGNORECASE)


def release_type_from_path(path: Any) -> str:
    """"Release" / "Pre-release" read from a completed move's destination path ("" if it is not in there)."""
    match = _RELEASE_FOLDER.search(str(path or ""))
    return match.group(1).capitalize() if match else ""


def find_repo(message: str, known: Mapping[str, str]) -> str:
    """The mapped repository a message talks about ("" if none): warnings before 2.17 carry it only in their text.

    `known` maps lower-cased owner/repo to its canonical spelling.
    """
    for candidate in _REPO_IN_TEXT.findall(message or ""):
        canonical = known.get(candidate.strip(".").lower())
        if canonical:
            return canonical
    return ""


# Shortening a message for its table cell; the detail pane, Copy text, the filter and the hover keep the full text.
_LONG_HASH = re.compile(r"\b([0-9a-f]{10})[0-9a-f]{22,}\b")  # a full commit hash (40) or longer digest
HASH_KEEP = 10
# A Windows path from its drive letter, then every folder that ends in a backslash (quotes and brackets end it).
_WINDOWS_PATH = re.compile(r"\b([A-Za-z]:\\)((?:[^\\'\"\[\]\n]+\\)+)")
# A POSIX path: a slash not inside a word, then the folders that end in a slash.
_POSIX_PATH = re.compile(r"(?<![\w.\-/])(/)((?:[^/'\"\[\]\n\s][^/'\"\[\]\n]*/)+)")
PATH_KEEP_FOLDERS = 2  # folders kept before the last part of a path
_ELLIPSIS = "…"
_TIDY = (
    (re.compile(r" {2,}"), " "),
    (re.compile(r"([\[(]) "), r"\1"),
    (re.compile(r" ([\]).,;:])"), r"\1"),
    (re.compile(r"\(\)\s*"), ""),
    (re.compile(r"\[\]\s*"), ""),
)


def _shorten_path(match: re.Match[str], separator: str) -> str:
    """Keep the root and the last folders of a matched path, with "…" for the folders in between."""
    root, folders = match.group(1), match.group(2)
    parts = folders.split(separator)[:-1]  # the match ends in a separator
    if len(parts) <= PATH_KEEP_FOLDERS + 1:
        return match.group(0)  # only one folder would be saved: not worth the "…"
    return root + _ELLIPSIS + separator + separator.join(parts[-PATH_KEEP_FOLDERS:]) + separator


def compact_message(message: str, repo: str = "") -> str:
    """Return a message as its table cell shows it: without the row's own repository, long hashes and paths cut.

    The repository is already in its own column; "for owner/repo" and "'owner/repo'" go as a whole. A hash keeps
    its first 10 characters, a path its drive (or root) and its last two folders. Never used for stored text.
    """
    text = str(message or "")
    if repo:
        name = re.escape(repo)
        edge_before, edge_after = r"(?<![\w.\-/])", r"(?![\w\-/]|\.\w)"
        text = re.sub(rf"\s+(?:for|of)\s+'?{edge_before}{name}{edge_after}'?", "", text, flags=re.IGNORECASE)
        text = re.sub(rf"'{name}'|{edge_before}{name}{edge_after}", "", text, flags=re.IGNORECASE)
    text = _LONG_HASH.sub(lambda match: match.group(1) + _ELLIPSIS, text)
    text = _WINDOWS_PATH.sub(lambda match: _shorten_path(match, "\\"), text)
    text = _POSIX_PATH.sub(lambda match: _shorten_path(match, "/"), text)
    for pattern, replacement in _TIDY:
        text = pattern.sub(replacement, text)
    return text.strip()


def unmapped_rows(entries: Iterable[Mapping[str, Any]]) -> list[UnmappedRow]:
    """Active mapping entries without a destination (the daemon adds these when an unknown repo notifies).

    An entry switched off (active false) is left out: that was a deliberate choice, so it needs no warning.
    """
    rows = []
    for entry in entries:
        name = str(entry.get("repository") or "").strip()
        if not name or str(entry.get("destination") or "").strip() or entry.get("active") is False:
            continue
        stamp = str(entry.get("last_notification") or "")
        rows.append(
            UnmappedRow(
                repo=name,
                folder=str(entry.get("folder") or "").strip(),
                first_seen=_format_stamp(stamp),
            )
        )
    rows.sort(key=lambda row: row.repo.casefold())
    rows.sort(key=lambda row: row.first_seen, reverse=True)  # newest first, ties by name
    return rows


def _format_stamp(stamp: str) -> str:
    """mapping.json stamps look like 2026-10-06_04-47; show 2026-10-06 04:47."""
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})", stamp)
    return f"{match.group(1)} {match.group(2)}:{match.group(3)}" if match else stamp


@dataclass
class _TabState:
    """What the model keeps per event tab: its rows (newest first) and the newest event id seen."""
    rows: list[StatusRow] = field(default_factory=list)  # newest first
    newest_id: Optional[int] = None


class StatusTabsModel:
    """Rows, unread counts and read marks for the event tabs."""

    def __init__(
        self,
        defs: Iterable[TabDef],
        fetch: FetchEvents,
        fetch_max_id: Callable[[], int],
        store: SeenStore,
        known_repos: Callable[[], Mapping[str, str]] = lambda: {},
        limit: int = DEFAULT_ROW_LIMIT,
        existing_ids: Optional[Callable[[list[int]], set[int]]] = None,
        cleared_store: Optional[SeenStore] = None,
        follow_marks: bool = False,
    ) -> None:
        """Wire the model to its data sources (fetch functions, read-mark store, repo names), all injectable for tests.

        `cleared_store` keeps the "Clear view" marks; without one a clear lasts only while the model lives.
        `follow_marks` re-reads both stores at every refresh, for a model that shows marks another process sets.
        """
        self._defs = {tab.key: tab for tab in defs}
        self._fetch = fetch
        self._fetch_max_id = fetch_max_id
        self._store = store
        self._known_repos = known_repos
        self._limit = limit
        self._existing_ids = existing_ids  # which of these event ids still exist (None = never check)
        self._states = {key: _TabState() for key, tab in self._defs.items() if tab.kind == KIND_EVENTS}
        self._seen: dict[str, int] = {}
        self._cleared_store = cleared_store
        self._cleared: dict[str, int] = {}  # per tab: events up to this id are hidden ("Clear view")
        self._follow_marks = follow_marks
        self._started = False

    @property
    def event_tab_keys(self) -> list[str]:
        """Return the keys of the tabs fed by lifecycle events."""
        return list(self._states)

    def refresh(self) -> set[str]:
        """Pull events that arrived since the last call; return the keys of tabs whose rows changed."""
        changed: set[str] = set()
        if not self._started:
            self._start()
        elif self._follow_marks:
            changed = self._reload_marks()
        known = self._known_repos()
        for key, state in self._states.items():
            if self._existing_ids is not None and state.rows:
                alive = self._existing_ids([row.id for row in state.rows])  # the daemon or the CLI may have deleted some
                if len(alive) != len(state.rows):
                    state.rows = [row for row in state.rows if row.id in alive]
                    changed.add(key)
            # A tab not loaded yet starts after its Clear view mark, so the hidden events are never fetched.
            after = state.newest_id if state.newest_id is not None else (self._cleared.get(key) or None)
            raw = self._fetch(self._defs[key], after, self._limit)
            if not raw:
                continue
            new_rows = [self._to_row(self._defs[key], event, known) for event in raw]
            state.rows = (new_rows + state.rows)[: self._limit]
            state.newest_id = new_rows[0].id
            changed.add(key)
        return changed

    def rows(self, key: str) -> list[StatusRow]:
        """Return a tab's rows; tabs with latest_per_repo keep only the newest row per repository."""
        rows = list(self._states[key].rows)
        if not self._defs[key].latest_per_repo:
            return rows
        newest: dict[str, StatusRow] = {}
        older: dict[str, int] = {}
        for row in rows:  # newest first, so the first one seen per repository is the newest
            if not row.repo:
                continue
            if row.repo in newest:
                older[row.repo] = older.get(row.repo, 0) + 1
            else:
                newest[row.repo] = row
        folded = []
        for row in rows:
            if not row.repo:
                folded.append(row)
            elif newest[row.repo] is row:
                count = older.get(row.repo, 0)
                folded.append(replace(row, earlier=count, kind=f"{row.kind} (+{count} earlier)" if count else row.kind))
        return folded

    def drop_repo(self, key: str, repo: str) -> None:
        """Forget one repository's rows in a tab (its events were deleted)."""
        state = self._states[key]
        state.rows = [row for row in state.rows if row.repo != repo]

    def seen_id(self, key: str) -> int:
        """Return the highest event id the user has seen in this tab."""
        return self._seen.get(key, 0)

    def unread_rows(self, key: str) -> list[StatusRow]:
        """The rows of a tab that arrived after its read mark (newest first); empty for tabs without a counter."""
        if not self._defs[key].counter:
            return []
        seen = self.seen_id(key)
        return [row for row in self._states[key].rows if row.id > seen]

    def unread(self, key: str) -> int:
        """Return how many rows of the tab are unread."""
        return len(self.unread_rows(key))

    def title(self, key: str) -> str:
        """Return the tab title with its unread count, e.g. "Warnings (3)", or its row count, e.g. "Folder limits (2)"."""
        tab = self._defs[key]
        return format_title(tab.title, len(self.rows(key)) if tab.count_rows else self.unread(key))

    def clear(self, key: str) -> None:
        """Forget the rows of a tab whose events were deleted (newer events still arrive normally)."""
        self._states[key].rows = []

    def cleared_id(self, key: str) -> int:
        """Return the id up to which "Clear view" hides this tab's events (0 = nothing hidden)."""
        return self._cleared.get(key, 0)

    def hide_rows(self, key: str) -> int:
        """Hide every row the tab holds now (nothing is deleted); return how many rows were hidden.

        Older events the tab never loaded are hidden too: the mark is an id, and only newer events are listed.
        The hidden rows also count as read.
        """
        state = self._states[key]
        if not state.rows:
            return 0
        count = len(self.rows(key))
        newest = max(state.rows[0].id, state.newest_id or 0)
        self._cleared[key] = newest
        state.rows = []
        state.newest_id = newest
        self._save_cleared()
        if newest > self.seen_id(key):
            self._seen[key] = newest
            self._store.save(dict(self._seen))
        return count

    def show_cleared(self, key: str) -> bool:
        """Forget the tab's Clear view mark so its hidden rows come back at the next refresh; False if none."""
        if not self._cleared.get(key):
            return False
        self._cleared[key] = 0
        state = self._states[key]
        state.rows = []
        state.newest_id = None  # the next refresh loads the newest rows again
        self._save_cleared()
        return True

    def mark_read(self, key: str) -> bool:
        """Mark everything currently in the tab as read; True when the read mark moved."""
        rows = self._states[key].rows
        if not rows or rows[0].id <= self.seen_id(key):
            return False
        self._seen[key] = rows[0].id
        self._store.save(dict(self._seen))
        return True

    # ----- internals -----

    def _start(self) -> None:
        """Load the saved read marks; tabs seen for the first time start with everything read."""
        self._started = True
        self._seen = {key: int(value) for key, value in self._store.load().items() if isinstance(value, int)}
        newest = self._fetch_max_id()
        dirty = False
        for key in self._states:
            if key not in self._seen or self._seen[key] > newest:  # new tab, or the event table was reset
                self._seen[key] = newest
                dirty = True
        if dirty:
            self._store.save(dict(self._seen))
        self._cleared = self._load_cleared(newest)

    def _load_cleared(self, newest: int) -> dict[str, int]:
        """Return the stored Clear view marks that still apply; `newest` is the highest event id there is."""
        if self._cleared_store is None:
            return {}
        return {
            key: int(value) for key, value in self._cleared_store.load().items()
            if key in self._states and isinstance(value, int) and 0 < value <= newest  # above = the table was reset
        }

    def _reload_marks(self) -> set[str]:
        """Take over marks set since the last look; return the tabs whose rows that changed.

        A tab without a stored read mark keeps the one it started with.
        """
        for key, value in self._store.load().items():
            if key in self._states and isinstance(value, int):
                self._seen[key] = value
        cleared = self._load_cleared(self._fetch_max_id())
        changed: set[str] = set()
        for key, state in self._states.items():
            old, new = self._cleared.get(key, 0), cleared.get(key, 0)
            if new == old:
                continue
            if new < old:  # "Show cleared": load the tab again from the start
                state.rows, state.newest_id = [], None
            else:
                state.rows = [row for row in state.rows if row.id > new]
                if state.newest_id is not None:
                    state.newest_id = max(state.newest_id, new)
            changed.add(key)
        self._cleared = cleared
        return changed

    def _save_cleared(self) -> None:
        """Store the Clear view marks (all tabs; 0 = nothing hidden)."""
        if self._cleared_store is not None:
            self._cleared_store.save(dict(self._cleared))

    @staticmethod
    def _to_row(tab: TabDef, event: Mapping[str, Any], known: Mapping[str, str]) -> StatusRow:
        """Convert one stored event into a display row (the tab decides what goes in the Type column)."""
        message = str(event.get("message") or "")
        if tab.type_source == TYPE_TAG:
            # A release moved later from Complete has no tag to show: it reads "(R) Moved".
            tag = "Moved" if event.get("event_type") == RELOCATED_EVENT_TYPE else event.get("tag")
            kind = format_tag(tag, release_type_from_path(event.get("destination_path")))
        elif tab.type_source == TYPE_TAG_CATEGORY:
            kind = format_tag(event.get("tag"), event.get("category"))
        elif tab.type_source == TYPE_FIXED:
            kind = tab.type_text
        else:
            kind = str(event.get("category") or str(event.get("event_type") or "").replace("_", " ").capitalize())
        stored = str(event.get("repo") or "")
        # The mapping's spelling where it knows the repository (for the jump to the Mappings tab), else as stored.
        repo = known.get(stored.lower(), stored) if stored else find_repo(message, known)
        return StatusRow(
            id=int(event["id"]),
            time=format_event_time(event.get("created_at")),
            repo=repo,
            kind=kind,
            tag=str(event.get("tag") or ""),
            files=format_file_count(event.get("file_count")),
            message=message,
        )
