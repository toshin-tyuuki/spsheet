import tempfile
import tkinter as tk
import unittest
from tkinter import ttk
from pathlib import Path
from unittest.mock import patch

from spsheet_auto import cli
from spsheet_core import access, permissions, review_style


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
            if window.title() == "範囲ごとの許可":
                text = next(w for w in widgets(window) if isinstance(w, tk.Text))
                text.insert("1.0", "21,1,1,4")
                entry = next(w for w in widgets(window) if isinstance(w, ttk.Entry))
                entry.insert(0, "21")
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
            self.assertNotIn("許可", choices[1].cget("values"))
            self.assertNotIn("許可", choices[5].cget("values"))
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
