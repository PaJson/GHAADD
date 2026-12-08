"""Tests for forgetting a period of history (db_maintenance + the db_manager maintenance queries).

Run from the project root: python -m unittest discover -s tests -t .
"""
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from typing import Any, Optional
from unittest import mock

from modules import config_manager, db_maintenance, db_manager, mapping_manager
from modules.db_maintenance import KIND_JOBS, KIND_MAPPING_DATES, KIND_SIZES, KIND_SKIP_DETAILS
from modules.stats import DateRange


def at(day: str) -> float:
    """Noon of a YYYY-MM-DD day, local time."""
    return datetime.strptime(day + " 12:00", "%Y-%m-%d %H:%M").timestamp()


def until(day: str) -> DateRange:
    """From the beginning up to and including `day`."""
    return db_maintenance.parse_range("", day) or DateRange(None, None, "")


def between(first: str, last: str) -> DateRange:
    return db_maintenance.parse_range(first, last) or DateRange(None, None, "")


class MaintenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp_dir.cleanup)
        folder = self._temp_dir.name
        self.db_path = os.path.join(folder, "state.db")
        self.config_path = os.path.join(folder, "config.json")
        self.mapping_path = os.path.join(folder, "mapping.json")
        for target, name, value in (
            (db_manager, "get_state_db_path", lambda: self.db_path),
            (config_manager, "_config_file_path", lambda: self.config_path),
            (mapping_manager, "_mapping_file_path", lambda: self.mapping_path),
            (db_maintenance, "is_daemon_running", lambda: False),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        with open(self.mapping_path, "w", encoding="utf-8") as handle:
            json.dump({"repositories": [
                {"repository": "o/app", "destination": "K:\\Apps", "last_notification": "2026-09-15_10-00",
                 "last_finalized": "2026-09-16_10-00", "last_finalized_file_count": 5},
                {"repository": "o/lib", "destination": "K:\\Libs", "last_notification": "2026-10-15_10-00",
                 "last_finalized": "2026-10-16_10-00", "last_finalized_file_count": 7},
            ]}, handle)
        self.backups: list[str] = []

    # ----- data helpers -----

    def connect(self) -> sqlite3.Connection:
        return db_manager.open_database()

    def job(self, repo: str, tag: str, status: str, day: str, size: Optional[int] = None, details: int = 0) -> int:
        with closing(self.connect()) as connection:
            moment = at(day)
            cursor = connection.execute(
                """INSERT INTO job_queue (repo, tag, status, next_check_time, created_at, updated_at, completed_at,
                                          folder_bytes, folder_files)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (repo, tag, status, moment, moment, moment, None if status == "PENDING" else moment,
                 size, None if size is None else 1),
            )
            job_id = int(cursor.lastrowid or 0)
            for number in range(details):
                connection.execute(
                    "INSERT INTO job_skip_details (job_id, attempt_count, file_name, reason, recorded_at) VALUES (?, 1, ?, 'same', ?)",
                    (job_id, f"f{number}", moment),
                )
            connection.commit()
            return job_id

    def asset(self, repo: str, tag: str, day: str) -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO asset_state (release_key, item_key, file_path, size, last_modified) VALUES (?, ?, ?, 10, ?)",
                (f"{repo}|{tag}", "a", "C:\\x", at(day)),
            )
            connection.commit()

    def event(self, event_type: str, day: str, category: Optional[str] = None) -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO lifecycle_events (event_type, category, message, created_at) VALUES (?, ?, 'm', ?)",
                (event_type, category, at(day)),
            )
            connection.commit()

    def archive(self, day: str) -> None:
        with closing(self.connect()) as connection:
            connection.execute(
                "INSERT INTO job_size_archive (repo, tag, created_at, folder_bytes, folder_files) VALUES ('o/old', 'v0', ?, 100, 1)",
                (at(day),),
            )
            connection.commit()

    def rows(self, sql: str) -> list[Any]:
        with closing(self.connect()) as connection:
            return [tuple(row) for row in connection.execute(sql).fetchall()]

    def count(self, table: str) -> int:
        return self.rows(f"SELECT COUNT(*) FROM {table}")[0][0]

    def backup(self) -> tuple[bool, str, Optional[str]]:
        self.backups.append("made")
        return True, "ok", "backup.zip"

    def purge(self, window: Optional[DateRange], kinds: set[str], **kwargs: Any) -> db_maintenance.PurgeResult:
        kwargs.setdefault("make_backup", self.backup)
        return db_maintenance.purge(window, kinds, **kwargs)

    def history(self) -> None:
        """September and October 2026, a pending job from August, and a release whose only job is in September."""
        self.job("o/app", "v1", "COMPLETED", "2026-09-10", size=1000, details=3)
        self.job("o/app", "v2", "COMPLETED", "2026-10-10", size=2000, details=2)
        self.job("o/app", "v0", "FAILED", "2026-09-11")
        self.job("o/lib", "nightly", "COMPLETED", "2026-09-12")
        self.job("o/lib", "nightly", "COMPLETED", "2026-10-12")  # the reused tag keeps a job after the cut-off
        self.job("o/lib", "rc", "PENDING", "2026-08-01", details=1)  # old but still waiting: always kept
        for repo, tag in (("o/app", "v1"), ("o/app", "v2"), ("o/lib", "nightly"), ("o/lib", "rc")):
            self.asset(repo, tag, "2026-09-10")
        self.asset("o/gone", "v9", "2026-05-01")  # no job at all (purged long ago)
        self.archive("2026-09-01")
        self.archive("2026-10-01")
        for day in ("2026-09-20", "2026-10-20"):
            self.event("WARNING", day, "API")
            self.event("COMPLETED_MOVE", day)
            self.event("CYCLE_SUMMARY", day)
        self.event("SOMETHING_NEW", "2026-09-21")

    # ----- the rules -----

    def test_a_cut_off_forgets_the_finished_jobs_before_it_and_keeps_pending_ones(self) -> None:
        self.history()
        result = self.purge(until("2026-09-30"), {KIND_JOBS})
        self.assertEqual(
            sorted(self.rows("SELECT repo, tag, status FROM job_queue")),
            [("o/app", "v2", "COMPLETED"), ("o/lib", "nightly", "COMPLETED"), ("o/lib", "rc", "PENDING")],
        )
        self.assertEqual(result.removed[KIND_JOBS], 3)
        self.assertEqual(self.count("job_skip_details"), 3)  # v2's two and the pending job's one
        self.assertEqual(self.backups, ["made"])

    def test_download_memory_goes_only_for_releases_left_without_a_job(self) -> None:
        self.history()
        self.purge(until("2026-09-30"), {KIND_JOBS})
        # v1 lost its only job, o/gone never had one and its files are older than the cut-off.
        self.assertEqual(
            sorted(key for (key,) in self.rows("SELECT release_key FROM asset_state")),
            ["o/app|v2", "o/lib|nightly", "o/lib|rc"],
        )

    def test_unticked_data_volumes_keep_the_deleted_jobs_sizes_in_the_archive(self) -> None:
        self.history()
        self.purge(until("2026-09-30"), {KIND_JOBS})
        self.assertIn(("o/app", "v1", 1000), self.rows("SELECT repo, tag, folder_bytes FROM job_size_archive"))

    def test_ticked_data_volumes_forget_the_sizes_of_the_period(self) -> None:
        self.history()
        result = self.purge(until("2026-09-30"), {KIND_JOBS, KIND_SIZES})
        self.assertEqual(self.rows("SELECT created_at FROM job_size_archive"), [(at("2026-10-01"),)])
        self.assertEqual(result.removed[KIND_SIZES], 2)  # the September archive row and v1's measured size

    def test_events_go_by_kind_and_period(self) -> None:
        self.history()
        self.purge(until("2026-09-30"), {"warnings", "other_events"})
        self.assertEqual(
            sorted(self.rows("SELECT event_type, created_at FROM lifecycle_events")),
            sorted([("WARNING", at("2026-10-20")), ("COMPLETED_MOVE", at("2026-09-20")),
                    ("COMPLETED_MOVE", at("2026-10-20")), ("CYCLE_SUMMARY", at("2026-09-20")),
                    ("CYCLE_SUMMARY", at("2026-10-20"))]),
        )

    def test_a_period_in_the_middle_keeps_what_is_before_and_after(self) -> None:
        self.history()
        self.job("o/app", "v-1", "COMPLETED", "2026-07-01")
        self.purge(between("2026-09-01", "2026-09-30"), set(db_maintenance.TICKABLE_KEYS))
        self.assertEqual(
            sorted(tag for (tag,) in self.rows("SELECT tag FROM job_queue")), ["nightly", "rc", "v-1", "v2"]
        )
        self.assertEqual(self.count("lifecycle_events"), 3)  # October's
        self.assertIn(("o/gone|v9",), self.rows("SELECT release_key FROM asset_state"))  # its files are from May

    def test_everything_leaves_only_the_pending_jobs_and_their_download_memory(self) -> None:
        self.history()
        self.purge(None, set(db_maintenance.TICKABLE_KEYS))
        self.assertEqual(self.rows("SELECT tag, status FROM job_queue"), [("rc", "PENDING")])
        self.assertEqual(self.rows("SELECT release_key FROM asset_state"), [("o/lib|rc",)])
        self.assertEqual(self.count("job_skip_details"), 1)
        for table in ("lifecycle_events", "job_size_archive"):
            self.assertEqual(self.count(table), 0, table)

    def test_the_mapping_dates_of_the_period_are_emptied(self) -> None:
        self.purge(until("2026-09-30"), {KIND_MAPPING_DATES})
        entries = {e["repository"]: e for e in mapping_manager.load_mapping()["repositories"]}
        self.assertEqual(
            (entries["o/app"]["last_notification"], entries["o/app"]["last_finalized"],
             entries["o/app"]["last_finalized_file_count"]), ("", "", 0)
        )
        self.assertEqual(entries["o/lib"]["last_finalized_file_count"], 7)  # October stays

    def test_skip_details_can_go_alone_and_keep_their_jobs(self) -> None:
        self.history()
        self.purge(until("2026-09-30"), {KIND_SKIP_DETAILS})
        self.assertEqual(self.count("job_queue"), 6)
        self.assertEqual(self.count("job_skip_details"), 3)  # October's (v2) and the pending job's

    # ----- preview, safety -----

    def test_the_preview_counts_what_a_purge_removes_and_changes_nothing(self) -> None:
        self.history()
        kinds = {KIND_JOBS, "warnings", KIND_MAPPING_DATES}
        shown = db_maintenance.preview(until("2026-09-30"), kinds)
        self.assertEqual(self.count("job_queue"), 7 - 1)  # nothing deleted (6 jobs)
        ticked = {line.key: line.rows for line in shown.lines if line.ticked}
        self.assertEqual(ticked, {KIND_JOBS: 3, "asset_state": 2, KIND_SKIP_DETAILS: 3, "warnings": 1, KIND_MAPPING_DATES: 2})
        result = self.purge(until("2026-09-30"), kinds)
        self.assertEqual(result.removed, ticked)

    def test_unticked_lines_show_what_ticking_them_would_remove(self) -> None:
        self.history()
        shown = {line.key: line for line in db_maintenance.preview(until("2026-09-30"), set()).lines}
        self.assertEqual((shown[KIND_JOBS].rows, shown[KIND_JOBS].ticked), (3, False))
        self.assertEqual(shown[KIND_SKIP_DETAILS].rows, 3)
        self.assertEqual(shown["cycles"].rows, 1)
        self.assertGreater(shown[KIND_JOBS].bytes, 0)

    def test_jobs_tick_their_skip_details_too(self) -> None:
        self.assertEqual(db_maintenance.effective_selection({KIND_JOBS}), {KIND_JOBS, KIND_SKIP_DETAILS})
        self.assertEqual(db_maintenance.effective_selection({"warnings", "bogus"}), {"warnings"})

    def test_a_running_daemon_blocks_purge_and_compact(self) -> None:
        self.history()
        with mock.patch.object(db_maintenance, "is_daemon_running", lambda: True):
            with self.assertRaises(db_maintenance.DaemonRunningError):
                self.purge(None, {KIND_JOBS})
            with self.assertRaises(db_maintenance.DaemonRunningError):
                db_maintenance.compact()
        self.assertEqual(self.count("job_queue"), 6)

    def test_a_failed_backup_deletes_nothing(self) -> None:
        self.history()
        with self.assertRaises(RuntimeError):
            self.purge(None, {KIND_JOBS}, make_backup=lambda: (False, "disk full", None))
        self.assertEqual(self.count("job_queue"), 6)

    def test_without_backup_none_is_made(self) -> None:
        self.history()
        self.purge(None, {"warnings"}, backup=False)
        self.assertEqual(self.backups, [])

    def test_a_dry_run_only_counts(self) -> None:
        self.history()
        with mock.patch.object(db_maintenance, "is_dry_run", lambda: True):
            result = self.purge(None, {KIND_JOBS})
        self.assertTrue(result.dry_run)
        self.assertEqual(result.removed[KIND_JOBS], 5)
        self.assertEqual((self.count("job_queue"), self.backups), (6, []))
        self.assertIn("[DRY-RUN]", db_maintenance.format_result(result))

    def test_compacting_shrinks_the_file(self) -> None:
        with closing(self.connect()) as connection:
            connection.executemany(
                "INSERT INTO lifecycle_events (event_type, message, created_at) VALUES ('CYCLE_SUMMARY', ?, ?)",
                [("x" * 500, at("2026-01-01"))] * 3000,
            )
            connection.commit()
        before = db_maintenance.file_size()
        result = self.purge(None, {"cycles"}, backup=False)
        self.assertLess(result.size_after, before / 2)
        self.assertIn("state.db:", db_maintenance.format_result(result))


class HelperTests(unittest.TestCase):
    def test_parse_kinds(self) -> None:
        self.assertEqual(db_maintenance.parse_kinds("all"), set(db_maintenance.TICKABLE_KEYS))
        self.assertEqual(db_maintenance.parse_kinds(" jobs, Warnings "), {"jobs", "warnings"})
        for wrong in ("jobs,nope", "", "asset_state"):
            with self.assertRaises(ValueError):
                db_maintenance.parse_kinds(wrong)

    def test_presets_reach_up_to_n_days_ago(self) -> None:
        self.assertIsNone(db_maintenance.preset_range(None, date(2026, 12, 8)))
        window = db_maintenance.preset_range(30, date(2026, 12, 8))
        assert window is not None
        self.assertIsNone(window.start)
        self.assertEqual(window.end, datetime(2026, 11, 9).timestamp())  # 2026-11-08 is the last day forgotten

    def test_preset_field_texts_mean_the_same_period_as_the_preset(self) -> None:
        today = date(2026, 12, 8)
        self.assertEqual(db_maintenance.preset_texts(None, today), ("", ""))
        self.assertEqual(db_maintenance.preset_texts(30, today), ("", "2026-11-08"))
        for _label, days in db_maintenance.PRESETS:  # what the Database window's fields say is what is forgotten
            self.assertEqual(
                db_maintenance.parse_range(*db_maintenance.preset_texts(days, today)),
                db_maintenance.preset_range(days, today),
            )

    def test_a_middle_range_is_recognised(self) -> None:
        self.assertFalse(db_maintenance.is_middle_range(None))
        self.assertFalse(db_maintenance.is_middle_range(until("2026-09-30")))
        self.assertTrue(db_maintenance.is_middle_range(between("2026-01-01", "2026-12-31")))

    def test_every_kind_is_described(self) -> None:
        for kind in db_maintenance.KINDS:
            self.assertTrue(kind.label and kind.help, kind.key)
        self.assertEqual(len(set(db_maintenance.KIND_KEYS)), len(db_maintenance.KINDS))


if __name__ == "__main__":
    unittest.main()
