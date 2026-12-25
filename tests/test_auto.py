import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from spsheet_core import access, outcome
from spsheet_write import cli, engine, sheet_review
from spsheet_write.changes import ChangePlan, ReviewError, SendRejected, approval_groups, selected_plan
from test_changes import ADD, existing, op, plan
from test_write import PLAN, SID, metadata
from tk_support import close_on_failure, find_named, raise_first, tk_root, widgets


class AutoTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Diagnostics written by the engine must stay in the temporary home.
        self.enterContext(patch.object(access, "home", return_value=self.home / "state"))
        self.store = engine.Store(self.home / "history.sqlite")
        self.addCleanup(self.store.db.close)
        self.http = Mock()
        self.http.fetch_sheet_metadata.return_value = metadata()
        self.connect = Mock(return_value=self.http)

    def allow(self, *actions):
        self.store.update(SID, {a: ("許可", 0) for a in actions})

    def process(self, proposal, **options):
        return engine.process(self.store, proposal, self.connect, **options)

    def test_review_backup_is_frozen_hidden_and_precedes_only_selected_changes(self):
        from spsheet_write.approval import approve

        proposal = plan(op("tabColor", color="ACCENT1"), op("visibility", hidden=False), ADD)
        chosen = selected_plan(proposal, approval_groups(proposal), [True, False])
        reviewed = cli.target(self.http, chosen, backup=True)
        ticket = reviewed.ticket
        self.assertEqual(ticket.ordered_op_ids, (0, 1))
        ((name, gid),) = ticket.backups
        self.assertRegex(name, r"^_BACKUP_\d{8}_\d{6}_明細$")
        self.assertTrue(any(name in row.text for row in ticket.render_model))
        with self.assertRaises(ReviewError):
            approve(ticket, "policy")
        cli.apply_once(self.http, chosen, reviewed)
        copy, hide, color, show = self.http.batch_update.call_args.args[1]["requests"]
        self.assertEqual(
            copy["duplicateSheet"], dict(sourceSheetId=0, newSheetId=gid, newSheetName=name, insertSheetIndex=1)
        )
        self.assertEqual(hide["updateSheetProperties"]["properties"], dict(sheetId=gid, hidden=True))
        self.assertEqual(color["updateSheetProperties"]["properties"]["sheetId"], 0)
        self.assertFalse(show["updateSheetProperties"]["properties"]["hidden"])
        self.assertFalse(cli.target(self.http, chosen).ticket.backups)
        self.assertFalse(cli.target(self.http, plan(ADD), backup=True).ticket.backups)

    def test_backup_copies_do_not_change_where_new_tabs_end_up(self):
        def order(backup):
            tabs = ["明細"]
            changes = (
                op("add", "追加", rows=1, cols=1),
                op("duplicate", "複製", source="明細"),
                op("duplicate", "先頭", source="明細", position="first"),
                op("tabColor", color="ACCENT1"),
            )
            for request in json.loads(cli.target(self.http, plan(*changes), backup=backup).ticket.payload)["requests"]:
                if body := request.get("duplicateSheet"):
                    tabs.insert(body["insertSheetIndex"], body["newSheetName"])
                elif body := request.get("addSheet"):
                    self.assertNotIn("index", body["properties"])
                    tabs.append(body["properties"]["title"])
            return [name for name in tabs if not name.startswith("_BACKUP_")]

        self.assertEqual(order(False), ["先頭", "明細", "追加", "複製"])
        self.assertEqual(order(True), order(False))

    def test_backup_skips_tab_whose_writes_are_all_unchanged(self):
        from spsheet_write.approval import backup_sources
        from spsheet_write.changes import compile_changes, entered, omit_unchanged

        same = plan(op("write", range="A1", values=[[1]]))
        batch = compile_changes(same, metadata())
        omit_unchanged(same, batch, {(0, 0, 0): {"userEnteredValue": entered(1)}})
        self.assertEqual(batch.unchanged, {0})
        self.assertEqual(backup_sources(same, batch.unchanged), [])

    def test_backup_respects_create_ban_and_existing_backup(self):
        edit = op("tabColor", color=None)
        existing_copy = op("duplicate", "_BACKUP_明細", source="明細", hidden=True)
        self.assertFalse(cli.target(self.http, plan(existing_copy, edit), backup=True).ticket.backups)
        proposal = plan(edit)
        reviewed = cli.target(self.http, proposal, backup=True)
        digest = self.store.claim(proposal)
        attempt = self.store.attempt_for(digest)
        self.store.transition_attempt(attempt, "PREPARED", "REVIEW")
        self.store.update(SID, {"create": ("禁止", 0)})
        session = engine.Session(self.store, digest, attempt_id=attempt, proposal=proposal)
        with self.assertRaisesRegex(ReviewError, "禁止"):
            cli.apply_once(self.http, proposal, reviewed, before_send=session.before_send)
        self.http.batch_update.assert_not_called()

    def test_group_veto_matches_renamed_tab_and_can_be_restored(self):
        original = ChangePlan(
            SID,
            "説明A",
            {"明細": 0, "別": 1},
            [
                op("add", "入力", rows=10, cols=2, group="first"),
                op("add", "設定", rows=10, cols=2, group="second"),
            ],
        )
        groups = engine.approval_groups(original)
        self.assertEqual(len(groups), 2)
        self.store.reject_groups(original, [1])
        renamed = ChangePlan(
            SID,
            "別の説明",
            {"名前変更": 0, "別": 1},
            [
                op("add", "入力", rows=10, cols=2, group="renamed"),
                op("add", "設定", rows=10, cols=2, group="second"),
            ],
        )
        self.assertEqual(self.store.blocked_groups(renamed), [(1, (1,))])
        allowed, denied = self.store.without_vetoed_groups(renamed)
        self.assertEqual((len(allowed.changes), denied), (1, [1]))
        self.assertEqual(list(self.store.veto_labels(SID).values()), ["入力：add"])  # For the person's release list.
        for digest, _ in self.store.list_vetoes(SID):  # Production release path.
            self.assertTrue(self.store.restore_veto(SID, digest))
        self.assertEqual(self.store.blocked_groups(renamed), [])
        self.assertEqual(self.store.veto_labels(SID), {})

    def test_writing_empty_text_counts_as_clearing(self):
        self.assertTrue(engine.destructive(op("write", "明細", range="A1", values=[[""]])))

    def _dispatch_write(self, proposal, previous):
        from spsheet_write.changes import Reviewed

        reviewed = Reviewed("合成データ", {}, previous, None, ticket=Mock(backups=()))
        digest = self.store.claim(proposal)
        attempt = self.store.attempt_for(digest)
        self.store.transition_attempt(attempt, "PREPARED", "REVIEW")
        session = engine.Session(self.store, digest, attempt_id=attempt, proposal=proposal)
        session.before_send(proposal, reviewed)
        return digest, attempt, session

    def test_pre_send_values_recorded_from_fresh_snapshot_and_kept_for_unknown(self):
        proposal = plan(op("write", range="B2", values=[["新"]]))
        previous = {(0, 1, 1): {"userEnteredValue": {"stringValue": "旧"}}}
        digest, attempt, _session = self._dispatch_write(proposal, previous)
        self.assertEqual(self.store.pre_send_values(attempt), {"v": 1, "cells": [[0, 1, 1, {"stringValue": "旧"}]]})
        self.assertTrue(self.store.close_attempt(digest, attempt, "結果未確認", "UNKNOWN"))
        self.assertIsNotNone(self.store.pre_send_values(attempt))
        # A verified not-applied resolution drops the values and the same
        # proposal becomes retryable again -- exactly once, never resent here.
        self.assertTrue(self.store.resolve_write(attempt, "UNKNOWN", applied=False))
        self.assertIsNone(self.store.pre_send_values(attempt))
        self.assertIsNotNone(self.store.claim_retry(proposal))

    def test_pre_send_values_dropped_when_resolved_applied(self):
        proposal = plan(op("write", range="B2", values=[["新"]]))
        digest, attempt, _session = self._dispatch_write(proposal, {})
        self.assertEqual(self.store.pre_send_values(attempt), {"v": 1, "cells": [[0, 1, 1, {}]]})
        self.assertTrue(self.store.resolve_write(attempt, "DISPATCHING", applied=True))
        self.assertIsNone(self.store.pre_send_values(attempt))
        self.assertIsNone(self.store.claim_retry(proposal))
        self.assertFalse(self.store.resolve_write(attempt, "DISPATCHING", applied=False))

    def test_pre_send_values_only_for_plain_writes_and_never_block_the_send(self):
        # A non-write operation records nothing but still dispatches.
        format_proposal = plan(op("tabColor", color="ACCENT1"))
        digest, attempt, _session = self._dispatch_write(format_proposal, {})
        self.assertIsNone(self.store.pre_send_values(attempt))
        self.assertEqual(self.store.attempt(attempt)[6], "DISPATCHING")
        self.assertTrue(self.store.resolve_write(attempt, "DISPATCHING", applied=False))
        # An observed value this cannot certify also records nothing.
        proposal = plan(op("write", range="B2", values=[["新"]]))
        weird = {(0, 1, 1): {"userEnteredValue": {"errorValue": "broken"}}}
        _digest, attempt2, _s2 = self._dispatch_write(proposal, weird)
        self.assertIsNone(self.store.pre_send_values(attempt2))
        self.assertEqual(self.store.attempt(attempt2)[6], "DISPATCHING")
        # Mixed operations and ranges over the cell cap also record nothing.
        from spsheet_write.changes import Reviewed

        empty = Reviewed("合成データ", {}, {}, None)
        self.assertIsNone(
            engine._pre_send_payload(
                plan(op("tabColor", color="ACCENT1"), op("write", range="B2", values=[["新"]])), empty
            )
        )
        wide = plan(op("write", range="A1:AY101", values=[["x"] * 51 for _ in range(101)]))
        self.assertIsNone(engine._pre_send_payload(wide, empty))

    def test_pre_send_values_dropped_after_a_confirmed_send(self):
        proposal = plan(op("write", range="B2", values=[["新"]]))

        def fetch(_book, *, params):
            result = metadata()
            if "ranges" in params:
                result["sheets"][0]["data"] = [{"startRow": 1, "startColumn": 1, "rowData": [{"values": [{}]}]}]
            return result

        self.http.fetch_sheet_metadata.side_effect = fetch
        reviewed = cli.target(self.http, proposal)
        digest = self.store.claim(proposal)
        attempt = self.store.attempt_for(digest)
        self.store.transition_attempt(attempt, "PREPARED", "REVIEW")
        session = engine.Session(self.store, digest, attempt_id=attempt, proposal=proposal)
        gid = cli.apply_once(
            self.http, proposal, reviewed, on_approval=session.on_approval, before_send=session.before_send
        )
        self.assertIsNotNone(self.store.pre_send_values(attempt))  # recorded at dispatch
        session.applied(gid)
        self.assertIsNone(self.store.pre_send_values(attempt))
        self.assertEqual(self.store.attempt(attempt)[6], "APPLIED")
        self.assertEqual(self.http.batch_update.call_count, 1)  # sent exactly once

    def test_veto_survives_regrouping_and_keeps_other_books_separate(self):
        a = op("add", "入力", rows=10, cols=2, group="together")
        b = op("add", "設定", rows=10, cols=2, group="together")
        original = ChangePlan(SID, "説明", {}, [a, b])
        self.store.reject_groups(original, [1])
        split = ChangePlan(SID, "説明", {}, [dict(b, group="another")])
        self.assertEqual(self.store.blocked_groups(split), [(1, (1,))])
        merged = ChangePlan(SID, "説明", {}, [a, b, op("add", "集計", rows=10, cols=2, group="together")])
        self.assertEqual(self.store.blocked_groups(merged), [(1, (1, 2, 3))])
        self.assertEqual(self.store.blocked_groups(ChangePlan("different-book" * 3, "説明", {}, [b])), [])
        for digest, _ in self.store.list_vetoes(SID):  # Production release path.
            self.assertTrue(self.store.restore_veto(SID, digest))
        self.assertEqual(self.store.blocked_groups(split), [])

    def test_mixed_veto_only_sends_unblocked_groups(self):
        proposal = plan(op("add", "設定", rows=10, cols=2), ADD)
        self.store.reject_groups(proposal, [1])
        self.allow("create")
        result = self.accepting(proposal)
        self.assertEqual(result.status, "applied_subset", result.message)
        public = result.project("write", "R-" + "1" * 32)
        self.assertEqual(public["applied_ops"], [2])
        self.assertEqual(public["denied_ops"], [1])
        self.assertEqual((public["selected_count"], public["unselected_count"]), (1, 1))
        self.http.batch_update.assert_called_once()
        self.assertEqual(self.process(proposal).status, "duplicate")
        self.http.batch_update.assert_called_once()

    def test_append_reentry_keeps_unsent_group_and_requires_fresh_permission(self):
        proposal = plan(op("append", values=[[1]]), ADD)
        groups = approval_groups(proposal)
        append = selected_plan(proposal, groups, [True, False])
        add = selected_plan(proposal, groups, [False, True])
        self.assertEqual(self.accepting(proposal, selected=append).status, "applied_subset")
        self.assertEqual(self.accepting(proposal, selected=add).status, "applied_subset")
        self.assertEqual(self.accepting(proposal, selected=add).status, "rejected")
        for _ in range(2):
            self.assertEqual(self.accepting(proposal, selected=append, permit_append=True).status, "applied_subset")
        self.assertEqual(self.http.batch_update.call_count, 4)

    def test_sent_original_proposal_ops_cannot_be_resent_in_either_outcome(self):
        for outcome_name, failure, first_status in (
            ("applied", None, "applied"),
            ("unknown", TimeoutError(), "unknown"),
        ):
            with self.subTest(outcome=outcome_name):
                self.store.db.close()
                self.store = engine.Store(self.home / f"history-{outcome_name}.sqlite")
                self.addCleanup(self.store.db.close)
                self.http.batch_update.reset_mock()
                self.http.batch_update.side_effect = None
                self.allow("append", "create")
                proposal = plan(op("append", values=[[1]]), ADD)
                self.http.batch_update.side_effect = failure
                self.assertEqual(self.accepting(proposal).status, first_status)
                self.assertEqual(self.http.batch_update.call_count, 1)
                self.http.batch_update.side_effect = None
                groups = approval_groups(proposal)
                # Selecting only the already-sent non-append operation must not resend it.
                only_add = selected_plan(proposal, groups, [False, True])
                stopped = "rejected" if outcome_name == "applied" else "duplicate"
                self.assertEqual(self.accepting(proposal, selected=only_add).status, stopped)
                self.assertEqual(self.http.batch_update.call_count, 1)
                # Permitting the append must not carry the already-sent non-append along.
                permitted = self.accepting(proposal, permit_append=True)
                self.assertEqual(permitted.status, stopped)
                self.assertEqual(self.http.batch_update.call_count, 1)
                if outcome_name == "applied":
                    # Re-entering only the permitted append of that proposal stays
                    # allowed (in a fresh history: the full-permit attempt above
                    # consumed its one-time authorization even though it was stopped).
                    self.store.db.close()
                    self.store = engine.Store(self.home / "history-applied-append.sqlite")
                    self.addCleanup(self.store.db.close)
                    self.http.batch_update.reset_mock()
                    self.allow("append", "create")
                    resent = plan(op("append", values=[[1]]), ADD)
                    self.assertEqual(self.accepting(resent).status, "applied")
                    only_append = selected_plan(resent, approval_groups(resent), [True, False])
                    permitted_append = self.accepting(resent, selected=only_append, permit_append=True)
                    self.assertEqual(permitted_append.status, "applied_subset")
                    self.assertEqual(self.http.batch_update.call_count, 2)

    def test_veto_filtered_retry_subset_cannot_be_resent_as_fresh_proposal(self):
        for outcome_name, failure, first_status in (
            ("applied", None, "applied_subset"),
            ("unknown", TimeoutError(), "unknown"),
        ):
            with self.subTest(outcome=outcome_name):
                self.store.db.close()
                self.store = engine.Store(self.home / f"retry-history-{outcome_name}.sqlite")
                self.addCleanup(self.store.db.close)
                self.http.batch_update.reset_mock()
                self.http.batch_update.side_effect = None
                proposal = plan(op("add", "設定", rows=10, cols=2), ADD)
                with patch.object(cli, "review", return_value=1):
                    self.assertEqual(self.process(proposal).status, "declined")
                self.store.reject_groups(proposal, [1])
                self.allow("create")
                self.http.batch_update.side_effect = failure
                self.assertEqual(self.accepting(proposal).status, first_status)
                self.assertEqual(self.http.batch_update.call_count, 1)
                self.http.batch_update.side_effect = None
                # The retry trial reserved a random digest; its subset fingerprint
                # must still stop the same operation arriving as a fresh proposal.
                stopped = "rejected" if outcome_name == "applied" else "duplicate"
                self.assertEqual(self.accepting(plan(ADD)).status, stopped)
                self.assertEqual(self.http.batch_update.call_count, 1)

    def test_manual_partial_selection_blocks_fresh_subset_resend(self):
        # No create grant: the decision stays manual, so the mocked screen
        # is what selects the subset (an automatic path would send it all).
        proposal = plan(op("add", "設定", rows=10, cols=2), ADD)
        selected = selected_plan(proposal, approval_groups(proposal), [False, True])
        self.assertEqual(self.accepting(proposal, selected=selected).status, "applied_subset")
        self.assertEqual(self.http.batch_update.call_count, 1)
        self.assertEqual(self.accepting(plan(ADD)).status, "duplicate")
        self.assertEqual(self.accepting(proposal, selected=selected).status, "duplicate")
        self.assertEqual(self.http.batch_update.call_count, 1)

    def test_gas_veto_is_scoped_to_source_and_edit(self):
        a = {"file": "Code.gs", "old": "f();", "new": "g();"}
        b = {"file": "Util.gs", "new": "function util() {}"}
        self.store.reject_gas_edits(SID, [a, b], [2])
        self.assertEqual(self.store.gas_vetoes(SID, [b, a]), [1])
        self.assertEqual(self.store.gas_vetoes("other-book", [b]), [])
        [(digest, _)] = self.store.list_vetoes(SID)
        self.assertTrue(self.store.restore_veto(SID, digest))
        self.assertEqual(self.store.gas_vetoes(SID, [b]), [])

    def test_read_or_gas_veto_alone_never_recomputes_groups(self):
        # A1 acceptance: 2 groups, structure veto present -> approval_groups once.
        proposal = plan(
            op("add", "設定", rows=10, cols=2, group="one"),
            op("write", "明細", range="A1", values=[[{"formula": "='設定'!A1"}]], group="one"),
            op("add", "入力", rows=10, cols=2, group="two"),
        )
        self.store.reject_read(SID, "structure")
        with patch.object(engine, "approval_groups", wraps=engine.approval_groups) as groups:
            self.assertEqual(self.store.blocked_groups(proposal), [])
            self.assertEqual(self.store.blocked_groups(proposal), [])
            allowed, denied = self.store.without_vetoed_groups(proposal)
            self.assertIs(allowed, proposal)
            self.assertEqual(denied, [])
        self.assertEqual(groups.call_count, 1)
        # A GAS edit veto alone never blocks Sheets groups either.
        gas_book = "gas-book-for-veto-test"
        self.store.reject_gas_edits(gas_book, [{"file": "Code.gs", "old": "f();", "new": "g();"}], [1])
        gas_plan = ChangePlan(
            gas_book,
            "説明",
            {"明細": 0},
            [
                op("add", "設定", rows=10, cols=2, group="one"),
                op("write", "明細", range="A1", values=[[{"formula": "='設定'!A1"}]], group="one"),
                op("add", "入力", rows=10, cols=2, group="two"),
            ],
        )
        with patch.object(engine, "approval_groups", wraps=engine.approval_groups) as groups:
            self.assertEqual(self.store.blocked_groups(gas_plan), [])
        self.assertEqual(groups.call_count, 1)

    def test_memberless_sheets_veto_no_longer_blocks(self):
        # Pre-members veto rows (no member rows) are legacy format: they no
        # longer block, so the change goes back to review like any other.
        # The migration script deletes these rows.
        proposal = plan(
            op("add", "設定", rows=10, cols=2, group="one"), op("add", "入力", rows=10, cols=2, group="two")
        )
        legacy_digest = engine.fingerprint(selected_plan(proposal, approval_groups(proposal), [True, False]))
        with self.store.db:
            self.store.db.execute("INSERT INTO write_vetoes VALUES(?,?,1)", (SID, legacy_digest))
            self.store.db.execute("INSERT INTO write_veto_labels VALUES(?,?,?)", (SID, legacy_digest, "設定：add"))
        self.assertEqual(self.store.blocked_groups(proposal), [])
        allowed, denied = self.store.without_vetoed_groups(proposal)
        self.assertIs(allowed, proposal)
        self.assertEqual(denied, [])
        # The row itself stays listed until the person releases it or migrates.
        self.assertTrue(self.store.restore_veto(SID, legacy_digest))

    def test_mutated_plan_dicts_are_rechecked(self):
        # Acceptance 1: mutating the same plan/dicts in place must not leave a
        # stale veto decision. The content stamp forces a rebuild.
        proposal = plan(
            op("add", "設定", rows=10, cols=2, group="one"), op("add", "入力", rows=10, cols=2, group="two")
        )
        self.store.reject_groups(proposal, [1])
        self.assertEqual(self.store.blocked_groups(proposal), [(1, (1,))])
        proposal.changes[0]["rows"] = 99  # Same dict, new content and veto key.
        self.assertEqual(self.store.blocked_groups(proposal), [])
        self.assertTrue(self.store.restore_veto(SID, self.store.list_vetoes(SID)[0][0]))

        grouped = plan(
            op("add", "設定", rows=10, cols=2, group="together"), op("add", "入力", rows=10, cols=2, group="together")
        )
        self.store.reject_groups(grouped, [1])
        self.assertEqual(self.store.blocked_groups(grouped), [(1, (1, 2))])
        grouped.changes[1]["group"] = "apart"  # Regrouping the same dicts splits the veto.
        self.assertEqual(self.store.blocked_groups(grouped), [(1, (1,)), (2, (2,))])

    def test_preparation_is_eager_before_send_and_retry_locks(self):
        # Acceptance 2: after claim prepared the plan outside any transaction,
        # neither start_send nor claim_retry may recompute groups under BEGIN.
        proposal = plan(
            op("add", "設定", rows=10, cols=2, group="one"),
            op("write", "明細", range="A1", values=[[{"formula": "='設定'!A1"}]], group="one"),
        )
        digest = self.store.claim(proposal)
        attempt = self.store.attempt_for(digest)
        self.assertTrue(self.store.transition_attempt(attempt, "PREPARED", "REVIEW"))
        self.allow("create")
        with patch.object(engine, "approval_groups", side_effect=AssertionError("recomputed under lock")):
            self.store.start_send(digest, proposal, attempt_id=attempt)
            self.store.rejected(digest, proposal, None, attempt)
            retry = self.store.claim_retry(proposal)
        self.assertIsNotNone(retry)

    def test_duplicate_reports_vetoed_retry_reason(self):
        proposal = plan(op("add", "設定", rows=10, cols=2), ADD)

        def reject_all(chosen, http, *, session, project=None):
            session.store.reject_groups(chosen, range(1, len(approval_groups(chosen)) + 1))
            session.decline_veto = True
            return 1

        with patch.object(cli, "review", reject_all):
            self.assertEqual(self.process(proposal).status, "declined")
        outcome = self.store.duplicate(proposal, retry=True)
        self.assertEqual((outcome.status, outcome.reason), ("duplicate", "vetoed"))
        self.assertIn("却下", outcome.message)
        # Known to be unsent: the person releases the rejection, there is nothing to reconcile.
        result = outcome.project("write", "R-" + "0" * 32)
        self.assertEqual((result["safe_next"], result["history"]), ("ask_human_review", "not_asserted"))
        for digest, _ in self.store.list_vetoes(SID):
            self.store.restore_veto(SID, digest)
        self.assertEqual(self.store.duplicate(proposal).reason, "retry_available")

    def test_duplicate_of_a_partly_rejected_plan_names_the_rejected_operations(self):
        proposal = plan(op("add", "設定", rows=10, cols=2), ADD)
        self.store.reject_groups(proposal, [1])
        allowed, _ = self.store.without_vetoed_groups(proposal)
        self.assertIsNotNone(self.store.claim(allowed))
        result = self.process(proposal)
        self.assertEqual((result.status, result.denied_ops, result.proposed_count), ("duplicate", [1], 2))

    def test_rejection_blocks_retry_until_released_then_requires_review(self):
        proposal = plan(op("add", "設定", rows=10, cols=2), ADD)

        def reject_all(chosen, http, *, session, project=None):
            # What the review's "却下" records before closing the window.
            session.store.reject_groups(chosen, range(1, len(approval_groups(chosen)) + 1))
            session.decline_veto = True
            return 1

        with patch.object(cli, "review", reject_all):
            self.assertEqual(self.process(proposal).status, "declined")
        self.assertEqual([row[2] for row in self.store.history()], ["却下"])
        review = Mock(return_value=1)
        with patch.object(cli, "review", review):
            for retry in (False, True):
                self.assertEqual(self.process(proposal, retry=retry).reason, "vetoed")
            self.assertIsNone(self.store.claim_retry(proposal))  # Even without the admission filter.
            for digest, _ in self.store.list_vetoes(SID):
                self.store.restore_veto(SID, digest)
            self.allow("create")  # A grant never skips the review a rejected plan now needs.
            self.assertEqual(self.process(proposal, retry=True).status, "declined")
            self.assertEqual(self.process(proposal).status, "declined")
        self.assertEqual(review.call_count, 2)
        self.http.batch_update.assert_not_called()

    def test_partial_rejection_then_close_is_mixed(self):
        proposal = plan(op("add", "設定", rows=10, cols=2), ADD)

        def reject_first(chosen, http, *, session, project=None):
            # What the review's per-group "却下" records before the person closes the window.
            session.store.reject_groups(chosen, [1])
            session.denied_ops, session.decline_veto = [1], True
            return 1

        with patch.object(cli, "review", reject_first):
            result = self.process(proposal)
        public = result.project("write", "R-" + "1" * 32)
        self.assertEqual((public["status"], public["effect"], public["denied_ops"]), ("mixed", "none", [1]))
        self.assertEqual([row[2] for row in self.store.history()], ["一部却下"])
        review = Mock(return_value=1)
        with patch.object(cli, "review", review):
            # While group 1 stays vetoed, resubmitting only reviews group 2 and closes as mixed.
            self.assertEqual(self.process(proposal).status, "mixed")
            self.assertEqual(review.call_count, 1)
            for digest, _ in self.store.list_vetoes(SID):
                self.store.restore_veto(SID, digest)
            # After releasing the veto, retry recognizes the "一部却下" job history and opens review.
            self.assertEqual(self.process(proposal, retry=True).status, "declined")
            self.assertEqual(review.call_count, 2)
        self.http.batch_update.assert_not_called()
        with self.assertRaises(ValueError):  # Every operation rejected is not mixed.
            outcome.Outcome("mixed", proposed_count=1, denied_ops=[1])

    @staticmethod
    def send_selected(proposal, http, session, *, append_permission=None):
        # Substitute the decision only; exercise the real preflight, reservation and dispatch.
        reviewed = cli.target(http, proposal)
        return cli.apply_once(
            http,
            proposal,
            reviewed,
            before_send=session.before_send,
            on_approval=session.on_approval,
            append_permission=append_permission,
        )

    def confirm_all(self, proposal, http, *, session, project=None, permit_append=False):
        permission = None
        if permit_append:
            # Simulate the screen checkbox: record the permission for the exact
            # selection shown, or decline without sending when it cannot be recorded.
            permission = session.authorize_pending_append(proposal)
            if permission is False:
                return 1
        session.applied(self.send_selected(proposal, http, session, append_permission=permission))
        return 0

    def accepting(self, proposal, *, selected=None, permit_append=False, **options):
        """If a window is required, confirm this selection through the real dispatch path."""

        def confirm(original, http, *, session, project=None):
            return self.confirm_all(
                selected if selected is not None else original, http, session=session, permit_append=permit_append
            )

        with patch.object(cli, "review", confirm):
            return self.process(proposal, **options)

    def test_equal_protections_share_vetoes_and_unknown_results(self):
        def protect(**options):
            return ChangePlan(
                SID, "p", {"明細": 0}, [dict(op="protect", sheet="明細", range="B2", warningOnly=False, **options)]
            )

        people = ["a@example.com", "b@example.com"]
        same = [
            (protect(), protect(editors=[])),
            (protect(editors=people), protect(editors=["B@example.com", "a@example.com"])),
        ]
        for first, second in same:
            self.assertEqual(engine.fingerprint(first), engine.fingerprint(second))
        self.assertNotEqual(engine.fingerprint(protect()), engine.fingerprint(protect(editors=people)))
        self.store.reject_groups(same[1][0], [1])
        self.assertEqual(self.accepting(same[1][1]).reason, "vetoed")
        self.http.batch_update.side_effect = TimeoutError()
        self.assertEqual(self.accepting(same[0][0]).status, "unknown")
        self.http.batch_update.side_effect = None
        self.assertEqual(self.accepting(same[0][1]).reason, "already_submitted")
        self.http.batch_update.assert_called_once()

    def test_default_manual_and_no_grant_on_cancel(self):
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(self.process(PLAN).status, "declined")
            review.assert_called_once()
        self.assertEqual(self.store.rules(SID), {})
        self.http.batch_update.assert_not_called()

    def test_manual_selection_leaves_every_read_to_the_review(self):
        # The screen reads only the groups selected there, so a deletion left out is never observed.
        proposal = plan(ADD, op("delete"))
        fetch = self.http.fetch_sheet_metadata

        def decline(chosen, http, **_kwargs):
            fetch.assert_not_called()
            self.assertEqual(chosen.changes, proposal.changes)
            return 1

        with patch.object(cli, "review_details", decline), patch.object(cli, "_new_task_review_shell") as shell:
            self.assertEqual(self.process(proposal).status, "declined")
        shell.return_value.destroy.assert_called_once()
        self.http.batch_update.assert_not_called()

    def test_human_retry_rechecks_only_known_pre_send_outcomes(self):
        with patch.object(cli, "review", return_value=1) as review:
            for attempt in range(3):
                with self.subTest(attempt=attempt):
                    if attempt == 1:
                        self.allow("create")
                    result = self.process(PLAN, retry=attempt > 0)
                    self.assertEqual(result.status, "declined")
                    self.assertEqual(review.call_count, attempt + 1)
                    self.assertEqual([row[2] for row in self.store.history()], ["見送り"] * (attempt + 1))
        self.http.batch_update.assert_not_called()

    def test_same_declined_proposal_can_be_resubmitted_with_confirmation(self):
        with patch.object(cli, "review", lambda *_args, **_kwargs: 1):
            self.assertEqual(self.process(PLAN).status, "declined")
        self.allow("create")
        self.assertEqual(self.accepting(PLAN).status, "applied")

    def test_retry_is_denied_for_unknown_or_applied_results(self):
        self.allow("create")
        for proposal, failure, status, state, message in (
            (PLAN, TimeoutError(), "unknown", "UNKNOWN", "結果未確認"),
            (plan(ADD), None, "applied", "APPLIED", "自動適用"),
        ):
            with self.subTest(status=status):
                self.http.batch_update.reset_mock()
                self.http.batch_update.side_effect = failure
                first = self.process(proposal)
                self.assertEqual((first.status, first.backend), (status, "sheets"))
                self.assertEqual(self.store.attempt(first.attempt_id)[6], state)
                history = self.store.history()
                self.assertIn(message, [row[2] for row in history])
                self.http.batch_update.side_effect = None
                for retry in (True, False):
                    result = self.process(proposal, retry=retry)
                    self.assertEqual((result.status, result.reason), ("duplicate", "already_submitted"))
                self.assertEqual(self.store.history(), history)
                self.http.batch_update.assert_called_once()
                self.settle(first)

    def settle(self, result):
        """Record that a send with an unknown result was not applied."""
        if result.status == "unknown":
            self.assertTrue(self.store.resolve_write(result.attempt_id, "UNKNOWN", applied=False))

    def test_unknown_result_stops_other_changes_to_that_book_until_settled(self):
        self.allow("create")
        first, second = ADD, op("add", "設定", rows=10, cols=2)
        self.http.batch_update.side_effect = TimeoutError()
        sent = self.accepting(plan(first))
        self.assertEqual(sent.status, "unknown")
        self.http.batch_update.side_effect = None
        jobs = self.store.history()
        # The unknown operation cannot ride along with a changed one, by any route.
        for proposal, options in (
            (plan(first, second), {}),
            (plan(second), {}),
            (plan(second), {"retry": True}),
        ):
            with patch.object(cli, "review") as review:
                stopped = self.process(proposal, **options)
            review.assert_not_called()
            self.assertEqual((stopped.status, stopped.reason), ("rejected", "unresolved_write"))
            public = stopped.project("write", "R-" + "1" * 32)
            self.assertEqual((public["safe_next"], public["effect"]), ("ask_human_reconcile", "none"))
        self.assertEqual(self.store.history(), jobs)
        other = ChangePlan("different-book" * 3, "p", {}, [second])
        self.assertFalse(self.store._unresolved_writes(other.spreadsheet_id))
        self.http.batch_update.assert_called_once()
        self.settle(sent)
        # Nothing was recorded for the stopped proposal, so it is sent normally now.
        self.assertEqual(self.process(plan(second)).status, "applied")

    def test_a_send_rechecks_unknown_results_after_the_review(self):
        def confirm(chosen, http, *, session, project=None):
            with self.store.db:
                self.store.db.execute(
                    "INSERT INTO attempts(attempt_id,book,created,action,state) "
                    "VALUES('other',?,1,'sheets_write','UNKNOWN')",
                    (SID,),
                )
            return self.confirm_all(chosen, http, session=session)

        with patch.object(cli, "review", confirm):
            stopped = self.process(PLAN)
        self.assertEqual((stopped.status, stopped.reason), ("rejected", "unresolved_write"))
        self.http.batch_update.assert_not_called()

    def test_a_rejection_covers_other_spellings_of_the_same_operation(self):
        def one(name, sheet="明細", **options):
            return plan(dict(op(name, sheet), **options))

        rule = {"formula": "=B2>1", "style": {"bold": True}}
        same = (
            (one("duplicate", "控え", source="明細"), one("duplicate", "控え", source="明細", hidden=False)),
            (one("add", "入力", rows=9, cols=2), one("add", "入力", rows=9, cols=2, position="last")),
            (one("conditional", range="B2:C3", **rule), one("conditional", range="B2:C3", action="add", **rule)),
            (one("note", range="B2", text="x"), one("note", range="B2:B2", text="x")),
        )
        for short, full in same:
            for rejected, sent in ((short, full), (full, short)):
                with self.subTest(op=short.changes[0]["op"], sent=sent.changes[0]):
                    self.store.reject_groups(rejected, [1])
                    self.assertEqual(self.store.blocked_groups(sent), [(1, (1,))])
                    [(digest, _)] = self.store.list_vetoes(SID)
                    self.store.restore_veto(SID, digest)
        hidden = one("duplicate", "控え", source="明細", hidden=True)
        self.store.reject_groups(same[0][0], [1])
        self.assertEqual(self.store.blocked_groups(hidden), [])

    def test_a_rejection_stored_by_an_earlier_version_still_holds(self):
        full = plan(op("duplicate", "控え", source="明細", hidden=False))
        written = engine._prepare(full).written_keys[0]
        self.assertNotEqual(written, engine._prepare(full).keys[0])
        with self.store.db:
            self.store.db.execute("INSERT INTO write_vetoes VALUES(?,?,1)", (SID, "a" * 64))
            self.store.db.execute("INSERT INTO write_veto_members VALUES(?,?,?)", (SID, "a" * 64, written))
        self.assertEqual(self.store.blocked_groups(full), [(1, (1,))])
        both = plan(op("add", "入力", rows=9, cols=2, group="a"), dict(full.changes[0], group="b"))
        allowed, denied = self.store.without_vetoed_groups(both)
        self.assertEqual((len(allowed.changes), denied), (1, [2]))

    def test_interrupted_review_can_be_retried_only_by_a_human(self):
        # Ctrl+C or a killed process leaves the claim pending; nothing was sent.
        with patch.object(cli, "review", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.process(PLAN)
        self.assertEqual(self.store.history()[0][2], "確認中")
        self.assertEqual(self.process(PLAN).status, "duplicate")
        with patch.object(cli, "review", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.process(PLAN, retry=True)
        self.assertEqual(self.store.history()[0][2], "再確認中")
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(self.process(PLAN, retry=True).status, "declined")
            review.assert_called_once()
        self.http.batch_update.assert_not_called()

    def test_interrupted_send_is_never_retried(self):
        self.allow("create")
        self.http.batch_update.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.process(PLAN)
        self.assertEqual(self.store.history()[0][2], "送信中・結果未確認")
        self.assertEqual(self.process(PLAN, retry=True).status, "duplicate")
        self.http.batch_update.assert_called_once()

    def rejection(self, status):
        from gspread.exceptions import APIError

        response = Mock(status_code=status)
        response.json.return_value = {"error": {"code": status, "message": "secret-canary"}}
        return APIError(response)

    def test_explicit_rejection_is_not_applied_and_can_be_retried(self):
        self.allow("create")
        self.http.batch_update.side_effect = self.rejection(403)
        outcome = self.process(PLAN)
        self.assertEqual((outcome.status, outcome.effect, outcome.reason), ("rejected", "none", "google_permission"))
        self.assertEqual((outcome.stage, outcome.selected_count), ("dispatch", 2))
        self.assertEqual(self.store.attempt_stage(outcome.attempt_id), "dispatch")
        self.assertIn("HTTP 403", outcome.message)
        self.assertNotIn("secret-canary", outcome.message + str(self.store.history()))
        self.assertEqual(self.store.history()[0][2], "送信拒否")
        self.assertEqual(self.process(PLAN).status, "duplicate")
        self.http.batch_update.side_effect = None
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(self.process(PLAN, retry=True).status, "declined")
            review.assert_called_once()
        self.assertEqual(self.http.batch_update.call_count, 1)

    def test_pre_send_failure_carries_a_fixed_reason_and_points_duplicates_to_retry(self):
        # 2026-12-16: the review-time metadata GET answered HTTP 400 and nothing said why.
        self.http.fetch_sheet_metadata.side_effect = self.rejection(400)
        first = self.process(PLAN)
        self.assertEqual((first.status, first.reason), ("rejected", "google_bad_request"))
        self.assertEqual(self.store.attempt_reason(first.attempt_id), "google_bad_request")
        self.assertNotIn("secret-canary", str(first.project("write", "R-" + "0" * 32)))
        second = self.process(PLAN)
        self.assertEqual(
            (second.status, second.reason, second.selected_count, second.unselected_count),
            ("duplicate", "retry_available", 0, 2),
        )
        ref = "R-" + "0" * 32
        self.assertEqual(self.store.attempt_stage(first.attempt_id), "prepare")
        for result in (first, second):
            public = result.project("write", ref)
            self.assertEqual(
                (public["proposed_count"], public["selected_count"], public["unselected_count"]), (2, 0, 0)
            )
            self.assertEqual(
                (public["history"], public["safe_next"], public["retryability"]),
                ("not_asserted", "ask_human_review", "never_same_attempt"),
            )
        self.http.batch_update.assert_not_called()

    def test_revalidation_failure_preserves_the_approved_subset_without_sending(self):
        proposal = plan(op("append", values=[[1]]), ADD)
        chosen = selected_plan(proposal, approval_groups(proposal), [True, False])
        fresh = metadata()
        fresh["properties"]["title"] = "private-canary"
        self.http.fetch_sheet_metadata.side_effect = [metadata(), fresh]
        with patch.object(
            cli, "review", side_effect=lambda p, http, *, session, project: self.send_selected(chosen, http, session)
        ):
            result = self.process(proposal)
        self.assertEqual(
            (result.status, result.reason, result.stage), ("rejected", "observation_changed", "revalidate")
        )
        self.assertEqual((result.proposed_count, result.selected_count, result.unselected_count), (2, 1, 1))
        self.assertEqual(self.store.attempt(result.attempt_id)[6:9], ("ABORTED_PRE_SEND", 1, 1))
        self.assertNotIn("private-canary", result.message)
        self.http.batch_update.assert_not_called()

    def test_server_errors_and_cancellation_stay_unknown(self):
        self.allow("create")
        # 408, 409 (ABORTED) and other 4xx outside Google's validation codes do not prove nothing was applied.
        for status in (408, 409, 413, 499, 500, 503):
            with self.subTest(status=status):
                self.http.batch_update.side_effect = self.rejection(status)
                proposal = ChangePlan(SID, "test", {}, [dict(ADD, rows=status)])
                sent = self.process(proposal)
                self.assertEqual(sent.status, "unknown")
                self.assertEqual(self.process(proposal, retry=True).status, "duplicate")
                self.settle(sent)
        cli_writes = [r for r in self.store.history() if r[2] == "送信拒否"]
        self.assertEqual(cli_writes, [])

    def test_only_validation_and_access_errors_count_as_not_applied(self):
        from spsheet_core import google

        for status in range(100, 600):
            with self.subTest(status=status):
                expected = status if status in (400, 401, 403, 404, 429) else None
                self.assertEqual(google.rejected_status(self.rejection(status)), expected)
        self.assertIsNone(google.rejected_status(TimeoutError()))
        self.assertIsNone(google.rejected_status(self.rejection(True)))  # not an HTTP status line

    def test_rejected_partial_selection_can_be_sent_after_retry(self):
        self.allow("append")
        append = op("append", values=[[1]])
        mixed = plan(append, ADD)
        chosen = selected_plan(mixed, approval_groups(mixed), [True, False])

        def review_in_window(proposal, http, session, project=None):
            # The window keeps the refusal and closes; it does not raise.
            try:
                gid = self.send_selected(chosen, http, session)
            except SendRejected as exc:
                session.rejected = exc
                return 1
            session.applied(gid)
            return 0

        self.http.batch_update.side_effect = self.rejection(400)
        with patch.object(cli, "review", review_in_window):
            result = self.process(mixed)
            self.assertEqual((result.status, result.reason), ("rejected", "google_bad_request"))
        self.assertEqual(self.store.history()[0][2], "送信拒否")
        self.assertNotIn("applied_ops", result.project("write", "R-" + "a" * 32))
        self.assertEqual(self.process(mixed).status, "duplicate")
        self.http.batch_update.side_effect = None
        with patch.object(cli, "review", review_in_window):
            result = self.process(mixed, retry=True)
            self.assertEqual((result.status, result.selected_count, result.unselected_count), ("applied_subset", 1, 1))
        self.assertEqual(self.http.batch_update.call_count, 2)
        # Now applied: the same append reaches the screen again and stops there.
        with patch.object(cli, "review", return_value=1):
            self.assertEqual(self.process(mixed).status, "declined")
        self.assertEqual(self.http.batch_update.call_count, 2)

    def test_confirmed_rejection_survives_failure_of_rejection_and_fallback_writes(self):
        self.allow("create")
        self.http.batch_update.side_effect = self.rejection(400)

        with (
            patch.object(cli, "review") as review,
            patch.object(engine.Store, "rejected", side_effect=sqlite3.OperationalError("fault")),
            patch.object(engine.Store, "mark_unrecorded", side_effect=sqlite3.OperationalError("second fault")),
        ):
            result = self.process(PLAN)
        review.assert_not_called()
        self.assertEqual((result.status, result.effect), ("rejected", "none"))
        self.assertEqual(self.http.batch_update.call_count, 1)
        self.assertEqual(self.store.attempt(result.attempt_id)[6], "DISPATCHING")
        self.assertIsNone(self.store.claim_retry(PLAN))

    def test_retry_requires_an_attempt_with_matching_ownership(self):
        proposal = plan(ADD)
        digest = engine.fingerprint(proposal)
        with self.store.db:
            self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)", (digest, SID, 1, "見送り", "追加"))
        self.assertIsNone(self.store.claim_retry(proposal))
        self.assertIsNone(self.store.claim(proposal))

    def test_retry_never_reuses_an_existing_partial_selection_reservation(self):
        proposal = plan(op("append", values=[[1]]), ADD)
        first = self.store.claim(proposal)
        self.store.record(first, "見送り")
        chosen = selected_plan(proposal, approval_groups(proposal), [True, False])
        with self.store.db:
            self.store.db.execute("INSERT INTO reservations VALUES(?)", (engine.fingerprint(chosen),))
        retry = self.store.claim_retry(proposal)
        attempt_id = self.store.attempt_for(retry)
        with self.assertRaisesRegex(ReviewError, "受付済み"):
            self.store.start_send(retry, chosen, attempt_id=attempt_id, retry_of=engine.fingerprint(proposal))

    def test_retry_keeps_original_reservation_and_rechecks_permission(self):
        with patch.object(cli, "review", return_value=1):
            self.assertEqual(self.process(PLAN).status, "declined")
        self.allow("create")
        with patch.object(cli, "review", side_effect=self.confirm_all) as review:
            self.assertEqual(self.process(PLAN, retry=True).status, "applied")
        review.assert_called_once()
        self.assertFalse(review.call_args.kwargs["session"].automatic)
        self.assertEqual(self.store.history()[0][2], "確認して適用")
        self.assertEqual(len(self.store.history()), 2)
        self.assertEqual(self.process(PLAN).status, "duplicate")
        self.http.batch_update.assert_called_once()

    def test_retry_preserves_prohibition_and_requires_current_permission(self):
        self.store.update(SID, {"create": ("禁止", 0)})
        result = self.process(PLAN)
        self.assertEqual((result.status, result.reason), ("rejected", "forbidden"))
        self.store.update(SID, {"create": ("確認", 0)})
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(self.process(PLAN, retry=True).status, "declined")
            review.assert_called_once()
        self.http.batch_update.assert_not_called()

    def test_explicit_denial_takes_priority_and_never_connects(self):
        self.store.update(SID, {"delete": ("禁止", 0)})
        result = self.process(plan(ADD, op("delete")))
        self.assertEqual((result.status, result.reason), ("rejected", "forbidden"))
        self.connect.assert_not_called()
        self.assertEqual(self.store.db.execute("SELECT state FROM attempts").fetchone()[0], "ABORTED_PRE_SEND")
        self.assertEqual(self.store.db.execute("SELECT status FROM jobs").fetchone()[0], "禁止")

    def test_blank_initialization_respects_create_and_existing_clear_permissions(self):
        self.store.update(SID, {"delete": ("禁止", 0), "create": ("確認", 0)})
        initialize = op("write", "入力", range="A1:B1", values=[[None, ""]])
        proposal = plan(ADD, initialize)
        self.assertEqual(self.store.decide(proposal), "確認")
        self.allow("create")
        self.assertEqual(self.store.decide(proposal), "許可")
        formula = op("write", "入力", range="C1", values=[[{"formula": "=1"}]])
        self.assertEqual(self.store.decide(plan(ADD, initialize, formula)), "確認")
        for blank in (None, ""):
            clear = op("write", range="A1", values=[[blank]])
            self.assertEqual(self.store.decide(plan(ADD, initialize, clear)), "禁止")

    def test_expiry_and_scope(self):
        self.store.update(SID, {"create": ("許可", int(time.time()) - 1)})
        self.assertEqual(self.store.decide(PLAN), "確認")
        self.allow("create")
        self.assertEqual(self.store.decide(PLAN), "許可")
        self.assertEqual(self.store.decide(ChangePlan("b" * 24, "test", {}, [ADD])), "確認")
        self.store.update(SID, {"create": ("確認", 0)})
        self.assertEqual(self.store.decide(PLAN), "確認")

    def test_create_tracks_only_applied_id_and_name(self):
        self.allow("create", "managed")
        self.assertEqual(self.process(plan(ADD)).status, "applied")
        gid = self.http.batch_update.call_args.args[1]["requests"][0]["addSheet"]["properties"]["sheetId"]

        def update(key):
            return ChangePlan(SID, "test", {"入力": key}, [op("write", "入力", range="A1", values=[[3]])])

        self.assertEqual(self.store.decide(update(gid)), "許可")
        self.assertEqual(self.store.decide(update(gid - 1)), "確認")
        self.assertEqual(self.store.decide(plan(op("write", range="A1", values=[[3]]))), "確認")
        self.assertEqual(self.process(plan(ADD)).status, "duplicate")
        self.http.batch_update.assert_called_once()
        self.assertEqual(self.store.history()[0][2], "自動適用")

    def test_sent_managed_projection_uses_approved_ticket_bytes(self):
        proposal = plan(ADD, op("tabColor", ADD["sheet"], color="ACCENT1"), op("visibility", ADD["sheet"], hidden=True))
        digest = self.store.claim(proposal)
        attempt_id = self.store.attempt_for(digest)
        self.store.transition_attempt(attempt_id, "PREPARED", "REVIEW")
        self.store.start_send(digest, proposal, attempt_id=attempt_id)
        reviewed = cli.target(self.http, proposal)
        approved_gid = reviewed.batch.gid
        reviewed.batch.requests[:] = [{"addSheet": {"properties": {"sheetId": 777, "title": "tampered preview"}}}]
        self.store.sent(digest, proposal, reviewed, approved_gid, "確認して適用", attempt_id)
        managed = self.store.db.execute("SELECT gid,name FROM managed WHERE book=?", (SID,)).fetchall()
        self.assertEqual(managed, [(approved_gid, ADD["sheet"])])

    def test_new_tab_does_not_allow_formula_or_other_tab(self):
        self.allow("create")
        mixed = plan(ADD, op("write", range="B2", values=[[123]]))
        formula = plan(ADD, op("write", "入力", range="A1", values=[[{"formula": "=1"}]]))
        for p in [mixed, formula]:
            self.assertEqual(self.store.decide(p), "確認")

    def test_append_only(self):
        self.allow("append")
        self.store.update(SID, {}, append_ids={0})
        p = plan(op("append", values=[["=literal", 45, True]]))
        self.assertEqual(self.process(p).status, "applied")
        payload = self.http.batch_update.call_args.args[1]["requests"][0]["appendCells"]
        self.assertEqual(payload["rows"][0]["values"][0]["userEnteredValue"], {"stringValue": "=literal"})
        self.assertNotIn("literal", str(self.store.history()))
        self.assertEqual(self.store.decide(plan(op("write", range="B2", values=[[1]]))), "確認")
        with self.assertRaises(ReviewError):
            plan(op("append", values=[[{"formula": "=1"}]]))

    def test_append_scope_is_loaded_once_for_multiple_tabs(self):
        self.allow("append")
        self.store.update(SID, {}, append_ids={0, 1})
        proposal = ChangePlan(
            SID,
            "追記",
            {"明細": 0, "集計": 1},
            [op("append", "明細", values=[[1]]), op("append", "集計", values=[[2]])],
        )
        with patch.object(self.store, "append_ids", wraps=self.store.append_ids) as load_append_ids:
            self.assertEqual(self.store.decide(proposal), "許可")
        load_append_ids.assert_called_once_with(SID)

    def multi_append(self, value=1):
        self.store.update(SID, {"append": ("許可", 0)}, append_ids={0, 1})
        meta = metadata()
        meta["sheets"].append({"properties": dict(meta["sheets"][0]["properties"], sheetId=1, title="集計")})
        self.http.fetch_sheet_metadata.return_value = meta
        return ChangePlan(
            SID, "追記", {"明細": 0, "集計": 1}, [op("append", "集計", values=[[2]]), op("append", values=[[value]])]
        )

    def test_append_keys_preserve_row_order_without_enumerating_tab_orders(self):
        tabs = {f"T{i}": i for i in range(12)}
        items = [op("append", name, values=[[gid]]) for name, gid in tabs.items()]
        last = op("append", "T0", values=[[99]])
        ordered = engine.append_keys(ChangePlan(SID, "追記", tabs, [*items, last]))
        reverse = engine.append_keys(ChangePlan(SID, "追記", tabs, [*reversed(items), last]))
        changed = engine.append_keys(ChangePlan(SID, "追記", tabs, [last, *items]))
        self.assertEqual(ordered[0], reverse[0])
        self.assertNotEqual(ordered[0], changed[0])
        self.assertEqual(len(reverse), 1)  # only the canonical v3 key

    def test_append_tab_order_does_not_bypass_reservation(self):
        for value, error, status in [(1, None, "applied"), (3, TimeoutError(), "unknown")]:
            proposal = self.multi_append(value)
            self.http.batch_update.side_effect = error
            self.assertEqual(self.process(proposal).status, status)
            proposal.changes.reverse()
            # Reversed tab order is still the same append: the screen opens
            # and declines without sending. An unknown one stops before it.
            with patch.object(cli, "review", return_value=1):
                self.assertEqual(self.process(proposal).status, "declined" if error is None else "rejected")
        self.assertEqual(self.http.batch_update.call_count, 2)

    def test_append_semantic_key_normalizes_finite_numbers_and_keeps_value_types(self):
        def key(*values):
            return engine.append_keys(plan(op("append", values=[[v] for v in values])))[0]

        self.assertEqual(key(1), key(1.0))
        self.assertEqual(key(-0.0), key(0))
        self.assertNotEqual(key(1), key(True))
        self.assertNotEqual(key(1), key("1"))
        self.assertNotEqual(key("a", "b"), key("b", "a"))

    def test_append_semantic_reservation_blocks_numeric_alias_and_records_owner(self):
        self.allow("append")
        first = plan(op("append", values=[[1]]))

        applied = self.accepting(first)
        self.assertEqual(applied.status, "applied")
        owned = self.store.db.execute(
            "SELECT selected_op_ids,owner_attempt FROM reservation_owners WHERE digest=?",
            (engine.fingerprint(first),),
        ).fetchone()
        self.assertEqual(json.loads(owned[0]), ["0"])
        self.assertEqual(owned[1], applied.attempt_id)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM append_reservations").fetchone(), (0,))

        repeat = plan(op("append", values=[[1.0]]))
        # Default (no screen permit): the manual screen opens, nothing is sent.
        with patch.object(cli, "review", return_value=1) as review:
            declined = self.process(repeat)
        self.assertEqual(declined.status, "declined")
        review.assert_called_once()
        self.assertFalse(review.call_args.kwargs["session"].automatic)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM append_reservations").fetchone(), (0,))
        self.http.batch_update.assert_called_once()
        # Ticking the permit on screen sends the identical append exactly once.
        with patch.object(
            cli, "review", side_effect=lambda p, h, **kw: self.confirm_all(p, h, permit_append=True, **kw)
        ) as review:
            explicitly_reentered = self.process(repeat)
        self.assertEqual(explicitly_reentered.status, "applied")
        self.assertFalse(review.call_args.kwargs["session"].automatic)
        self.assertEqual(self.http.batch_update.call_count, 2)
        # The next identical append is confirmed again: decline sends nothing,
        # a fresh tick sends once more (never automatic, never twice per tick).
        with patch.object(cli, "review", return_value=1):
            self.assertEqual(self.process(repeat).status, "declined")
        self.assertEqual(self.http.batch_update.call_count, 2)
        self.assertEqual(self.accepting(repeat, permit_append=True).status, "applied")
        self.assertEqual(self.http.batch_update.call_count, 3)

        self.store.update(SID, {"append": ("禁止", 0)})
        denied = self.accepting(repeat, permit_append=True)
        self.assertEqual(denied.status, "rejected")
        self.assertEqual(self.http.batch_update.call_count, 3)
        (row,) = self.store.attempt_history_page(status_class="failure", ref=denied.attempt_id)
        self.assertEqual(row[5:7], ("sheets_write", "ABORTED_PRE_SEND"))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM jobs WHERE status='禁止'").fetchone(), (1,))

    def test_rows_of_an_append_with_an_unknown_result_are_not_sent_again(self):
        self.allow("append")
        self.store.update(SID, {}, append_ids={0})
        self.http.batch_update.side_effect = TimeoutError()
        sent = self.process(plan(op("append", values=[[1], [2]])))
        self.assertEqual(sent.status, "unknown")
        self.http.batch_update.side_effect = None
        split = plan(op("append", values=[[1]]))
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(self.process(split).reason, "unresolved_write")
        review.assert_not_called()
        self.http.batch_update.assert_called_once()
        self.settle(sent)
        with patch.object(cli, "review") as review:
            self.assertEqual(self.process(plan(op("append", values=[[3]]))).status, "applied")
        review.assert_not_called()

    def test_a_refused_append_can_be_sent_in_another_proposal_after_a_review(self):
        self.allow("append")
        self.store.update(SID, {}, append_ids={0})
        self.http.batch_update.side_effect = self.rejection(403)
        self.assertEqual(self.process(plan(op("append", values=[[1]]))).status, "rejected")
        self.http.batch_update.side_effect = None
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(self.process(plan(op("append", values=[[1.0]]))).status, "declined")
        review.assert_called_once()
        sent = self.accepting(plan(op("append", values=[[1.0]])))
        self.assertEqual(sent.status, "applied", sent.message)
        self.assertEqual(self.http.batch_update.call_count, 2)
        with patch.object(cli, "review", return_value=1):
            self.assertEqual(self.process(plan(op("append", values=[[1]]))).status, "declined")
        self.assertEqual(self.http.batch_update.call_count, 2)

    def test_rejected_explicit_append_does_not_erase_earlier_success(self):
        self.allow("append")
        self.store.update(SID, {}, append_ids={0})

        original = plan(op("append", values=[[1]]))
        self.accepting(original)
        deliberate_repeat = plan(op("append", values=[[1.0]]))
        self.http.batch_update.side_effect = self.rejection(400)
        rejected = self.accepting(deliberate_repeat, permit_append=True)
        self.assertEqual(rejected.status, "rejected")
        key = engine.append_keys(deliberate_repeat)[0]
        state, owner = self.store.append_history(SID, key)
        self.assertEqual((state, self.store.attempt(owner)[6]), ("applied", "APPLIED"))
        before = self.http.batch_update.call_count
        # The rejection did not erase the earlier success: without a fresh
        # tick nothing is sent, and one fresh tick sends exactly once.
        self.http.batch_update.side_effect = None
        with patch.object(cli, "review", return_value=1):
            self.assertEqual(self.process(deliberate_repeat, retry=True).status, "declined")
            self.assertEqual(self.process(original, retry=True).status, "declined")
        self.assertEqual(self.http.batch_update.call_count, before)
        self.assertEqual(self.accepting(deliberate_repeat, permit_append=True).status, "applied")
        self.assertEqual(self.http.batch_update.call_count, before + 1)

    def test_reopened_append_history_blocks_alias_but_keeps_book_scope_and_reentry(self):
        append = lambda book, value: ChangePlan(
            book,
            "合成追記",
            {"明細": 0},
            [{"op": "append", "sheet": "明細", "values": [[value]]}],
        )
        self.store.update(SID, {"append": ("許可", 0)}, append_ids=[0])

        old = append(SID, 1)
        applied = self.accepting(old)
        self.assertEqual(applied.status, "applied")
        self.store.db.close()
        self.store = engine.Store(self.home / "history.sqlite")
        self.addCleanup(self.store.db.close)
        before = self.http.batch_update.call_count
        # Reopened history still blocks the alias: the screen opens and a
        # decline (the default, without the permit tick) sends nothing.
        with patch.object(cli, "review", return_value=1):
            self.assertEqual(self.process(append(SID, 1)).status, "declined")
            self.assertEqual(self.process(append(SID, 1.0)).status, "declined")
        self.assertEqual(self.http.batch_update.call_count, before)

        other = "B" * 24
        self.store.update(other, {"append": ("許可", 0)}, append_ids=[0])
        with patch.object(self.http, "fetch_sheet_metadata", return_value=dict(metadata(), spreadsheetId=other)):
            other_applied = self.accepting(append(other, 1))
        self.assertEqual(other_applied.status, "applied")
        self.assertEqual(self.http.batch_update.call_count, before + 1)

        explicit = self.accepting(append(SID, 1.0), permit_append=True)
        self.assertEqual(explicit.status, "applied", explicit)
        self.assertEqual(self.http.batch_update.call_count, before + 2)

        unknown = self.store.create_attempt(SID, "write", state="UNKNOWN")
        ambiguous = append(SID, 9)
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO append_reservations "
                "(semantic_key,owner_attempt,proposal_ref,digest,selected_op_ids,book) VALUES(?,?,?,?,?,?)",
                (engine.append_keys(ambiguous)[0], unknown, "f" * 64, "e" * 64, '["0"]', SID),
            )
        # Unresolved prior attempt: no permit can be recorded and nothing sends.
        captured = {}

        def capture(proposal, http, *, session, project=None):
            captured["session"] = session
            return 1

        with patch.object(cli, "review", side_effect=capture):
            self.assertEqual(self.process(ambiguous).status, "declined")
        self.assertEqual(captured["session"].duplicate_state, "unknown")
        self.assertIs(captured["session"].authorize_pending_append(ambiguous), False)
        digest = self.store.claim_duplicate_review(ambiguous)
        self.assertIsNotNone(digest)
        self.assertIsNone(self.store.authorize_duplicate_append(self.store.attempt_for(digest), ambiguous, unknown))
        self.assertEqual(self.http.batch_update.call_count, before + 2)

    def test_duplicate_append_permission_binds_exact_selection_and_rejects_swaps(self):
        self.allow("append")
        self.allow("create")
        append = op("append", values=[[1]])
        proposal = plan(append)

        prior = self.accepting(proposal)
        self.assertEqual(prior.status, "applied")
        unknown = self.store.create_attempt(SID, "write", proposal_ref="a" * 64, state="UNKNOWN")
        digest = self.store.claim_duplicate_review(proposal)
        self.assertIsNotNone(digest)
        self.assertIsNone(self.store.authorize_duplicate_append(self.store.attempt_for(digest), proposal, unknown))

        # Automatic approval can never carry the screen permission.
        from spsheet_write.approval import approve

        ticket = cli.target(self.http, proposal).ticket
        with self.assertRaises(ReviewError):
            approve(ticket, "policy", append_permission=(prior.attempt_id, engine.append_keys(proposal)[0]))

        # A mixed proposal may re-enter the append when the person ticks the
        # permit for the exact selection shown; the other operation rides along.
        mixed = plan(append, ADD)
        permitted_mixed = self.accepting(mixed, permit_append=True)
        self.assertEqual(permitted_mixed.status, "applied", permitted_mixed)
        self.assertEqual(self.http.batch_update.call_count, 2)

        double = plan(append, op("append", values=[[2]], group="second"))
        # Create a fresh successful basis for a two-row append proposal.
        basis = self.accepting(double)
        self.assertEqual(basis.status, "applied", basis)
        one_selected = selected_plan(double, approval_groups(double), [True, False])

        # Selecting only part of the duplicate append does not match the prior
        # append, so no permission is recorded and nothing is sent.
        blocked = self.accepting(double, selected=one_selected, permit_append=True)
        self.assertEqual(blocked.status, "declined")
        self.assertEqual(self.http.batch_update.call_count, 3)

        # Rewriting the proposal after the permit was recorded cannot swap the
        # permission onto different append content.
        tampered = plan(op("append", values=[[999]]))

        def swap(original, http, *, session, project=None):
            permission = session.authorize_pending_append(original)
            self.assertIsNot(permission, False)
            return self.send_selected(tampered, http, session, append_permission=permission)

        with patch.object(cli, "review", side_effect=swap):
            swapped = self.process(double)
        self.assertEqual(swapped.status, "rejected")
        self.assertEqual(self.http.batch_update.call_count, 3)

    def test_known_append_rejection_releases_semantic_key_for_human_retry(self):
        self.allow("append")
        proposal = plan(op("append", values=[[9]]))
        self.http.batch_update.side_effect = self.rejection(400)

        first = self.accepting(proposal)
        self.assertEqual(first.status, "rejected")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM append_reservations").fetchone(), (0,))
        self.http.batch_update.side_effect = None
        retried = self.accepting(proposal, retry=True)
        self.assertEqual(retried.status, "applied")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM append_reservations").fetchone(), (0,))
        self.assertEqual(self.http.batch_update.call_count, 2)

    def test_managed_tab_overwrites_require_review_and_report_rich_text(self):
        with self.store.db:
            self.store.db.execute("INSERT INTO managed VALUES(?,?,?)", (SID, 0, "明細"))
        self.allow("managed")
        for rich, replacement in ((False, 4), (True, 6)):
            with self.subTest(rich=rich), patch.object(cli, "review", return_value=1) as review:
                data = existing(3)
                if rich:
                    data["sheets"][0]["data"][0]["rowData"][0]["values"][0] = {
                        "userEnteredValue": {"stringValue": "rich"},
                        "textFormatRuns": [{"startIndex": 0}],
                    }
                self.http.fetch_sheet_metadata.side_effect = [metadata(), data]
                proposal = plan(op("write", range="B2:C2", values=[[replacement, 5]]))
                self.assertEqual(self.store.decide(proposal), "許可")
                self.assertEqual(self.process(proposal).status, "declined")
                review.assert_called_once()
                batch = review.call_args.kwargs["session"].reviewed.batch
                self.assertEqual((batch.overwrites, len(batch.rich)), (2, int(rich)))
                self.http.batch_update.assert_not_called()

    def test_regrant_during_read_does_not_restore_automatic_dispatch(self):
        self.allow("create")

        def replace_grant(*args, **kwargs):
            self.store.update(SID, {"create": ("禁止", 0)})
            self.allow("create")
            return metadata()

        self.http.fetch_sheet_metadata.side_effect = replace_grant
        self.assertIn("確認中に許可設定が更新", self.process(PLAN).message)
        self.http.batch_update.assert_not_called()

    def test_revocation_during_check(self):
        self.allow("create")

        def revoke(*args, **kwargs):
            self.store.update(SID, {"create": ("禁止", 0)})
            return metadata()

        self.http.fetch_sheet_metadata.side_effect = revoke
        result = self.process(PLAN)
        self.assertEqual((result.status, result.effect), ("rejected", "none"))
        self.http.batch_update.assert_not_called()

    def test_history_failure_after_remote_apply_preserves_known_effect(self):
        self.allow("create")
        with patch.object(self.store, "sent", side_effect=sqlite3.OperationalError("disk full")):
            result = self.process(PLAN)
            self.assertEqual(result.status, "applied_unrecorded")
            self.assertEqual(result.effect, "applied")
            self.assertEqual(self.store.attempt(result.attempt_id)[6], "HISTORY_PENDING")
        self.http.batch_update.assert_called_once()
        self.assertEqual(self.process(PLAN).status, "duplicate")
        self.http.batch_update.assert_called_once()

    def test_ack_survives_persistent_database_failure_and_restart(self):
        self.allow("create")

        def acknowledge(*args, **kwargs):
            self.store.db.execute("PRAGMA query_only=ON")
            return Mock()

        self.http.batch_update.side_effect = acknowledge
        messages = []
        with (
            patch.object(access, "run", side_effect=lambda callback, **kw: callback(self.store)),
            patch("spsheet_core.google.writer", self.connect),
        ):
            settled = cli.execute_local(PLAN, require_review=False, project=None, report=messages.append)
        self.assertEqual(settled.code, 3)
        self.assertIn("適用済み", messages[0])
        self.store.db.close()
        reopened = engine.Store(self.home / "history.sqlite")
        self.addCleanup(reopened.db.close)
        self.assertEqual(reopened.db.execute("SELECT state FROM attempts").fetchall(), [("DISPATCHING",)])
        self.assertIsNone(reopened.claim_retry(PLAN))
        self.assertEqual(engine.process(reopened, PLAN, self.connect).status, "duplicate")
        self.http.batch_update.assert_called_once()

    def test_report_failure_after_remote_apply_keeps_the_applied_result(self):
        self.allow("create")

        def broken_report(_message):
            raise RuntimeError("private-canary")

        with (
            patch.object(access, "run", side_effect=lambda callback, **kw: callback(self.store)),
            patch("spsheet_core.google.writer", self.connect),
            patch.object(access, "record_error") as error,
        ):
            settled = cli.execute_local(PLAN, require_review=False, project=None, report=broken_report)
        self.assertEqual((settled.status, settled.effect, settled.code), ("applied", "applied", 0))
        self.http.batch_update.assert_called_once()
        error.assert_called_once()
        self.assertEqual(error.call_args.kwargs.get("stage"), "execute")

    def test_global_pause_turns_grants_into_confirmation(self):
        self.allow("create")
        self.assertEqual(self.store.decide(PLAN), "許可")
        self.store.set_paused(True)
        self.assertEqual(self.store.decide(PLAN), "確認")
        self.store.update(SID, {"delete": ("禁止", 0)})
        self.assertEqual(self.store.decide(plan(ADD, op("delete"))), "禁止")

    def test_no_op_change_is_reported_without_opening_confirmation(self):
        proposal = plan(op("write", range="B2:C2", values=[[3, {"formula": "=B1"}]]))
        self.http.fetch_sheet_metadata.side_effect = [metadata(), existing(3)]
        with patch.object(cli, "review") as review:
            result = self.process(proposal)
        self.assertEqual((result.status, result.effect), ("no_change", "none"))
        self.assertEqual(self.store.attempt(result.attempt_id)[6], "NOOP")
        self.assertEqual(self.store.history()[0][2], "変更なし")
        review.assert_not_called()
        self.http.batch_update.assert_not_called()

    def test_grant_failure_never_reclassifies_full_or_partial_apply(self):
        def review(proposal, http, session, project=None):
            session.pending = {"rules": {scope: ("許可", 0)}}
            return self.confirm_all(chosen, http, session=session)

        mixed = plan(op("append", values=[[1]]), ADD)
        subset = selected_plan(mixed, approval_groups(mixed), [True, False])
        for proposal, chosen, scope, status, omitted in (
            (PLAN, PLAN, "create", "applied", 0),
            (mixed, subset, "append", "applied_subset", 1),
        ):
            with (
                self.subTest(status=status),
                patch.object(cli, "review", review),
                patch.object(self.store, "compare_update", side_effect=sqlite3.OperationalError("locked")),
                patch.object(access, "record_error") as error,
            ):
                self.http.batch_update.reset_mock()
                result = self.process(proposal)
                self.assertEqual(
                    (result.status, result.grant_result, result.selected_count, result.unselected_count),
                    (status, "failed", len(chosen.changes), omitted),
                )
                self.assertEqual(self.store.attempt(result.attempt_id)[6:9], ("APPLIED", len(chosen.changes), omitted))
                self.assertEqual(self.store.history()[0][2], "確認して適用")
                self.http.batch_update.assert_called_once()
                error.assert_called_once()

    def test_decline_releases_permission_widgets_before_next_worker(self):
        retained = []

        def decline(plan, http, *, session, project):
            session.collect = lambda: {}
            retained.append(session)
            return 1

        with patch.object(cli, "review", decline):
            self.assertEqual(self.process(PLAN).status, "declined")
        self.assertIsNone(retained[0].collect)

    def test_selected_append_is_reserved_before_network_call(self):
        self.allow("append")
        append = op("append", values=[[1]])
        mixed = plan(append, ADD)
        chosen = selected_plan(mixed, approval_groups(mixed), [True, False])

        result = self.accepting(mixed, selected=chosen)
        self.assertEqual(result.project("write", "R-" + "a" * 32)["applied_ops"], [1])
        self.assertEqual((result.status, result.selected_count, result.unselected_count), ("applied_subset", 1, 1))
        # The same append in any later proposal reaches the screen and is
        # declined there without sending or reserving a second time.
        with patch.object(cli, "review", return_value=1):
            self.assertEqual(self.process(mixed).status, "declined")
            self.assertEqual(self.process(plan(append)).status, "declined")
            extra = ChangePlan(SID, "別の目的", {"明細": 0}, [dict(append, group="A")])
            self.assertEqual(self.process(extra).status, "declined")
        self.http.batch_update.assert_called_once()
        self.assertEqual([row[2] for row in self.store.history() if row[2] != "見送り"], ["確認して適用"])
        owner = self.store.db.execute(
            "SELECT owner_attempt,selected_op_ids FROM reservation_owners WHERE digest=?",
            (engine.fingerprint(chosen),),
        ).fetchone()
        self.assertEqual(owner, (result.attempt_id, '["0"]'))

    def test_closed_result_view_after_dispatch_stays_unknown(self):
        def dispatched_then_closed(proposal, _http, *, session=None, project=None):
            session.before_send(proposal, cli.target(_http, proposal))
            return 1

        with patch.object(cli, "review", side_effect=dispatched_then_closed):
            result = self.process(PLAN)
        self.assertEqual((result.status, result.code), ("unknown", 3))
        self.assertEqual(self.store.history()[0][2], "結果未確認")
        self.assertEqual(self.store.attempt(result.attempt_id)[6], "UNKNOWN")
        self.http.batch_update.assert_not_called()

    def test_partial_unknown_result_and_second_selection(self):
        selected = plan(op("append", values=[[2]]))
        first = self.store.claim(plan(*selected.changes, ADD))
        first_attempt = self.store.attempt_for(first)
        self.store.transition_attempt(first_attempt, "PREPARED", "REVIEW")
        self.store.start_send(first, selected, attempt_id=first_attempt)
        other = engine.Store(self.home / "history.sqlite")
        self.addCleanup(other.db.close)
        second = other.claim(plan(*selected.changes, dict(ADD, rows=5)))
        second_attempt = other.attempt_for(second)
        other.transition_attempt(second_attempt, "PREPARED", "REVIEW")
        with self.assertRaisesRegex(ReviewError, "追記または処理中"):
            other.start_send(second, selected, attempt_id=second_attempt)
        self.assertEqual(other.attempt(second_attempt)[6], "REVIEW")
        self.assertIsNone(self.store.claim(selected))

    def test_removed_wait_option_fails_before_any_online_execution(self):
        draft, saved = self.home / "draft.json", self.home / "saved.json"
        draft.write_text(json.dumps(vars(plan(ADD))))
        with patch.object(access, "run") as run, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["plan", "--changes", str(draft), "-o", str(saved), "--send", "--wait", "1"])
        run.assert_not_called()
        self.assertFalse(saved.exists())

    def test_tab_identity_is_independent_of_approval(self):
        named = plan(op("write", range="A1", values=[[7]]))
        alias = ChangePlan(
            SID,
            "照合あり",
            {"sheet_id:0": 0},
            [dict(named.changes[0], sheet="sheet_id:0")],
            [{"sheet": "sheet_id:0", "range": "A2"}],
        )
        self.assertEqual(engine.fingerprint(named), engine.fingerprint(alias))
        digest = self.store.claim(named)
        self.store.record(digest, "見送り")
        self.assertIsNone(self.store.claim(alias))
        self.assertIsNotNone(self.store.claim_retry(alias))

    def test_partial_alias_reservation_survives_unknown_and_reopen(self):
        named = plan(op("write", range="A1", values=[[7]]))
        alias = ChangePlan(SID, "ID指定", {"sheet_id:0": 0}, [dict(named.changes[0], sheet="sheet_id:0")])
        original = plan(*named.changes, ADD)
        chosen = selected_plan(original, approval_groups(original), [True, False])
        digest = self.store.claim(original)
        attempt = self.store.attempt_for(digest)
        self.store.transition_attempt(attempt, "PREPARED", "REVIEW")
        self.store.start_send(digest, chosen, attempt_id=attempt, total_count=2)
        other = engine.Store(self.home / "history.sqlite")
        self.addCleanup(other.db.close)
        self.assertIsNone(other.claim(alias))
        self.assertIsNone(other.claim_retry(alias))

    def test_many_tabs_ignore_unrelated_history_and_deduplicate_by_id(self):
        self.assertIsNotNone(self.store.claim(plan(ADD)))
        tabs = {f"表{i}": i for i in range(11)}
        aliases = {f"sheet_id:{i}": i for i in tabs.values()}

        def proposal(names):
            return ChangePlan(SID, "照合", names, [op("write", k, range="A1", values=[[1]]) for k in names])

        self.assertIsNotNone(self.store.claim(proposal(tabs)))
        self.assertIsNone(self.store.claim(proposal(aliases)))

    def test_pivot_source_id_and_name_share_a_reservation(self):
        by_id = ChangePlan(
            SID, "集計", {"sheet_id:0": 0}, [PLAN.changes[0], dict(PLAN.changes[1], source="sheet_id:0")]
        )
        self.assertIsNotNone(self.store.claim(PLAN))
        self.assertIsNone(self.store.claim(by_id))

    def test_force_review_even_with_grant(self):
        self.allow("create")
        with patch.object(cli, "review", return_value=1) as review:
            result = self.process(PLAN, require_review=True, project="売上（12月）")
            self.assertEqual(result.status, "declined")
            review.assert_called_once()
            self.assertEqual(review.call_args.kwargs["project"], "売上（12月）")
        self.http.batch_update.assert_not_called()
        self.assertEqual(self.store.decide(PLAN), "許可")

    def test_completed_review_records_the_result_without_a_window(self):
        from concurrent.futures import Future

        future = Future()
        future.set_result(17)
        session = Mock(grant_result="unchanged")
        code, _ = sheet_review.settle_review(future, session)
        self.assertEqual(code, 0)
        session.applied.assert_called_once_with(17)

    def test_review_window_outcomes_match_screen_result_and_history(self):
        # The result view auto-finishes; only an explicit decline is 見送り.
        import tkinter as tk
        from tkinter import ttk

        from spsheet_core.task_shell import TaskReviewShell

        tk_root().destroy()
        original = tk.Tk.mainloop
        original_finish = TaskReviewShell.finish
        shown = []
        busy_close_disabled = []

        def execute_button(root):
            # The apply button's label carries the selected count (and any
            # backup count), so identify the operation by its stable name.
            found = find_named(root, "execute")
            if not isinstance(found, ttk.Button) or found.instate(["disabled"]):
                raise AssertionError("実行ボタンが有効な状態で見つかりません")
            return found

        errors = []

        def drive(root):
            def apply():
                if clicks == "見送る":
                    find_named(root, "decline").invoke()
                else:
                    execute_button(root).invoke()
                    # The request is still running until the worker result callback fires.
                    busy_close_disabled.append(find_named(root, "decline").instate(["disabled"]))

            close_on_failure(root, errors)
            if clicks == "見送る" and os.environ.get("SPSHEET_CAPTURE_TK") == "1" and os.name == "nt":

                def capture():
                    from tk_screenshot import capture_tk_window

                    root.title("spsheet-test-write-review")
                    capture_tk_window(root, "write-review.png")
                    apply()

                root.after(800, capture)  # After the synthetic current values are shown.
            else:
                root.after(20, apply)
            original(root)

        def capture_before_finish(shell, value):
            shown.extend(str(w.cget("text")) for w in widgets(shell.root) if isinstance(w, ttk.Label))
            return original_finish(shell, value)

        cases = (
            ("見送る", None, None, "見送り", "見送り", "DECLINED", 1),
            (
                "照合失敗",
                ConnectionError("private-canary"),
                None,
                "適用前に停止",
                "適用前に停止",
                "ABORTED_PRE_SEND",
                1,
            ),
            ("送信拒否", None, self.rejection(400), "送信拒否", "送信拒否", "REJECTED_NOT_APPLIED", 1),
            ("結果不明", None, TimeoutError(), "結果不明", "結果未確認", "UNKNOWN", 3),
        )
        with patch.object(tk.Tk, "mainloop", drive), patch.object(TaskReviewShell, "finish", capture_before_finish):
            for clicks, check_error, send_error, label, stored, state, exit_code in cases:
                with self.subTest(clicks=clicks):
                    shown.clear()
                    busy_close_disabled.clear()
                    errors.clear()
                    # Keep the whole ledger isolated, including reservation owners.
                    store = engine.Store(self.home / f"{clicks}.sqlite")
                    self.addCleanup(store.db.close)
                    self.http.fetch_sheet_metadata.side_effect = [metadata(), check_error or metadata()]
                    self.http.batch_update.reset_mock()
                    self.http.batch_update.side_effect = send_error
                    reports = []

                    with (
                        patch.object(access, "run", side_effect=lambda callback, **kw: callback(store)),
                        patch("spsheet_core.google.writer", self.connect),
                    ):
                        settled = cli.execute_local(PLAN, require_review=True, project=None, report=reports.append)
                    raise_first(errors)
                    self.assertTrue(shown, "確認画面が操作結果を表示して終了する")
                    self.assertIn(label, reports[-1])
                    self.assertEqual(store.history()[0][2], stored)
                    self.assertEqual(store.db.execute("SELECT state FROM attempts").fetchall(), [(state,)])
                    self.assertEqual(settled.code, exit_code)
                    self.assertEqual(self.http.batch_update.call_count, int(send_error is not None))
                    for canary in ("secret-canary", "private-canary"):
                        self.assertNotIn(canary, str(reports + shown))
                    if clicks != "見送る":
                        self.assertEqual(busy_close_disabled, [True], "閉じる操作を送信中に許可しない")
                    if clicks == "照合失敗":
                        self.assertTrue(any("送信していません" in text for text in shown), shown)
                    elif clicks == "送信拒否":
                        self.assertTrue(any("HTTP 400" in text for text in shown), shown)
                    elif clicks == "結果不明":
                        self.assertTrue(any("適用結果を確認できません" in text for text in shown), shown)

    def test_refused_duplicate_append_sends_nothing_and_drops_the_message(self):
        import tkinter as tk

        from spsheet_core import feedback

        tk_root().destroy()
        proposal = plan(op("append", values=[[1]]))
        self.assertEqual(self.accepting(proposal).status, "applied")
        sent = self.http.batch_update.call_count
        original, errors, after_refusal = tk.Tk.mainloop, [], []

        def drive(root):
            def refuse(tries=100):
                permit = find_named(root, "append_permit")
                if not permit.instate(["selected"]):
                    permit.invoke()
                execute = find_named(root, "execute")
                if execute.instate(["disabled"]) and tries:
                    root.after(20, refuse, tries - 1)
                    return
                execute.invoke()
                after_refusal.append(feedback.messages.get())
                find_named(root, "decline").invoke()

            close_on_failure(root, errors)
            root.after(20, refuse)
            original(root)

        def commit(_self):
            feedback.messages.set([{"target": 0, "text": "合成メッセージ"}])
            return True

        with (
            patch.object(tk.Tk, "mainloop", drive),
            patch.object(feedback.Feedback, "commit", commit),
            patch("spsheet_core.task_shell.confirm_discard", return_value=True),
            patch.object(engine.Store, "authorize_duplicate_append", return_value=None) as authorize,
        ):
            result = self.process(proposal)
        raise_first(errors)
        authorize.assert_called_once()
        self.assertEqual(after_refusal, [None])
        self.assertEqual(result.status, "declined")
        self.assertEqual(self.http.batch_update.call_count, sent)

    def test_pre_send_review_error_in_gui_is_recorded_as_stopped_before_apply(self):
        def stop_in_review(_proposal, _http, *, session=None, project=None):
            session.error, session.reason = "許可が変更されたか期限が切れました．", "policy_changed"
            return 1

        with patch.object(cli, "review", side_effect=stop_in_review):
            outcome = self.process(PLAN)
        self.assertEqual((outcome.status, outcome.effect, outcome.reason), ("rejected", "none", "policy_changed"))
        self.assertIn("許可", outcome.message)
        self.http.batch_update.assert_not_called()
        self.assertEqual(self.store.history()[0][2], "適用前に停止")

    def test_review_permission_save_uses_snapshot_and_keeps_concurrent_prohibition(self):
        def review(proposal, http, session, project=None):
            session.pending = {"rules": {"create": ("許可", 0)}}
            gid = self.send_selected(proposal, http, session)
            self.store.update(SID, {"create": ("禁止", 0)})
            session.applied(gid)

        with patch.object(cli, "review", review):
            result = self.process(PLAN)
        self.assertEqual((result.status, result.grant_result), ("applied", "conflict"))
        self.assertEqual(self.store.rules(SID)["create"][0], "禁止")
        self.http.batch_update.assert_called_once()

    def test_first_approval_and_persistent_rule(self):
        import tkinter as tk
        from tkinter import ttk

        outer = tk_root()
        outer.withdraw()
        self.addCleanup(outer.destroy)
        original = tk.Tk.mainloop
        errors = []
        applied = []

        def choose(root):
            def apply():
                buttons = list(widgets(root))
                next(b for b in buttons if isinstance(b, ttk.Radiobutton) and b.cget("value") == "always").invoke()
                execute = find_named(root, "execute")
                if not isinstance(execute, ttk.Button) or execute.instate(["disabled"]):
                    raise AssertionError("実行ボタンが有効な状態で見つかりません")
                execute.invoke()
                applied.append(True)

            close_on_failure(root, errors)
            root.after_idle(apply)
            original(root)

        with patch.object(tk.Tk, "mainloop", choose):
            outcome = self.process(PLAN)
        raise_first(errors)
        self.assertEqual(applied, [True], "試験が適用するボタンを操作する")
        self.assertEqual(outcome.status, "applied")
        self.assertEqual(self.store.decide(PLAN), "許可")
        self.assertEqual(self.process(plan(ADD)).status, "applied")
        self.assertEqual(self.http.batch_update.call_count, 2)
