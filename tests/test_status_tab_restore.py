"""The open status tab shows rows that arrived while the window was hidden, once it is shown again.

The feed reports new rows only on the tick that fetched them; while the window is hidden that tick
does not draw them, so restoring the window must redraw the open tab itself. Widgets are faked.
Run from the project root: python -m unittest discover -s tests -t .
"""
import importlib
import unittest
from types import SimpleNamespace
from typing import Any, Optional

main_gui: Any
try:
    main_gui = importlib.import_module("main_gui")
except ImportError:  # no Tk on this machine
    main_gui = None


class FakeModel:
    def __init__(self) -> None:
        self.event_tab_keys = ["warnings"]
        self.all_rows: list[Any] = [SimpleNamespace(id=1, time="t1", repo="o/a", kind="API", message="old", tag="")]
        self.seen = 1

    def rows(self, key: str) -> list[Any]:
        return list(self.all_rows)

    def seen_id(self, key: str) -> int:
        return self.seen

    def mark_read(self, key: str) -> None:
        self.seen = max(row.id for row in self.all_rows)

    def cleared_id(self, key: str) -> int:
        return 0

    def title(self, key: str) -> str:
        unread = sum(1 for row in self.all_rows if row.id > self.seen)
        return f"Warnings ({unread})" if unread else "Warnings"


class FakeFeed:
    def __init__(self) -> None:
        self.model = FakeModel()
        self.pending: set[str] = set()

    def refresh(self) -> set[str]:
        changed, self.pending = self.pending, set()
        return changed

    def unmapped(self) -> list[Any]:
        return []


class FakeTab:
    def __init__(self) -> None:
        self.shown: list[int] = []
        self._highlight_after: Optional[int] = None

    def set_rows(self, rows: list[Any], repos: list[str], ids: Optional[list[int]] = None,
                 highlight_after: Optional[int] = None, shown: Optional[list[Any]] = None) -> None:
        self.shown = list(ids or [])
        self._highlight_after = highlight_after

    def set_highlight_after(self, highlight_after: Optional[int]) -> None:
        self._highlight_after = highlight_after

    def set_cleared(self, cleared: bool) -> None:
        pass


if main_gui is not None:
    class FakeWindow:
        FOLDER_TABS = main_gui.MainWindow.FOLDER_TABS
        _on_map = main_gui.MainWindow._on_map
        _refresh_status_tabs = main_gui.MainWindow._refresh_status_tabs
        _enter_status_tab = main_gui.MainWindow._enter_status_tab
        _show_event_rows = main_gui.MainWindow._show_event_rows
        _window_hidden = main_gui.MainWindow._window_hidden

        def __init__(self) -> None:
            self.status_feed = FakeFeed()
            self._status_tabs = {"warnings": FakeTab(), "unmapped": FakeTab()}
            self._unmapped_rows: list[Any] = []
            self._current_status_key = "warnings"
            self._failed_unseen = 0
            self.window_state = "normal"
            self.titles: dict[str, str] = {}

        def state(self) -> str:
            return self.window_state

        def _set_status_title(self, key: str, title: str) -> None:
            self.titles[key] = title

        def _refresh_mappings_if_visible(self) -> None:
            pass

        def _terminal_log_active(self) -> bool:
            return False

        def _announce_news(self, unmapped: list[Any]) -> None:
            pass

        def _update_tray_icon(self) -> None:
            pass

        def _update_daemon_view(self) -> None:
            pass


@unittest.skipIf(main_gui is None, "tkinter is not available")
class RestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.window = FakeWindow()
        self.window._enter_status_tab("warnings")  # the user has the Warnings tab open
        self.tab = self.window._status_tabs["warnings"]
        self.model = self.window.status_feed.model

    def arrive_while_hidden(self) -> None:
        self.window.window_state = "withdrawn"
        self.model.all_rows.insert(0, SimpleNamespace(id=2, time="t2", repo="o/b", kind="API", message="new", tag=""))
        self.window.status_feed.pending = {"warnings"}
        self.window._refresh_status_tabs()  # the hidden tick: fetched, not drawn, not read

    def test_rows_fetched_while_hidden_are_not_drawn_or_read(self) -> None:
        self.arrive_while_hidden()
        self.assertEqual(self.tab.shown, [1])
        self.assertEqual(self.window.titles["warnings"], "Warnings (1)")

    def test_showing_the_window_draws_them_bold_and_marks_them_read(self) -> None:
        self.arrive_while_hidden()
        self.window.window_state = "normal"
        self.window._on_map(SimpleNamespace(widget=self.window))
        self.assertEqual(self.tab.shown, [2, 1])
        self.assertEqual(self.tab._highlight_after, 1)  # the new row is bold
        self.assertEqual(self.window.titles["warnings"], "Warnings")

    def test_a_map_event_of_a_child_widget_changes_nothing(self) -> None:
        self.arrive_while_hidden()
        self.window.window_state = "normal"
        self.window._on_map(SimpleNamespace(widget=object()))
        self.assertEqual(self.tab.shown, [1])


if __name__ == "__main__":
    unittest.main()
