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

    def test_pending_evidence_is_for_reconciliation_only(self):
        attempt = self.store.create_attempt("book", "gas", state="DISPATCHING")
        self.store.db.execute("INSERT INTO gas_candidate_intents VALUES(?,?,?,?,?,?)",
                              (attempt, "candidate", "a" * 64, "rel-base", "INTENT", 1))
        text = cli.attempt_evidence(self.store, attempt, "DISPATCHING")
        for value in ("candidate", "a" * 64, "rel-base", "再出力しない"):
            self.assertIn(value, text)
        pending = self.store.create_attempt("book", "read", state="VISIBLE_UNCONFIRMED")
        self.store.db.execute("INSERT INTO publication_intents VALUES(?,?,?,?,?,?,?,?)",
                              (pending, "id", "demo", "gas", "sources/X/releases/rel-x", "b" * 64, "{}", "PENDING"))
        text = cli.attempt_evidence(self.store, pending, "VISIBLE_UNCONFIRMED")
        self.assertIn("未確定", text)
        self.assertNotIn("公開の記録", text)

    def test_attempt_notes_show_what_was_read_and_why_it_stopped(self):
        attempt = self.store.create_attempt("book", "read", state="ABORTED_PRE_SEND")
        self.store.log("book", "取得中止", "GAS共有記録の照合", attempt_id=attempt)
        self.store.set_attempt_reason(attempt, "gas_release_acl")
        text = cli.attempt_notes(self.store, attempt)
        self.assertIn("GAS共有記録の照合", text)
        self.assertIn("アクセス制限", text)
        self.assertIn("gas_release_acl", text)
        self.assertEqual(cli.attempt_notes(self.store, self.store.create_attempt("book", "read")), "")

    def test_store_lists_books_from_history_and_rules(self):
        self.store.log("book-from-history", "取得", "構造")
        self.store.update("book-from-rules", {"structure": ("禁止", 0)})
        self.store.register_book("book-registered", "合成台帳")
        self.assertEqual(
            cli.managed_books(self.store),
            ["book-from-history", "book-from-rules", "book-registered"],
        )
        self.assertEqual(self.store.book_title("book-registered"), "合成台帳")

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
            "spreadsheetId": "synthetic-id", "sheets": [
                {"properties": {"sheetId": 4, "title": "合計", "sheetType": "GRID",
                                "gridProperties": {"rowCount": 200, "columnCount": 12}}},
                {"properties": {"title": "受付", "sheetType": "GRID",
                                "gridProperties": {"rowCount": 100, "columnCount": 8}}},
                {"properties": {"sheetId": 5, "title": "対象外", "sheetType": "OBJECT"}},
            ]
        }
        with patch("spsheet_core.google.reader", reader):
            tabs = access_scopes.fetch_tabs("synthetic-id")
        reader.assert_called_once_with()
        reader.return_value.http_client.fetch_sheet_metadata.assert_called_once_with(
            "synthetic-id",
            params={"fields": "spreadsheetId,sheets(properties(sheetId,title,sheetType,gridProperties(rowCount,columnCount)))"},
        )
        self.assertEqual([tab["id"] for tab in tabs], [0, 4])
        with patch("spsheet_core.google.reader", reader), self.assertRaises(ValueError):
            access_scopes.fetch_tabs("different-id")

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
            window.update()
            if not window.winfo_viewable():
                window.wait_visibility()
            if window.title() == "範囲ごとの許可":
                # Auto-load fetches tab names on open without requiring a manual button click.
                import time
                load = next(w for w in widgets(window)
                            if isinstance(w, ttk.Button) and w.cget("text") == "タブ名を取得")
                deadline = time.monotonic() + 3
                while (load.instate(["disabled"]) or not next(
                        w for w in widgets(window) if isinstance(w, ttk.Combobox)).get()) and time.monotonic() < deadline:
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
                tree.selection_set(*tree.get_children())
                next(w for w in widgets(window)
                     if isinstance(w, ttk.Button) and w.cget("text") == "選択した許可を削除").invoke()
                self.assertEqual(tree.get_children(), ())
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

        with patch.object(access_scopes, "fetch_tabs", return_value=[
                {"id": 21, "name": "受付", "rows": 10, "columns": 8}]), \
             patch.object(tk.Misc, "wait_window", wait_window), \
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
        request_ref = "R-" + "a" * 32
        proposal_ref = "c" * 64
        self.store.create_attempt("synthetic-id", "sheets_write", request_ref=request_ref,
                                  proposal_ref=proposal_ref, state="UNKNOWN", selected_count=3, unselected_count=1)
        published = self.store.create_attempt("synthetic-id", "read", request_ref="R-" + "b" * 32,
                                              state="PUBLISHED")
        self.store.db.execute("INSERT INTO publication_intents VALUES(?,?,?,?,?,?,?,?)",
                              (published, "project-id", "demo", "structure",
                               "data/structure-20261215-123456-123456.json",
                               "d" * 64, "{}", "CONFIRMED"))
        self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                              (proposal_ref, "synthetic-id", 1, "自動適用", "Sheets変更"))

        def widgets(root):
            for child in root.winfo_children():
                yield child
                yield from widgets(child)

        def mainloop(root):
            root.geometry("680x440")
            root.update()
            notebook = next(w for w in widgets(root) if isinstance(w, ttk.Notebook))
            # Footer and active tab buttons must be mapped and wide enough at minimum size.
            for label in ("自動実行を一時停止", "最新の状態に更新", "閉じる", "追加して開く", "変更を保存"):
                btn = next(w for w in widgets(root) if isinstance(w, ttk.Button) and w.cget("text") == label)
                self.assertTrue(btn.winfo_ismapped(), label)
                self.assertGreaterEqual(btn.winfo_width(), btn.winfo_reqwidth(), label)
            # Register a new spreadsheet by URL and edit its disclosure limit & auto default inline.
            new_id = "1NewSyntheticBookId0123456789abcdefgh"
            add_entry = next(w for w in widgets(root) if isinstance(w, ttk.Entry) and not isinstance(w, ttk.Combobox))
            add_entry.insert(0, f"https://docs.google.com/spreadsheets/d/{new_id}/edit")
            next(w for w in widgets(root) if isinstance(w, ttk.Button) and w.cget("text") == "追加して開く").invoke()
            root.update()
            self.assertIn(new_id, cli.managed_books(self.store))
            # Switch to independent History tab and verify its button is mapped.
            notebook.select(1)
            root.update()
            hist_btn = next(w for w in widgets(root)
                            if isinstance(w, ttk.Button) and w.cget("text") == "選択したファイルの権限を開く")
            self.assertTrue(hist_btn.winfo_ismapped())
            table = next(w for w in widgets(root) if isinstance(w, ttk.Treeview)
                         and "reference" in w.cget("columns"))
            self.assertFalse(any(table.item(i, "values")[1] == "適用済み" for i in table.get_children()))
            legacy_digest = "e" * 64
            with self.store.db:
                self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                                      (legacy_digest, "synthetic-id", 2, "適用済み", "Sheets変更"))
            self.enterContext(patch.object(root, "clipboard_clear"))
            copied = self.enterContext(patch.object(root, "clipboard_append"))
            hist_filter = next(w for w in widgets(root) if isinstance(w, ttk.Entry) and w.cget("width") == 28)
            hist_filter.insert(0, proposal_ref.upper())
            root.update()
            self.assertTrue(any(table.item(i, "values")[1] == "結果未確認" for i in table.get_children()))
            table.selection_set(next(i for i in table.get_children() if "結果未確認" in table.item(i, "values")))
            root.update()
            next(w for w in widgets(root) if isinstance(w, ttk.Button)
                 and w.cget("text") == "照合番号をコピー").invoke()
            copied.assert_called_with(proposal_ref)
            hist_filter.delete(0, "end")
            hist_filter.insert(0, legacy_digest.upper())
            root.update()
            self.assertEqual([table.item(i, "values")[1] for i in table.get_children()], ["適用済み"])
            table.selection_set(table.get_children()[0])
            root.update()
            next(w for w in widgets(root) if isinstance(w, ttk.Button)
                 and w.cget("text") == "照合番号をコピー").invoke()
            copied.assert_called_with(legacy_digest)
            hist_filter.delete(0, "end")
            root.update()
            # Redrawing the list clears the selection, so row actions must be disabled too.
            for label in ("試行の詳細", "照合番号をコピー", "選択したファイルの権限を開く"):
                self.assertTrue(next(w for w in widgets(root) if isinstance(w, ttk.Button)
                                     and w.cget("text") == label).instate(["disabled"]), label)
            table.selection_set(next(i for i in table.get_children() if "結果未確認" in table.item(i, "values")))
            root.update()
            with patch("tkinter.messagebox.showinfo") as detail:
                next(w for w in widgets(root) if isinstance(w, ttk.Button)
                     and w.cget("text") == "試行の詳細").invoke()
                detail.assert_called_once()
                self.assertIn("結果未確認（UNKNOWN）", detail.call_args.args[1])
                self.assertIn("再送せず", detail.call_args.args[1])
                self.assertIn("未選択　1件", detail.call_args.args[1])
                self.assertNotIn("公開の記録", detail.call_args.args[1])
                next(w for w in widgets(root) if isinstance(w, ttk.Button)
                     and w.cget("text") == "照合番号をコピー").invoke()
                copied.assert_called_with(request_ref)
            table.selection_set(next(i for i in table.get_children() if "公開済み" in table.item(i, "values")))
            root.update()
            with patch("tkinter.messagebox.showinfo") as detail:
                next(w for w in widgets(root) if isinstance(w, ttk.Button)
                     and w.cget("text") == "試行の詳細").invoke()
                self.assertIn("data/structure-20261215-123456-123456.json", detail.call_args.args[1])
                self.assertIn("公開の記録　確定（CONFIRMED）", detail.call_args.args[1])
                self.assertIn("d" * 64, detail.call_args.args[1])
            notebook.select(0)
            root.update()
            button = next(w for w in widgets(root)
                          if isinstance(w, ttk.Button) and w.cget("text") == "自動実行を一時停止")
            cells = next(w for w in widgets(root) if isinstance(w, ttk.Combobox)
                         and tuple(w.cget("values")) == ("確認", "禁止"))
            cells.set("禁止")
            cells.event_generate("<<ComboboxSelected>>")
            root.update()

            def choose_draft(label):
                dialog = next(w for w in root.winfo_children()
                              if isinstance(w, tk.Toplevel) and w.title() == "未保存の変更")
                next(w for w in widgets(dialog)
                     if isinstance(w, ttk.Button) and w.cget("text") == label).invoke()

            root.after(20, lambda: choose_draft("編集に戻る"))
            with patch("tkinter.messagebox.askyesno", return_value=True) as confirm_pause:
                button.invoke()
                self.assertFalse(self.store.paused())
                confirm_pause.assert_not_called()

            cells.set("禁止")
            cells.event_generate("<<ComboboxSelected>>")
            root.update()
            root.after(20, lambda: choose_draft("保存"))
            observed_before_pause = []

            def confirm_after_save(*_args, **_kwargs):
                observed_before_pause.append(self.store.rules(new_id)["cells"])
                return True

            with patch("tkinter.messagebox.askyesno", side_effect=confirm_after_save) as confirm_pause:
                button.invoke()
                self.assertEqual(observed_before_pause, [("禁止", 0)])
                confirm_pause.assert_called_once()
            self.assertTrue(self.store.paused())
            button = next(w for w in widgets(root)
                          if isinstance(w, ttk.Button) and w.cget("text") == "自動実行を再開")
            self.assertTrue(button.instate(["!disabled"]))
            for scenario in ("元に戻す", "同値", "変更"):
                for expected in ("確認", "禁止"):
                    edits = {"元に戻す": ("確認", "禁止"), "同値": ("禁止",), "変更": (expected,)}[scenario]
                    paused = self.store.paused()
                    cells = next(w for w in widgets(root) if isinstance(w, ttk.Combobox)
                                 and tuple(w.cget("values")) == ("確認", "禁止"))
                    for mode in edits:
                        cells.set(mode)
                        cells.event_generate("<<ComboboxSelected>>")
                    root.update()
                    with patch.object(tk.Toplevel, "wait_window", side_effect=lambda: choose_draft("保存")) as prompt:
                        button.invoke()
                        prompt.assert_called_once()
                    root.update()
                    self.assertEqual(self.store.paused(), not paused)
                    self.assertEqual(button.cget("text"), "自動実行を一時停止" if paused else "自動実行を再開")
                    self.assertEqual(self.store.mode(new_id, "cells"), edits[-1])
            button = next(w for w in widgets(root)
                          if isinstance(w, ttk.Button) and w.cget("text") == "閉じる")
            button.invoke()

        with patch.object(access_scopes, "fetch_book_info", return_value=("合成ブック", [
                {"id": 0, "name": "明細", "rows": 50, "columns": 10}])), \
             patch.object(tk.Tk, "mainloop", mainloop), \
             patch("tkinter.messagebox.askyesno", return_value=True):
            cli.dashboard(self.store)
        self.assertTrue(self.store.paused())

    @unittest.skipIf(__import__("os").environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_scrollable_frame_wheel_dispatch_and_destroy_are_safe(self):
        from spsheet_core import review_style as ui

        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display")
        try:
            root.withdraw()
            s1 = ui.ScrollableFrame(root)
            s1.pack(fill="both", expand=True)
            combo = ttk.Combobox(s1.inner, values=("a", "b"))
            combo.pack()
            dlg = tk.Toplevel(root)
            s2 = ui.ScrollableFrame(dlg)
            s2.pack(fill="both", expand=True)
            root.update()
            self.assertIn(s1, ui.ScrollableFrame._instances)
            self.assertIn(s2, ui.ScrollableFrame._instances)
            # Pointer over combobox should not error or scroll the parent canvas.
            ev = type("E", (), {"widget": combo, "delta": -120, "num": 0})()
            self.assertIsNone(ui.ScrollableFrame._dispatch_wheel(ev))
            dlg.destroy()
            root.update()
            self.assertNotIn(s2, ui.ScrollableFrame._instances)
            self.assertIn(s1, ui.ScrollableFrame._instances)
        finally:
            root.destroy()
        self.assertEqual(len(ui.ScrollableFrame._instances), 0)


if __name__ == "__main__":
    unittest.main()
