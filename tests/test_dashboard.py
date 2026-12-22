import gc
import sqlite3
import tempfile
import threading
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from spsheet_auto import cli, dashboard_data, diagnostics
from spsheet_core import access, access_scopes, projects
from spsheet_write.engine import Store as WriteStore
from test_manage_undo_compare import make_unknown_undo
from test_write import SID
from tk_support import find_named, run_with_driver, select_tab, tk_root, tree_find, wait_until

STANDALONE_KEYS = (
    "独立型スクリプト",
    "独立型スクリプト-申込フォーム",
    "gas-standalone:" + "a" * 32,
    "gas-standalone:None",
)


class DashboardJudgmentTest(unittest.TestCase):
    def test_only_spreadsheet_ids_are_offered_to_sheets(self):
        for book, expected in ((SID, True), *((key, False) for key in STANDALONE_KEYS), ("", False), (None, False)):
            with self.subTest(book=book):
                self.assertIs(dashboard_data.is_spreadsheet(book), expected)
                row = ("att", None, None, book, 0, "gas", "EXPORTED", 1, 0, "exported", "")
                states = dashboard_data.history_action_states("att", row, has_refs=True, comparing=False)
                self.assertIs(states["open_sheet"], expected)
                self.assertIs(states["copy_book_id"], expected)

    def test_unchecked_hooks_are_neither_ok_nor_a_problem(self):
        for issue, label, ok in (
            (diagnostics.UNCHECKED, "未確認", None),
            (None, "保護対象は一致", True),
            ("未コミットの変更があります．", "要確認", False),
        ):
            with self.subTest(label=label):
                modes = diagnostics.runtime_modes({}, hook_issue=issue)
                self.assertEqual(modes["hook"][:2], (label, ok))
                self.assertIs(diagnostics.runtime_mode_badge({}, hook_issue=issue)[2], ok)
        # A real problem elsewhere still wins over "not checked".
        broken = {"SPSHEET_RECEIVER": "0"}
        self.assertIs(diagnostics.runtime_mode_badge(broken, hook_issue=diagnostics.UNCHECKED)[2], False)

    def test_checks_for_an_open_window_leave_tk_alone(self):
        with (
            patch("tkinter.Tk", side_effect=AssertionError("Tk must not be touched")),
            patch.object(diagnostics.protection, "warning", return_value=None),
        ):
            rows = diagnostics.checks(gui_ok=True, find_spec=lambda _: object(), home=Path("missing"), env={})
        self.assertTrue(next(row for row in rows if row[0] == "確認画面")[1])


class DashboardScreenTest(unittest.TestCase):
    def setUp(self):
        tk_root().destroy()
        # Collect each closed window's Tk variables here, not from a later test's worker thread.
        self.addCleanup(gc.collect)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(folder))
        self.enterContext(patch.object(access, "home", return_value=folder))
        projects.project("demo", create=True)
        self.store = WriteStore(folder / "history.sqlite")
        self.addCleanup(self.store.db.close)

    def run_dashboard(self, mainloop, *, auto_fetch=False):
        run_with_driver(mainloop, lambda: cli.dashboard(self.store, auto_fetch=auto_fetch), timeout_ms=60000)

    def test_standalone_script_is_never_sent_to_google(self):
        key = "独立型スクリプト"
        self.store.create_attempt(key, "read", state="PUBLISHED")

        def mainloop(window):
            for name in ("refetch_book", "open_book_sheet", "copy_book_id", "edit_scopes"):
                self.assertTrue(find_named(window, name).instate(["disabled"]), name)
            # Before anyone ran the check the header must not report a match.
            self.assertIn("未確認", find_named(window, "runtime_mode_badge").cget("text"))
            select_tab(find_named(window, "dashboard_tabs"), "tab_history")
            table = find_named(window, "history_table")
            table.selection_set(tree_find(table, "id", key))
            window.update()
            for name in ("open_history_sheet", "copy_history_book_id"):
                self.assertTrue(find_named(window, name).instate(["disabled"]), name)
            window.destroy()

        with (
            patch.object(diagnostics.protection, "developing", return_value=False),
            patch.object(access_scopes, "fetch_book_info") as info,
            patch.object(access_scopes, "fetch_tabs") as tabs,
        ):
            self.run_dashboard(mainloop, auto_fetch=True)
        info.assert_not_called()
        tabs.assert_not_called()

    def test_workers_never_use_the_screen_connection(self):
        self.store.register_book(SID, "合成台帳")
        _prior, undo_id = make_unknown_undo(self.store)
        used_by = set()
        self.store.db.set_trace_callback(lambda _statement: used_by.add(threading.current_thread()))

        def mainloop(window):
            select_tab(find_named(window, "dashboard_tabs"), "tab_history")
            table = find_named(window, "history_table")
            find_named(window, "history_filter").insert(0, "結果不明")
            wait_until(window, lambda: len(table.get_children()) == 1)
            table.selection_set(table.get_children()[0])
            window.update()
            compare = next(
                button
                for button in find_named(window, "restore_veto").master.winfo_children()
                if str(button.winfo_class()) == "TButton" and "照合" in str(button.cget("text"))
            )
            compare.invoke()
            wait_until(window, lambda: compared.called)
            window.destroy()

        with (
            patch.object(dashboard_data, "compare_prepared_write", return_value=[]) as compared,
            patch("tkinter.messagebox.showinfo"),
            patch("tkinter.messagebox.askyesnocancel", return_value=None),
        ):
            self.run_dashboard(mainloop)
        self.assertEqual(self.store.attempt(undo_id)[6], "UNKNOWN")
        self.assertEqual(used_by, {threading.main_thread()})

    def test_environment_check_runs_in_the_background_and_survives_closing(self):
        release, finished, ran_on = threading.Event(), threading.Event(), []

        def slow_checks(**_kwargs):
            ran_on.append(threading.current_thread())
            release.wait(10)
            finished.set()
            return [("合成", True, "")]

        def mainloop(window):
            trigger = find_named(window, "env_check")
            trigger.invoke()
            self.assertTrue(trigger.instate(["disabled"]))
            window.destroy()

        with (
            patch.object(diagnostics, "checks", slow_checks),
            patch("tkinter.messagebox.showinfo") as info,
        ):
            self.run_dashboard(mainloop)
            gc.collect()
            release.set()
            self.assertTrue(finished.wait(10))
        self.assertIsNot(ran_on[0], threading.main_thread())
        info.assert_not_called()


class ReaderConnectionTest(unittest.TestCase):
    def test_reader_is_read_only_and_outlives_the_screen_connection(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = WriteStore(folder / "history.sqlite")
        self.addCleanup(store.db.close)
        attempt = store.create_attempt(SID, "sheets_write")
        with store.reader() as reader:
            self.assertIsNot(reader.db, store.db)
            store.db.close()
            self.assertEqual(reader.attempt(attempt)[0], attempt)
            with self.assertRaises(sqlite3.OperationalError):
                reader.set_paused(True)


if __name__ == "__main__":
    unittest.main()
