"""Synthetic regression tests: append re-authorization and HISTORY_PENDING settlement.

1. A duplicate-append permission recorded for an attempt that closed
   before sending (ABORTED_PRE_SEND / DECLINED / NOOP with effect
   "none") must not block the person from granting the same prior
   append again. Permissions consumed by any live, dispatched,
   unknown, history-pending, applied or refused attempt stay held:
   one grant allows exactly one send, and only with a fresh grant.
2. A Sheets write whose ACK or definite refusal was recorded but
   whose history write failed (mark_unrecorded -> HISTORY_PENDING)
   settles through the same human-verified path as UNKNOWN, but only
   in the direction of the recorded effect. The management screen
   offers the existing compare operation for it, shows the recorded
   result without reading the sheet, and never records automatically.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from spsheet_auto import dashboard_data
from spsheet_core import access
from spsheet_write import engine, undo, undo_flow
from spsheet_write.changes import ChangePlan, Reviewed, ReviewError, approval_groups, selected_plan
from test_write import SID

BOOK = SID
OLD = "旧-秘密の値"
NEW = "新-秘密の値"


def write_plan():
    return ChangePlan(
        BOOK, "合成目的", {"明細": 0}, [{"op": "write", "sheet": "明細", "range": "B2", "values": [[NEW]]}]
    )


def append_plan(value=1):
    return ChangePlan(BOOK, "合成追記", {"明細": 0}, [{"op": "append", "sheet": "明細", "values": [[value]]}])


def undo_payload_text(plan=None):
    source = plan or write_plan()
    built = undo.build_undo_payload(
        source,
        Reviewed(
            "合成データ", {}, {(0, 1, 1): {"userEnteredValue": {"stringValue": OLD}}}, None, ticket=Mock(backups=())
        ),
    )
    assert built.payload is not None, built.reason
    return built.payload


def applied_append_prior(store, plan):
    """Claim, dispatch and confirm one append through the storage APIs."""
    digest = store.claim(plan)
    assert digest is not None
    attempt = store.attempt_for(digest)
    assert store.transition_attempt(attempt, "PREPARED", "REVIEW")
    store.start_send(digest, plan, attempt_id=attempt)
    with store.db:
        assert store.db.execute(
            "UPDATE attempts SET state='APPLIED',effect='applied' WHERE attempt_id=? AND state='DISPATCHING'",
            (attempt,),
        ).rowcount
        assert store.db.execute("UPDATE jobs SET status='自動適用' WHERE digest=?", (digest,)).rowcount
    store.release_append_reservation(attempt)
    return digest, attempt


def make_history_pending(store, plan, *, applied, undo_payload=None, selected=None, total_count=None):
    """Dispatch ``plan`` (or ``selected``) and record only the known effect."""
    digest = store.claim(plan)
    assert digest is not None
    attempt = store.attempt_for(digest)
    assert store.transition_attempt(attempt, "PREPARED", "REVIEW")
    store.start_send(
        digest,
        selected or plan,
        attempt_id=attempt,
        total_count=total_count,
        pre_send_values=json.dumps({"v": 1, "cells": [[0, 1, 1, {"stringValue": OLD}]]}),
        undo_snapshot=undo_payload,
    )
    store.mark_unrecorded(digest, attempt, applied=applied)
    return digest, attempt


class AppendAuthorizationReleaseTest(unittest.TestCase):
    def fresh_store(self):
        store = engine.Store(":memory:")
        self.addCleanup(store.db.close)
        return store

    def authorize_new(self, store, plan, prior):
        digest = store.claim_duplicate_review(plan)
        self.assertIsNotNone(digest)
        attempt = store.attempt_for(digest)
        return digest, attempt, store.authorize_duplicate_append(attempt, plan, prior)

    def consumed_attempts(self, store, prior):
        return [
            row[0]
            for row in store.db.execute(
                "SELECT consumed_attempt_id FROM new_append_authorizations "
                "WHERE prior_attempt_id=? ORDER BY consumed_attempt_id",
                (prior,),
            )
        ]

    def test_consumers_that_changed_nothing_release_the_permission(self):
        # A refusal by Sheets and a review cut off by a killed process, too.
        for state, effect in (
            ("REJECTED_NOT_APPLIED", "none"),
            ("PREPARED", ""),
            ("REVIEW", ""),
            ("READY", ""),
        ):
            with self.subTest(state=state):
                store = self.fresh_store()
                plan = append_plan()
                _prior_digest, prior = applied_append_prior(store, plan)
                first_digest, first_attempt, granted = self.authorize_new(store, plan, prior)
                self.assertIsNotNone(granted)
                with store.db:
                    store.db.execute(
                        "UPDATE attempts SET state=?,effect=? WHERE attempt_id=?", (state, effect, first_attempt)
                    )
                _d2, second_attempt, granted2 = self.authorize_new(store, plan, prior)
                self.assertIsNotNone(granted2)
                self.assertEqual(self.consumed_attempts(store, prior), [second_attempt])
                # The dropped grant can no longer send.
                with self.assertRaises(ReviewError):
                    store.start_send(first_digest, plan, attempt_id=first_attempt, authorized_prior=prior)

    def test_unsent_terminal_outcomes_release_the_permission_for_a_fresh_grant(self):
        for state in ("ABORTED_PRE_SEND", "DECLINED", "NOOP"):
            with self.subTest(state=state):
                store = self.fresh_store()
                plan = append_plan()
                _prior_digest, prior = applied_append_prior(store, plan)
                first_digest, first_attempt, granted = self.authorize_new(store, plan, prior)
                self.assertEqual(granted, engine.append_keys(plan)[0])
                self.assertEqual(self.consumed_attempts(store, prior), [first_attempt])
                # The permitted attempt never sent: closed before dispatch.
                self.assertTrue(store.close_attempt(first_digest, first_attempt, "見送り", state))
                settled = store.attempt(first_attempt)
                self.assertEqual((settled[6], settled[9]), (state, "none"))
                _d2, second_attempt, granted2 = self.authorize_new(store, plan, prior)
                self.assertEqual(granted2, engine.append_keys(plan)[0])
                # The stale row is gone; exactly the fresh grant remains.
                self.assertEqual(self.consumed_attempts(store, prior), [second_attempt])

    def test_dispatched_consumers_keep_the_permission_held(self):
        held = [
            ("DISPATCHING", ""),
            ("UNKNOWN", "unknown"),
            ("HISTORY_PENDING", "applied"),
            ("HISTORY_PENDING", "none"),
            ("APPLIED", "applied"),
            # The releasable states only release without an effect.
            ("ABORTED_PRE_SEND", "applied"),
            ("DECLINED", "applied"),
            ("NOOP", "unknown"),
        ]
        for state, effect in held:
            with self.subTest(state=state, effect=effect):
                store = self.fresh_store()
                plan = append_plan()
                _prior_digest, prior = applied_append_prior(store, plan)
                _digest, first_attempt, granted = self.authorize_new(store, plan, prior)
                self.assertEqual(granted, engine.append_keys(plan)[0])
                with store.db:
                    store.db.execute(
                        "UPDATE attempts SET state=?,effect=? WHERE attempt_id=?", (state, effect, first_attempt)
                    )
                _d2, _second_attempt, granted2 = self.authorize_new(store, plan, prior)
                self.assertIsNone(granted2)
                self.assertEqual(self.consumed_attempts(store, prior), [first_attempt])


class HistoryPendingSettlementTest(unittest.TestCase):
    def setUp(self):
        # A refused settlement is written to errors.log; keep it out of the person's own log.
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(access, "home", return_value=self.home))

    def fresh_store(self):
        store = engine.Store(":memory:")
        self.addCleanup(store.db.close)
        return store

    def job_status(self, store, digest):
        return store.db.execute("SELECT status FROM jobs WHERE digest=?", (digest,)).fetchone()[0]

    def test_applied_pending_settles_only_as_applied_and_keeps_undo(self):
        store = self.fresh_store()
        plan = write_plan()
        digest, attempt = make_history_pending(store, plan, applied=True, undo_payload=undo_payload_text(plan))
        row = store.attempt(attempt)
        self.assertEqual((row[6], row[9]), ("HISTORY_PENDING", "applied"))
        self.assertEqual(self.job_status(store, digest), "適用済み・履歴未確定")
        self.assertIsNone(store.pre_send_values(attempt))  # Dropped by mark_unrecorded.
        # Undo is not usable yet: the snapshot reader requires APPLIED.
        self.assertIsNone(store.undo_snapshot(attempt))
        # The reverse direction is refused and changes nothing.
        self.assertFalse(store.resolve_write(attempt, "HISTORY_PENDING", applied=False))
        row = store.attempt(attempt)
        self.assertEqual((row[6], row[9]), ("HISTORY_PENDING", "applied"))
        self.assertEqual(self.job_status(store, digest), "適用済み・履歴未確定")
        # The recorded direction settles through the verified path.
        self.assertTrue(store.resolve_write(attempt, "HISTORY_PENDING", applied=True))
        row = store.attempt(attempt)
        self.assertEqual((row[6], row[9], row[10]), ("APPLIED", "applied", "verified_applied"))
        self.assertEqual(self.job_status(store, digest), "適用を確認")
        self.assertFalse(store.resolve_write(attempt, "HISTORY_PENDING", applied=True))
        # Duplicate prevention holds and the undo record survived for use.
        self.assertIsNone(store.claim_retry(plan))
        payload = store.undo_snapshot(attempt)
        self.assertIsNotNone(payload)
        undo_plan = undo_flow.prepare_undo_plan(undo_flow.UndoTarget(attempt, BOOK, payload), {"明細": 0})
        self.assertIsNotNone(store.claim(undo_plan))

    def test_refused_pending_settles_only_as_not_applied_and_reopens_retry(self):
        store = self.fresh_store()
        plan = write_plan()
        digest, attempt = make_history_pending(store, plan, applied=False, undo_payload=undo_payload_text(plan))
        row = store.attempt(attempt)
        self.assertEqual((row[6], row[9]), ("HISTORY_PENDING", "none"))
        self.assertEqual(self.job_status(store, digest), "送信拒否・履歴未確定")
        self.assertFalse(store.resolve_write(attempt, "HISTORY_PENDING", applied=True))
        self.assertEqual(store.attempt(attempt)[6], "HISTORY_PENDING")
        self.assertEqual(self.job_status(store, digest), "送信拒否・履歴未確定")
        self.assertTrue(store.resolve_write(attempt, "HISTORY_PENDING", applied=False))
        row = store.attempt(attempt)
        self.assertEqual((row[6], row[9], row[10]), ("REJECTED_NOT_APPLIED", "none", "verified_not_applied"))
        self.assertEqual(self.job_status(store, digest), "未適用を確認")
        # No undo record remains, and a person may re-review the proposal.
        self.assertEqual(
            store.db.execute(
                "SELECT COUNT(*) FROM write_attempt_undo_snapshots WHERE attempt_id=?", (attempt,)
            ).fetchone(),
            (0,),
        )
        self.assertIsNotNone(store.claim_retry(plan))

    def test_job_status_mismatch_rolls_back_the_whole_settlement(self):
        store = self.fresh_store()
        plan = write_plan()
        digest, attempt = make_history_pending(store, plan, applied=True)
        with store.db:
            store.db.execute("UPDATE jobs SET status='確認中' WHERE digest=?", (digest,))
        self.assertFalse(store.resolve_write(attempt, "HISTORY_PENDING", applied=True))
        row = store.attempt(attempt)
        self.assertEqual((row[6], row[9]), ("HISTORY_PENDING", "applied"))
        self.assertEqual(self.job_status(store, digest), "確認中")
        self.assertTrue((self.home / "errors.log").is_file())
        with store.db:
            store.db.execute("UPDATE jobs SET status='適用済み・履歴未確定' WHERE digest=?", (digest,))
        self.assertTrue(store.resolve_write(attempt, "HISTORY_PENDING", applied=True))
        self.assertEqual(store.attempt(attempt)[6], "APPLIED")

    def test_append_reservation_released_on_settlement_like_unknown(self):
        for applied in (True, False):
            with self.subTest(applied=applied):
                store = self.fresh_store()
                plan = append_plan()
                _digest, attempt = make_history_pending(store, plan, applied=applied)
                # mark_unrecorded keeps the semantic reservation; settling drops it.
                self.assertEqual(
                    store.db.execute(
                        "SELECT COUNT(*) FROM append_reservations WHERE owner_attempt=?", (attempt,)
                    ).fetchone(),
                    (1,),
                )
                self.assertTrue(store.resolve_write(attempt, "HISTORY_PENDING", applied=applied))
                self.assertEqual(
                    store.db.execute(
                        "SELECT COUNT(*) FROM append_reservations WHERE owner_attempt=?", (attempt,)
                    ).fetchone(),
                    (0,),
                )

    def test_partial_selection_reservation_released_only_when_not_applied(self):
        plan = ChangePlan(
            BOOK,
            "合成目的",
            {"明細": 0},
            [
                {"op": "write", "sheet": "明細", "range": "B2", "values": [[NEW]], "group": "one"},
                {"op": "write", "sheet": "明細", "range": "C3", "values": [["別"]], "group": "two"},
            ],
        )
        chosen = selected_plan(plan, approval_groups(plan), [True, False])
        for applied, retryable in ((False, True), (True, False)):
            with self.subTest(applied=applied):
                store = self.fresh_store()
                digest, attempt = make_history_pending(store, plan, applied=applied, selected=chosen, total_count=2)
                self.assertTrue(store.resolve_write(attempt, "HISTORY_PENDING", applied=applied))
                self.assertEqual(self.job_status(store, digest), "適用を確認" if applied else "未適用を確認")
                self.assertEqual(bool(store.claim_retry(plan)), retryable)

    def test_gas_and_read_history_pending_are_not_settled_by_this_path(self):
        store = self.fresh_store()
        for action, effect in (("gas", "exported"), ("read", "none"), ("read", "applied")):
            with self.subTest(action=action, effect=effect):
                attempt = store.create_attempt(BOOK, action, state="HISTORY_PENDING")
                with store.db:
                    store.db.execute("UPDATE attempts SET effect=? WHERE attempt_id=?", (effect, attempt))
                for applied in (True, False):
                    self.assertFalse(store.resolve_write(attempt, "HISTORY_PENDING", applied=applied))
                self.assertEqual(store.attempt(attempt)[6], "HISTORY_PENDING")

    def test_dashboard_record_resolution_and_offer_follow_the_recorded_effect(self):
        store = self.fresh_store()
        plan = write_plan()
        _digest, attempt = make_history_pending(store, plan, applied=False)
        row = store.attempt(attempt)
        self.assertEqual(row[5], "sheets_write")
        states = dashboard_data.history_action_states(attempt, row, has_refs=True, comparing=False)
        self.assertTrue(states["compare_result"])
        # The recorded result is exposed without any sheet read.
        self.assertIs(dashboard_data.history_pending_result(store, attempt), False)
        self.assertIn("反映されていません", dashboard_data.history_pending_report(False))
        # Reverse direction through the dashboard path changes nothing.
        self.assertFalse(dashboard_data.record_resolution(store, attempt, "HISTORY_PENDING", applied=True))
        self.assertEqual(store.attempt(attempt)[6], "HISTORY_PENDING")
        self.assertTrue(dashboard_data.record_resolution(store, attempt, "HISTORY_PENDING", applied=False))
        self.assertEqual(store.attempt(attempt)[6], "REJECTED_NOT_APPLIED")
        self.assertIsNone(dashboard_data.history_pending_result(store, attempt))

    def test_compare_offered_only_for_sheets_history_pending(self):
        def row_for(action, state, effect):
            return ("att-" + "a" * 32, None, "d" * 64, BOOK, 0, action, state, 1, 0, effect, None)

        for action, state, effect, expected in (
            ("sheets_write", "HISTORY_PENDING", "applied", True),
            ("sheets_write", "HISTORY_PENDING", "none", True),
            ("sheets_write", "HISTORY_PENDING", "", False),
            ("gas", "HISTORY_PENDING", "exported", False),
            ("read", "HISTORY_PENDING", "none", False),
            ("sheets_write", "APPLIED", "applied", False),
            ("sheets_write", "UNKNOWN", "unknown", True),
            ("sheets_write", "DISPATCHING", "", True),
        ):
            with self.subTest(action=action, state=state, effect=effect):
                row = row_for(action, state, effect)
                states = dashboard_data.history_action_states(row[0], row, has_refs=True, comparing=False)
                self.assertEqual(states["compare_result"], expected)


if __name__ == "__main__":
    unittest.main()
