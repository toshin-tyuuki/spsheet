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

from spsheet_auto import cli, dashboard_data, diagnostics
from spsheet_core import access, access_scopes, management_reads, outcome, permissions, review_style
from spsheet_write.engine import Store as WriteStore
from spsheet_write import engine
from spsheet_write.engine import fingerprint
from spsheet_write.changes import ChangePlan
from test_write import SID
from tk_support import (find_button, find_named, run_with_driver, select_tab, tk_root, tree_find,
                        tree_row, wait_until, widgets)


def compare_unresolved_write(store, attempt_id, plan, http):
    """The two steps the management screen runs: verify the selection, then compare."""
    selected = dashboard_data.prepare_unresolved_write(store, attempt_id, plan)
    return dashboard_data.compare_prepared_write(plan, selected, http,
                                                 pre_values=store.pre_send_values(attempt_id))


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
        for query in ("straße", "OLDER-BOOK", old):
            self.assertEqual([row[0] for row in dashboard_data.search_history(self.store, query)], [old])
        page = dashboard_data.search_history(self.store, "適用済み", status_class="applied", limit=1)
        self.assertEqual([row[0] for row in page], [recent])
        page = dashboard_data.search_history(self.store, "適用済み", status_class="applied",
                                  cursor=(page[0][4], page[0][0]), limit=1)
        self.assertEqual([row[0] for row in page], [old])

    def test_partial_history_search_marks_only_the_background_queries(self):
        # Only these take the background path in the dashboard; empty and
        # complete-reference queries stay on the synchronous exact SQL path.
        self.assertTrue(dashboard_data.partial_history_search("zzz"))
        self.assertTrue(dashboard_data.partial_history_search("ファイル名の一部"))
        self.assertTrue(dashboard_data.partial_history_search("att-" + "a" * 8))
        self.assertFalse(dashboard_data.partial_history_search(""))
        self.assertFalse(dashboard_data.partial_history_search("   "))
        self.assertFalse(dashboard_data.partial_history_search("att-" + "a" * 32))
        self.assertFalse(dashboard_data.partial_history_search("R-" + "a" * 32))
        self.assertFalse(dashboard_data.partial_history_search("a" * 64))

    def test_partial_history_search_matches_legacy_judgement_on_synthetic_history(self):
        # A few thousand synthetic attempts covering every state/action/effect
        # combination the search can display. Expected results come from the
        # former Python predicate, restricted to ASCII-compatible queries
        # (where SQL LIKE's ASCII folding and casefold agree). Queries are
        # substrings of a single field, as the SQL search matches per field.
        books = [
            ("alpha-book", "Alpha 適用済み 一覧"),
            ("book%_\\back", r"達成率100%_完了\メモ"),
            ("book-100plain", "達成率100完了"),
            ("beta-book", "Beta 台帳"),
            ("under_score-book", "under_score 表"),
        ]
        for book, title in books:
            self.store.register_book(book, title)
        states = ("PREPARED", "REVIEW", "READY", "DISPATCHING", "APPLIED",
                  "REJECTED_NOT_APPLIED", "UNKNOWN", "HISTORY_PENDING",
                  "ABORTED_PRE_SEND", "NOOP", "DECLINED", "EXPORTED",
                  "PRIVATE_STAGE", "VISIBLE_UNCONFIRMED", "PUBLISHED")
        actions = ("sheets_write", "pivot_create", "read", "gas", "release", "write")
        effects = ("", "none", "applied", "unknown", "exported", "published", "possibly_visible")
        attempt_ids, vetoed_ids = [], []
        index = 0
        with self.store.db:
            for cycle in range(30):
                for state in states:
                    for action in actions:
                        attempt_id = self.store.create_attempt(
                            books[index % len(books)][0], action, state=state, in_transaction=True,
                            request_ref=None if index % 5 == 0 else f"R-{index:032x}",
                            proposal_ref=None if index % 7 == 0 else f"{index:064x}")
                        self.store.db.execute(
                            "UPDATE attempts SET created=?,effect=? WHERE attempt_id=?",
                            (1_700_000_000 + index // 3, effects[index % len(effects)], attempt_id))
                        attempt_ids.append(attempt_id)
                        if state == "DECLINED" and cycle % 2 == 0:
                            vetoed_ids.append(attempt_id)
                        index += 1
        for attempt_id in vetoed_ids:
            self.store.set_attempt_reason(attempt_id, "vetoed", "review")
        # Directly inserted unknown codes exercise the fallback display names.
        with self.store.db:
            for attempt_id, state in (("att-unknown-state", "MYSTERY"), ("att-unknown-action", "APPLIED")):
                self.store.db.execute(
                    "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (attempt_id, None, None, "alpha-book", 1_700_009_999, "mystery", state, 0, 0, "", ""))
                attempt_ids.append(attempt_id)
        self.assertGreaterEqual(len(attempt_ids), 2000)
        rows = [self.store.attempt(attempt_id) for attempt_id in attempt_ids]
        titles = self.store.book_titles()
        vetoed = management_reads.vetoed_attempt_ids(self.store)

        def expected(query, status_class=None):
            allowed = access.ATTEMPT_HISTORY.get(status_class) if status_class else None
            folded = query.strip().casefold()
            matched = []
            for row in rows:
                if allowed and row[6] not in allowed:
                    continue
                status, operation = dashboard_data.history_labels(self.store, row, vetoed=vetoed)
                text = (f"{status} {operation} {titles.get(row[3], '')} {row[3]} "
                        f"{row[0]} {row[1] or ''} {row[2] or ''}")
                if folded in text.casefold():
                    matched.append(row)
            matched.sort(key=lambda r: (r[4], r[0]), reverse=True)
            return [row[0] for row in matched]

        def collected(query, status_class=None, limit=63):
            found, cursor = [], None
            for _ in range(1000):
                page = dashboard_data.search_history(
                    self.store, query, status_class=status_class, cursor=cursor, limit=limit)
                found.extend(row[0] for row in page)
                if len(page) < limit:
                    return found
                cursor = (page[-1][4], page[-1][0])
            self.fail("paging did not terminate")

        sample = next(row for row in rows if row[1] and row[2])
        queries = [
            ("適用済み", None), ("適用済み", "applied"),
            ("共有済み", None),
            ("結果不明", None), ("結果不明", "unresolved"),
            ("却下", None), ("却下", "failure"),
            ("見送り", None),
            ("候補出力", None),
            ("候補出力中・要照合", None), ("送信中・要照合", None),
            ("照合済み", None), ("変更なし", None),
            ("候補出力済み・履歴未確定", None),
            ("未適用・履歴未確定", None), ("処理済み・履歴未確定", None),
            ("履歴未確定", "unresolved"),
            ("Sheets変更", None), ("sheets変更", None),
            ("gas候補", None), ("GAS候補", None),
            ("データ取得", None), ("ピボット作成", None), ("共有", None),
            ("内容", None), ("状態確認が必要", None),
            ("ALPHA", None), ("alpha-book", None),
            ("100%", None), ("%", None), ("_", None), ("\\", None), ("%_\\", None),
            ("r-" + "0" * 4, None),
            (sample[1].lower()[:10], None), (sample[2][:12], None), (sample[0][:12], None),
            ("zzz存在しない", None),
        ]
        for query, status_class in queries:
            with self.subTest(query=query, status_class=status_class):
                self.assertEqual(collected(query, status_class), expected(query, status_class))
        # Small pages must neither duplicate nor drop rows.
        self.assertEqual(collected("結果不明", limit=7), expected("結果不明"))
        self.assertEqual(collected("%", limit=7), expected("%"))

    def test_pending_evidence_is_for_reconciliation_only(self):
        attempt = self.store.create_attempt("book", "gas", state="DISPATCHING")
        self.store.db.execute("INSERT INTO gas_candidate_intents VALUES(?,?,?,?,?,?)",
                              (attempt, "candidate", "a" * 64, "rel-base", "INTENT", 1))
        text = dashboard_data.attempt_evidence(self.store, attempt, "DISPATCHING")
        for value in ("candidate", "a" * 64, "rel-base", "再出力しない"):
            self.assertIn(value, text)
        pending = self.store.create_attempt("book", "read", state="VISIBLE_UNCONFIRMED")
        self.store.db.execute("INSERT INTO publication_intents VALUES(?,?,?,?,?,?,?,?)",
                              (pending, "id", "demo", "gas", "sources/X/releases/rel-x", "b" * 64, "{}", "PENDING"))
        text = dashboard_data.attempt_evidence(self.store, pending, "VISIBLE_UNCONFIRMED")
        self.assertIn("共有の結果不明", text)
        self.assertNotIn("共有の記録", text)

    def test_attempt_notes_show_what_was_read_and_why_it_stopped(self):
        attempt = self.store.create_attempt("book", "read", state="ABORTED_PRE_SEND")
        self.store.log("book", "取得中止", "GAS共有記録の照合", attempt_id=attempt)
        self.store.set_attempt_reason(attempt, "gas_release_acl")
        text = dashboard_data.attempt_notes(self.store, attempt)
        self.assertIn("GAS共有記録の照合", text)
        self.assertIn("アクセス制限", text)
        self.assertIn("gas_release_acl", text)
        self.assertEqual(dashboard_data.attempt_notes(self.store, self.store.create_attempt("book", "read")), "")
        # Unknown historical reason codes are omitted from the management display.
        old = self.store.create_attempt("book", "write", state="ABORTED_PRE_SEND")
        with self.store.db:
            self.store.db.execute("INSERT INTO attempt_reasons VALUES(?,?)", (old, "precheck"))
        self.assertNotIn("理由", dashboard_data.attempt_notes(self.store, old))
        self.assertNotIn("precheck", outcome.REASONS)

    def test_diagnostic_copy_contains_only_minimal_attempt_metadata(self):
        attempt_id = self.store.create_attempt("sensitive-book-id", "sheets_write", state="UNKNOWN",
                                               request_ref="R-" + "a" * 32,
                                               proposal_ref="b" * 64)
        row = self.store.attempt(attempt_id)
        text = dashboard_data.diagnostic_text(row, version="0.7.0", platform_name="win32")
        self.assertIn("spsheet-auto 0.7.0", text)
        self.assertIn("state=UNKNOWN", text)
        self.assertNotIn("sensitive-book-id", text)
        self.assertNotIn("R-" + "a" * 32, text)
        self.assertNotIn("b" * 64, text)
        text = dashboard_data.diagnostic_text(row, version="0.7.0", platform_name="win32", stage="dispatch", reason="connection")
        self.assertIn("stage=dispatch", text)
        self.assertIn("reason=connection", text)

    def test_conclusion_never_invites_a_resend_while_the_result_is_open(self):
        conclude = dashboard_data.attempt_conclusion
        for state in ("UNKNOWN", "DISPATCHING", "HISTORY_PENDING", "VISIBLE_UNCONFIRMED"):
            with self.subTest(state=state):
                self.assertNotIn("再確認できます", conclude(state, None, "unresolved", "sheets_write"))
        # A person's verification decides over the raw state.
        self.assertIn("確認済み", conclude("UNKNOWN", "unknown", "verified_applied", "sheets_write"))
        self.assertIn("再確認できます", conclude("UNKNOWN", "unknown", "verified_not_applied", "sheets_write"))
        self.assertIn("解除", conclude("DECLINED", "none", None, "read", "vetoed"))
        self.assertIn("また確認", conclude("DECLINED", "none", None, "read", None))
        for state in access.ATTEMPT_STATES:
            self.assertTrue(conclude(state, None, None, "sheets_write"))

    def test_proposal_is_opened_from_the_recorded_location_only_while_it_matches(self):
        plan = ChangePlan(SID, "合成", {"sheet_id:4": 4},
                          [{"op": "write", "sheet": "sheet_id:4", "range": "A1", "values": [["x"]]}])
        ref = fingerprint(plan)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "demo" / "changes").mkdir(parents=True)
            (root / "demo" / "changes" / "draft.json").write_text("{}", encoding="utf-8")
            plan.save(root / "demo" / "changes" / "change.plan.json")
            plan.save(root / "demo" / "changes" / "copy.plan.json")
            self.assertEqual(dashboard_data.find_proposal(ref, ("demo", "change.plan.json"), root),
                             root / "demo" / "changes" / "change.plan.json")
            # Nothing is scanned: no location, a stale fingerprint, an edited or
            # missing file, or a path-like name all leave the choice to the person.
            self.assertIsNone(dashboard_data.find_proposal(ref, None, root))
            self.assertIsNone(dashboard_data.find_proposal("0" * 64, ("demo", "change.plan.json"), root))
            self.assertIsNone(dashboard_data.find_proposal(ref, ("demo", "draft.json"), root))
            self.assertIsNone(dashboard_data.find_proposal(ref, ("demo", "missing.json"), root))
            self.assertIsNone(dashboard_data.find_proposal(ref, ("demo", "../demo/change.plan.json"), root))

    def test_sent_proposal_location_is_recorded_with_the_attempt(self):
        from spsheet_core import outcome
        store = self.store
        plan = ChangePlan(SID, "合成", {"sheet_id:4": 4},
                          [{"op": "write", "sheet": "sheet_id:4", "range": "A1", "values": [["x"]]}])
        with outcome.proposal_file.set(("demo", "change.plan.json")):
            digest = store.claim(plan)
        attempt_id, = store.db.execute("SELECT owner_attempt FROM reservation_owners WHERE digest=?",
                                       (digest,)).fetchone()
        self.assertEqual(store.attempt_proposal(attempt_id), ("demo", "change.plan.json"))
        # A refused duplicate reservation rolls its attempt back together with the location.
        with outcome.proposal_file.set(("demo", "change.plan.json")):
            self.assertIsNone(store.claim(plan))
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM attempt_proposals").fetchone(), (1,))
        with self.assertRaises(ValueError):
            store.create_attempt("book", "sheets_write", proposal_file=("demo", "../x.json"))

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

    def test_partial_veto_trial_finds_file_and_retries_full_after_release(self):
        # A trial claimed only for the unvetoed subset records the subset
        # fingerprint on the attempt/job, while its reservation keeps the
        # original proposal fingerprint. After the veto is released, the
        # file lookup and retry guard must resolve through that reservation.
        from spsheet_write import cli as write_cli
        plan = ChangePlan(SID, "合成", {"明細": 0}, [
            {"op": "write", "sheet": "明細", "range": "A1", "values": [[1]], "group": "one"},
            {"op": "write", "sheet": "明細", "range": "C3", "values": [[2]], "group": "two"}])
        full_ref = fingerprint(plan)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "demo" / "changes").mkdir(parents=True)
            path = root / "demo" / "changes" / "change.plan.json"
            plan.save(path)
            self.store.reject_groups(plan, [1])
            subset, denied = self.store.without_vetoed_groups(plan)
            self.assertEqual(denied, [1])
            subset_ref = self.store.claim(subset)
            self.assertIsNotNone(subset_ref)
            self.assertNotEqual(subset_ref, full_ref)
            attempt_id = self.store.attempt_for(subset_ref)
            self.assertEqual(self.store.attempt(attempt_id)[2], subset_ref)
            self.assertEqual(
                self.store.db.execute(
                    "SELECT proposal_ref,selected_op_ids FROM reservation_owners WHERE digest=?",
                    (subset_ref,)).fetchone(),
                (full_ref, '["1"]'))
            self.store.transition_attempt(attempt_id, "PREPARED", "REVIEW")
            self.assertTrue(self.store.close_attempt(subset_ref, attempt_id, "一部却下", "DECLINED"))
            # While the veto stands, the whole proposal stays shut.
            self.assertIsNone(self.store.claim_retry(plan))
            self.assertEqual(self.store.duplicate(plan, retry=True).reason, "vetoed")
            for veto_digest, _ in self.store.list_vetoes(SID):
                self.assertTrue(self.store.restore_veto(SID, veto_digest))
            self.assertEqual(self.store.blocked_groups(plan), [])
            # The recorded location resolves to the original proposal file.
            file_ref = dashboard_data.file_proposal_ref(self.store, attempt_id, subset_ref)
            self.assertEqual(file_ref, full_ref)
            self.assertEqual(
                dashboard_data.find_proposal(
                    subset_ref, ("demo", "change.plan.json"), root, original_ref=file_ref),
                path)
            self.assertIsNone(dashboard_data.find_proposal(
                subset_ref, ("demo", "change.plan.json"), root))
            self.assertIsNone(dashboard_data.find_proposal(
                subset_ref, ("demo", "change.plan.json"), root, original_ref="0" * 64))
            edited = ChangePlan(SID, plan.purpose, plan.tabs,
                                [plan.changes[0],
                                 {**plan.changes[1], "values": [[99]]}])
            edited.save(root / "demo" / "changes" / "edited.plan.json")
            self.assertIsNone(dashboard_data.find_proposal(
                subset_ref, ("demo", "edited.plan.json"), root, original_ref=full_ref))
            # The retry guard accepts the bridged original reference only.
            with patch.object(write_cli, "send") as send:
                write_cli.main(["retry", str(path)], expected_ref=file_ref)
                send.assert_called_once()
                self.assertTrue(send.call_args.kwargs["retry"])
                with self.assertRaises(SystemExit):
                    write_cli.main(["retry", str(path)], expected_ref=subset_ref)
                send.assert_called_once()
            # No fresh claim of the whole, but the human retry reopens it.
            self.assertIsNone(self.store.claim(plan))
            self.assertTrue(self.store._only_declined(plan))
            self.assertEqual(self.store.duplicate(plan).reason, "retry_available")
            retry_digest = self.store.claim_retry(plan)
            self.assertIsNotNone(retry_digest)
            self.assertEqual(self.store.attempt(self.store.attempt_for(retry_digest))[2], full_ref)

    def test_partial_retry_keeps_original_ref_while_veto_stands(self):
        # A veto-filtered trial that stops before sending, retried from the
        # same original proposal while the veto stands, must keep the
        # original file fingerprint on its reservations across retries: the
        # attempt records the subset actually tried, the reservation keeps
        # the original that identifies the file.
        plan = ChangePlan(SID, "合成", {"明細": 0}, [
            {"op": "write", "sheet": "明細", "range": "A1", "values": [[1]], "group": "one"},
            {"op": "write", "sheet": "明細", "range": "C3", "values": [[2]], "group": "two"}])
        full_ref = fingerprint(plan)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "demo" / "changes").mkdir(parents=True)
            path = root / "demo" / "changes" / "change.plan.json"
            plan.save(path)
            self.store.reject_groups(plan, [1])
            subset, _denied = self.store.without_vetoed_groups(plan)
            subset_ref = self.store.claim(subset)
            self.assertIsNotNone(subset_ref)
            self.assertNotEqual(subset_ref, full_ref)
            first_id = self.store.attempt_for(subset_ref)
            self.store.transition_attempt(first_id, "PREPARED", "REVIEW")
            self.assertTrue(self.store.close_attempt(subset_ref, first_id, "一部却下", "DECLINED"))
            edited = ChangePlan(SID, plan.purpose, plan.tabs,
                                [plan.changes[0],
                                 {**plan.changes[1], "values": [[99]]}])
            edited.save(root / "demo" / "changes" / "edited.plan.json")
            for _round in range(2):
                # The veto still stands: the whole proposal cannot be
                # retried or freshly claimed, only the subset trial can.
                self.assertIsNone(self.store.claim_retry(plan))
                self.assertEqual(self.store.duplicate(plan, retry=True).reason, "vetoed")
                self.assertIsNone(self.store.claim(plan))
                subset, _denied = self.store.without_vetoed_groups(plan)
                retry_digest = self.store.claim_retry(subset)
                self.assertIsNotNone(retry_digest)
                self.assertNotIn(retry_digest, (subset_ref, full_ref))
                retry_id = self.store.attempt_for(retry_digest)
                # The attempt records the subset actually tried...
                self.assertEqual(self.store.attempt(retry_id)[2], subset_ref)
                # ...while both reservations keep the original file ref.
                for digest in (subset_ref, retry_digest):
                    self.assertEqual(
                        self.store.db.execute(
                            "SELECT proposal_ref FROM reservation_owners WHERE digest=?",
                            (digest,)).fetchone(),
                        (full_ref,))
                file_ref = dashboard_data.file_proposal_ref(self.store, retry_id, subset_ref)
                self.assertEqual(file_ref, full_ref)
                self.assertEqual(
                    dashboard_data.find_proposal(
                        subset_ref, ("demo", "change.plan.json"), root, original_ref=file_ref),
                    path)
                # A modified file is still rejected either way.
                self.assertIsNone(dashboard_data.find_proposal(
                    subset_ref, ("demo", "edited.plan.json"), root, original_ref=file_ref))
                self.store.transition_attempt(retry_id, "PREPARED", "REVIEW")
                self.assertTrue(self.store.close_attempt(retry_digest, retry_id, "一部却下", "DECLINED"))

    def test_partial_veto_trial_stays_shut_when_applied_or_unknown(self):
        # The linked subset identity must keep the whole proposal shut for
        # every linked digest when the subset trial was applied or its
        # result is unknown; comparison still identifies the selected ops.
        for end in ("APPLIED", "UNKNOWN"):
            with self.subTest(end=end):
                store = WriteStore(":memory:")
                self.addCleanup(store.db.close)
                plan = ChangePlan(SID, "合成", {"明細": 0}, [
                    {"op": "write", "sheet": "明細", "range": "A1", "values": [[1]], "group": "one"},
                    {"op": "write", "sheet": "明細", "range": "C3", "values": [[2]], "group": "two"}])
                store.reject_groups(plan, [1])
                subset, _denied = store.without_vetoed_groups(plan)
                digest = store.claim(subset)
                attempt_id = store.attempt_for(digest)
                store.transition_attempt(attempt_id, "PREPARED", "REVIEW")
                store.start_send(digest, subset, attempt_id=attempt_id)
                self.assertTrue(store.close_attempt(digest, attempt_id, "結果未確認", "UNKNOWN"))
                if end == "APPLIED":
                    self.assertTrue(store.resolve_write(attempt_id, "UNKNOWN", applied=True))
                for veto_digest, _ in store.list_vetoes(SID):
                    self.assertTrue(store.restore_veto(SID, veto_digest))
                self.assertIsNone(store.claim_retry(plan))
                self.assertIsNone(store.claim(plan))
                self.assertFalse(store._only_declined(plan))
                self.assertEqual(store.duplicate(plan, retry=True).reason, "already_submitted")
                self.assertEqual(store.duplicate(plan).reason, "already_submitted")
                if end == "UNKNOWN":
                    self.assertEqual(
                        dashboard_data.prepare_unresolved_write(store, attempt_id, plan), (1,))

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
                dashboard_data.record_resolution(self.store, attempt_id, "DISPATCHING", applied=False)
            self.assertTrue(self.store.close_attempt(digest, attempt_id, "結果未確認", "UNKNOWN"))
            with self.store.db:
                self.store.db.execute("UPDATE jobs SET status='確認中' WHERE digest=?", (digest,))
            self.assertFalse(dashboard_data.record_resolution(self.store, attempt_id, "UNKNOWN", applied=applied))
            self.assertEqual(self.store.attempt(attempt_id)[6], "UNKNOWN")
            with self.store.db:
                self.store.db.execute("UPDATE jobs SET status='結果未確認' WHERE digest=?", (digest,))
            self.assertTrue(dashboard_data.record_resolution(self.store, attempt_id, "UNKNOWN", applied=applied))
            row = self.store.attempt(attempt_id)
            self.assertEqual((row[6], dashboard_data.retry_offered(row[5], row[6])), (state, retry))
            # A stale state is not overwritten.
            self.assertFalse(dashboard_data.record_resolution(self.store, attempt_id, "UNKNOWN", applied=applied))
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
            result = compare_unresolved_write(self.store, attempt_id, plan, object())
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
            self.assertEqual(compare_unresolved_write(self.store, attempt_id, plan, object())[0][2],
                             "現在値と提案値が異なる")
        with patch("spsheet_write.changes.observe", side_effect=[metadata, OSError, second_response]):
            result = compare_unresolved_write(self.store, attempt_id, plan, object())
            self.assertEqual([row[2] for row in result], ["判定不能（取得失敗）", "現在値と提案値が一致"])
        with patch("spsheet_write.changes.observe", side_effect=OSError) as observe:
            result = compare_unresolved_write(self.store, attempt_id, plan, object())
            self.assertEqual([row[2] for row in result], ["判定不能（取得失敗）"] * 2)
            observe.assert_called_once()
        bad = ChangePlan(SID, "変更済み", plan.tabs, [plan.changes[0] | {"values": [["別", {"formula": "=1+1"}]]}, plan.changes[1]])
        reader = Mock()
        with self.assertRaises(ValueError):
            compare_unresolved_write(self.store, attempt_id, bad, reader)
        reader.assert_not_called()

    def test_three_way_comparison_decides_only_on_strong_evidence(self):
        plan = ChangePlan(SID, "合成比較", {"sheet_id:4": 4}, [
            {"op": "write", "sheet": "sheet_id:4", "range": "B2", "values": [["新"]]},
            {"op": "write", "sheet": "sheet_id:4", "range": "D2", "values": [["別"]]},
        ])
        ref = fingerprint(plan)
        attempt_id = self.store.create_attempt(SID, "sheets_write", proposal_ref=ref, state="UNKNOWN",
                                               selected_count=2)
        self.store.db.execute("INSERT INTO reservation_owners VALUES(?,?,?,?)",
                              ("reservation-digest", attempt_id, ref, json.dumps(engine.selected_op_ids(plan))))
        metadata = {"spreadsheetId": SID, "sheets": [{"properties": {
            "sheetId": 4, "title": "明細", "sheetType": "GRID"}}]}

        def response(value, column):
            return {"spreadsheetId": SID, "sheets": [{"properties": {
                "sheetId": 4, "title": "明細", "sheetType": "GRID"}, "data": [{
                    "startRow": 1, "startColumn": column, "rowData": [{"values": [
                        {"userEnteredValue": {"stringValue": value}}]}]}]}]}

        def compare(pre_cells, first, second):
            if pre_cells is not None:
                self.store.record_pre_send_values(
                    attempt_id, SID, json.dumps({"v": 1, "cells": pre_cells}))
            with patch("spsheet_write.changes.observe",
                       side_effect=[metadata, response(first, 1), response(second, 3)]):
                return compare_unresolved_write(self.store, attempt_id, plan, object())

        old = [[4, 1, 1, {"stringValue": "旧"}], [4, 1, 3, {"stringValue": "前の別"}]]
        applied = compare(old, "新", "別")
        self.assertEqual([row[2] for row in applied],
                         [dashboard_data.PRE_APPLIED_LABEL] * 2)
        self.assertIs(dashboard_data.resolution_verdict(applied), True)
        not_applied = compare(old, "旧", "前の別")
        self.assertEqual([row[2] for row in not_applied],
                         [dashboard_data.PRE_NOT_APPLIED_LABEL] * 2)
        # Never recorded automatically: the send may still be processing on
        # Google's side, so a person must confirm after enough time has passed.
        self.assertIsNone(dashboard_data.resolution_verdict(not_applied))
        self.assertIn("十分な時間", dashboard_data.comparison_report(not_applied))
        # Mixed evidence, a third-party value, and no informative cell all
        # stay with the person.
        self.assertIsNone(dashboard_data.resolution_verdict(compare(old, "新", "前の別")))
        third = compare(old, "書き換え", "別")
        self.assertTrue(third[0][2].startswith("判定不能"))
        self.assertIsNone(dashboard_data.resolution_verdict(third))
        same = [[4, 1, 1, {"stringValue": "新"}], [4, 1, 3, {"stringValue": "別"}]]
        unchanged = compare(same, "新", "別")
        self.assertEqual(unchanged[0][2], "判定不能（送信前の値が提案値と同じです）")
        self.assertIsNone(dashboard_data.resolution_verdict(unchanged))
        partial = compare([[4, 1, 1, {"stringValue": "旧"}]], "新", "別")
        self.assertEqual(partial[1][2], "判定不能（送信前の値の記録にないセルがあります）")
        self.assertIsNone(dashboard_data.resolution_verdict(partial))
        # Without recorded pre-send values the two-value labels stand and
        # no verdict is offered.
        self.store.delete_pre_send_values(attempt_id)
        self.assertIsNone(self.store.pre_send_values(attempt_id))
        fallback = compare(None, "新", "別")
        self.assertEqual([row[2] for row in fallback], ["現在値と提案値が一致"] * 2)
        self.assertIsNone(dashboard_data.resolution_verdict(fallback))

    def test_auto_resolution_records_once_and_drops_pre_send_values(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(access, "home", return_value=Path(folder)))
        plan = ChangePlan(SID, "合成", {"入力": 4},
                          [{"op": "write", "sheet": "入力", "range": "A1", "values": [["新"]]}])
        digest = self.store.claim(plan)
        attempt_id = self.store.attempt_for(digest)
        self.store.transition_attempt(attempt_id, "PREPARED", "REVIEW")
        self.store.start_send(digest, plan, attempt_id=attempt_id, pre_send_values=json.dumps(
            {"v": 1, "cells": [[4, 0, 0, {"stringValue": "旧"}]]}))
        self.assertTrue(self.store.close_attempt(digest, attempt_id, "結果未確認", "UNKNOWN"))
        self.assertIsNotNone(self.store.pre_send_values(attempt_id))  # UNKNOWN keeps it.
        self.assertTrue(dashboard_data.record_resolution(self.store, attempt_id, "UNKNOWN", applied=True))
        self.assertIsNone(self.store.pre_send_values(attempt_id))  # Settled: dropped.
        self.assertEqual(self.store.attempt(attempt_id)[6], "APPLIED")
        # Duplicate prevention is intact: no retry, and a second record is refused.
        self.assertFalse(dashboard_data.record_resolution(self.store, attempt_id, "UNKNOWN", applied=False))
        self.assertIsNone(self.store.claim_retry(plan))
        self.assertIsNone(self.store.claim(plan))

    def test_compare_preparation_does_not_open_a_google_client(self):
        plan = ChangePlan(SID, "合成比較", {"sheet_id:4": 4}, [
            {"op": "write", "sheet": "sheet_id:4", "range": "B2", "values": [["合成"]]}])
        ref = fingerprint(plan)
        attempt_id = self.store.create_attempt(SID, "sheets_write", proposal_ref=ref, state="UNKNOWN",
                                               selected_count=1)
        self.store.db.execute("INSERT INTO reservation_owners VALUES(?,?,?,?)",
                              ("reservation-digest", attempt_id, ref, json.dumps(engine.selected_op_ids(plan))))
        with patch("spsheet_core.google.reader", side_effect=AssertionError("network must stay in the worker")):
            selected = dashboard_data.prepare_unresolved_write(self.store, attempt_id, plan)
        self.assertEqual(selected, (0,))
        factory = Mock()
        self.assertEqual(dashboard_data.compare_prepared_write(plan, (), factory), [])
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
        self.assertEqual(compare_unresolved_write(self.store, attempt_id, plan, http),
                         [(2, "対象外の操作", "判定不能")])
        self.store.db.execute("INSERT INTO reservation_owners VALUES(?,?,?,?)",
                              ("ambiguous", attempt_id, ref, '["0"]'))
        http.reset_mock()
        with self.assertRaises(ValueError):
            compare_unresolved_write(self.store, attempt_id, plan, http)
        http.assert_not_called()

    def test_store_lists_books_from_history_and_rules(self):
        self.store.log("book-from-history", "取得", "構造")
        self.store.update("book-from-rules", {"structure": ("禁止", 0)})
        self.store.register_book("book-registered", "合成台帳")
        self.assertEqual(
            sorted({row[0] for row in self.store.db.execute(management_reads.BOOKS)}),
            ["book-from-history", "book-from-rules", "book-registered"],
        )
        self.assertEqual(self.store.book_title("book-registered"), "合成台帳")

    def test_management_overview_batches_policy_queries_and_matches_snapshots(self):
        now = int(time.time())
        self.store.update("book-a", {"structure": ("許可", now + 3600), "delete": ("禁止", 0)},
                          auto_disclosure="full", title="合成表A")
        self.store.update("book-b", {"structure": ("許可", now - 1)})
        self.store.set_paused(True)
        self.store.log("book-c", "取得", "構造")
        statements = []
        self.store.db.set_trace_callback(statements.append)
        try:
            snapshot = management_reads.overview(self.store)
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(len(statements), 4)
        self.assertEqual(snapshot.books, tuple(sorted(
            {row[0] for row in self.store.db.execute(management_reads.BOOKS)})))
        self.assertEqual(snapshot.titles, {"book-a": "合成表A"})
        self.assertTrue(snapshot.paused)
        for book in snapshot.books:
            expected = self.store.snapshot_policy(book)
            got = snapshot.policies[book]
            self.assertEqual((got.auto, got.rule_map()),
                             (expected.auto, expected.rule_map()))
            self.assertEqual(dashboard_data._summary_from_snapshot(book, snapshot.titles.get(book, ""), got),
                             dashboard_data._summary_from_snapshot(book, snapshot.titles.get(book, ""), expected))

    def test_structure_summary_uses_effective_mode_and_auto(self):
        now = int(time.time())
        future = now + 3600
        self.store.update("book-full", {"structure": ("許可", future)},
                          auto_disclosure="full")
        self.store.update("book-limited", {"structure": ("許可", future)},
                          auto_disclosure="limited")
        self.store.update("book-expired", {"structure": ("許可", now - 1)},
                          auto_disclosure="full")
        self.store.update("book-denied", {"structure": ("禁止", 0)},
                          auto_disclosure="full")
        expected = {"book-full": "自動・含める", "book-limited": "自動・伏せる",
                    "book-expired": "確認", "book-denied": "禁止", "book-default": "確認"}
        for book, label in expected.items():
            with self.subTest(book=book):
                summary = dashboard_data._summary_from_snapshot(book, "", self.store.snapshot_policy(book))
                self.assertEqual(summary["structure"], label)
                self.assertNotIn("limit", summary)
        self.store.set_paused(True)
        summary = dashboard_data._summary_from_snapshot("book-full", "", self.store.snapshot_policy("book-full"))
        self.assertEqual(summary["structure"], "確認")

    def test_history_search_matches_vetoed_label_with_one_sql_query(self):
        attempts = [self.store.create_attempt("book", "sheets_write", state="DECLINED")
                    for _ in range(20)]
        for attempt in attempts[::2]:
            self.store.set_attempt_reason(attempt, "vetoed", "review")
        statements = []
        self.store.db.set_trace_callback(statements.append)
        try:
            rows = dashboard_data.search_history(self.store, "却下")
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(len(rows), 10)
        self.assertEqual(len(statements), 1)

    def test_history_search_treats_only_complete_generated_ids_as_exact(self):
        request = "R-" + "a" * 32
        proposal = "b" * 64
        exact = self.store.create_attempt(
            "book-exact", "sheets_write", request_ref=request, proposal_ref=proposal, state="APPLIED")
        partial = self.store.create_attempt(
            "book-partial", "sheets_write", request_ref="R-" + "c" * 32,
            proposal_ref="d" * 64, state="APPLIED")
        self.store.register_book("book-other", f"見出し {exact}")
        other = self.store.create_attempt(
            "book-other", "read", request_ref="R-" + "e" * 32, state="APPLIED")

        self.assertEqual(dashboard_data.history_exact_ref(request), request)
        self.assertEqual(dashboard_data.history_exact_ref(exact), exact)
        self.assertEqual(dashboard_data.history_exact_ref(proposal.upper()), proposal)
        for partial_ref in (request[:20], exact[:20], proposal[:32], "R-" + "g" * 32):
            self.assertIsNone(dashboard_data.history_exact_ref(partial_ref), partial_ref)
        # A complete ID matches the exact field only, even when another row shows it as text.
        self.assertEqual([row[0] for row in dashboard_data.search_history(self.store, exact)], [exact])
        self.assertEqual([row[0] for row in dashboard_data.search_history(self.store, exact.upper())], [exact])
        for query in (request, request.upper(), request[:8], exact[:8], "ATT-" + exact[4:].upper(),
                      proposal, proposal.upper(), proposal[:16]):
            with self.subTest(query=query):
                self.assertIn(exact, {row[0] for row in dashboard_data.search_history(self.store, query)})
        self.assertEqual({row[0] for row in dashboard_data.search_history(self.store, "R-")},
                         {exact, partial, other})
        self.assertEqual({row[0] for row in dashboard_data.search_history(self.store, "att-")},
                         {exact, partial, other})
        self.assertEqual([row[0] for row in dashboard_data.search_history(self.store, "r-" + "c" * 8)], [partial])

    def test_history_status_filter_extracts_only_unresolved_and_keeps_failure_separate(self):
        applied = self.store.create_attempt("book", "sheets_write", state="APPLIED")
        declined = self.store.create_attempt("book", "sheets_write", state="DECLINED")
        unknown = self.store.create_attempt("book", "sheets_write", state="UNKNOWN")
        expected = {
            "すべて": {applied, declined, unknown},
            "取得・適用": {applied},
            "見送り・禁止・停止": {declined},
            "結果不明": {unknown},
        }
        self.assertEqual(set(dashboard_data.HISTORY_FILTERS), set(expected))
        for label, category in dashboard_data.HISTORY_FILTERS.items():
            with self.subTest(label=label):
                rows = dashboard_data.search_history(self.store, "", status_class=category)
                self.assertEqual({row[0] for row in rows}, expected[label])

    def test_history_pages_prefetch_one_extra_row_at_each_boundary(self):
        for total in (99, 100, 101, 200):
            with self.subTest(total=total):
                store = WriteStore(":memory:")
                self.addCleanup(store.db.close)
                attempt_ids = []
                with store.db:
                    for _ in range(total):
                        attempt_ids.append(store.create_attempt(
                            "book", "sheets_write", state="APPLIED", in_transaction=True))
                first, more = dashboard_data.history_page(store, "")
                displayed = list(first)
                self.assertEqual(len(displayed), min(total, 100))
                self.assertEqual(more, total > 100)
                if more:
                    second, more_after = dashboard_data.history_page(
                        store, "", cursor=(displayed[-1][4], displayed[-1][0]))
                    self.assertEqual(len(second), min(total - 100, 100))
                    self.assertEqual(more_after, total > 200)
                    displayed.extend(second)
                self.assertEqual(len(displayed), len({row[0] for row in displayed}))
                self.assertEqual({row[0] for row in displayed}, set(attempt_ids))

    def test_history_page_search_is_one_query_without_row_lookups(self):
        self.store.register_book("book", "合成台帳")
        self.store.create_attempt("book", "sheets_write", state="DECLINED")
        self.store.create_attempt("book", "sheets_write", state="UNKNOWN")
        statements = []
        self.store.db.set_trace_callback(statements.append)
        try:
            rows, more = dashboard_data.history_page(self.store, "合成")
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual({row[6] for row in rows}, {"DECLINED", "UNKNOWN"})
        self.assertFalse(more)
        self.assertEqual(len(statements), 1)

    def test_history_title_updates_keep_existing_rows_and_selection_mapping(self):
        rows = [("att-a", None, None, "book-a"), ("att-b", None, None, "book-b")]
        actions = {"i1": ("att-a", ("att-a",)), "i2": ("att-b", ("att-b",))}
        self.assertEqual(dashboard_data.history_title_updates(rows, actions, {"book-b": "合成表B"}),
                         [("i1", "—"), ("i2", "合成表B")])
        self.assertEqual(dashboard_data.history_title_updates(rows, actions, {}),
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
                dashboard_data.save_project_pseudonyms("demo", target)
                payload = json.loads(target.read_text(encoding="utf-8"))
                self.assertEqual(payload["format_version"], 1)
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

                missing = root / "missing.json"
                with self.assertRaises(ValueError):
                    dashboard_data.save_project_pseudonyms("../bad", missing)
                self.assertFalse(missing.exists())

                projects.project("plain", create=True)
                failed = root / "failed.json"
                with self.assertRaises(ValueError):
                    dashboard_data.save_project_pseudonyms("plain", failed)
                self.assertFalse(failed.exists())

                failed_stage = root / "stage-fail.json"
                with patch.object(projects.os, "fsync", side_effect=OSError("synthetic")):
                    with self.assertRaises(OSError):
                        dashboard_data.save_project_pseudonyms("demo", failed_stage)
                self.assertFalse(failed_stage.exists())
                self.assertEqual([p.name for p in root.iterdir() if p.name.startswith(".spsheet-save-")], [])

                existing = root / "existing.json"
                existing.write_bytes(b"keep")
                with self.assertRaises(FileExistsError):
                    dashboard_data.save_project_pseudonyms("demo", existing)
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
        attempt_id = self.store.create_attempt(book, "sheets_write", proposal_ref=digest, state="DECLINED")
        self.store.set_attempt_reason(attempt_id, "vetoed", "review")
        self.store.db.execute("INSERT INTO write_vetoes VALUES(?,?,?)", (book, digest, 1))
        self.store.reject_read(book, "structure")

        def mainloop(window):
            from spsheet_core import review_style as ui

            notebook = find_named(window, "dashboard_tabs")
            select_tab(notebook, "tab_history")
            window.update()
            history = find_named(window, "history_table")
            self.assertEqual(tree_row(history, history.get_children()[0])["status"], "却下")
            history.selection_set(history.get_children()[0])
            window.update()
            find_button(window, "却下を解除").invoke()
            dialog = find_named(window, "veto_dialog")
            dialog.update()
            for label in ("選択した却下を解除", "閉じる"):
                btn = find_button(dialog, label)
                self.assertEqual(ui.control_clip_issues(dialog, btn), (), label)
            dialog.geometry("{}x{}".format(*dialog.minsize()))
            dialog.update()
            for label in ("選択した却下を解除", "閉じる"):
                btn = find_button(dialog, label)
                self.assertEqual(ui.control_clip_issues(dialog, btn), (), label)
            labels_text = [w.cget("text") for w in widgets(dialog) if isinstance(w, ttk.Label)]
            self.assertTrue(any("取得や変更案" in text for text in labels_text))
            tree = next(w for w in widgets(dialog) if isinstance(w, ttk.Treeview))
            self.assertEqual(tree.heading("digest", "text"), "却下した項目")
            tree.selection_set("read:structure")
            with patch("tkinter.messagebox.askyesno", return_value=True) as ask_read:
                find_button(dialog, "選択した却下を解除").invoke()
            self.assertIn("再依頼", ask_read.call_args.args[1])
            tree.selection_set(digest)
            self.store.create_attempt(book, "sheets_write", proposal_ref="e" * 64, state="APPLIED")
            with patch("tkinter.messagebox.askyesno", return_value=True) as ask_write:
                find_button(dialog, "選択した却下を解除").invoke()
            self.assertIn("再送", ask_write.call_args.args[1])
            self.assertEqual(self.store.list_vetoes(book), [])
            window.update()
            self.assertEqual(len(history.get_children()), 2)
            self.assertIn("却下", [tree_row(history, i)["status"] for i in history.get_children()])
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
            with patch.object(dashboard_data, "find_proposal", return_value=path), \
                 patch("spsheet_write.cli.main", return_value=0) as retry:
                find_button(window, "変更案を人が再確認").invoke()
                # The proposal is read in a worker thread.
                wait_until(window, lambda: retry.call_count == 1)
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
                wait_until(window, lambda: retry.call_count == 1, timeout=10)
                retry.assert_called_once()
            self.assertNotEqual(window.state(), "withdrawn")
            window.destroy()

        run_with_driver(mainloop, lambda: cli.dashboard(self.store, auto_fetch=False))

    def test_history_partial_search_renders_worker_results(self):
        root = tk_root()
        self.addCleanup(root.destroy)
        book = "synthetic-book"
        self.store.register_book(book, "合成台帳")
        self.store.create_attempt(book, "sheets_write", state="APPLIED")

        def mainloop(window):
            notebook = find_named(window, "dashboard_tabs")
            select_tab(notebook, "tab_history")
            window.update()
            history = find_named(window, "history_table")
            hist_filter = find_named(window, "history_filter")
            # A partial (non-exact) query takes the background scan path.
            hist_filter.insert(0, "合成")
            wait_until(window, lambda: [tree_row(history, i)["id"] for i in history.get_children()] == [book])
            hist_filter.delete(0, "end")
            hist_filter.insert(0, "zzz存在しない")
            wait_until(window, lambda: history.get_children() == ())
            window.destroy()

        run_with_driver(mainloop, lambda: cli.dashboard(self.store, auto_fetch=False))

    def test_retry_is_offered_only_for_unsent_sheets_and_gas_outcomes(self):
        for state in ("DECLINED", "ABORTED_PRE_SEND", "REVIEW"):
            for action in ("sheets_write", "gas"):
                self.assertTrue(dashboard_data.retry_offered(action, state), (action, state))
        self.assertTrue(dashboard_data.retry_offered("sheets_write", "REJECTED_NOT_APPLIED"))
        for state in ("APPLIED", "UNKNOWN", "DISPATCHING", "HISTORY_PENDING", "EXPORTED"):
            self.assertFalse(dashboard_data.retry_offered("sheets_write", state), state)
            self.assertFalse(dashboard_data.retry_offered("gas", state), state)
        self.assertFalse(dashboard_data.retry_offered("read", "DECLINED"))
        self.assertFalse(dashboard_data.retry_offered("release", "READY"))

    def test_undo_attempt_is_not_offered_the_normal_proposal_review(self):
        # The restore plan of an undo attempt is built in memory and never
        # written as a proposal file, so the history row must not offer the
        # proposal-file review; ordinary rows keep offering it.
        row = ("att-" + "a" * 32, None, "d" * 64, "synthetic-book", 0,
               "sheets_write", "DECLINED", 0, 1, "none", None)
        normal = dashboard_data.history_action_states(row[0], row, has_refs=True, comparing=False)
        self.assertTrue(normal["review_again"])
        undo = dashboard_data.history_action_states(
            row[0], row, has_refs=True, comparing=False, undo=True)
        self.assertFalse(undo["review_again"])
        self.assertFalse(dashboard_data.retry_offered("sheets_write", "DECLINED", undo=True))
        # The rest of the history row keeps its ordinary behaviour.
        for name, enabled in normal.items():
            if name != "review_again":
                self.assertEqual(undo[name], enabled, name)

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
                find_named(window, "scope_input_mode")
                a1_radio = next(
                    w for w in widgets(find_named(window, "scope_input_mode"))
                    if isinstance(w, ttk.Radiobutton) and str(w.cget("value")) == "a1"
                )
                a1_radio.invoke()
                entry = find_named(window, "scope_range")
                confirm = find_named(window, "scope_confirm")
                add_btn = find_named(window, "scope_add")
                self.assertEqual(entry.get(), "")
                entry.insert(0, "B1:D1")
                window.update()
                self.assertTrue(add_btn.instate(["disabled"]))
                confirm.invoke()
                window.update()
                add_btn.invoke()
                find_button(window, "このタブへの追記を許可").invoke()
                tree = find_named(window, "scope_tree")
                self.assertIn("受付", tree_row(tree, tree.get_children()[0])["target"])
                tree.selection_set(*tree.get_children())
                find_button(window, "選択した許可を削除").invoke()
                self.assertEqual(tree.get_children(), ())
                entry.insert(0, "B1:D1")
                window.update()
                confirm.invoke()
                add_btn.invoke()
                find_button(window, "このタブへの追記を許可").invoke()
                find_button(window, "下書きに反映").invoke()
            else:
                find_button(window, "取得・追記できる範囲を設定").invoke()
                find_button(window, "設定を確認").invoke()
                # Closing with an applied but unsaved scope draft asks once and keeps state on cancel.
                with patch("tkinter.messagebox.askokcancel", return_value=False) as discard_cancel:
                    find_button(window, "キャンセル").invoke()
                discard_cancel.assert_called_once()
                self.assertEqual(discard_cancel.call_args.kwargs["default"], "cancel")
                self.assertTrue(window.winfo_exists())
                with patch("tkinter.messagebox.askokcancel", return_value=True) as discard_ok:
                    find_button(window, "キャンセル").invoke()
                discard_ok.assert_called_once()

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
                group = find_named(window, f"rule_{action}")
                values = [str(w.cget("value")) for w in widgets(group) if isinstance(w, ttk.Radiobutton)]
                self.assertNotIn("許可", values)
                if action in permissions.ALWAYS_REVIEWED:
                    checks = [w for w in widgets(group) if isinstance(w, ttk.Checkbutton)]
                    self.assertEqual(len(checks), 1)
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
            self.assertIn(new_id, {row[0] for row in self.store.db.execute(management_reads.BOOKS)})
            # Switch to independent History tab and verify its button is mapped.
            select_tab(notebook, "tab_history")
            root.update()
            hist_pane = find_named(notebook, "tab_history")
            hist_btn = find_button(hist_pane, "選択したファイルの権限を開く")
            self.assertTrue(hist_btn.winfo_ismapped())
            copy_btn = find_named(hist_pane, "copy_reference_button")
            self.assertTrue(copy_btn.winfo_ismapped())
            for label in ("依頼の詳細", "診断情報をコピー", "IDをコピー",
                          "シートを開く", "変更案を人が再確認", "現在値と提案を照合", "却下を解除"):
                control = find_button(hist_pane, label)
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
                wait_until(root, lambda: [tree_row(table, i)["status"] for i in table.get_children()] == [label])
                matches = table.get_children()
                self.assertEqual([tree_row(table, i)["status"] for i in matches], [label])
                table.selection_set(matches[0])
                root.update()
                self.assertEqual(copy_btn.cget("text"), "提案参照をコピー")
                copy_btn.invoke()
                copied.assert_called_with(reference)
                hist_filter.delete(0, "end")
            wait_until(root, lambda: find_button(root, "依頼の詳細").instate(["disabled"]))
            # Redrawing the list clears the selection, so row actions must be disabled too.
            for label in ("依頼の詳細", "選択したファイルの権限を開く"):
                self.assertTrue(find_button(root, label).instate(["disabled"]), label)
            self.assertTrue(copy_btn.instate(["disabled"]))
            for label, summary_expected, dev_expected in (
                ("結果不明", ("再送せず", "未選択", "1件"), ("UNKNOWN",)),
                ("共有済み", ("共有しました",), ("data/structure-20261215-123456-123456.json", "共有の記録", "CONFIRMED", "d" * 64)),
            ):
                table.selection_set(tree_find(table, "status", label))
                root.update()

                def inspect_detail(dialog=None, *, _summary=summary_expected, _dev=dev_expected, _label=label):
                    from spsheet_core import review_style as ui

                    dialog = find_named(root, "attempt_detail_dialog")
                    dialog.update()
                    initial_height = dialog.winfo_height()
                    conclusion_text = find_named(dialog, "detail_conclusion_text").cget("text")
                    summary_text = conclusion_text + "\n\n" + find_named(dialog, "detail_summary_text").cget("text")
                    for text in _summary:
                        self.assertIn(text, summary_text)
                    self.assertNotIn("UNKNOWN", summary_text)
                    self.assertNotIn("CONFIRMED", summary_text)
                    if _label == "結果不明":
                        req_row = find_named(dialog, "detail_request_row")
                        copy_req = find_named(req_row, "detail_copy_request")
                        self.assertEqual(ui.control_clip_issues(dialog, copy_req), ())
                        req_labels = [w.cget("text") for w in widgets(req_row) if isinstance(w, ttk.Label)]
                        self.assertTrue(any(dashboard_data.short_request_ref(request_ref) in t for t in req_labels))
                        self.assertFalse(any(request_ref in t for t in req_labels))
                        copy_req.invoke()
                        copied.assert_called_with(request_ref)
                    find_named(dialog, "detail_toggle").invoke()
                    root.update()
                    dev_box = find_named(dialog, "detail_developer_text")
                    self.assertEqual(str(dev_box.cget("relief")), "flat")
                    self.assertEqual(str(dev_box.cget("highlightbackground")), ui.LINE)
                    dev_text = dev_box.get("1.0", "end")
                    for text in _dev:
                        self.assertIn(text, dev_text)
                    if _label == "結果不明":
                        self.assertNotIn("共有の記録", dev_text)
                    find_named(dialog, "detail_toggle").invoke()
                    dialog.update()
                    self.assertGreaterEqual(dialog.winfo_height(), initial_height - 2)
                    find_button(dialog, "閉じる").invoke()

                root.after(20, inspect_detail)
                find_button(root, "依頼の詳細").invoke()
                if label == "結果不明":
                    self.assertEqual(copy_btn.cget("text"), "依頼番号をコピー")
                    copy_btn.invoke()
                    copied.assert_called_with(request_ref)
            table.selection_set(tree_find(table, "status", "結果不明"))
            root.update()
            with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as copied_id, \
                 patch.object(cli.webbrowser, "open") as open_url:
                find_button(hist_pane, "IDをコピー").invoke()
                copied_id.assert_called_with("synthetic-id")
                find_button(hist_pane, "シートを開く").invoke()
                open_url.assert_called_with("https://docs.google.com/spreadsheets/d/synthetic-id/edit")
            with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as copied_diag:
                find_button(root, "診断情報をコピー").invoke()
                diagnostic = copied_diag.call_args.args[0]
                self.assertIn("state=UNKNOWN", diagnostic)
                self.assertNotIn("synthetic-id", diagnostic)
            select_tab(notebook, "tab_permissions")
            root.update()
            def select_rule(action, mode):
                group = find_named(root, f"rule_{action}")
                if action in permissions.ALWAYS_REVIEWED:
                    checkbox = next(w for w in widgets(group) if isinstance(w, ttk.Checkbutton))
                    want_denied = mode == "禁止"
                    current_denied = bool(root.tk.getboolean(root.getvar(str(checkbox.cget("variable")))))
                    if current_denied != want_denied:
                        checkbox.invoke()
                    return
                button = next(w for w in widgets(group)
                              if isinstance(w, ttk.Radiobutton) and str(w.cget("value")) == mode)
                button.invoke()

            control = find_button(root, "自動実行を一時停止")
            select_rule("cells", "禁止")
            root.update()

            def choose_draft(label):
                dialog = find_named(root, "unsaved_dialog")
                find_button(dialog, label).invoke()

            root.after(20, lambda: choose_draft("編集に戻る"))
            with patch("tkinter.messagebox.askyesno", return_value=True) as confirm_pause:
                control.invoke()
                self.assertFalse(self.store.paused())
                confirm_pause.assert_not_called()

            select_rule("cells", "禁止")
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
            # Touched then restored, already-selected (no click for a checkbox), then both transitions.
            for edits, expect_prompt in (
                (("確認", "禁止"), True),
                (("禁止",), False),
                (("確認",), True),
                (("禁止",), True),
            ):
                paused = self.store.paused()
                for mode in edits:
                    select_rule("cells", mode)
                root.update()
                with patch.object(tk.Toplevel, "wait_window", side_effect=lambda: choose_draft("保存")) as prompt:
                    control.invoke()
                    if expect_prompt:
                        prompt.assert_called_once()
                    else:
                        prompt.assert_not_called()
                root.update()
                self.assertEqual(self.store.paused(), not paused)
                self.assertEqual(control.cget("text"), "自動実行を一時停止" if paused else "自動実行を再開")
                self.assertEqual(self.store.mode(new_id, "cells"), edits[-1])
            find_button(root, "閉じる").invoke()

        with patch.object(access_scopes, "fetch_book_info", return_value=("合成ブック", [
                {"id": 0, "name": "明細", "rows": 50, "columns": 10}])), \
             patch("tkinter.messagebox.askyesno", return_value=True):
            run_with_driver(mainloop, lambda: cli.dashboard(self.store), timeout_ms=120000)
        self.assertTrue(self.store.paused())

    def test_environment_check_summary_reports_status_guidance_and_boundary(self):
        ok_badge, ok_report, ok_state = dashboard_data.environment_check_summary([
            ("作業フォルダ", True, "unused-guidance"),
            ("確認画面", True, "unused-tk-guidance"),
        ])
        self.assertTrue(ok_state)
        self.assertEqual(ok_badge, "環境: OK（2/2）")
        self.assertIn("OK　作業フォルダ", ok_report)
        self.assertNotIn("unused-guidance", ok_report)
        self.assertIn(diagnostics.BOUNDARY_NOTICE, ok_report)

        warn_badge, warn_report, warn_state = dashboard_data.environment_check_summary([
            ("作業フォルダ", True, "unused-guidance"),
            ("実行前フックの保護対象", False, "保護対象を確認してください．"),
        ])
        self.assertFalse(warn_state)
        self.assertEqual(warn_badge, "環境: 要対応 1件（1/2）")
        self.assertIn("要対応　実行前フックの保護対象", warn_report)
        self.assertIn("保護対象を確認してください．", warn_report)
        self.assertIn(diagnostics.BOUNDARY_NOTICE, warn_report)

        empty_badge, empty_report, empty_state = dashboard_data.environment_check_summary([])
        self.assertFalse(empty_state)
        self.assertIn("確認項目なし", empty_badge)
        self.assertIn("実シートへの接続は検査していません", empty_report)

    def test_reference_labels_and_detail_sections_hide_internal_codes_from_summary(self):
        req = "R-" + "a" * 32
        att = "att-" + "b" * 32
        prop = "c" * 64
        self.assertEqual(dashboard_data.reference_kind(req), "依頼番号")
        self.assertEqual(dashboard_data.short_request_ref(req), "R-" + "a" * 8 + "…")
        self.assertEqual(dashboard_data.short_request_ref("R-1234"), "R-1234")
        self.assertEqual(dashboard_data.short_request_ref(""), "")
        self.assertEqual(dashboard_data.reference_kind(att), "履歴ID")
        self.assertEqual(dashboard_data.reference_kind(att), "履歴ID")
        self.assertEqual(dashboard_data.reference_kind(prop), "提案参照")
        self.assertIsNone(dashboard_data.reference_kind(""))
        refs = (req, att, prop)
        self.assertEqual(dashboard_data.copy_reference_label(refs, ""), "依頼番号をコピー")
        self.assertEqual(dashboard_data.copy_reference_label(refs, att.upper()), "履歴IDをコピー")
        self.assertEqual(dashboard_data.copy_reference_label(refs, prop), "提案参照をコピー")
        self.assertEqual(dashboard_data.copy_reference_label((), ""), "番号をコピー")
        self.assertIn("提案参照", dashboard_data.copy_reference_tooltip(refs, prop))

        attempt_id = self.store.create_attempt(
            "book", "sheets_write", request_ref=req, proposal_ref=prop,
            state="UNKNOWN", selected_count=2, unselected_count=1,
        )
        self.store.set_attempt_reason(attempt_id, "connection", "dispatch")
        summary, developer = dashboard_data.attempt_detail_sections(self.store, self.store.attempt(attempt_id))
        self.assertIn("再送せず", summary)
        self.assertIn("提案 3件（選択 2件・未選択 1件）", summary)
        for hidden in ("UNKNOWN", "connection", "dispatch", req, attempt_id, prop):
            self.assertNotIn(hidden, summary)
            self.assertIn(hidden, developer)

        pending = self.store.create_attempt("book", "sheets_write", state="HISTORY_PENDING")
        with self.store.db:
            self.store.db.execute("UPDATE attempts SET effect='none' WHERE attempt_id=?", (pending,))
        pending_summary, _ = dashboard_data.attempt_detail_sections(self.store, self.store.attempt(pending))
        self.assertIn("送信は拒否されました", pending_summary)

        gas_attempt = self.store.create_attempt("book", "gas", state="DISPATCHING")
        self.store.db.execute("INSERT INTO gas_candidate_intents VALUES(?,?,?,?,?,?)",
                              (gas_attempt, "cand-1", "a" * 64, "rel-base", "INTENT", 1))
        gas_summary, gas_dev = dashboard_data.attempt_detail_sections(self.store, self.store.attempt(gas_attempt))
        self.assertIn("再出力しないでください", gas_summary)
        self.assertNotIn("INTENT", gas_summary)
        self.assertIn("cand-1", gas_dev)

    def test_pseudonym_status_and_import_summary_never_expose_secret_key(self):
        from spsheet_core import projects
        from spsheet_get import cell_exports

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = root / "workspace"
            workspace.mkdir()
            home = root / "home"
            with patch.object(access, "home", return_value=home), chdir(workspace):
                src = projects.project("src", create=True)
                dst = projects.project("dst", create=True)
                self.assertEqual(dashboard_data.project_pseudonym_status("src")["state"], "missing")
                self.assertFalse(home.exists())

                names = cell_exports.project_pseudonyms(src)
                names.index.setdefault("sheet", {})["digest-a"] = "シート_1"
                names.updated.add("sheet")
                cell_exports.save_index(src, names)

                status = dashboard_data.project_pseudonym_status("src")
                self.assertEqual((status["state"], status["slots"], status["entries"]), ("present", 1, 1))
                bundle_path = root / "bundle.json"
                exported = dashboard_data.save_project_pseudonyms("src", bundle_path)
                self.assertEqual((exported["project"], exported["slots"], exported["entries"]), ("src", 1, 1))
                self.assertNotIn("key", exported)

                raw = bundle_path.read_bytes()
                imported = dashboard_data.import_project_pseudonyms_summary("dst", raw)
                self.assertEqual(imported["mode_label"], "新規に取り込み")
                self.assertEqual((imported["file_entries"], imported["total_entries"]), (1, 1))
                self.assertNotIn("key", imported)

                reimported = dashboard_data.import_project_pseudonyms_summary("dst", raw)
                self.assertEqual(reimported["mode_label"], "同じ鍵の情報を追加・照合")
                self.assertEqual(reimported["total_entries"], 1)

                other = projects.project("other", create=True)
                cell_exports.project_pseudonyms(other)
                with self.assertRaises(ValueError):
                    dashboard_data.import_project_pseudonyms_summary("other", raw)

                # Corrupt marker is reported as unknown rather than missing.
                (dst / ".spsheet-project-id").write_text("bad-format", encoding="ascii")
                self.assertEqual(dashboard_data.project_pseudonym_status("dst")["state"], "unknown")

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
        self.assertEqual(dashboard_data.attempt_state("DECLINED", "none", "sheets_write"), "見送り")
        self.assertEqual(dashboard_data.attempt_state("DECLINED", "none", "sheets_write", "vetoed"), "却下")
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
            self.assertEqual(rows[dashboard_data._short_id(vetoed_id)], "却下")
            self.assertEqual(rows[dashboard_data._short_id(plain_id)], "見送り")
            window.destroy()

        run_with_driver(mainloop, lambda: cli.dashboard(self.store, auto_fetch=False))

    def test_dashboard_stacked_900x560_keeps_both_panes_usable(self):
        from spsheet_core import review_style as ui

        tk_root().destroy()
        first = "synthetic-ledger-0123456789"
        second = "synthetic-ledger-9876543210"
        self.store.register_book(first, "合成 経理台帳")
        self.store.register_book(second, "合成 入金台帳")

        def mainloop(window):
            window.geometry("900x560")
            window.update_idletasks()
            window.update()
            book_table = find_named(window, "book_table")
            book_filter = find_named(window, "book_filter")
            editor = next(w for w in widgets(window) if isinstance(w, permissions.PermissionEditor))
            self.assertEqual(ui.control_clip_issues(window, book_filter), ())
            row_bbox = book_table.bbox(first)
            self.assertTrue(row_bbox)
            self.assertGreaterEqual(row_bbox[1] + row_bbox[3], 50)
            self.assertLessEqual(row_bbox[1] + row_bbox[3], book_table.winfo_height())
            for label in ("名前・タブを再取得", "このファイルの却下", "ブラウザで開く", "IDをコピー",
                          "変更を戻す", "許可をすべて取り消す", "変更を保存"):
                btn = find_button(window, label)
                self.assertEqual(ui.control_clip_issues(window, btn), (), label)
            header_card = editor.scroller.inner.winfo_children()[0]
            self.assertFalse(editor.status_box.winfo_ismapped())
            self.assertGreaterEqual(editor.scroller.canvas.winfo_height(), header_card.winfo_reqheight())
            editor.status_var.set("確認用の通知です．")
            window.update_idletasks()
            window.update()
            self.assertTrue(editor.status_box.winfo_ismapped())
            self.assertEqual(ui.control_clip_issues(window, find_button(window, "変更を保存")), ())
            editor.status_var.set("")
            window.update_idletasks()
            window.update()
            self.assertFalse(editor.status_box.winfo_ismapped())
            window.destroy()

        run_with_driver(mainloop, lambda: cli.dashboard(self.store, auto_fetch=False))


if __name__ == "__main__":
    unittest.main()
