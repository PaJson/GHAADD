"""The folder-limit check over many repositories: one read of mapping.json and state.db per check (A), and the
after-every-poll recheck of only the repositories whose limit settings changed (D), and the recount for
repositories sharing a folder after a move.

Everything runs in a temporary folder. Run from the project root: python -m unittest discover -s tests -t .
"""
from typing import Any
import contextlib
import io
import json
import os
import tempfile
import unittest
from contextlib import closing
from unittest import mock

from modules import asset_downloader, config_manager, db_manager, mapping_manager


class FolderLimitTestCase(unittest.TestCase):
    """A temporary state.db / config.json / mapping.json with `repos` repositories, each with 3 release folders."""

    repos = 3

    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp_dir.cleanup)
        self.root = self._temp_dir.name
        db_path = os.path.join(self.root, "state.db")
        self.mapping_path = os.path.join(self.root, "mapping.json")
        config_path = os.path.join(self.root, "config.json")
        self.destination = os.path.join(self.root, "dest")
        with open(config_path, "w", encoding="utf-8") as handle:
            json.dump({"paths": {"default_download_dir": self.root}}, handle)
        for target, name, value in (
            (db_manager, "get_state_db_path", lambda: db_path),
            (config_manager, "_config_file_path", lambda: config_path),
            (mapping_manager, "_mapping_file_path", lambda: self.mapping_path),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.entries = [
            {"repository": f"o/app{index}", "destination": self.destination, "folder": f"App{index}", "limit": 5}
            for index in range(self.repos)
        ]
        for entry in self.entries:
            for name in ("a", "b", "c"):
                os.makedirs(os.path.join(self.destination, entry["folder"], "Release", name))
        self.save_mapping()

    def save_mapping(self) -> None:
        with open(self.mapping_path, "w", encoding="utf-8") as handle:
            json.dump({"repositories": self.entries}, handle)

    def counts(self) -> dict[str, int]:
        with closing(db_manager.open_database()) as connection:
            return {repo: value["folder_count"] for repo, value in db_manager.get_folder_counts(connection).items()}

    def warned(self) -> set[str]:
        with closing(db_manager.open_database()) as connection:
            return db_manager.get_repos_with_limit_warnings(connection)

    def quietly(self, function: Any, *args: Any) -> Any:
        with contextlib.redirect_stdout(io.StringIO()):
            return function(*args)


class DatabaseHelperTests(FolderLimitTestCase):
    def test_many_counts_are_stored_and_removed_together(self) -> None:
        with closing(db_manager.open_database()) as connection:
            db_manager.store_folder_counts(connection, {"o/A": 3, "o/b": 4}, 1.0)
            db_manager.store_folder_counts(connection, {"o/a": None, "o/b": 7}, 2.0)
        self.assertEqual(self.counts(), {"o/b": 7})

    def test_release_types_per_repository(self) -> None:
        with closing(db_manager.open_database()) as connection:
            db_manager.enqueue_job(connection, "o/a", "v1", release_type="Nightly")
            db_manager.enqueue_job(connection, "o/a", "v2", release_type="Release")
            db_manager.enqueue_job(connection, "o/b", "v1", release_type="Release")
            self.assertEqual(
                db_manager.get_release_types_by_repo(connection),
                {"o/a": {"Nightly", "Release"}, "o/b": {"Release"}},
            )
            self.assertEqual(db_manager.get_release_types_by_repo(connection, "o/b"), {"o/b": {"Release"}})
            self.assertEqual(db_manager.get_release_types_by_repo(connection, "o/none"), {})


class OneReadPerCheckTests(FolderLimitTestCase):
    repos = 20

    def test_a_full_check_reads_mapping_json_once_and_state_db_a_fixed_number_of_times(self) -> None:
        opened = []
        real_open = asset_downloader.open_database

        def counting_open() -> Any:
            opened.append(1)
            return real_open()

        with mock.patch.object(asset_downloader, "load_mapping", wraps=mapping_manager.load_mapping) as loads, \
                mock.patch.object(asset_downloader, "get_repository_mapping", side_effect=AssertionError("per repo")), \
                mock.patch.object(asset_downloader, "open_database", counting_open):
            self.assertEqual(self.quietly(asset_downloader.check_folder_limits), 0)

        self.assertEqual(loads.call_count, 1)
        self.assertLessEqual(len(opened), 3)  # prune, release types, counts: not 2 per repository any more
        self.assertEqual(len(self.counts()), 20)
        self.assertEqual(set(self.counts().values()), {3})

    def test_the_counts_follow_the_queued_release_types_as_before(self) -> None:
        nightly = os.path.join(self.destination, "App0", "Nightly")
        for name in ("x", "y"):
            os.makedirs(os.path.join(nightly, name))
        self.quietly(asset_downloader.check_folder_limits)
        self.assertEqual(self.counts()["o/app0"], 3)  # Nightly is not a known type yet
        with closing(db_manager.open_database()) as connection:
            db_manager.enqueue_job(connection, "o/app0", "v1", release_type="Nightly")
        self.quietly(asset_downloader.check_folder_limits)
        self.assertEqual(self.counts()["o/app0"], 5)

    def test_limit_folders_still_override_the_counted_folders(self) -> None:
        self.entries[0]["limit_folders"] = ["Nightly"]
        self.save_mapping()
        self.quietly(asset_downloader.check_folder_limits)
        self.assertEqual(self.counts()["o/app0"], 0)

    def test_over_the_limit_still_warns_once(self) -> None:
        self.entries[1]["limit"] = 2
        self.save_mapping()
        self.assertEqual(self.quietly(asset_downloader.check_folder_limits), 1)
        self.assertEqual(self.quietly(asset_downloader.check_folder_limits), 0)
        self.assertEqual(self.warned(), {"o/app1"})

    def test_a_dry_run_stores_no_counts(self) -> None:
        with mock.patch.object(asset_downloader, "is_dry_run", return_value=True):
            self.quietly(asset_downloader.check_folder_limits)
        self.assertEqual(self.counts(), {})


class ChangedSettingsTests(FolderLimitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tracker = asset_downloader.FolderLimitTracker()

    def recheck(self) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            raised = asset_downloader.check_changed_folder_limits(self.tracker)
        return raised, output.getvalue()

    def test_nothing_is_rechecked_before_the_first_full_check(self) -> None:
        self.entries[0]["limit"] = 2
        self.save_mapping()
        self.assertEqual(self.recheck(), (0, ""))
        self.assertEqual(self.counts(), {})

    def test_unchanged_settings_touch_no_folder(self) -> None:
        self.quietly(asset_downloader.check_folder_limits, self.tracker)
        with mock.patch.object(asset_downloader, "_count_repository_release_folders", side_effect=AssertionError):
            self.assertEqual(self.recheck(), (0, ""))

    def test_a_lowered_limit_warns_after_the_next_poll(self) -> None:
        self.quietly(asset_downloader.check_folder_limits, self.tracker)
        self.entries[2]["limit"] = 2
        self.save_mapping()
        raised, output = self.recheck()
        self.assertEqual(raised, 1)
        self.assertIn("rechecking o/app2.", output)
        self.assertEqual(self.warned(), {"o/app2"})
        self.assertEqual(self.recheck(), (0, ""))  # remembered: not rechecked again

    def test_a_raised_limit_clears_the_warning(self) -> None:
        self.entries[0]["limit"] = 2
        self.save_mapping()
        self.quietly(asset_downloader.check_folder_limits, self.tracker)
        self.assertEqual(self.warned(), {"o/app0"})
        self.entries[0]["limit"] = 10
        self.save_mapping()
        self.recheck()
        self.assertEqual(self.warned(), set())

    def test_a_new_repository_and_a_switched_off_limit_are_rechecked(self) -> None:
        self.quietly(asset_downloader.check_folder_limits, self.tracker)
        self.entries[0]["limit"] = 0
        self.entries.append({"repository": "o/new", "destination": self.destination, "folder": "App1", "limit": 9})
        self.save_mapping()
        _raised, output = self.recheck()
        self.assertIn("o/app0, o/new", output)
        self.assertNotIn("o/app0", self.counts())
        self.assertEqual(self.counts()["o/new"], 3)

    def test_a_new_destination_is_rechecked(self) -> None:
        self.quietly(asset_downloader.check_folder_limits, self.tracker)
        other = os.path.join(self.root, "other", "App0", "Release")
        for name in ("a", "b", "c", "d", "e", "f"):
            os.makedirs(os.path.join(other, name))
        self.entries[0]["destination"] = os.path.join(self.root, "other")
        self.save_mapping()
        self.assertEqual(self.recheck()[0], 1)

    def test_the_daemon_s_own_fields_are_no_change(self) -> None:
        self.quietly(asset_downloader.check_folder_limits, self.tracker)
        self.entries[0]["last_notification"] = "2026-12-03 10:00"
        self.entries[0]["recheck_intervals"] = [5, 10]
        self.save_mapping()
        self.assertEqual(self.recheck(), (0, ""))

    def test_folders_added_by_hand_wait_for_the_full_check(self) -> None:
        self.entries[0]["limit"] = 3
        self.save_mapping()
        self.quietly(asset_downloader.check_folder_limits, self.tracker)
        os.makedirs(os.path.join(self.destination, "App0", "Release", "d"))
        self.assertEqual(self.recheck(), (0, ""))  # nothing in mapping.json changed
        self.assertEqual(self.quietly(asset_downloader.check_folder_limits, self.tracker), 1)

    def test_a_long_list_of_changes_is_shortened(self) -> None:
        self.quietly(asset_downloader.check_folder_limits, self.tracker)
        for index in range(7):
            self.entries.append({"repository": f"o/more{index}", "limit": 0})
        self.save_mapping()
        self.assertIn("and 2 more.", self.recheck()[1])


class SharedFolderCountTests(FolderLimitTestCase):
    """app0 and app1 share the folder App0 (3 releases); app2 has its own."""

    def setUp(self) -> None:
        super().setUp()
        self.entries[1]["folder"] = "App0"
        self.save_mapping()
        self.quietly(asset_downloader.check_folder_limits)

    def finalize(self, repo: str) -> None:
        working_dir = os.path.join(self.root, "GHAADD", "Processing", "staged", "Release", "d")
        os.makedirs(working_dir)
        folders = {"ghaadd_root": "GHAADD", "processing": "Processing", "complete": "Complete", "partial": "Partial"}
        with mock.patch.object(asset_downloader, "get_folder_settings", return_value=folders):
            target = self.quietly(asset_downloader.move_processing_folder_to_complete, working_dir, repo)
        self.assertEqual(target, os.path.join(self.destination, "App0", "Release", "d"))

    def test_a_finalized_release_updates_every_repository_of_the_folder(self) -> None:
        self.finalize("o/app0")
        self.assertEqual(self.counts(), {"o/app0": 4, "o/app1": 4, "o/app2": 3})

    def test_a_deferred_move_updates_every_repository_of_the_folder(self) -> None:
        folders = {"ghaadd_root": "GHAADD", "processing": "Processing", "complete": "Complete", "partial": "Partial"}
        parent = asset_downloader._build_repo_parent_folder("o/app1")
        os.makedirs(os.path.join(self.root, "GHAADD", "Complete", parent, "Release", "d"))
        with mock.patch.object(asset_downloader, "get_folder_settings", return_value=folders), \
                mock.patch.object(asset_downloader, "get_all_download_dirs", return_value=[self.root]):
            self.quietly(asset_downloader.move_complete_folders_to_mapped_destinations)
        self.assertEqual(self.counts(), {"o/app0": 4, "o/app1": 4, "o/app2": 3})

    def test_only_the_finalized_repository_warns(self) -> None:
        self.entries[0]["limit"] = self.entries[1]["limit"] = 3
        self.save_mapping()
        self.finalize("o/app0")
        self.assertEqual(self.warned(), {"o/app0"})
        self.assertEqual(self.counts()["o/app1"], 4)
        self.assertEqual(self.quietly(asset_downloader.check_folder_limits), 1)  # the full check adds the other
        self.assertEqual(self.warned(), {"o/app0", "o/app1"})

    def test_each_repository_keeps_its_own_counted_folders(self) -> None:
        self.entries[1]["limit_folders"] = ["Nightly"]
        self.save_mapping()
        self.finalize("o/app0")
        self.assertEqual(self.counts(), {"o/app0": 4, "o/app1": 0, "o/app2": 3})

    def test_a_repository_without_a_limit_gets_no_count(self) -> None:
        self.entries[1]["limit"] = 0
        self.save_mapping()
        self.quietly(asset_downloader.check_folder_limits)
        self.finalize("o/app0")
        self.assertNotIn("o/app1", self.counts())

    def test_a_failed_recount_does_not_fail_the_move(self) -> None:
        with mock.patch.object(asset_downloader, "load_mapping", side_effect=OSError("locked")):
            self.finalize("o/app0")
        self.assertEqual(self.counts()["o/app0"], 4)


if __name__ == "__main__":
    unittest.main()
