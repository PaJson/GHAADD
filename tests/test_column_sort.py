"""Sorting the GUI tables by a click on a column heading (gui_forms.next_sort / sort_heading / sort_order)."""
import unittest

from modules import gui_forms, gui_tooltips, repo_overview


class ColumnSortTests(unittest.TestCase):
    def ordered(self, cells: list[str], descending: bool = False) -> list[str]:
        return [cells[index] for index in gui_forms.sort_order(cells, descending)]

    def test_clicks_cycle_ascending_descending_default(self) -> None:
        first = gui_forms.next_sort(None, "repo")
        second = gui_forms.next_sort(first, "repo")
        self.assertEqual((first, second), (("repo", False), ("repo", True)))
        self.assertIsNone(gui_forms.next_sort(second, "repo"))

    def test_another_column_starts_ascending(self) -> None:
        self.assertEqual(gui_forms.next_sort(("repo", True), "tag"), ("tag", False))

    def test_only_the_sorted_heading_has_an_arrow(self) -> None:
        self.assertEqual(gui_forms.sort_heading("Tag", "tag", ("tag", False)), "Tag ▲")
        self.assertEqual(gui_forms.sort_heading("Tag", "tag", ("tag", True)), "Tag ▼")
        self.assertEqual(gui_forms.sort_heading("Tag", "tag", ("repo", True)), "Tag")
        self.assertEqual(gui_forms.sort_heading("Tag", "tag", None), "Tag")

    def test_numbers_sort_by_value_and_case_is_ignored(self) -> None:
        self.assertEqual(self.ordered(["v1.10", "V1.9", "v1.2"]), ["v1.2", "V1.9", "v1.10"])
        self.assertEqual(self.ordered(["17", "8 / 16", "100"]), ["8 / 16", "17", "100"])

    def test_text_and_numbers_can_be_mixed(self) -> None:
        self.assertEqual(self.ordered(["nightly", "2026", "a1", "1a"]), ["1a", "2026", "a1", "nightly"])

    def test_empty_cells_are_last_in_both_directions(self) -> None:
        self.assertEqual(self.ordered(["-", "b", "", "a"]), ["a", "b", "-", ""])
        self.assertEqual(self.ordered(["-", "b", "", "a"], descending=True), ["b", "a", "-", ""])

    def test_the_limit_warning_sign_is_ignored(self) -> None:
        self.assertEqual(self.ordered(["\u26a0 16 / 15", "20", "3 / 5"]), ["3 / 5", "\u26a0 16 / 15", "20"])

    def test_equal_cells_keep_their_order(self) -> None:
        self.assertEqual(gui_forms.sort_order(["x", "a", "x"], False), [1, 0, 2])
        self.assertEqual(gui_forms.sort_order(["x", "a", "x"], True), [0, 2, 1])

    def test_every_status_has_a_place_in_the_order(self) -> None:
        self.assertEqual(set(repo_overview.STATUS_ORDER), set(gui_tooltips.STATUS_HINTS))


if __name__ == "__main__":
    unittest.main()
