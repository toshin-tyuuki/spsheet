import json
import tempfile
import tkinter as tk
import unittest
from contextlib import chdir
from pathlib import Path
from tkinter import ttk
from unittest.mock import Mock, patch

from spsheet_auto import cli, diagnostics
from spsheet_core import access, access_scopes, outcome, permissions, review_style
from spsheet_write.engine import Store as WriteStore
from spsheet_write import engine
from spsheet_write.engine import fingerprint
from spsheet_write.changes import ChangePlan
from test_write import SID
from tk_support import close_on_failure, raise_first, tk_root, widgets


def button(parent, label):
    return next(w for w in widgets(parent) if isinstance(w, ttk.Button) and w.cget("text") == label)


class ManageTest(unittest.TestCase):
    def setUp(self):
        self.store = WriteStore(":memory:")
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
        # Unknown historical reason codes are omitted from the management display.
        old = self.store.create_attempt("book", "write", state="ABORTED_PRE_SEND")
        with self.store.db:
            self.store.db.execute("INSERT INTO attempt_reasons VALUES(?,?)", (old, "precheck"))
        self.assertNotIn("理由", cli.attempt_notes(self.store, old))
        self.assertNotIn("precheck", outcome.REASONS)

    def test_diagnostic_copy_contains_only_minimal_attempt_metadata(self):
        attempt_id = self.store.create_attempt("sensitive-book-id", "sheets_write", state="UNKNOWN",
                                               request_ref="R-" + "a" * 32,
                                               proposal_ref="b" * 64)
        row = self.store.attempt(attempt_id)
        text = cli.diagnostic_text(row, version="0.7.0", platform_name="win32")
        self.assertIn("spsheet-auto 0.7.0", text)
        self.assertIn("state=UNKNOWN", text)
        self.assertNotIn("sensitive-book-id", text)
        self.assertNotIn("R-" + "a" * 32, text)
        self.assertNotIn("b" * 64, text)
        text = cli.diagnostic_text(row, version="0.7.0", platform_name="win32", stage="dispatch", reason="connection")
        self.assertIn("stage=dispatch", text)
        self.assertIn("reason=connection", text)

    def test_proposal_is_found_by_fingerprint_not_by_name(self):
        plan = ChangePlan(SID, "合成", {"sheet_id:4": 4},
                          [{"op": "write", "sheet": "sheet_id:4", "range": "A1", "values": [["x"]]}])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "demo" / "changes").mkdir(parents=True)
            (root / "demo" / "changes" / "draft.json").write_text("{}", encoding="utf-8")
            plan.save(root / "demo" / "changes" / "change.plan.json")
            self.assertEqual(cli.find_proposal(fingerprint(plan), root).name, "change.plan.json")
            self.assertIsNone(cli.find_proposal("0" * 64, root))

    def test_retry_checks_loaded_proposal_before_send(self):
        from spsheet_write import cli as write_cli
        plan = ChangePlan(SID, "合成", {"入力": 4},
                          [{"op": "write", "sheet": "入力", "range": "A1", "values": [["x"]]}])
        with tempfile.TemporaryDirectory() as folder, patch.object(write_cli, "send") as send:
            path = Path(folder) / "proposal.json"
            plan.save(path)
            with self.assertRaises(SystemExit):
                write_cli.main(["retry", str(path)], expected_ref="0" * 64)
            send.assert_not_called()
            write_cli.main(["retry", str(path)], expected_ref=fingerprint(plan))
            send.assert_called_once()
            self.assertTrue(send.call_args.kwargs["retry"])

    def test_recorded_resolution_never_sends_and_sets_retry_or_dedup(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(access, "home", return_value=Path(folder)))
        for applied, state, retry in ((True, "APPLIED", False), (False, "REJECTED_NOT_APPLIED", True)):
            plan = ChangePlan(SID, "合成", {"入力": 4},
                              [{"op": "write", "sheet": "入力", "range": "A1", "values": [[applied]]}])
            digest = self.store.claim(plan)
            attempt_id = self.store.attempt_for(digest)
            self.store.transition_attempt(attempt_id, "PREPARED", "REVIEW")
            self.store.start_send(digest, plan, attempt_id=attempt_id)
            with access.exclusive(Path(folder)), self.assertRaises(access.Busy):
                cli.record_resolution(self.store, attempt_id, "DISPATCHING", applied=False)
            self.assertTrue(self.store.close_attempt(digest, attempt_id, "結果未確認", "UNKNOWN"))
            with self.store.db:
                self.store.db.execute("UPDATE jobs SET status='確認中' WHERE digest=?", (digest,))
            self.assertFalse(cli.record_resolution(self.store, attempt_id, "UNKNOWN", applied=applied))
            self.assertEqual(self.store.attempt(attempt_id)[6], "UNKNOWN")
            with self.store.db:
                self.store.db.execute("UPDATE jobs SET status='結果未確認' WHERE digest=?", (digest,))
            self.assertTrue(cli.record_resolution(self.store, attempt_id, "UNKNOWN", applied=applied))
            row = self.store.attempt(attempt_id)
            self.assertEqual((row[6], cli.retry_offered(row[5], row[6])), (state, retry))
            # A stale state is not overwritten.
            self.assertFalse(cli.record_resolution(self.store, attempt_id, "UNKNOWN", applied=applied))
            self.assertEqual(bool(self.store.claim_retry(plan)), retry)

    def test_partial_resolution_preserves_prior_jobs_and_releases_only_unsent_selection(self):
        from spsheet_write.changes import approval_groups, selected_plan
        plan = ChangePlan(SID, "合成", {"入力": 4}, [
            {"op": "write", "sheet": "入力", "range": cell, "group": cell, "values": [[1]]}
            for cell in ("A1", "C3")])
        chosen = selected_plan(plan, approval_groups(plan), [True, False])
        original = self.store.claim(plan)
        digest = original
        for applied in (False, True):
            attempt = self.store.attempt_for(digest)
            self.store.transition_attempt(attempt, "PREPARED", "REVIEW")
            self.store.start_send(digest, chosen, attempt_id=attempt, total_count=2,
                                  retry_of=original if applied else None)
            self.assertTrue(self.store.resolve_write(attempt, "DISPATCHING", applied=applied))
            self.assertEqual(self.store.attempt_for(original), attempt)
            digest = self.store.claim_retry(plan)
            self.assertEqual(bool(digest), not applied)
        self.assertIsNone(self.store.claim(chosen))
        self.assertEqual(self.store.db.execute("SELECT status FROM jobs WHERE digest=?",
                                               (original,)).fetchone(), ("未適用を確認",))

    def test_read_only_comparison_checks_identity_and_selected_operations(self):
        plan = ChangePlan(SID, "合成比較", {"sheet_id:4": 4}, [
            {"op": "write", "sheet": "sheet_id:4", "range": "B2:C2", "values": [["合成", {"formula": "=1+1"}]]},
            {"op": "format", "sheet": "sheet_id:4", "range": "B2:C2", "style": {"bold": True}},
        ])
        ref = fingerprint(plan)
        attempt_id = self.store.create_attempt(SID, "sheets_write", proposal_ref=ref, state="UNKNOWN",
                                               selected_count=2)
        self.store.db.execute("INSERT INTO reservation_owners VALUES(?,?,?,?)",
                              ("reservation-digest", attempt_id, ref, json.dumps(engine.selected_op_ids(plan))))
        response = {"spreadsheetId": SID, "sheets": [{"properties": {
            "sheetId": 4, "title": "明細", "sheetType": "GRID"}, "data": [{
                "startRow": 1, "startColumn": 1, "rowData": [{"values": [
                    {"userEnteredValue": {"stringValue": "合成"}},
                    {"userEnteredValue": {"formulaValue": "=1+1"}},
                ]}],
            }]}]}
        metadata = {"spreadsheetId": SID, "sheets": [{"properties": {
            "sheetId": 4, "title": "明細", "sheetType": "GRID"}}]}
        with patch("spsheet_write.changes.observe", side_effect=[metadata, response, metadata, response]) as observe:
            result = cli.compare_unresolved_write(self.store, attempt_id, plan, object())
        self.assertEqual(result, [(1, "B2:C2", "現在値と提案値が一致"), (2, "対象外の操作", "判定不能")])
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(observe.call_args.kwargs["ranges"], ["'明細'!B2:C2"])
        self.assertEqual(observe.call_args.kwargs["cell_fields"], "userEnteredValue")
        different = {"spreadsheetId": SID, "sheets": [{"properties": {
            "sheetId": 4, "title": "明細", "sheetType": "GRID"}, "data": [{
                "startRow": 1, "startColumn": 1, "rowData": [{"values": [
                    {"userEnteredValue": {"stringValue": "別"}},
                    {"userEnteredValue": {"formulaValue": "=1+1"}},
                ]}],
            }]}]}
        with patch("spsheet_write.changes.observe", side_effect=[metadata, different]):
            self.assertEqual(cli.compare_unresolved_write(self.store, attempt_id, plan, object())[0][2],
                             "現在値と提案値が異なる")
        with patch("spsheet_write.changes.observe", side_effect=[metadata, OSError]):
            self.assertEqual(cli.compare_unresolved_write(self.store, attempt_id, plan, object())[0][2],
                             "判定不能（取得失敗）")
        bad = ChangePlan(SID, "変更済み", plan.tabs, [plan.changes[0] | {"values": [["別", {"formula": "=1+1"}]]}, plan.changes[1]])
        reader = Mock()
        with self.assertRaises(ValueError):
            cli.compare_unresolved_write(self.store, attempt_id, bad, reader)
        reader.assert_not_called()

    def test_read_only_comparison_accepts_original_reservation_and_exact_subset(self):
        plan = ChangePlan(SID, "合成比較", {"sheet_id:4": 4}, [
            {"op": "format", "sheet": "sheet_id:4", "range": "B2", "style": {"bold": True}},
            {"op": "validation", "sheet": "sheet_id:4", "range": "B2", "choices": ["合成"]},
        ])
        ref = fingerprint(plan)
        attempt_id = self.store.create_attempt(SID, "sheets_write", proposal_ref=fingerprint(ChangePlan(SID, plan.purpose, plan.tabs, [plan.changes[1]])),
                                               state="UNKNOWN", selected_count=1)
        self.store.db.executemany("INSERT INTO reservation_owners VALUES(?,?,?,?)",
                                  [("whole", attempt_id, ref, '["0","1"]'), ("chosen", attempt_id, ref, '["1"]')])
        http = Mock()
        self.assertEqual(cli.compare_unresolved_write(self.store, attempt_id, plan, http),
                         [(2, "対象外の操作", "判定不能")])
        self.store.db.execute("INSERT INTO reservation_owners VALUES(?,?,?,?)",
                              ("ambiguous", attempt_id, ref, '["0"]'))
        http.reset_mock()
        with self.assertRaises(ValueError):
            cli.compare_unresolved_write(self.store, attempt_id, plan, http)
        http.assert_not_called()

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
            self.assertEqual(run.call_args.kwargs, {"store_class": WriteStore, "manage": True})
            self.assertEqual(callback(self.store), 0)
            dashboard.assert_called_once_with(self.store)
        with patch("spsheet_auto.server.start", return_value=0) as start:
            self.assertEqual(cli.main(["start"]), 0)
            start.assert_called_once_with()

    def test_dashboard_restores_only_the_selected_veto(self):
        root = tk_root()
        self.addCleanup(root.destroy)
        book = "synthetic-book"
        digest = "c" * 64
        self.store.register_book(book, "合成台帳")
        self.store.create_attempt(book, "sheets_write", proposal_ref=digest, state="DECLINED")
        self.store.db.execute("INSERT INTO write_vetoes VALUES(?,?,?)", (book, digest, 1))
        self.store.reject_read(book, "structure")

        def mainloop(window):
            notebook = next(w for w in widgets(window) if isinstance(w, ttk.Notebook))
            notebook.select(1)
            window.update()
            history = next(w for w in widgets(window) if isinstance(w, ttk.Treeview)
                           and "reference" in w.cget("columns"))
            history.selection_set(history.get_children()[0])
            window.update()
            button(window, "却下を解除").invoke()
            dialog = next(w for w in window.winfo_children()
                          if isinstance(w, tk.Toplevel) and w.title() == "却下の解除")
            labels_text = [w.cget("text") for w in widgets(dialog) if isinstance(w, ttk.Label)]
            self.assertTrue(any("取得や変更案" in text for text in labels_text))
            tree = next(w for w in widgets(dialog) if isinstance(w, ttk.Treeview))
            self.assertEqual(tree.heading("digest", "text"), "却下した項目")
            tree.selection_set("read:structure")
            with patch("tkinter.messagebox.askyesno", return_value=True) as ask_read:
                button(dialog, "選択した却下を解除").invoke()
            self.assertIn("再依頼", ask_read.call_args.args[1])
            tree.selection_set(digest)
            with patch("tkinter.messagebox.askyesno", return_value=True) as ask_write:
                button(dialog, "選択した却下を解除").invoke()
            self.assertIn("再送", ask_write.call_args.args[1])
            self.assertEqual(self.store.list_vetoes(book), [])
            window.destroy()

        with patch.object(tk.Tk, "mainloop", mainloop):
            cli.dashboard(self.store, auto_fetch=False)

    def test_review_again_is_human_selected_and_goes_through_retry_confirmation(self):
        root = tk_root()
        self.addCleanup(root.destroy)
        book = "synthetic-book"
        self.store.register_book(book, "合成台帳")
        attempt_id = self.store.create_attempt(book, "sheets_write", proposal_ref="d" * 64, state="DECLINED")

        def mainloop(window):
            notebook = next(w for w in widgets(window) if isinstance(w, ttk.Notebook))
            notebook.select(1)
            window.update()
            history = next(w for w in widgets(window) if isinstance(w, ttk.Treeview)
                           and "reference" in w.cget("columns"))
            iid = next(i for i in history.get_children() if history.item(i, "values")[5] == book)
            history.selection_set(iid)
            window.update()
            self.assertTrue(button(window, "変更案を人が再確認").instate(["!disabled"]))
            path = Path("synthetic/proposal.json")
            with patch.object(cli, "find_proposal", return_value=path), \
                 patch("spsheet_write.cli.main", return_value=0) as retry:
                button(window, "変更案を人が再確認").invoke()
                retry.assert_called_once_with(["retry", str(path)], expected_ref="d" * 64)

            def refuse(_argv, *, expected_ref):
                # The nested review owns input; argparse refusal must not end the dashboard.
                self.assertEqual(window.state(), "withdrawn")
                raise SystemExit(2)

            iid = next(i for i in history.get_children() if history.item(i, "values")[5] == book)
            history.selection_set(iid)  # The history reloads after each retry.
            window.update()
            with patch("tkinter.filedialog.askopenfilename", return_value="C:/synthetic/missing.json"), \
                 patch("spsheet_write.cli.main", side_effect=refuse) as retry:
                button(window, "変更案を人が再確認").invoke()
                retry.assert_called_once()
            self.assertNotEqual(window.state(), "withdrawn")
            window.destroy()

        with patch.object(tk.Tk, "mainloop", mainloop):
            cli.dashboard(self.store, auto_fetch=False)

    def test_retry_is_offered_only_for_unsent_sheets_and_gas_outcomes(self):
        for state in ("DECLINED", "ABORTED_PRE_SEND", "REVIEW"):
            for action in ("sheets_write", "gas"):
                self.assertTrue(cli.retry_offered(action, state), (action, state))
        self.assertTrue(cli.retry_offered("sheets_write", "REJECTED_NOT_APPLIED"))
        for state in ("APPLIED", "UNKNOWN", "DISPATCHING", "HISTORY_PENDING", "EXPORTED"):
            self.assertFalse(cli.retry_offered("sheets_write", state), state)
            self.assertFalse(cli.retry_offered("gas", state), state)
        self.assertFalse(cli.retry_offered("read", "DECLINED"))
        self.assertFalse(cli.retry_offered("release", "READY"))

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

    def test_scope_change_requires_confirmation_and_cancel_discards_it(self):
        root = tk_root()
        self.addCleanup(root.destroy)
        review_style.configure(root)
        root.update()

        def wait_window(_parent, window):
            window.update()
            if not window.winfo_viewable():
                window.wait_visibility()
            if window.title() == "範囲ごとの許可":
                # Auto-load fetches tab names on open without requiring a manual button click.
                import time
                load = button(window, "タブ名を取得")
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
                entry.insert(0, "B1:D1")
                button(window, "見出し範囲を追加").invoke()
                button(window, "このタブへの追記を許可").invoke()
                tree = next(w for w in widgets(window) if isinstance(w, ttk.Treeview))
                self.assertIn("受付", tree.item(tree.get_children()[0], "values")[1])
                tree.selection_set(*tree.get_children())
                button(window, "選択した許可を削除").invoke()
                self.assertEqual(tree.get_children(), ())
                button(window, "見出し範囲を追加").invoke()
                button(window, "このタブへの追記を許可").invoke()
                button(window, "保存").invoke()
            else:
                button(window, "見出し・追記の範囲を設定").invoke()
                button(window, "設定を確認").invoke()
                button(window, "キャンセル").invoke()

        with patch.object(access_scopes, "fetch_tabs", return_value=[
                {"id": 21, "name": "受付", "rows": 10, "columns": 8}]), \
             patch.object(tk.Misc, "wait_window", wait_window), \
             patch("tkinter.messagebox.askyesno", return_value=False) as confirm:
            result = permissions.permissions(root, "synthetic-id", {}, store=self.store)
        self.assertEqual(result, {})
        confirm.assert_called_once()
        confirmation_text = confirm.call_args.args[1]
        self.assertIn("B1:D1", confirmation_text)
        self.assertEqual(confirmation_text.count("受付（タブID 21）"), 2)
        self.assertFalse(self.store.headers("synthetic-id") or self.store.append_ids("synthetic-id"))

    def test_header_and_append_cannot_be_granted_without_scope_store(self):
        root = tk_root()
        self.addCleanup(root.destroy)
        review_style.configure(root)

        def close(_parent, window):
            choices = [w for w in widgets(window) if isinstance(w, ttk.Combobox)]
            order = list(permissions.LABELS)
            for action in ("header", "append", "gas"):
                self.assertNotIn("許可", choices[order.index(action)].cget("values"))
            button(window, "キャンセル").invoke()

        with patch.object(tk.Misc, "wait_window", close):
            result = permissions.permissions(root, "synthetic-id", {}, store=None)
        self.assertEqual(result, {})

    def test_dashboard_toggles_global_pause_and_closes(self):
        tk_root().destroy()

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

        errors = []

        def mainloop(root):
            # The draft dialogs below run a real wait_window; a failed scripted click must close it.
            close_on_failure(root, errors)
            root.geometry("{}x{}".format(*root.minsize()))
            root.update()
            notebook = next(w for w in widgets(root) if isinstance(w, ttk.Notebook))
            # Footer and active tab buttons must be mapped and wide enough at minimum size.
            for label in ("自動実行を一時停止", "最新の状態に更新", "閉じる", "追加して開く", "変更を保存"):
                btn = button(root, label)
                self.assertTrue(btn.winfo_ismapped(), label)
                self.assertGreaterEqual(btn.winfo_width(), btn.winfo_reqwidth(), label)
            # Register a new spreadsheet by URL and edit its disclosure limit & auto default inline.
            new_id = "1NewSyntheticBookId0123456789abcdefgh"
            active_tab = root.nametowidget(notebook.select())
            add_entry = next(w for w in widgets(active_tab) if isinstance(w, ttk.Entry) and not isinstance(w, ttk.Combobox))
            add_entry.insert(0, f"https://docs.google.com/spreadsheets/d/{new_id}/edit")
            button(root, "追加して開く").invoke()
            root.update()
            self.assertIn(new_id, cli.managed_books(self.store))
            # Switch to independent History tab and verify its button is mapped.
            notebook.select(1)
            root.update()
            hist_btn = button(root, "選択したファイルの権限を開く")
            self.assertTrue(hist_btn.winfo_ismapped())
            for label in ("照合番号をコピー", "試行の詳細", "診断情報をコピー", "IDをコピー",
                          "シートを開く", "変更案を人が再確認", "現在値と提案を照合", "却下を解除"):
                control = button(root, label)
                self.assertTrue(control.winfo_ismapped(), label)
                self.assertGreaterEqual(control.winfo_width(), control.winfo_reqwidth(), label)
            table = next(w for w in widgets(root) if isinstance(w, ttk.Treeview)
                         and "reference" in w.cget("columns"))
            self.assertFalse(any(table.item(i, "values")[1] == "適用済み" for i in table.get_children()))
            applied_ref = "e" * 64
            self.store.create_attempt("synthetic-id", "sheets_write", proposal_ref=applied_ref, state="APPLIED")
            self.enterContext(patch.object(root, "clipboard_clear"))
            copied = self.enterContext(patch.object(root, "clipboard_append"))
            hist_filter = next(w for w in widgets(root) if isinstance(w, ttk.Entry) and w.cget("width") == 28)
            for reference, label in ((proposal_ref, "結果未確認"), (applied_ref, "適用済み")):
                hist_filter.insert(0, reference.upper())
                root.update()
                matches = table.get_children()
                self.assertEqual([table.item(i, "values")[1] for i in matches], [label])
                table.selection_set(matches[0])
                root.update()
                button(root, "照合番号をコピー").invoke()
                copied.assert_called_with(reference)
                hist_filter.delete(0, "end")
                root.update()
            # Redrawing the list clears the selection, so row actions must be disabled too.
            for label in ("試行の詳細", "照合番号をコピー", "選択したファイルの権限を開く"):
                self.assertTrue(button(root, label).instate(["disabled"]), label)
            for label, expected in (
                ("結果未確認", ("UNKNOWN", "再送せず", "未選択", "1件")),
                ("公開済み", ("data/structure-20261215-123456-123456.json", "公開の記録", "CONFIRMED", "d" * 64)),
            ):
                table.selection_set(next(i for i in table.get_children() if label in table.item(i, "values")))
                root.update()
                with patch("tkinter.messagebox.showinfo") as detail:
                    button(root, "試行の詳細").invoke()
                    detail.assert_called_once()
                    for text in expected:
                        self.assertIn(text, detail.call_args.args[1])
                    if label == "結果未確認":
                        self.assertNotIn("公開の記録", detail.call_args.args[1])
                        button(root, "照合番号をコピー").invoke()
                        copied.assert_called_with(request_ref)
            table.selection_set(next(i for i in table.get_children() if "結果未確認" in table.item(i, "values")))
            root.update()
            with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as copied_id, \
                 patch.object(cli.webbrowser, "open") as open_url:
                button(root, "IDをコピー").invoke()
                copied_id.assert_called_with("synthetic-id")
                button(root, "シートを開く").invoke()
                open_url.assert_called_with("https://docs.google.com/spreadsheets/d/synthetic-id/edit")
            with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as copied_diag:
                button(root, "診断情報をコピー").invoke()
                diagnostic = copied_diag.call_args.args[0]
                self.assertIn("state=UNKNOWN", diagnostic)
                self.assertNotIn("synthetic-id", diagnostic)
            notebook.select(0)
            root.update()
            control = button(root, "自動実行を一時停止")
            cells = next(w for w in widgets(root) if isinstance(w, ttk.Combobox)
                         and tuple(w.cget("values")) == ("確認", "禁止"))
            cells.set("禁止")
            cells.event_generate("<<ComboboxSelected>>")
            root.update()

            def choose_draft(label):
                dialog = next(w for w in root.winfo_children()
                              if isinstance(w, tk.Toplevel) and w.title() == "未保存の変更")
                button(dialog, label).invoke()

            root.after(20, lambda: choose_draft("編集に戻る"))
            with patch("tkinter.messagebox.askyesno", return_value=True) as confirm_pause:
                control.invoke()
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
                control.invoke()
                self.assertEqual(observed_before_pause, [("禁止", 0)])
                confirm_pause.assert_called_once()
            self.assertTrue(self.store.paused())
            control = button(root, "自動実行を再開")
            self.assertTrue(control.instate(["!disabled"]))
            # Touched then restored, unchanged, then both actual state transitions.
            for edits in (("確認", "禁止"), ("禁止",), ("確認",), ("禁止",)):
                paused = self.store.paused()
                cells = next(w for w in widgets(root) if isinstance(w, ttk.Combobox)
                             and tuple(w.cget("values")) == ("確認", "禁止"))
                for mode in edits:
                    cells.set(mode)
                    cells.event_generate("<<ComboboxSelected>>")
                root.update()
                with patch.object(tk.Toplevel, "wait_window", side_effect=lambda: choose_draft("保存")) as prompt:
                    control.invoke()
                    prompt.assert_called_once()
                root.update()
                self.assertEqual(self.store.paused(), not paused)
                self.assertEqual(control.cget("text"), "自動実行を一時停止" if paused else "自動実行を再開")
                self.assertEqual(self.store.mode(new_id, "cells"), edits[-1])
            button(root, "閉じる").invoke()

        with patch.object(access_scopes, "fetch_book_info", return_value=("合成ブック", [
                {"id": 0, "name": "明細", "rows": 50, "columns": 10}])), \
             patch.object(tk.Tk, "mainloop", mainloop), \
             patch("tkinter.messagebox.askyesno", return_value=True):
            try:
                cli.dashboard(self.store)
            finally:
                raise_first(errors)
        self.assertTrue(self.store.paused())

    def test_environment_check_summary_reports_status_guidance_and_boundary(self):
        ok_badge, ok_report, ok_state = cli.environment_check_summary([
            ("作業フォルダ", True, "unused-guidance"),
            ("確認画面", True, "unused-tk-guidance"),
        ])
        self.assertTrue(ok_state)
        self.assertEqual(ok_badge, "環境: OK（2/2）")
        self.assertIn("OK　作業フォルダ", ok_report)
        self.assertNotIn("unused-guidance", ok_report)
        self.assertIn("鍵，ユーザー設定，許可履歴，実シートへの接続は検査していません．", ok_report)

        warn_badge, warn_report, warn_state = cli.environment_check_summary([
            ("作業フォルダ", True, "unused-guidance"),
            ("実行前フックの保護対象", False, "保護対象を確認してください．"),
        ])
        self.assertFalse(warn_state)
        self.assertEqual(warn_badge, "環境: 要対応 1件（1/2）")
        self.assertIn("要対応　実行前フックの保護対象", warn_report)
        self.assertIn("保護対象を確認してください．", warn_report)
        self.assertIn("鍵，ユーザー設定，許可履歴，実シートへの接続は検査していません．", warn_report)

        empty_badge, empty_report, empty_state = cli.environment_check_summary([])
        self.assertFalse(empty_state)
        self.assertIn("確認項目なし", empty_badge)
        self.assertIn("実シートへの接続は検査していません", empty_report)

    def test_run_local_environment_checks_probes_active_root_without_nested_tk(self):
        fake_root = Mock()
        fake_root.winfo_exists.return_value = True
        with patch("tkinter.Tk", side_effect=AssertionError("nested Tk root must not be created")), \
             patch.object(diagnostics.protection, "warning", return_value=None):
            rows = cli.run_local_environment_checks(
                fake_root,
                checks_fn=lambda *, tk: diagnostics.checks(
                    python_version=(3, 14), find_spec=lambda _: object(), tk=tk,
                ),
            )
        gui_row = next(row for row in rows if row[0] == "確認画面")
        self.assertTrue(gui_row[1])
        fake_root.winfo_exists.assert_called_once_with()
        fake_root.update_idletasks.assert_called_once_with()
        fake_root.destroy.assert_not_called()

        closed_root = Mock()
        closed_root.winfo_exists.return_value = False
        with patch.object(diagnostics.protection, "warning", return_value=None):
            closed_rows = cli.run_local_environment_checks(
                closed_root,
                checks_fn=lambda *, tk: diagnostics.checks(
                    python_version=(3, 14), find_spec=lambda _: object(), tk=tk,
                ),
            )
        self.assertFalse(next(row for row in closed_rows if row[0] == "確認画面")[1])

    def test_dashboard_runs_local_environment_check_on_demand_and_handles_failures(self):
        tk_root().destroy()
        with tempfile.TemporaryDirectory(prefix="spsheet-manage-env-") as tmp:
            temp_path = Path(tmp)
            store = WriteStore(temp_path / "history.sqlite")
            try:
                store.register_book("synthetic-env-book", "合成 環境台帳")

                ok_rows = [
                    ("作業フォルダ", True, "リポジトリのルートでコマンドを実行してください．"),
                    ("Python 3.14 以降", True, "uv sync --locked を実行してから uv run を使ってください．"),
                    ("spsheet共通パッケージ", True, "uv sync --locked を実行してください．"),
                    ("Google Sheets接続ライブラリ", True, "uv sync --locked を実行してください．"),
                    ("確認画面", True, "Tkを確認してください．"),
                    ("実行前フックの保護対象", True, "保護対象を確認してください．"),
                ]
                warn_rows = ok_rows[:-1] + [
                    ("実行前フックの保護対象", False, "保護対象を確認してください．"),
                ]
                checks_mock = Mock(side_effect=[ok_rows, warn_rows, RuntimeError("private-canary")])

                def mainloop(window):
                    window.geometry("{}x{}".format(*window.minsize()))
                    window.update()
                    checks_mock.assert_not_called()
                    trigger = button(window, "動作環境を確認")
                    self.assertTrue(trigger.winfo_ismapped())
                    self.assertGreaterEqual(trigger.winfo_width(), trigger.winfo_reqwidth())

                    with patch("tkinter.messagebox.showinfo") as info:
                        trigger.invoke()
                        window.update()
                    self.assertEqual(checks_mock.call_count, 1)
                    self.assertIn("tk", checks_mock.call_args.kwargs)
                    info.assert_called_once()
                    self.assertIn("すべてOK（6/6）", info.call_args.args[1])
                    self.assertIn("実シートへの接続は検査していません", info.call_args.args[1])
                    status_label = next(
                        w for w in widgets(window)
                        if isinstance(w, ttk.Label) and w.cget("text") == "環境: OK（6/6）"
                    )
                    self.assertTrue(status_label.winfo_ismapped())
                    self.assertGreaterEqual(status_label.winfo_width(), status_label.winfo_reqwidth())

                    with patch("tkinter.messagebox.showinfo") as info:
                        trigger.invoke()
                        window.update()
                    info.assert_called_once()
                    self.assertIn("要対応　実行前フックの保護対象", info.call_args.args[1])
                    self.assertIn("保護対象を確認してください．", info.call_args.args[1])
                    self.assertEqual(status_label.cget("text"), "環境: 要対応 1件（5/6）")
                    self.assertGreaterEqual(status_label.winfo_width(), status_label.winfo_reqwidth())
                    self.assertGreaterEqual(trigger.winfo_width(), trigger.winfo_reqwidth())

                    with patch("tkinter.messagebox.showerror") as err:
                        trigger.invoke()
                        window.update()
                    err.assert_called_once()
                    self.assertNotIn("private-canary", err.call_args.args[1])
                    self.assertEqual(status_label.cget("text"), "環境: 確認失敗")
                    window.destroy()

                with chdir(temp_path), \
                     patch.object(access, "home", return_value=temp_path / "private"), \
                     patch.object(diagnostics, "checks", checks_mock), \
                     patch.object(tk.Tk, "mainloop", mainloop):
                    cli.dashboard(store, auto_fetch=False)
            finally:
                store.db.close()

    def test_scrollable_frame_wheel_dispatch_and_destroy_are_safe(self):
        from spsheet_core import review_style as ui

        root = tk_root()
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

    def test_declined_veto_reason_and_history_status_display(self):
        from spsheet_core import outcome

        self.assertEqual(outcome.REASONS["vetoed"], "却下された操作または取得が含まれています")
        self.assertEqual(cli.attempt_state("DECLINED", "none", "sheets_write"), "見送り")
        self.assertEqual(cli.attempt_state("DECLINED", "none", "sheets_write", "vetoed"), "却下")
        root = tk_root()
        self.addCleanup(root.destroy)
        book = "synthetic-book"
        self.store.register_book(book, "合成台帳")
        vetoed_id = self.store.create_attempt(book, "sheets_write", state="DECLINED")
        self.store.set_attempt_reason(vetoed_id, "vetoed", "review")
        plain_id = self.store.create_attempt(book, "sheets_write", state="DECLINED")

        def mainloop(window):
            notebook = next(w for w in widgets(window) if isinstance(w, ttk.Notebook))
            notebook.select(1)
            window.update()
            history = next(w for w in widgets(window) if isinstance(w, ttk.Treeview)
                           and "reference" in w.cget("columns"))
            rows = {history.item(iid, "values")[3]: history.item(iid, "values")[1]
                    for iid in history.get_children()}
            self.assertEqual(rows[cli._short_id(vetoed_id)], "却下")
            self.assertEqual(rows[cli._short_id(plain_id)], "見送り")
            window.destroy()

        with patch.object(tk.Tk, "mainloop", mainloop):
            cli.dashboard(self.store, auto_fetch=False)


if __name__ == "__main__":
    unittest.main()
