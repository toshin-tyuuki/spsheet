"""Reservation takeover when a human retry re-selects an aborted subset.

Scenario: a veto-filtered (partial) trial stopped before sending, the veto
was released, and the person re-reviewed the whole proposal from the retry
path but selected only the old subset. Admission succeeds through
``claim_retry`` (which reserves a fresh random digest for the whole plan),
so the collision surfaces only at ``before_send``/``start_send``: reserving
the selected subset fingerprint finds the aborted trial still recorded as
its owner and refuses with ``already_submitted``.

The takeover under test is narrow: only a verified retry of the same
original proposal, only when the selected fingerprint is exactly the
reservation being claimed, and only when the old owner is terminally
closed without any effect. Every other history keeps the reservation shut.
"""
import json
import unittest

from spsheet_write.changes import ChangePlan, approval_groups, selected_plan
from spsheet_write.engine import Store, fingerprint
from test_write import SID


def whole_plan():
    return ChangePlan(SID, "合成", {"明細": 0}, [
        {"op": "write", "sheet": "明細", "range": "A1", "values": [[1]], "group": "one"},
        {"op": "write", "sheet": "明細", "range": "C3", "values": [[2]], "group": "two"}])


class RetryReservationTakeoverTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)

    def _aborted_partial_trial(self, plan, close_state="ABORTED_PRE_SEND"):
        """Veto group one, claim the group-two subset, close it unsent."""
        self.store.reject_groups(plan, [1])
        subset, _denied = self.store.without_vetoed_groups(plan)
        subset_ref = self.store.claim(subset)
        self.assertIsNotNone(subset_ref)
        old_attempt = self.store.attempt_for(subset_ref)
        self.store.transition_attempt(old_attempt, "PREPARED", "REVIEW")
        if close_state == "REJECTED_NOT_APPLIED":
            self.store.start_send(subset_ref, subset, attempt_id=old_attempt)
            self.store.rejected(subset_ref, subset, None, old_attempt)
        else:
            self.assertTrue(self.store.close_attempt(
                subset_ref, old_attempt, "適用前に停止", close_state))
        return subset_ref, old_attempt

    def _release_vetoes(self):
        for veto_digest, _label in self.store.list_vetoes(SID):
            self.assertTrue(self.store.restore_veto(SID, veto_digest))

    def _retry_session(self, plan):
        """Human retry of the whole plan; returns (session digest, attempt)."""
        retry_digest = self.store.claim_retry(plan)
        self.assertIsNotNone(retry_digest)
        attempt_id = self.store.attempt_for(retry_digest)
        self.store.transition_attempt(attempt_id, "PREPARED", "REVIEW")
        return retry_digest, attempt_id

    def _setup(self, close_state="ABORTED_PRE_SEND"):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        plan = whole_plan()
        subset_ref, old_attempt = self._aborted_partial_trial(plan, close_state)
        self._release_vetoes()
        retry_digest, attempt_id = self._retry_session(plan)
        chosen = selected_plan(plan, approval_groups(plan), [False, True])
        return plan, subset_ref, old_attempt, retry_digest, attempt_id, chosen

    def _owner_row(self, digest):
        return self.store.db.execute(
            "SELECT owner_attempt,proposal_ref,selected_op_ids FROM reservation_owners "
            "WHERE digest=?", (digest,)).fetchone()

    def test_retry_reselecting_aborted_subset_takes_over_reservation(self):
        for close_state in ("ABORTED_PRE_SEND", "DECLINED", "NOOP", "REJECTED_NOT_APPLIED"):
            with self.subTest(close_state=close_state):
                store = Store(":memory:")
                self.addCleanup(store.db.close)
                plan = whole_plan()
                self.store = store
                subset_ref, old_attempt = self._aborted_partial_trial(plan, close_state)
                self._release_vetoes()
                retry_digest, attempt_id = self._retry_session(plan)
                chosen = selected_plan(plan, approval_groups(plan), [False, True])
                self.assertEqual(self._owner_row(subset_ref),
                                 (old_attempt, fingerprint(plan), '["1"]'))

                store.start_send(retry_digest, chosen, attempt_id=attempt_id,
                                 retry_of=fingerprint(plan), total_count=2)

                # Same transaction: dispatched, and the subset reservation now
                # belongs to the retry attempt under the original fingerprint.
                self.assertEqual(store.attempt(attempt_id)[6], "DISPATCHING")
                self.assertEqual(self._owner_row(subset_ref),
                                 (attempt_id, fingerprint(plan), '["1"]'))

    def test_takeover_never_steals_from_an_unsettled_old_owner(self):
        flips = [
            ("APPLIED", "applied"),
            ("UNKNOWN", "unknown"),
            ("DISPATCHING", ""),
            ("HISTORY_PENDING", "applied"),
            ("HISTORY_PENDING", "none"),
            ("PREPARED", ""),
            ("REVIEW", ""),
            ("READY", ""),
        ]
        for state, effect in flips:
            with self.subTest(state=state, effect=effect):
                plan, subset_ref, old_attempt, retry_digest, attempt_id, chosen = self._setup()
                with self.store.db:
                    self.store.db.execute(
                        "UPDATE attempts SET state=?,effect=? WHERE attempt_id=?",
                        (state, effect, old_attempt))
                with self.assertRaisesRegex(Exception, "受付済み"):
                    self.store.start_send(retry_digest, chosen, attempt_id=attempt_id,
                                          retry_of=fingerprint(plan), total_count=2)
                self.assertEqual(self._owner_row(subset_ref)[0], old_attempt)
                self.assertEqual(self.store.attempt(attempt_id)[6], "REVIEW")

    def test_takeover_requires_the_same_original_proposal(self):
        plan, subset_ref, old_attempt, retry_digest, attempt_id, chosen = self._setup()
        other = ChangePlan(SID, "合成", {"明細": 0}, [
            {"op": "write", "sheet": "明細", "range": "A1", "values": [[7]], "group": "one"},
            {"op": "write", "sheet": "明細", "range": "C3", "values": [[8]], "group": "two"}])
        with self.store.db:
            self.store.db.execute(
                "UPDATE reservation_owners SET proposal_ref=? WHERE digest=?",
                (fingerprint(other), subset_ref))
        with self.assertRaisesRegex(Exception, "受付済み"):
            self.store.start_send(retry_digest, chosen, attempt_id=attempt_id,
                                  retry_of=fingerprint(plan), total_count=2)
        self.assertEqual(self._owner_row(subset_ref), (old_attempt, fingerprint(other), '["1"]'))

    def test_takeover_requires_a_verified_retry_of_this_proposal(self):
        for retry_of in (None, "0" * 64):
            with self.subTest(retry_of=retry_of):
                plan, subset_ref, old_attempt, retry_digest, attempt_id, chosen = self._setup()
                with self.assertRaisesRegex(Exception, "受付済み"):
                    self.store.start_send(retry_digest, chosen, attempt_id=attempt_id,
                                          retry_of=retry_of, total_count=2)
                self.assertEqual(self._owner_row(subset_ref)[0], old_attempt)

    def test_takeover_never_applies_to_an_undo_attempt(self):
        plan, subset_ref, old_attempt, retry_digest, attempt_id, chosen = self._setup()
        self.assertTrue(self.store.record_undo_link("att-" + "ab" * 16, attempt_id))
        with self.assertRaisesRegex(Exception, "受付済み"):
            self.store.start_send(retry_digest, chosen, attempt_id=attempt_id,
                                  retry_of=fingerprint(plan), total_count=2)
        self.assertEqual(self._owner_row(subset_ref)[0], old_attempt)

    def test_takeover_requires_a_recorded_old_owner(self):
        plan, subset_ref, old_attempt, retry_digest, attempt_id, chosen = self._setup()
        with self.store.db:
            self.store.db.execute("DELETE FROM reservation_owners WHERE digest=?", (subset_ref,))
        with self.assertRaisesRegex(Exception, "受付済み"):
            self.store.start_send(retry_digest, chosen, attempt_id=attempt_id,
                                  retry_of=fingerprint(plan), total_count=2)
        self.assertIsNone(self._owner_row(subset_ref))


if __name__ == "__main__":
    unittest.main()
