import tempfile
import tkinter as tk
import unittest
from tkinter import ttk
from pathlib import Path
from unittest.mock import Mock, patch

from spsheet_auto import cli
from spsheet_core import access, access_scopes, permissions, review_style


class ManageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "history.sqlite"
        self.store = access.Store(self.path)
        self.addCleanup(self.store.db.close)

    def test_store_lists_books_from_history_and_rules(self):
        self.store.log("book-from-history", "取得", "構造")
        self.store.update("book-from-rules", {"structure": ("禁止", 0)})
        self.assertEqual(cli.managed_books(self.store), ["book-from-history", "book-from-rules"])

    def test_manage_uses_the_shared_store_without_starting_a_receiver(self):
        with patch.object(access, "run", return_value=0) as run, \
             patch.object(cli, "dashboard", return_value=0) as dashboard:
            self.assertEqual(cli.main(["manage"]), 0)
            callback = run.call_args.args[0]
            self.assertEqual(run.call_args.kwargs, {"manage": True})
            self.assertEqual(callback(self.store), 0)
            dashboard.assert_called_once_with(self.store)
        with patch("spsheet_auto.server.start", return_value=0) as start:
            self.assertEqual(cli.main(["start"]), 0)
            start.assert_called_once_with()

    def test_a1_header_ranges_resolve_to_stable_column_numbers(self):
        self.assertEqual(access_scopes.parse_header_range("B1:D1"), (1, 2, 4))
        self.assertEqual(access_scopes.parse_header_range("$AA$12:$AC$12"), (12, 27, 29))
        self.assertEqual(access_scopes.column_label(27), "AA")
        for invalid in ("", "B1:D2", "D1:B1", "A0:B1", "A1:ZZZA1", "tab!A1:B1", "A1:B2:C3"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                access_scopes.parse_header_range(invalid)

    def test_tab_metadata_lookup_is_explicit_and_read_only(self):
        reader = Mock()
        reader.return_value.http_client.fetch_sheet_metadata.return_value = {
            "sheets": [
                {"properties": {"sheetId": 4, "title": "合計",
                                "gridProperties": {"rowCount": 200, "columnCount": 12}}},
                {"properties": {"sheetId": 0, "title": "受付",
                                "gridProperties": {"rowCount": 100, "columnCount": 8}}},
            ]
        }
        with patch("spsheet_core.google.reader", reader):
            tabs = access_scopes.fetch_tabs("synthetic-id")
        reader.assert_called_once_with()
        reader.return_value.http_client.fetch_sheet_metadata.assert_called_once_with(
            "synthetic-id",
            params={"fields": "sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))"},
        )
        self.assertEqual([tab["id"] for tab in tabs], [0, 4])

    @unittest.skipIf(__import__("os").environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_scope_change_requires_confirmation_and_cancel_discards_it(self):
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display")
        self.addCleanup(root.destroy)
        review_style.configure(root)
        root.update()

        def widgets(window):
            for child in window.winfo_children():
                yield child
                yield from widgets(child)

        def wait_window(_parent, window):
            # A transient child may stay hidden if opened before its parent is mapped.
            window.update()
            if not window.winfo_viewable():
                window.wait_visibility()
            if window.title() == "範囲ごとの許可":
                with patch.object(access_scopes, "fetch_tabs", return_value=[
                        {"id": 21, "name": "受付", "rows": 10, "columns": 8}]), \
                     patch("spsheet_core.permissions.threading.Thread") as thread:
                    thread.return_value.start.side_effect = lambda: thread.call_args.kwargs["target"]()
                    load = next(w for w in widgets(window)
                                if isinstance(w, ttk.Button) and w.cget("text") == "タブ名を取得")
                    load.invoke()
                    import time
                    deadline = time.monotonic() + 3
                    while load.instate(["disabled"]) and time.monotonic() < deadline:
                        window.update()
                        time.sleep(0.01)
                    self.assertFalse(load.instate(["disabled"]))
                    window.update_idletasks()
                self.assertLessEqual(window.winfo_width(), 700)
                self.assertLessEqual(window.winfo_height(), 560)
                for control in widgets(window):
                    if isinstance(control, ttk.Button):
                        self.assertTrue(control.winfo_ismapped(), control.cget("text"))
                entry = next(w for w in widgets(window)
                             if isinstance(w, ttk.Entry) and not isinstance(w, ttk.Combobox))
                self.assertEqual(entry.get(), "")
                entry.delete(0, "end")
                entry.insert(0, "B1:D1")
                next(w for w in widgets(window)
                     if isinstance(w, ttk.Button) and w.cget("text") == "見出し範囲を追加").invoke()
                next(w for w in widgets(window)
                     if isinstance(w, ttk.Button) and w.cget("text") == "このタブへの追記を許可").invoke()
                tree = next(w for w in widgets(window) if isinstance(w, ttk.Treeview))
                self.assertIn("受付", tree.item(tree.get_children()[0], "values")[1])
                # Delete multiple selected rows in one redraw-safe operation.
                tree.selection_set(*tree.get_children())
                next(w for w in widgets(window)
                     if isinstance(w, ttk.Button) and w.cget("text") == "選択した許可を削除").invoke()
                self.assertEqual(tree.get_children(), ())
                # Re-add so the saved draft exercises both scope types.
                next(w for w in widgets(window)
                     if isinstance(w, ttk.Button) and w.cget("text") == "見出し範囲を追加").invoke()
                next(w for w in widgets(window)
                     if isinstance(w, ttk.Button) and w.cget("text") == "このタブへの追記を許可").invoke()
                next(w for w in widgets(window)
                     if isinstance(w, ttk.Button) and w.cget("text") == "保存").invoke()
            else:
                next(w for w in widgets(window)
                     if isinstance(w, ttk.Button) and w.cget("text") == "見出し・追記の範囲を設定").invoke()
                next(w for w in widgets(window)
                     if isinstance(w, ttk.Button) and w.cget("text") == "設定を確認").invoke()
                next(w for w in widgets(window)
                     if isinstance(w, ttk.Button) and w.cget("text") == "キャンセル").invoke()

        with patch.object(tk.Misc, "wait_window", wait_window), \
             patch("tkinter.messagebox.askyesno", return_value=False) as confirm:
            result = permissions.permissions(root, "synthetic-id", {}, store=self.store)
        self.assertEqual(result, {})
        confirm.assert_called_once()
        confirmation_text = confirm.call_args.args[1]
        self.assertIn("受付（タブID 21） B1:D1", confirmation_text)
        self.assertIn("受付（タブID 21）", confirmation_text)
        self.assertEqual(self.store.headers("synthetic-id"), set())

    @unittest.skipIf(__import__("os").environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_header_and_append_cannot_be_granted_without_scope_store(self):
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display")
        self.addCleanup(root.destroy)
        review_style.configure(root)

        def widgets(window):
            for child in window.winfo_children():
                yield child
                yield from widgets(child)

        def close(_parent, window):
            choices = [w for w in widgets(window) if isinstance(w, ttk.Combobox)]
            order = list(permissions.LABELS)
            self.assertNotIn("許可", choices[order.index("header")].cget("values"))
            self.assertNotIn("許可", choices[order.index("append")].cget("values"))
            self.assertNotIn("許可", choices[order.index("gas")].cget("values"))
            next(w for w in widgets(window)
                 if isinstance(w, ttk.Button) and w.cget("text") == "キャンセル").invoke()

        with patch.object(tk.Misc, "wait_window", close):
            result = permissions.permissions(root, "synthetic-id", {}, store=None)
        self.assertEqual(result, {})

    @unittest.skipIf(__import__("os").environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_dashboard_toggles_global_pause_and_closes(self):
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")

        self.store.log("synthetic-id", "取得", "構造")

        def widgets(root):
            for child in root.winfo_children():
                yield child
                yield from widgets(child)

        def mainloop(root):
            root.geometry("680x440")
            root.update()
            for control in widgets(root):
                if isinstance(control, ttk.Button):
                    self.assertTrue(control.winfo_ismapped(), control.cget("text"))
                    self.assertGreaterEqual(control.winfo_width(), control.winfo_reqwidth())
            button = next(w for w in widgets(root)
                          if isinstance(w, ttk.Button) and w.cget("text") == "自動実行を一時停止")
            button.invoke()
            self.assertTrue(self.store.paused())
            button = next(w for w in widgets(root)
                          if isinstance(w, ttk.Button) and w.cget("text") == "自動実行を再開")
            self.assertTrue(button.instate(["!disabled"]))
            button = next(w for w in widgets(root)
                          if isinstance(w, ttk.Button) and w.cget("text") == "閉じる")
            button.invoke()

        with patch.object(tk.Tk, "mainloop", mainloop), \
             patch("tkinter.messagebox.askyesno", return_value=True):
            cli.dashboard(self.store)
        self.assertTrue(self.store.paused())


if __name__ == "__main__":
    unittest.main()
