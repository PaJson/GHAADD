"""Tests for the status tabs model, its database queries and the feed that wires them together.

Run from the project root: python -m unittest discover -s tests -t .
"""
from typing import Any
import json
import os
import tempfile
import unittest
from contextlib import closing
from unittest import mock

from modules import config_manager, db_manager, gui_data, lifecycle_logger, mapping_manager, status_tabs
from modules.warning_types import OWN_TAB_TYPES
from modules.status_tabs import StatusTabsModel, TabDef, find_repo, format_title, unmapped_rows


class MemoryStore:
    def __init__(self, initial: Any = None) -> None:
        self.data = dict(initial or {})
        self.saves = 0

    def load(self) -> Any:
        return dict(self.data)

    def save(self, seen: Any) -> None:
        self.data = dict(seen)
        self.saves += 1


class FakeEvents:
    """An in-memory lifecycle_events table honouring the fetch contract (newest first, id > after)."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.fetches = 0

    def add(self, event_type: Any, category: Any = None, repo: Any = None, tag: Any = None, message: str = "m", created_at: float = 1_000_000.0,
            destination_path: Any = None) -> int:
        event_id = len(self.events) + 1
        self.events.append(dict(id=event_id, event_type=event_type, category=category, repo=repo,
                                tag=tag, message=message, created_at=created_at, destination_path=destination_path))
        return event_id

    def fetch(self, tab: TabDef, after_id: Any, limit: Any) -> Any:
        self.fetches += 1
        matching = [
            e for e in self.events
            if e["event_type"] in tab.event_types
            and (tab.categories is None or e["category"] in tab.categories)
            and e["category"] not in tab.exclude_categories
            and (after_id is None or e["id"] > after_id)
        ]
        return sorted(matching, key=lambda e: -e["id"])[:limit]

    def max_id(self) -> int:
        return len(self.events)


class ModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.events = FakeEvents()
        self.store = MemoryStore()

    def model(self, **kwargs: Any) -> StatusTabsModel:
        return StatusTabsModel(status_tabs.TAB_DEFS, self.events.fetch, self.events.max_id, self.store, **kwargs)

    def test_titles_show_unread_counts_only_when_there_are_some(self) -> None:
        self.assertEqual(format_title("Warnings", 0), "Warnings")
        self.assertEqual(format_title("Warnings", 3), "Warnings (3)")

    def test_folder_limit_tab_shows_only_the_newest_warning_per_repository(self) -> None:
        known = {"o/app": "o/app", "o/lib": "o/lib"}
        for count in (30, 31, 32):
            self.events.add("WARNING", "LIMIT", message=f"Folder limit warning: o/app currently has {count} folder(s)")
        self.events.add("WARNING", "LIMIT", message="Folder limit warning: o/lib currently has 12 folder(s)")
        model = self.model(known_repos=lambda: known)
        model.refresh()
        self.events.add("WARNING", "LIMIT", message="Folder limit warning: o/lib currently has 13 folder(s)")
        model.refresh()

        rows = model.rows("limits")
        self.assertEqual([(r.repo, r.earlier) for r in rows], [("o/lib", 1), ("o/app", 2)])  # newest first
        self.assertIn("32 folder", next(r.message for r in rows if r.repo == "o/app"))
        self.assertEqual(rows[1].kind, "Limit (+2 earlier)")
        warnings_tab = self.model(known_repos=lambda: known)
        warnings_tab.refresh()
        self.assertEqual(warnings_tab.rows("warnings"), [])  # other tabs keep every row

        model.drop_repo("limits", "o/app")
        self.assertEqual([r.repo for r in model.rows("limits")], ["o/lib"])

    def test_a_fresh_gui_starts_with_everything_read(self) -> None:
        for _ in range(5):
            self.events.add("WARNING", "API")
            self.events.add("COMPLETED_MOVE", tag="v1")
        model = self.model()
        model.refresh()

        self.assertEqual([model.unread(k) for k in ("warnings", "completed")], [0, 0])
        self.assertEqual(model.title("warnings"), "Warnings")
        self.assertEqual(len(model.rows("warnings")), 5)  # the history is still there to look at

    def test_new_events_become_unread_and_opening_the_tab_marks_them_read(self) -> None:
        model = self.model()
        model.refresh()
        self.events.add("WARNING", "API")
        self.events.add("WARNING", "SANITY_CHECK")
        self.events.add("COMPLETED_MOVE", tag="v2")

        changed = model.refresh()

        self.assertEqual(changed, {"warnings", "completed"})
        self.assertEqual((model.unread("warnings"), model.unread("completed")), (2, 1))
        self.assertEqual((model.title("warnings"), model.title("completed")), ("Warnings (2)", "Completed (1)"))
        self.assertTrue(model.mark_read("warnings"))
        self.assertEqual((model.title("warnings"), model.title("completed")), ("Warnings", "Completed (1)"))
        self.assertFalse(model.mark_read("warnings"))  # nothing new to mark

        self.events.add("WARNING", "API")  # a later one counts again: "Warnings (1)"
        model.refresh()
        self.assertEqual(model.title("warnings"), "Warnings (1)")

    def test_the_unread_rows_are_the_ones_after_the_read_mark(self) -> None:
        model = self.model()
        model.refresh()
        self.events.add("WARNING", "API", message="a")
        self.events.add("WARNING", "SANITY_CHECK", message="b")
        self.events.add("PARTIAL_MOVE", message="c")
        model.refresh()
        self.assertEqual([row.message for row in model.unread_rows("warnings")], ["c", "b", "a"])  # newest first
        self.assertEqual(model.unread("warnings"), len(model.unread_rows("warnings")))
        model.mark_read("warnings")
        self.assertEqual(model.unread_rows("warnings"), [])
        self.events.add("WARNING", "MAILBOX", message="d")
        model.refresh()
        self.assertEqual([row.kind for row in model.unread_rows("warnings")], ["MAILBOX"])

    def test_a_tab_without_a_counter_has_no_unread_rows(self) -> None:
        model = self.model()
        model.refresh()
        self.events.add("WARNING", "LIMIT", message="x")
        model.refresh()
        self.assertEqual(model.unread_rows("limits"), [])  # Folder limits has no unread counter
        self.assertEqual(model.unread("limits"), 0)

    def test_read_marks_survive_a_restart(self) -> None:
        model = self.model()
        model.refresh()
        self.events.add("WARNING", "API")
        self.events.add("WARNING", "API")
        model.refresh()
        model.mark_read("warnings")
        self.events.add("WARNING", "API")

        restarted = self.model()  # same store, as if the GUI was closed and reopened
        restarted.refresh()

        self.assertEqual(restarted.seen_id("warnings"), 2)  # the stored read mark was kept
        self.assertEqual(restarted.title("warnings"), "Warnings (1)")  # so only the later event is unread

    def test_tabs_filter_by_type_and_category(self) -> None:
        self.events.add("WARNING", "LIMIT", message="over limit")
        self.events.add("WARNING", "API", message="api trouble")
        self.events.add("PARTIAL_MOVE", message="moved to Partial")
        self.events.add("COMPLETED_MOVE", tag="v1", message="done")
        self.events.add("CYCLE_SUMMARY", message="summary")
        model = self.model()
        model.refresh()

        self.assertEqual([r.message for r in model.rows("warnings")], ["moved to Partial", "api trouble"])
        self.assertEqual([r.message for r in model.rows("limits")], ["over limit"])
        self.assertEqual([r.message for r in model.rows("completed")], ["done"])

    def test_folder_limits_title_counts_the_repositories_over_their_limit_not_unread_rows(self) -> None:
        model = self.model()
        model.refresh()
        self.assertEqual(model.title("limits"), "Folder limits")
        self.events.add("WARNING", "LIMIT", repo="a/one", message="a/one has 12 release folders (limit 10)")
        self.events.add("WARNING", "LIMIT", repo="b/two", message="b/two has 11 release folders (limit 10)")
        model.refresh()
        self.assertEqual((model.unread("limits"), model.title("limits")), (0, "Folder limits (2)"))
        self.events.add("WARNING", "LIMIT", repo="a/one", message="a/one has 13 release folders (limit 10)")
        model.refresh()
        self.assertEqual(model.title("limits"), "Folder limits (2)")  # an already flagged repository stays one
        self.events.add("WARNING", "LIMIT", repo="c/three", message="c/three has 11 release folders (limit 10)")
        model.refresh()
        self.assertEqual(model.title("limits"), "Folder limits (3)")  # a new one counts
        model.mark_read("limits")  # looking at the tab changes nothing: it stays until the folders are fixed
        self.assertEqual(model.title("limits"), "Folder limits (3)")
        model.clear("limits")  # cleared (or fixed): the number goes away
        self.assertEqual(model.title("limits"), "Folder limits")

    def test_hiding_rows_marks_them_read_and_hides_older_events_the_tab_never_loaded(self) -> None:
        cleared = MemoryStore()
        for number in range(5):
            self.events.add("WARNING", "API", message=f"w{number}")
        model = self.model(limit=2, cleared_store=cleared)
        model.refresh()
        self.events.add("WARNING", "API", message="unread")
        model.refresh()
        self.assertEqual(model.unread("warnings"), 1)

        self.assertEqual(model.hide_rows("warnings"), 2)
        self.assertEqual((model.rows("warnings"), model.unread("warnings")), ([], 0))
        self.assertEqual(cleared.data, {"warnings": 6})
        self.assertEqual(self.store.data["warnings"], 6)
        self.assertEqual(model.hide_rows("warnings"), 0)  # nothing left to hide

        restarted = self.model(limit=2, cleared_store=cleared)
        restarted.refresh()
        self.assertEqual(restarted.rows("warnings"), [])  # w0..w4 stay hidden, not only the two that were shown

    def test_show_cleared_reloads_the_newest_rows(self) -> None:
        cleared = MemoryStore()
        for number in range(3):
            self.events.add("WARNING", "API", message=f"w{number}")
        model = self.model(cleared_store=cleared)
        model.refresh()
        model.hide_rows("warnings")
        self.assertEqual(model.cleared_id("warnings"), 3)
        self.assertTrue(model.show_cleared("warnings"))
        self.assertEqual(cleared.data, {"warnings": 0})
        model.refresh()
        self.assertEqual([r.message for r in model.rows("warnings")], ["w2", "w1", "w0"])
        self.assertFalse(model.show_cleared("warnings"))

    def test_a_cleared_mark_above_the_newest_event_is_dropped(self) -> None:
        self.events.add("WARNING", "API", message="w")
        model = self.model(cleared_store=MemoryStore({"warnings": 99}))  # state.db was replaced
        model.refresh()
        self.assertEqual(model.cleared_id("warnings"), 0)
        self.assertEqual(len(model.rows("warnings")), 1)

    def test_only_the_limits_tab_counts_rows(self) -> None:
        self.assertEqual([tab.key for tab in status_tabs.TAB_DEFS if tab.count_rows], ["limits"])

    def test_only_new_rows_are_fetched_and_the_list_is_capped(self) -> None:
        model = self.model(limit=3)
        for number in range(5):
            self.events.add("WARNING", "API", message=f"w{number}")
        model.refresh()
        self.assertEqual([r.message for r in model.rows("warnings")], ["w4", "w3", "w2"])

        self.events.add("WARNING", "API", message="w5")
        self.events.add("WARNING", "API", message="w6")
        model.refresh()
        self.assertEqual([r.message for r in model.rows("warnings")], ["w6", "w5", "w4"])

    def test_row_columns_and_repo_lookup(self) -> None:
        self.events.add("WARNING", "API", message="Could not resolve current commit hash for Owner/Repo @ v1.", created_at=1_700_000_000.0)
        self.events.add("COMPLETED_MOVE", repo="o/app", tag="v9", message="Completed [o/app v9]")
        self.events.add("WARNING", "LIMIT", message="Folder limit warning: nobody/else has 31 folder(s)")
        model = self.model(known_repos=lambda: {"owner/repo": "Owner/Repo", "o/app": "o/app"})
        model.refresh()

        warning = model.rows("warnings")[0]
        self.assertEqual((warning.kind, warning.repo), ("API", "Owner/Repo"))  # repo found in the text
        self.assertRegex(warning.time, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        completed = model.rows("completed")[0]
        self.assertEqual((completed.kind, completed.repo), ("v9", "o/app"))  # Type column = tag
        limit = model.rows("limits")[0]
        self.assertEqual((limit.kind, limit.repo), ("Limit", ""))  # unknown repo: left empty

    def test_a_warning_with_a_stored_repository_does_not_depend_on_its_text_or_the_mapping(self) -> None:
        self.events.add("WARNING", "API", repo="owner/repo", message="no name in here")
        self.events.add("WARNING", "API", repo="gone/removed", message="Could not resolve Owner/Repo @ v1.")
        model = self.model(known_repos=lambda: {"owner/repo": "Owner/Repo"})
        model.refresh()
        # The column wins over the text, a removed repository keeps its name, a known one gets the mapping's spelling.
        self.assertEqual([r.repo for r in model.rows("warnings")], ["gone/removed", "Owner/Repo"])

    def test_a_warning_row_carries_its_stored_tag(self) -> None:
        self.events.add("WARNING", "SANITY_CHECK", repo="o/app", tag="v1.2", message="file count changed")
        self.events.add("WARNING", "MAILBOX", message="could not move emails")  # about no release
        model = self.model()
        model.refresh()
        self.assertEqual([r.tag for r in model.rows("warnings")], ["", "v1.2"])

    def test_a_release_moved_later_from_complete_shows_in_the_completed_tab_as_moved(self) -> None:
        self.assertEqual(status_tabs.RELOCATED_EVENT_TYPE, lifecycle_logger.RELOCATED_EVENT_TYPE)
        self.events.add(
            "COMPLETED_RELOCATED", repo="o/app", message="Moved from Complete [o/app x] to [y]",
            destination_path=os.path.join("dest", "App", "Pre-release", "2026-10-06_13-24, Big, v1"),
        )
        model = self.model()
        model.refresh()
        row = model.rows("completed")[0]
        self.assertEqual((row.kind, row.repo), ("(P) Moved", "o/app"))
        self.assertEqual(model.rows("warnings"), [])

    def test_skipped_notifications_have_their_own_tab(self) -> None:
        self.assertEqual(status_tabs.SKIPPED_EVENT_TYPE, lifecycle_logger.SKIPPED_INACTIVE_EVENT_TYPE)
        self.events.add("SKIPPED_INACTIVE", "Pre-release", repo="o/off", tag="nightly", message="Skipped [o/off nightly]")
        self.events.add("SKIPPED_INACTIVE", "Pre-release", repo="o/off", tag="nightly", message="Skipped [o/off nightly]")
        model = self.model()
        model.refresh()

        rows = model.rows("skipped")
        self.assertEqual([(r.repo, r.kind) for r in rows], [("o/off", "(P) nightly")] * 2)  # full history
        self.assertEqual(model.unread("skipped"), 0)  # first sight: everything counts as read
        self.assertEqual(model.rows("warnings"), [])
        self.assertEqual(model.rows("completed"), [])

    def test_a_reset_event_table_resets_the_read_marks(self) -> None:
        self.store.data = {"warnings": 5000, "completed": 5000, "limits": 5000}  # ids from an old database
        self.events.add("WARNING", "API")
        model = self.model()
        model.refresh()
        self.assertEqual(model.seen_id("warnings"), 1)
        self.events.add("WARNING", "API")
        model.refresh()
        self.assertEqual(model.unread("warnings"), 1)

    def test_marks_are_saved_only_when_they_change(self) -> None:
        model = self.model()
        model.refresh()
        saves_after_start = self.store.saves
        model.refresh()
        model.refresh()
        self.assertEqual(self.store.saves, saves_after_start)


class ReleaseTypeTests(unittest.TestCase):
    def test_the_release_type_is_read_from_the_destination_path(self) -> None:
        path = r"L:\Gaming\Emu\@GitHub\Pre-release\2026-10-06_13-24, NESd nightly, nightly, 2a91d3e"
        self.assertEqual(status_tabs.release_type_from_path(path), "Pre-release")
        self.assertEqual(status_tabs.release_type_from_path(path.replace("Pre-release", "Release")), "Release")
        self.assertEqual(status_tabs.release_type_from_path("K:/Apps/@GitHub/release/2026-10-06_13-24, x"), "Release")
        for odd in ("", None, r"K:\Apps\Release\notes", r"K:\Release Candidates\x"):
            self.assertEqual(status_tabs.release_type_from_path(odd), "", odd)

    def test_markers(self) -> None:
        from modules.repo_overview import format_tag, release_marker
        self.assertEqual((release_marker("Pre-release"), release_marker("Release"), release_marker(None)), ("(P)", "(R)", ""))
        self.assertEqual(format_tag("v1", "Pre-release"), "(P) v1")
        self.assertEqual(format_tag("v1", "Release"), "(R) v1")
        self.assertEqual(format_tag("v1", None), "v1")
        self.assertEqual(format_tag(None, "Release"), "")

    def test_completed_rows_carry_the_marker_and_the_tag(self) -> None:
        events = FakeEvents()
        events.add("COMPLETED_MOVE", tag="nightly", message="m")
        events.events[0]["destination_path"] = r"L:\@GitHub\Pre-release\2026-10-06_13-24, x"
        model = StatusTabsModel(status_tabs.TAB_DEFS, events.fetch, events.max_id, MemoryStore())
        model.refresh()
        events.add("COMPLETED_MOVE", tag="v2", message="m")
        events.events[1]["destination_path"] = r"L:\@GitHub\Release\2026-10-07_13-24, x"
        model.refresh()
        self.assertEqual([r.kind for r in model.rows("completed")], ["(R) v2", "(P) nightly"])  # newest first


class HelperTests(unittest.TestCase):
    def test_compact_message_drops_the_rows_repository(self) -> None:
        compact = status_tabs.compact_message
        self.assertEqual(
            compact("Sanity check: file count changed versus previous successful release for O/App (Release). "
                    "Current=4, Previous=5 (tag=v0.5.1, delta=-1).", "o/app"),
            "Sanity check: file count changed versus previous successful release (Release). "
            "Current=4, Previous=5 (tag=v0.5.1, delta=-1).",
        )
        self.assertEqual(
            compact("Release/tag v2 for o/app disappeared from GitHub before the re-check schedule finished.", "o/app"),
            "Release/tag v2 disappeared from GitHub before the re-check schedule finished.",
        )
        self.assertEqual(compact("Job #7 (o/app v2): staging folder changed", "o/app"), "Job #7 (v2): staging folder changed")
        self.assertEqual(compact("Mapped destination for 'o/app' no longer exists.", "o/app"), "Mapped destination no longer exists.")
        self.assertEqual(compact("Repository 'o/app' was added without a destination.", "o/app"),
                         "Repository was added without a destination.")
        self.assertEqual(compact("Completed [o/app v9 (abc1234)] moved", "o/app"), "Completed [v9 (abc1234)] moved")

    def test_compact_message_leaves_other_names_and_longer_names_alone(self) -> None:
        compact = status_tabs.compact_message
        self.assertEqual(compact("o/app2 and x/o/app and o/app.js", "o/app"), "o/app2 and x/o/app and o/app.js")
        self.assertEqual(compact("Release/tag v1 for other/repo", "o/app"), "Release/tag v1 for other/repo")
        self.assertEqual(compact("nothing (o.app) here", "o.app"), "nothing here")  # a dot is no regex wildcard
        self.assertEqual(compact("oXapp stays", "o.app"), "oXapp stays")
        self.assertEqual(compact("", "o/app"), "")
        self.assertEqual(compact("no repository given o/app", ""), "no repository given o/app")

    def test_compact_message_cuts_long_hashes(self) -> None:
        self.assertEqual(
            status_tabs.compact_message("Release/tag build-07fc5bc0117c754782df3bf52bb89802b9e55d75 is gone (d812f12)"),
            "Release/tag build-07fc5bc011\u2026 is gone (d812f12)",  # a short hash stays as it is
        )

    def test_compact_message_keeps_the_drive_and_the_last_folders_of_a_path(self) -> None:
        compact = status_tabs.compact_message
        self.assertEqual(
            compact("moved to [L:\\Gaming\\Emulators\\SONY - PS1 - DuckStation\\@GitHub\\Pre-release\\2026-12-05_13-5, X, v1]"),
            "moved to [L:\\\u2026\\@GitHub\\Pre-release\\2026-12-05_13-5, X, v1]",
        )
        self.assertEqual(compact("Old folder: 'D:\\A\\B\\C\\D\\old' -> New folder: 'D:\\A\\B\\C\\D\\new'."),
                         "Old folder: 'D:\\\u2026\\C\\D\\old' -> New folder: 'D:\\\u2026\\C\\D\\new'.")
        self.assertEqual(compact("in 'D:\\GHAADD\\Partial\\x'"), "in 'D:\\GHAADD\\Partial\\x'")  # nothing worth cutting
        self.assertEqual(compact("in '/home/me/ghaadd/Complete/o/x' now"), "in '/\u2026/Complete/o/x' now")
        self.assertEqual(compact("see https://github.com/o/r/releases/tag/v1"), "see https://github.com/o/r/releases/tag/v1")

    def test_find_repo_only_returns_known_repositories(self) -> None:
        known = {"ip7z/7zip": "ip7z/7zip"}
        self.assertEqual(find_repo("Update for IP7Z/7ZIP (24.09) ready", known), "ip7z/7zip")
        self.assertEqual(find_repo("Folder L:/Games/Emulators is full", known), "")  # a path, not a repo
        self.assertEqual(find_repo("", known), "")

    def test_unmapped_rows_lists_entries_without_destination_newest_first(self) -> None:
        entries = [
            {"repository": "a/mapped", "destination": "K:\\Apps", "last_notification": "2026-10-06_10-00"},
            {"repository": "b/old", "destination": "", "folder": "Old", "last_notification": "2026-09-01_08-30"},
            {"repository": "c/new", "destination": "  ", "last_notification": "2026-10-06_04-47"},
            {"repository": "d/nodate", "last_notification": ""},
            {"destination": ""},  # no name: ignored
        ]
        rows = unmapped_rows(entries)

        self.assertEqual([r.repo for r in rows], ["c/new", "b/old", "d/nodate"])
        self.assertEqual(rows[0].first_seen, "2026-10-06 04:47")
        self.assertEqual(rows[1].folder, "Old")

    def test_unmapped_rows_leaves_out_inactive_entries(self) -> None:
        entries = [
            {"repository": "a/off", "destination": "", "active": False},
            {"repository": "b/on", "destination": "", "active": True},
        ]

        self.assertEqual([r.repo for r in unmapped_rows(entries)], ["b/on"])


class DatabaseQueryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp_dir.cleanup)
        db_path = os.path.join(self._temp_dir.name, "state.db")
        patcher = mock.patch.object(db_manager, "get_state_db_path", lambda: db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.connection = db_manager.open_database()
        self.addCleanup(self.connection.close)

    def add(self, event_type: Any, category: Any = None, message: str = "m") -> None:
        db_manager.insert_lifecycle_event(self.connection, event_type, message, category=category)

    def test_filters_orders_and_limits(self) -> None:
        self.add("WARNING", "API", "first")
        self.add("WARNING", "LIMIT", "limit")
        self.add("COMPLETED_MOVE", None, "done")
        self.add("WARNING", None, "uncategorised")
        self.add("WARNING", "API", "last")

        everything = db_manager.get_events_for_tab(self.connection, ("WARNING",), exclude_categories=("LIMIT",))
        self.assertEqual([e["message"] for e in everything], ["last", "uncategorised", "first"])  # newest first, NULL kept

        only_limit = db_manager.get_events_for_tab(self.connection, ("WARNING",), categories=("LIMIT",))
        self.assertEqual([e["message"] for e in only_limit], ["limit"])

        newer = db_manager.get_events_for_tab(self.connection, ("WARNING",), after_id=everything[-1]["id"])
        self.assertEqual(len(newer), 3)
        self.assertEqual(len(db_manager.get_events_for_tab(self.connection, ("WARNING",), limit=2)), 2)
        self.assertEqual(db_manager.get_events_for_tab(self.connection, ("WARNING",), after_id=db_manager.get_max_event_id(self.connection)), [])

        self.add("WARNING", "UNMAPPED", "new repo")
        self.assertEqual(
            [e["message"] for e in db_manager.get_events_for_tab(self.connection, ("WARNING",), exclude_categories=OWN_TAB_TYPES)],
            ["last", "uncategorised", "first"],
        )

    def test_purge_removes_exactly_what_the_tab_lists(self) -> None:
        self.add("WARNING", "API")
        self.add("WARNING", "MAPPING")
        self.add("PARTIAL_MOVE")
        self.add("WARNING", "LIMIT")
        self.add("COMPLETED_MOVE")
        warnings = (("WARNING", "PARTIAL_MOVE"), None, ("LIMIT",))

        self.assertEqual(db_manager.purge_events_for_tab(self.connection, *warnings, dry_run=True), 3)
        self.assertEqual(db_manager.get_max_event_id(self.connection), 5)  # dry run deleted nothing
        self.assertEqual(db_manager.purge_events_for_tab(self.connection, *warnings), 3)

        left = db_manager.get_events_for_tab(self.connection, ("WARNING", "COMPLETED_MOVE", "PARTIAL_MOVE"))
        self.assertEqual({(e["event_type"], e["category"]) for e in left}, {("WARNING", "LIMIT"), ("COMPLETED_MOVE", None)})

    def test_purge_for_one_repository_matches_its_own_warnings_only(self) -> None:
        def limit(repo: Any) -> None:
            self.add("WARNING", "LIMIT", f"Folder limit warning: {repo} currently has 30 folder(s) in 'x' (limit=25).")
        limit("o/my_app")
        limit("O/MY_APP")
        limit("o/myXapp")  # "_" must not act as a wildcard
        limit("o/my_app2")  # a longer name is a different repository
        self.add("WARNING", "API", "Could not resolve o/my_app")

        self.assertEqual(db_manager.purge_limit_warnings_for_repo(self.connection, "o/my_app", dry_run=True), 2)
        self.assertEqual(db_manager.purge_limit_warnings_for_repo(self.connection, "o/my_app"), 2)
        left = [e["message"] for e in db_manager.get_events_for_tab(self.connection, ("WARNING",))]
        self.assertEqual(len(left), 3)
        self.assertEqual(db_manager.get_repos_with_limit_warnings(self.connection), {"o/myxapp", "o/my_app2"})

    def test_max_event_id(self) -> None:
        self.assertEqual(db_manager.get_max_event_id(self.connection), 0)
        self.add("WARNING", "API")
        self.assertEqual(db_manager.get_max_event_id(self.connection), 1)


class FeedTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp_dir.cleanup)
        folder = self._temp_dir.name
        db_path = os.path.join(folder, "state.db")
        self.config_path = os.path.join(folder, "config.json")
        self.mapping_path = os.path.join(folder, "mapping.json")
        for target, name, value in (
            (db_manager, "get_state_db_path", lambda: db_path),
            (config_manager, "_config_file_path", lambda: self.config_path),
            (mapping_manager, "_mapping_file_path", lambda: self.mapping_path),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        with open(self.mapping_path, "w", encoding="utf-8") as handle:
            json.dump({"repositories": [
                {"repository": "o/app", "destination": "K:\\Apps"},
                {"repository": "o/new", "destination": ""},
            ]}, handle)
        self.daemon = db_manager.open_database()  # stays open, like the daemon's connection
        self.addCleanup(self.daemon.close)

    def event(self, event_type: Any, category: Any = None, message: str = "m", repo: Any = None) -> None:
        db_manager.insert_lifecycle_event(self.daemon, event_type, message, category=category, repo=repo)

    def test_a_completed_row_shows_the_stored_file_count(self) -> None:
        feed = gui_data.StatusFeed()
        feed.refresh()
        db_manager.insert_lifecycle_event(self.daemon, "COMPLETED_MOVE", "m", repo="o/app", file_count=17)
        self.event("COMPLETED_MOVE", repo="o/app")  # an event from before the count was stored
        feed.refresh()
        self.assertEqual([row.files for row in feed.model.rows("completed")], ["-", "17"])

    def test_limit_cells_read_like_the_mappings_column(self) -> None:
        with open(self.mapping_path, "w", encoding="utf-8") as handle:
            json.dump({"repositories": [
                {"repository": "O/App", "destination": "K:\\Apps", "limit": 15},
                {"repository": "o/new", "destination": "", "limit": 3},
            ]}, handle)
        db_manager.set_folder_count(self.daemon, "O/App", 17, 1000.0)
        gui_data._counts_cache.invalidate()
        cells = gui_data.StatusFeed().limit_cells()
        self.assertEqual(cells, {"o/app": "\u26a0 17 / 15", "o/new": "\u26a0 3"})

    def test_events_flow_from_state_db_to_tab_titles(self) -> None:
        self.event("WARNING", "API", "old warning")
        feed = gui_data.StatusFeed()
        feed.refresh()
        self.assertEqual(feed.model.title("warnings"), "Warnings")  # existing history starts as read

        self.event("WARNING", "API", "Could not resolve commit for o/app")
        self.event("COMPLETED_MOVE", message="Completed [o/app v1]", repo="o/app")
        self.assertEqual(feed.refresh(), {"warnings", "completed"})

        self.assertEqual((feed.model.title("warnings"), feed.model.title("completed")), ("Warnings (1)", "Completed (1)"))
        self.assertEqual(feed.model.rows("warnings")[0].repo, "o/app")

    def test_read_marks_are_stored_in_config_json_and_survive_a_restart(self) -> None:
        feed = gui_data.StatusFeed()
        feed.refresh()
        self.event("WARNING", "API", "w")
        feed.refresh()
        feed.model.mark_read("warnings")

        with open(self.config_path, encoding="utf-8") as handle:
            stored = json.load(handle)["gui"]["status_tabs"]
        self.assertEqual(stored["warnings"], 1)

        self.event("WARNING", "API", "after")
        reopened = gui_data.StatusFeed()
        reopened.refresh()
        self.assertEqual(reopened.model.title("warnings"), "Warnings (1)")

    def test_an_unchanged_database_is_not_queried_again(self) -> None:
        feed = gui_data.StatusFeed()
        feed.refresh()
        with mock.patch.object(db_manager, "get_events_for_tab", wraps=db_manager.get_events_for_tab) as query:
            feed.refresh()
            feed.refresh()
            feed.refresh()
            unchanged = query.call_count
            self.event("WARNING", "API", "new")
            feed.refresh()
        self.assertLessEqual(unchanged, 3 * 3)  # at most one settling pass (3 event tabs)
        self.assertGreater(query.call_count, unchanged)

    def cleared_feed(self) -> gui_data.StatusFeed:
        return gui_data.StatusFeed(cleared_store=gui_data.ConfigSeenStore(gui_data.STATUS_CLEARED_SECTION))

    def count_events(self) -> int:
        with closing(db_manager.open_database()) as connection:
            return int(connection.execute("SELECT COUNT(*) FROM lifecycle_events").fetchone()[0])

    def test_clear_view_hides_only_that_tab_deletes_nothing_and_new_events_still_arrive(self) -> None:
        self.event("WARNING", "API", "w")
        self.event("WARNING", "LIMIT", "l")
        self.event("COMPLETED_MOVE", message="c", repo="o/app")
        feed = self.cleared_feed()
        feed.refresh()

        self.assertEqual(feed.hide_tab("warnings"), 1)
        self.assertEqual(feed.model.rows("warnings"), [])
        self.assertEqual(len(feed.model.rows("limits")), 1)
        self.assertEqual(len(feed.model.rows("completed")), 1)
        self.assertEqual(self.count_events(), 3)  # nothing deleted

        self.event("WARNING", "API", "after clearing")
        self.assertIn("warnings", feed.refresh())
        self.assertEqual([row.message for row in feed.model.rows("warnings")], ["after clearing"])
        self.assertEqual(feed.model.title("warnings"), "Warnings (1)")

    def test_the_cleared_view_survives_a_restart_and_show_cleared_brings_the_rows_back(self) -> None:
        self.event("WARNING", "API", "old")
        feed = self.cleared_feed()
        feed.refresh()
        feed.hide_tab("warnings")
        with open(self.config_path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["gui"]["status_tabs_cleared"]["warnings"], 1)

        reopened = self.cleared_feed()
        reopened.refresh()
        self.assertEqual(reopened.model.rows("warnings"), [])
        self.assertTrue(reopened.show_cleared("warnings"))
        reopened.refresh()
        self.assertEqual([row.message for row in reopened.model.rows("warnings")], ["old"])
        self.assertEqual(reopened.model.title("warnings"), "Warnings")  # what was cleared counts as read
        self.assertFalse(reopened.show_cleared("warnings"))  # nothing hidden any more

    def viewer_feed(self) -> gui_data.StatusFeed:
        return gui_data.StatusFeed(
            store=gui_data.ConfigSeenStore(read_only=True),
            cleared_store=gui_data.ConfigSeenStore(gui_data.STATUS_CLEARED_SECTION, read_only=True),
            follow_marks=True,
        )

    def test_a_following_feed_takes_over_marks_the_gui_sets_later_and_writes_none(self) -> None:
        self.event("WARNING", "API", "old")
        gui = self.cleared_feed()
        gui.refresh()
        viewer = self.viewer_feed()
        viewer.refresh()

        self.event("WARNING", "API", "new")
        gui.refresh()
        viewer.refresh()
        self.assertEqual([row.message for row in viewer.model.unread_rows("warnings")], ["new"])

        gui.model.mark_read("warnings")  # only config.json changes, not state.db
        viewer.refresh()
        self.assertEqual((viewer.model.unread("warnings"), len(viewer.model.rows("warnings"))), (0, 2))

        gui.hide_tab("warnings")
        self.assertIn("warnings", viewer.refresh())
        self.assertEqual(viewer.model.rows("warnings"), [])

        self.event("WARNING", "API", "after clearing")
        viewer.refresh()
        self.assertEqual([row.message for row in viewer.model.rows("warnings")], ["after clearing"])

        gui.show_cleared("warnings")
        viewer.refresh()
        self.assertEqual(len(viewer.model.rows("warnings")), 3)

    def test_a_following_feed_leaves_config_json_alone(self) -> None:
        self.event("WARNING", "API", "w")
        with mock.patch.object(config_manager, "set_config_values") as write:
            viewer = self.viewer_feed()
            viewer.refresh()
            viewer.model.mark_read("warnings")
            viewer.hide_tab("warnings")
        write.assert_not_called()

    def test_a_feed_without_a_cleared_store_lists_everything(self) -> None:
        self.event("WARNING", "API", "old")
        self.cleared_feed().refresh()
        hiding = self.cleared_feed()
        hiding.refresh()
        hiding.hide_tab("warnings")
        viewer_like = gui_data.StatusFeed()
        viewer_like.refresh()
        self.assertEqual(len(viewer_like.model.rows("warnings")), 1)

    def test_unmapped_list_comes_from_mapping_json(self) -> None:
        feed = gui_data.StatusFeed()
        self.assertEqual([row.repo for row in feed.unmapped()], ["o/new"])
        with open(self.mapping_path, "w", encoding="utf-8") as handle:
            json.dump({"repositories": [{"repository": "o/new", "destination": "K:\\Apps"}]}, handle)
        os.utime(self.mapping_path, ns=(1, 2_000_000_000_000_000_000))  # make the change visible to the stat cache
        self.assertEqual(feed.unmapped(), [])

    def test_events_deleted_elsewhere_disappear_from_the_tabs(self) -> None:
        self.event("WARNING", "LIMIT", "Folder limit warning: o/app currently has 30 folder(s)")
        self.event("WARNING", "LIMIT", "Folder limit warning: o/app currently has 31 folder(s)")
        self.event("WARNING", "API", "keep me")
        feed = gui_data.StatusFeed()
        feed.refresh()
        self.assertEqual(len(feed.model.rows("limits")), 1)

        with closing(db_manager.open_database()) as other:  # the daemon cleaning up after the folder shrank
            db_manager.purge_limit_warnings_for_repo(other, "o/app")
        self.assertEqual(feed.refresh(), {"limits"})
        self.assertEqual(feed.model.rows("limits"), [])
        self.assertEqual(len(feed.model.rows("warnings")), 1)

    def test_a_config_that_cannot_be_saved_does_not_break_the_feed(self) -> None:
        with open(self.config_path, "w", encoding="utf-8") as handle:
            handle.write("{ broken")
        feed = gui_data.StatusFeed()
        feed.refresh()  # the baseline save fails silently
        self.event("WARNING", "API", "w")
        feed.refresh()
        self.assertTrue(feed.model.mark_read("warnings"))  # still works in memory


if __name__ == "__main__":
    unittest.main()
