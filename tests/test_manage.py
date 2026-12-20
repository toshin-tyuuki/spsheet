import json
import os
import stat
import tempfile
import time
import tkinter as tk
import unittest
from contextlib import chdir
from pathlib import Path
from tkinter import ttk
from unittest.mock import Mock, patch

from spsheet_auto import cli, diagnostics
from spsheet_core import access, access_scopes, management_reads, outcome, permissions, review_style
from spsheet_write.engine import Store as WriteStore
from spsheet_write import engine
from spsheet_write.engine import fingerprint
from spsheet_write.changes import ChangePlan
from test_write import SID
from tk_support import (find_button, find_named, run_with_driver, select_tab, tk_root, tree_find,
                        tree_row, wait_until, widgets)


class ManageTest(unittest.TestCase):
    def setUp(self):
        self.store = WriteStore(":memory:")
        self.addCleanup(self.store.db.close)

    def test_history_search_filters_all_fields_before_pagination(self):
        self.store.register_book("older-book", "Straße 適用済み")
        with self.store.db:
            for _ in range(101):
                self.store.create_attempt("recent-book", "read", in_transaction=True)
            recent = self.store.create_attempt("recent-book", "sheets_write", state="APPLIED", in_transaction=True)
            old = self.store.create_attempt("older-book", "read", state="PUBLISHED", in_transaction=True)
            self.store.db.execute("UPDATE attempts SET created=0 WHERE attempt_id=?", (old,))
        for query in ("STRASSE", "OLDER-BOOK", old):
            self.assertEqual([row[0] for row in cli.search_history(self.store, query)], [old])
        page = cli.search_history(self.store, "適用済み", status_class="applied", limit=1)
        self.assertEqual([row[0] for row in page], [recent])
        page = cli.search_history(self.store, "適用済み", status_class="applied",
                                  cursor=(page[0][4], page[0][0]), limit=1)
        self.assertEqual([row[0] for row in page], [old])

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
        self.assertIn("共有の結果不明", text)
        self.assertNotIn("共有の記録", text)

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
            {"op": "write", "sheet": "sheet_id:4", "range": "D2", "values": [["別"]]},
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
        second_response = {"spreadsheetId": SID, "sheets": [{"properties": {
            "sheetId": 4, "title": "明細", "sheetType": "GRID"}, "data": [{
                "startRow": 1, "startColumn": 3, "rowData": [{"values": [
                    {"userEnteredValue": {"stringValue": "別"}},
                ]}],
            }]}]}
        with patch("spsheet_write.changes.observe", side_effect=[metadata, response, second_response]) as observe:
            result = cli.compare_unresolved_write(self.store, attempt_id, plan, object())
        self.assertEqual(result, [(1, "B2:C2", "現在値と提案値が一致"), (2, "D2", "現在値と提案値が一致")])
        self.assertEqual(observe.call_count, 3)
        self.assertEqual(observe.call_args_list[1].kwargs["ranges"], ["'明細'!B2:C2"])
        self.assertEqual(observe.call_args_list[1].kwargs["cell_fields"], "userEnteredValue")
        self.assertEqual(observe.call_args_list[2].kwargs["ranges"], ["'明細'!D2"])
        different = {"spreadsheetId": SID, "sheets": [{"properties": {
            "sheetId": 4, "title": "明細", "sheetType": "GRID"}, "data": [{
                "startRow": 1, "startColumn": 1, "rowData": [{"values": [
                    {"userEnteredValue": {"stringValue": "別"}},
                    {"userEnteredValue": {"formulaValue": "=1+1"}},
                ]}],
            }]}]}
        with patch("spsheet_write.changes.observe", side_effect=[metadata, different, second_response]):
            self.assertEqual(cli.compare_unresolved_write(self.store, attempt_id, plan, object())[0][2],
                             "現在値と提案値が異なる")
        with patch("spsheet_write.changes.observe", side_effect=[metadata, OSError, second_response]):
            result = cli.compare_unresolved_write(self.store, attempt_id, plan, object())
            self.assertEqual([row[2] for row in result], ["判定不能（取得失敗）", "現在値と提案値が一致"])
        with patch("spsheet_write.changes.observe", side_effect=OSError) as observe:
            result = cli.compare_unresolved_write(self.store, attempt_id, plan, object())
            self.assertEqual([row[2] for row in result], ["判定不能（取得失敗）"] * 2)
            observe.assert_called_once()
        bad = ChangePlan(SID, "変更済み", plan.tabs, [plan.changes[0] | {"values": [["別", {"formula": "=1+1"}]]}, plan.changes[1]])
        reader = Mock()
        with self.assertRaises(ValueError):
            cli.compare_unresolved_write(self.store, attempt_id, bad, reader)
        reader.assert_not_called()

    def test_compare_preparation_does_not_open_a_google_client(self):
        plan = ChangePlan(SID, "合成比較", {"sheet_id:4": 4}, [
            {"op": "write", "sheet": "sheet_id:4", "range": "B2", "values": [["合成"]]}])
        ref = fingerprint(plan)
        attempt_id = self.store.create_attempt(SID, "sheets_write", proposal_ref=ref, state="UNKNOWN",
                                               selected_count=1)
        self.store.db.execute("INSERT INTO reservation_owners VALUES(?,?,?,?)",
                              ("reservation-digest", attempt_id, ref, json.dumps(engine.selected_op_ids(plan))))
        with patch("spsheet_core.google.reader", side_effect=AssertionError("network must stay in the worker")):
            selected = cli.prepare_unresolved_write(self.store, attempt_id, plan)
        self.assertEqual(selected, (0,))
        factory = Mock()
        self.assertEqual(cli.compare_prepared_write(plan, (), factory), [])
        factory.assert_called_once_with()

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

    def test_management_overview_batches_policy_queries_and_matches_snapshots(self):
        now = int(time.time())
        self.store.update("book-a", {"structure": ("許可", now + 3600), "delete": ("禁止", 0)},
                          disclosure="full", auto_disclosure="full", title="合成表A")
        self.store.update("book-b", {"structure": ("許可", now - 1)}, disclosure="limited")
        self.store.set_paused(True)
        self.store.log("book-c", "取得", "構造")
        statements = []
        self.store.db.set_trace_callback(statements.append)
        try:
            snapshot = management_reads.overview(self.store)
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(len(statements), 4)
        self.assertEqual(snapshot.books, tuple(cli.managed_books(self.store)))
        self.assertEqual(snapshot.titles, {"book-a": "合成表A"})
        self.assertTrue(snapshot.paused)
        for book in snapshot.books:
            expected = self.store.snapshot_policy(book)
            got = snapshot.policies[book]
            self.assertEqual((got.ceiling, got.auto, got.rule_map()),
                             (expected.ceiling, expected.auto, expected.rule_map()))
            self.assertEqual(cli._summary_from_snapshot(book, snapshot.titles.get(book, ""), got),
                             cli._book_summary(self.store, book, snapshot.titles))

    def test_history_search_preloads_vetoed_reasons_without_per_row_queries(self):
        attempts = [self.store.create_attempt("book", "sheets_write", state="DECLINED")
                    for _ in range(20)]
        for attempt in attempts[::2]:
            self.store.set_attempt_reason(attempt, "vetoed", "review")
        statements = []
        self.store.db.set_trace_callback(statements.append)
        try:
            rows = cli.search_history(self.store, "却下")
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(len(rows), 10)
        self.assertEqual(len(statements), 3)

    def test_history_title_updates_keep_existing_rows_and_selection_mapping(self):
        rows = [("att-a", None, None, "book-a"), ("att-b", None, None, "book-b")]
        actions = {"i1": ("att-a", ("att-a",)), "i2": ("att-b", ("att-b",))}
        self.assertEqual(cli.history_title_updates(rows, actions, {"book-b": "合成表B"}),
                         [("i1", "—"), ("i2", "合成表B")])
        self.assertEqual(cli.history_title_updates(rows, actions, {}),
                         [("i1", "—"), ("i2", "—")])

    def test_export_pseudonyms_generates_before_atomic_private_creation(self):
        from spsheet_core import projects
        from spsheet_get import cell_exports

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = root / "workspace"
            workspace.mkdir()
            home = root / "home"
            with patch.object(access, "home", return_value=home), chdir(workspace):
                project = projects.project("demo", create=True)
                cell_exports.project_pseudonyms(project)
                target = root / "names.json"
                cli.save_project_pseudonyms("demo", target)
                payload = json.loads(target.read_text(encoding="utf-8"))
                self.assertEqual(payload["format_version"], 1)
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

                missing = root / "missing.json"
                with self.assertRaises(ValueError):
                    cli.save_project_pseudonyms("../bad", missing)
                self.assertFalse(missing.exists())

                projects.project("plain", create=True)
                failed = root / "failed.json"
                with self.assertRaises(ValueError):
                    cli.save_project_pseudonyms("plain", failed)
                self.assertFalse(failed.exists())

                failed_stage = root / "stage-fail.json"
                with patch.object(projects.os, "fsync", side_effect=OSError("synthetic")):
                    with self.assertRaises(OSError):
                        cli.save_project_pseudonyms("demo", failed_stage)
                self.assertFalse(failed_stage.exists())
                self.assertEqual([p.name for p in root.iterdir() if p.name.startswith(".spsheet-save-")], [])

                existing = root / "existing.json"
                existing.write_bytes(b"keep")
                with self.assertRaises(FileExistsError):
                    cli.save_project_pseudonyms("demo", existing)
                self.assertEqual(existing.read_bytes(), b"keep")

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
            notebook = find_named(window, "dashboard_tabs")
            select_tab(notebook, "tab_history")
            window.update()
            history = find_named(window, "history_table")
            history.selection_set(history.get_children()[0])
            window.update()
            find_button(window, "却下を解除").invoke()
            dialog = find_named(window, "veto_dialog")
            labels_text = [w.cget("text") for w in widgets(dialog) if isinstance(w, ttk.Label)]
            self.assertTrue(any("取得や変更案" in text for text in labels_text))
            tree = next(w for w in widgets(dialog) if isinstance(w, ttk.Treeview))
            self.assertEqual(tree.heading("digest", "text"), "却下した項目")
            tree.selection_set("read:structure")
            with patch("tkinter.messagebox.askyesno", return_value=True) as ask_read:
                find_button(dialog, "選択した却下を解除").invoke()
            self.assertIn("再依頼", ask_read.call_args.args[1])
            tree.selection_set(digest)
            with patch("tkinter.messagebox.askyesno", return_value=True) as ask_write:
                find_button(dialog, "選択した却下を解除").invoke()
            self.assertIn("再送", ask_write.call_args.args[1])
            self.assertEqual(self.store.list_vetoes(book), [])
            window.destroy()

        run_with_driver(mainloop, lambda: cli.dashboard(self.store, auto_fetch=False))

    def test_review_again_is_human_selected_and_goes_through_retry_confirmation(self):
        root = tk_root()
        self.addCleanup(root.destroy)
        book = "synthetic-book"
        self.store.register_book(book, "合成台帳")
        attempt_id = self.store.create_attempt(book, "sheets_write", proposal_ref="d" * 64, state="DECLINED")

        def mainloop(window):
            notebook = find_named(window, "dashboard_tabs")
            select_tab(notebook, "tab_history")
            window.update()
            history = find_named(window, "history_table")
            iid = tree_find(history, "id", book)
            history.selection_set(iid)
            window.update()
            self.assertTrue(find_button(window, "変更案を人が再確認").instate(["!disabled"]))
            path = Path("synthetic/proposal.json")
            with patch.object(cli, "find_proposal", return_value=path), \
                 patch("spsheet_write.cli.main", return_value=0) as retry:
                find_button(window, "変更案を人が再確認").invoke()
                retry.assert_called_once_with(["retry", str(path)], expected_ref="d" * 64)

            def refuse(_argv, *, expected_ref):
                # The nested review owns input; argparse refusal must not end the dashboard.
                self.assertEqual(window.state(), "withdrawn")
                raise SystemExit(2)

            iid = tree_find(history, "id", book)
            history.selection_set(iid)  # The history reloads after each retry.
            window.update()
            with patch("tkinter.filedialog.askopenfilename", return_value="C:/synthetic/missing.json"), \
                 patch("spsheet_write.cli.main", side_effect=refuse) as retry:
                find_button(window, "変更案を人が再確認").invoke()
                retry.assert_called_once()
            self.assertNotEqual(window.state(), "withdrawn")
            window.destroy()

        run_with_driver(mainloop, lambda: cli.dashboard(self.store, auto_fetch=False))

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
            if window.winfo_name() == "scope_dialog":
                # Auto-load fetches tab names on open without requiring a manual button click.
                load = find_named(window, "scope_load")
                tab_choice = find_named(window, "scope_tab")
                wait_until(window, lambda: not load.instate(["disabled"]) and bool(tab_choice.get()))
                self.assertFalse(load.instate(["disabled"]))
                window.update_idletasks()
                self.assertLessEqual(window.winfo_width(), 700)
                self.assertLessEqual(window.winfo_height(), 560)
                for control in widgets(window):
                    if isinstance(control, ttk.Button):
                        self.assertTrue(control.winfo_ismapped(), control.cget("text"))
                entry = find_named(window, "scope_range")
                self.assertEqual(entry.get(), "")
                entry.insert(0, "B1:D1")
                find_button(window, "見出し範囲を追加").invoke()
                find_button(window, "このタブへの追記を許可").invoke()
                tree = find_named(window, "scope_tree")
                self.assertIn("受付", tree_row(tree, tree.get_children()[0])["target"])
                tree.selection_set(*tree.get_children())
                find_button(window, "選択した許可を削除").invoke()
                self.assertEqual(tree.get_children(), ())
                find_button(window, "見出し範囲を追加").invoke()
                find_button(window, "このタブへの追記を許可").invoke()
                find_button(window, "保存").invoke()
            else:
                find_button(window, "取得・追記できる範囲を設定").invoke()
                find_button(window, "設定を確認").invoke()
                find_button(window, "キャンセル").invoke()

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
            for action in ("header", "append", "gas"):
                self.assertNotIn("許可", find_named(window, f"rule_{action}").cget("values"))
            find_button(window, "キャンセル").invoke()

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

        def mainloop(root):
            root.geometry("{}x{}".format(*root.minsize()))
            root.update()
            notebook = find_named(root, "dashboard_tabs")
            # Footer and active tab buttons must be mapped and wide enough at minimum size.
            for label in ("自動実行を一時停止", "最新の状態に更新", "閉じる", "追加して開く", "変更を保存"):
                btn = find_button(root, label)
                self.assertTrue(btn.winfo_ismapped(), label)
                self.assertGreaterEqual(btn.winfo_width(), btn.winfo_reqwidth(), label)
            # Register a new spreadsheet by URL and edit its disclosure limit & auto default inline.
            new_id = "1NewSyntheticBookId0123456789abcdefgh"
            add_entry = find_named(root, "add_entry")
            add_entry.insert(0, f"https://docs.google.com/spreadsheets/d/{new_id}/edit")
            find_button(root, "追加して開く").invoke()
            root.update()
            self.assertIn(new_id, cli.managed_books(self.store))
            # Switch to independent History tab and verify its button is mapped.
            select_tab(notebook, "tab_history")
            root.update()
            hist_btn = find_button(root, "選択したファイルの権限を開く")
            self.assertTrue(hist_btn.winfo_ismapped())
            for label in ("依頼番号をコピー", "依頼の詳細", "診断情報をコピー", "IDをコピー",
                          "シートを開く", "変更案を人が再確認", "現在値と提案を照合", "却下を解除"):
                control = find_button(root, label)
                self.assertTrue(control.winfo_ismapped(), label)
                self.assertGreaterEqual(control.winfo_width(), control.winfo_reqwidth(), label)
            table = find_named(root, "history_table")
            self.assertFalse(any(tree_row(table, i)["status"] == "適用済み" for i in table.get_children()))
            applied_ref = "e" * 64
            self.store.create_attempt("synthetic-id", "sheets_write", proposal_ref=applied_ref, state="APPLIED")
            self.enterContext(patch.object(root, "clipboard_clear"))
            copied = self.enterContext(patch.object(root, "clipboard_append"))
            hist_filter = find_named(root, "history_filter")
            for reference, label in ((proposal_ref, "結果不明"), (applied_ref, "適用済み")):
                hist_filter.insert(0, reference.upper())
                root.update()
                matches = table.get_children()
                self.assertEqual([tree_row(table, i)["status"] for i in matches], [label])
                table.selection_set(matches[0])
                root.update()
                find_button(root, "依頼番号をコピー").invoke()
                copied.assert_called_with(reference)
                hist_filter.delete(0, "end")
                root.update()
            # Redrawing the list clears the selection, so row actions must be disabled too.
            for label in ("依頼の詳細", "依頼番号をコピー", "選択したファイルの権限を開く"):
                self.assertTrue(find_button(root, label).instate(["disabled"]), label)
            for label, expected in (
                ("結果不明", ("UNKNOWN", "再送せず", "未選択", "1件")),
                ("共有済み", ("data/structure-20261215-123456-123456.json", "共有の記録", "CONFIRMED", "d" * 64)),
            ):
                table.selection_set(tree_find(table, "status", label))
                root.update()
                with patch("tkinter.messagebox.showinfo") as detail:
                    find_button(root, "依頼の詳細").invoke()
                    detail.assert_called_once()
                    for text in expected:
                        self.assertIn(text, detail.call_args.args[1])
                    if label == "結果不明":
                        self.assertNotIn("共有の記録", detail.call_args.args[1])
                        find_button(root, "依頼番号をコピー").invoke()
                        copied.assert_called_with(request_ref)
            table.selection_set(tree_find(table, "status", "結果不明"))
            root.update()
            with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as copied_id, \
                 patch.object(cli.webbrowser, "open") as open_url:
                find_button(root, "IDをコピー").invoke()
                copied_id.assert_called_with("synthetic-id")
                find_button(root, "シートを開く").invoke()
                open_url.assert_called_with("https://docs.google.com/spreadsheets/d/synthetic-id/edit")
            with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as copied_diag:
                find_button(root, "診断情報をコピー").invoke()
                diagnostic = copied_diag.call_args.args[0]
                self.assertIn("state=UNKNOWN", diagnostic)
                self.assertNotIn("synthetic-id", diagnostic)
            select_tab(notebook, "tab_permissions")
            root.update()
            control = find_button(root, "自動実行を一時停止")
            cells = find_named(root, "rule_cells")
            cells.set("禁止")
            cells.event_generate("<<ComboboxSelected>>")
            root.update()

            def choose_draft(label):
                dialog = find_named(root, "unsaved_dialog")
                find_button(dialog, label).invoke()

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
            control = find_button(root, "自動実行を再開")
            self.assertTrue(control.instate(["!disabled"]))
            # Touched then restored, unchanged, then both actual state transitions.
            for edits in (("確認", "禁止"), ("禁止",), ("確認",), ("禁止",)):
                paused = self.store.paused()
                cells = find_named(root, "rule_cells")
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
            find_button(root, "閉じる").invoke()

        with patch.object(access_scopes, "fetch_book_info", return_value=("合成ブック", [
                {"id": 0, "name": "明細", "rows": 50, "columns": 10}])), \
             patch("tkinter.messagebox.askyesno", return_value=True):
            run_with_driver(mainloop, lambda: cli.dashboard(self.store))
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
                    trigger = find_button(window, "動作環境を確認")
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
                    status_label = find_named(window, "env_status")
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
                     patch.object(diagnostics, "checks", checks_mock):
                    run_with_driver(mainloop, lambda: cli.dashboard(store, auto_fetch=False))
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
            notebook = find_named(window, "dashboard_tabs")
            select_tab(notebook, "tab_history")
            window.update()
            history = find_named(window, "history_table")
            rows = {}
            for iid in history.get_children():
                row = tree_row(history, iid)
                rows[row["reference"]] = row["status"]
            self.assertEqual(rows[cli._short_id(vetoed_id)], "却下")
            self.assertEqual(rows[cli._short_id(plain_id)], "見送り")
            window.destroy()

        run_with_driver(mainloop, lambda: cli.dashboard(self.store, auto_fetch=False))


if __name__ == "__main__":
    unittest.main()
