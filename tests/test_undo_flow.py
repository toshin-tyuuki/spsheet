"""Synthetic integration tests for recording, settling and undoing one trial."""

import copy
import json
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from offline import OfflineProject, text_request
from spsheet_core import access, column_number, guard
from spsheet_write import cli as write_cli
from spsheet_write import engine, sheet_review, undo, undo_flow
from spsheet_write.changes import ChangePlan, Reviewed, ReviewError, approval_groups, selected_plan
from test_write import SID, metadata

BOOK = SID
REF = "R-" + "a" * 32
OLD = "旧-秘密の値"
OLD_FORMULA = "=SUM(B1:B2)"
OLD_NOTE_CELL = "旧-メモセル"
OLD_NOTE = "旧-秘密のメモ"
EXTERNAL_EDIT = "外部編集-秘密の値"


class SyntheticSheets:
    """One in-memory sheet (gid 0) answering metadata reads and applying batches."""

    def __init__(self, state):
        self.state = {key: copy.deepcopy(cell) for key, cell in state.items()}
        self.sent = []
        self.fail_send = False

    @property
    def send_count(self):
        return len(self.sent)

    def fetch_sheet_metadata(self, _book, *, params):
        if "ranges" not in params:
            return metadata()
        blocks = []
        for address in params["ranges"]:
            title_part, _, range_part = address.rpartition("!")
            title = title_part[1:-1].replace("''", "'") if title_part.startswith("'") else title_part
            match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]*)(?::([A-Z]{1,3})([1-9][0-9]*))?", range_part)
            assert match is not None, address
            first_col, first_row, last_col, last_row = match.groups()
            top, left = int(first_row) - 1, column_number(first_col) - 1
            bottom = int(last_row) - 1 if last_row else top
            right = column_number(last_col) - 1 if last_col else left
            rows = [
                {"values": [copy.deepcopy(self.state.get((0, row, col), {})) for col in range(left, right + 1)]}
                for row in range(top, bottom + 1)
            ]
            blocks.append({"startRow": top, "startColumn": left, "rowData": rows})
            assert title == "明細", title
        return {
            "spreadsheetId": BOOK,
            "properties": {"title": "合成データ"},
            "sheets": [{"properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"}, "data": blocks}],
        }

    def batch_update(self, _book, body):
        self.sent.append(copy.deepcopy(body))
        if self.fail_send:
            raise TimeoutError("synthetic lost response")
        for request in body["requests"]:
            if "updateCells" in request:
                update = request["updateCells"]
                grid = update["range"]
                for offset, row in enumerate(update["rows"]):
                    for side, cell in enumerate(row["values"]):
                        key = (grid["sheetId"], grid["startRowIndex"] + offset, grid["startColumnIndex"] + side)
                        current = dict(self.state.get(key, {}))
                        entered = cell.get("userEnteredValue") if isinstance(cell, dict) else None
                        if entered:
                            current["userEnteredValue"] = copy.deepcopy(entered)
                        else:
                            current.pop("userEnteredValue", None)
                        if current:
                            self.state[key] = current
                        else:
                            self.state.pop(key, None)
            elif "repeatCell" in request:
                repeat = request["repeatCell"]
                grid = repeat["range"]
                for row in range(grid["startRowIndex"], grid["endRowIndex"]):
                    for col in range(grid["startColumnIndex"], grid["endColumnIndex"]):
                        key = (grid["sheetId"], row, col)
                        current = dict(self.state.get(key, {}))
                        if repeat["cell"].get("note"):
                            current["note"] = repeat["cell"]["note"]
                        else:
                            current.pop("note", None)
                        if current:
                            self.state[key] = current
                        else:
                            self.state.pop(key, None)
            else:
                raise AssertionError(f"unexpected synthetic request: {request!r}")
        return {}


def change(op, sheet="明細", range_text="B2", **extra):
    item = dict(op=op, sheet=sheet)
    if range_text:
        item["range"] = range_text
    item.update(extra)
    return item


def plan(*changes, tabs=None):
    return ChangePlan(BOOK, "合成目的", dict(tabs or {"明細": 0}), list(changes))


def reviewed(previous):
    return Reviewed("合成データ", {}, previous, None, ticket=Mock(backups=()))


def applied_payload():
    """(prior payload text, undo plan) for B2: OLD overwritten by a new value."""
    source = plan(change("write", values=[["new-value"]]))
    built = undo.build_undo_payload(source, reviewed({(0, 1, 1): {"userEnteredValue": {"stringValue": OLD}}}))
    assert built.payload is not None, built.reason
    target = undo_flow.UndoTarget("att-prior", BOOK, json.loads(built.payload))
    return built.payload, undo_flow.prepare_undo_plan(target, {"明細": 0})


class UndoFlowBase(unittest.TestCase):
    def setUp(self):
        self.store = engine.Store(":memory:")
        self.addCleanup(self.store.db.close)

    def prior_attempt(self, *, state="APPLIED", ref=REF, payload=None, captured=None):
        attempt_id = self.store.create_attempt(
            BOOK, "sheets_write", request_ref=ref, proposal_ref="b" * 64, state=state
        )
        if payload is not None:
            self.assertTrue(self.store.record_undo_snapshot(attempt_id, BOOK, payload, captured=captured))
        return attempt_id

    def snapshot_row(self, attempt_id):
        return self.store.db.execute(
            "SELECT payload FROM write_attempt_undo_snapshots WHERE attempt_id=?", (attempt_id,)
        ).fetchone()

    def undo_attempt(self, prior_id, undo_plan):
        digest = self.store.claim(undo_plan)
        self.assertIsNotNone(digest)
        attempt_id = self.store.attempt_for(digest)
        self.assertTrue(self.store.record_undo_link(prior_id, attempt_id))
        self.assertTrue(self.store.transition_attempt(attempt_id, "PREPARED", "REVIEW"))
        return digest, attempt_id

    def dispatch(self, proposal, previous, session=None):
        digest = self.store.claim(proposal)
        self.assertIsNotNone(digest)
        attempt_id = self.store.attempt_for(digest)
        self.assertTrue(self.store.transition_attempt(attempt_id, "PREPARED", "REVIEW"))
        sess = session or engine.Session(self.store, digest, attempt_id=attempt_id, proposal=proposal)
        sess.before_send(proposal, reviewed(previous))
        return digest, attempt_id, sess


class RecordingTest(UndoFlowBase):
    def test_selected_trial_records_pre_values_for_undo(self):
        proposal = plan(change("write", values=[["new-value"]]))
        _digest, attempt_id, _sess = self.dispatch(proposal, {(0, 1, 1): {"userEnteredValue": {"stringValue": OLD}}})
        row = self.snapshot_row(attempt_id)
        self.assertIsNotNone(row)
        self.assertEqual(json.loads(row[0])["cells"], [[0, 1, 1, {"stringValue": OLD}]])
        self.assertEqual(self.store.attempt(attempt_id)[6], "DISPATCHING")

    def test_partial_exclusion_records_nothing_for_the_whole_trial(self):
        proposal = plan(change("write", range_text="A1:B1", values=[["a", "b"]]))
        previous = {
            (0, 0, 0): {"userEnteredValue": {"stringValue": "old"}, "textFormatRuns": True},
            (0, 0, 1): {"userEnteredValue": {"stringValue": "old"}},
        }
        _digest, attempt_id, _sess = self.dispatch(proposal, previous)
        self.assertIsNone(self.snapshot_row(attempt_id))
        self.assertEqual(self.store.attempt(attempt_id)[6], "DISPATCHING")

    def test_record_failure_never_blocks_the_send(self):
        proposal = plan(change("write", values=[["new-value"]]))
        with patch.object(self.store, "record_undo_snapshot", side_effect=sqlite3.Error("broken")):
            _digest, attempt_id, _sess = self.dispatch(proposal, {})
        self.assertIsNone(self.snapshot_row(attempt_id))
        self.assertEqual(self.store.attempt(attempt_id)[6], "DISPATCHING")

    def test_only_the_selected_subset_is_recorded(self):
        first = change("write", range_text="A1", values=[["one"]], group="first")
        second = change("write", range_text="A2", values=[["two"]], group="second")
        source = plan(first, second, tabs={"明細": 0})
        chosen = selected_plan(source, approval_groups(source), [True, False])
        digest = self.store.claim(source)
        attempt_id = self.store.attempt_for(digest)
        self.assertTrue(self.store.transition_attempt(attempt_id, "PREPARED", "REVIEW"))
        session = engine.Session(self.store, digest, attempt_id=attempt_id, proposal=source)
        session.before_send(chosen, reviewed({}))
        row = self.snapshot_row(attempt_id)
        self.assertEqual(json.loads(row[0])["cells"], [[0, 0, 0, {}]])

    def test_undo_attempt_records_no_new_snapshot(self):
        payload, undo_plan = applied_payload()
        prior_id = self.prior_attempt(payload=payload)
        digest, attempt_id = self.undo_attempt(prior_id, undo_plan)
        undo_session = engine.Session(
            self.store,
            digest,
            attempt_id=attempt_id,
            proposal=undo_plan,
            undo_prior=prior_id,
            undo_payload=json.loads(payload),
        )
        undo_session.before_send(undo_plan, reviewed({(0, 1, 1): {"userEnteredValue": {"stringValue": "new-value"}}}))
        self.assertIsNone(self.snapshot_row(attempt_id))
        self.assertEqual(self.store.attempt(attempt_id)[6], "DISPATCHING")


class SettlementTest(UndoFlowBase):
    def test_undo_success_deletes_prior_snapshot(self):
        payload, undo_plan = applied_payload()
        prior_id = self.prior_attempt(payload=payload)
        digest, attempt_id = self.undo_attempt(prior_id, undo_plan)
        self.assertTrue(self.store.transition_attempt(attempt_id, "REVIEW", "DISPATCHING"))
        applied_review = Reviewed("合成", {}, {}, None, ticket=Mock(payload=b'{"requests":[]}'))
        self.store.sent(digest, undo_plan, applied_review, 0, "確認して適用", attempt_id)
        self.assertIsNone(self.snapshot_row(prior_id))

    def test_undo_refusal_and_decline_keep_prior_snapshot(self):
        payload, undo_plan = applied_payload()
        prior_id = self.prior_attempt(payload=payload)
        digest, attempt_id = self.undo_attempt(prior_id, undo_plan)
        self.assertTrue(self.store.transition_attempt(attempt_id, "REVIEW", "DISPATCHING"))
        self.store.db.execute("UPDATE jobs SET status='送信中・結果未確認' WHERE digest=?", (digest,))
        self.store.db.commit()
        self.store.rejected(digest, undo_plan, None, attempt_id)
        self.assertIsNotNone(self.snapshot_row(prior_id))

        source2 = plan(change("write", range_text="A1", values=[["v2"]]))
        built2 = undo.build_undo_payload(source2, reviewed({(0, 0, 0): {"userEnteredValue": {"stringValue": "old2"}}}))
        self.assertIsNotNone(built2.payload)
        payload2 = built2.payload
        undo_plan2 = undo_flow.prepare_undo_plan(
            undo_flow.UndoTarget("att-prior2", BOOK, json.loads(payload2)), {"明細": 0}
        )
        prior2 = self.prior_attempt(ref="R-" + "c" * 32, payload=payload2)
        digest2, attempt2 = self.undo_attempt(prior2, undo_plan2)
        self.assertTrue(self.store.close_attempt(digest2, attempt2, "見送り", "DECLINED"))
        self.assertIsNotNone(self.snapshot_row(prior2))

    def test_normal_refusal_and_not_applied_delete_own_snapshot(self):
        proposal = plan(change("write", values=[["new-value"]]))
        digest, attempt_id, _sess = self.dispatch(proposal, {})
        self.assertIsNotNone(self.snapshot_row(attempt_id))
        self.store.rejected(digest, proposal, None, attempt_id)
        self.assertIsNone(self.snapshot_row(attempt_id))

        _d2, attempt2, _s2 = self.dispatch2(proposal)
        self.assertTrue(self.store.resolve_write(attempt2, "UNKNOWN", applied=False))
        self.assertIsNone(self.snapshot_row(attempt2))
        self.assertEqual(self.store.attempt(attempt2)[6], "REJECTED_NOT_APPLIED")

    def dispatch2(self, proposal):
        digest = self.store.claim(proposal)
        if digest is None:
            # The identical proposal was refused above; its retry claim is the
            # same reservation path a person would take.
            digest = self.store.claim_retry(proposal)
        self.assertIsNotNone(digest)
        attempt_id = self.store.attempt_for(digest)
        if self.store.attempt(attempt_id)[6] == "PREPARED":
            self.assertTrue(self.store.transition_attempt(attempt_id, "PREPARED", "REVIEW"))
        session = engine.Session(
            self.store, digest, attempt_id=attempt_id, proposal=proposal, retry_of=engine.fingerprint(proposal)
        )
        session.before_send(proposal, reviewed({}))
        self.store.db.execute("UPDATE attempts SET state='UNKNOWN',effect='unknown' WHERE attempt_id=?", (attempt_id,))
        self.store.db.execute("UPDATE jobs SET status='結果未確認' WHERE digest=?", (digest,))
        self.store.db.commit()
        return digest, attempt_id, session

    def test_unknown_keeps_then_applied_resolution_deletes_prior(self):
        payload, undo_plan = applied_payload()
        prior_id = self.prior_attempt(payload=payload)
        digest, attempt_id = self.undo_attempt(prior_id, undo_plan)
        self.assertTrue(self.store.transition_attempt(attempt_id, "REVIEW", "DISPATCHING"))
        self.assertTrue(self.store.close_attempt(digest, attempt_id, "結果未確認", "UNKNOWN"))
        self.assertIsNotNone(self.snapshot_row(prior_id))  # unknown: keep evidence
        self.assertTrue(self.store.resolve_write(attempt_id, "UNKNOWN", applied=True))
        self.assertIsNone(self.snapshot_row(prior_id))

    def test_undo_not_applied_verdict_keeps_prior_snapshot(self):
        payload, undo_plan = applied_payload()
        prior_id = self.prior_attempt(payload=payload)
        digest, attempt_id = self.undo_attempt(prior_id, undo_plan)
        self.assertTrue(self.store.transition_attempt(attempt_id, "REVIEW", "DISPATCHING"))
        self.store.db.execute("UPDATE attempts SET state='UNKNOWN',effect='unknown' WHERE attempt_id=?", (attempt_id,))
        self.store.db.execute("UPDATE jobs SET status='結果未確認' WHERE digest=?", (digest,))
        self.store.db.commit()
        self.assertTrue(self.store.resolve_write(attempt_id, "UNKNOWN", applied=False))
        self.assertIsNotNone(self.snapshot_row(prior_id))


class UndoReclaimTest(UndoFlowBase):
    """Re-claiming an undo: safe pre-send history reopens, everything else holds."""

    def setUp(self):
        super().setUp()
        self.payload_text, self.undo_plan = applied_payload()
        self.prior_id = self.prior_attempt(payload=self.payload_text)
        self.digest = engine.fingerprint(self.undo_plan)

    def declined_undo(self):
        digest, attempt_id = self.undo_attempt(self.prior_id, self.undo_plan)
        self.assertTrue(self.store.close_attempt(digest, attempt_id, "見送り", "DECLINED"))
        return attempt_id

    def variant_plan(self):
        """Same restore content for the same prior, with a different fingerprint."""
        changes = copy.deepcopy(self.undo_plan.changes)
        changes[0]["range"] = "B2:B2"
        variant = ChangePlan(BOOK, self.undo_plan.purpose, dict(self.undo_plan.tabs), changes, self.undo_plan.checks)
        self.assertNotEqual(engine.fingerprint(variant), self.digest)
        return variant

    def test_declined_same_prior_can_be_claimed_again(self):
        self.declined_undo()
        claimed = self.store.claim_undo_review(self.undo_plan, self.prior_id)
        self.assertIsNotNone(claimed)
        self.assertEqual(self.store.attempt(self.store.attempt_for(claimed))[6], "PREPARED")

    def test_dispatching_and_unknown_same_prior_stay_blocked(self):
        _digest, attempt_id = self.undo_attempt(self.prior_id, self.undo_plan)
        self.assertTrue(self.store.transition_attempt(attempt_id, "REVIEW", "DISPATCHING"))
        self.assertIsNone(self.store.claim_undo_review(self.undo_plan, self.prior_id))
        self.store.db.execute("UPDATE attempts SET state='UNKNOWN',effect='unknown' WHERE attempt_id=?", (attempt_id,))
        self.store.db.commit()
        self.assertIsNone(self.store.claim_undo_review(self.undo_plan, self.prior_id))

    def test_vetoed_same_prior_stays_blocked_until_released(self):
        self.declined_undo()
        self.store.reject_groups(self.undo_plan, [1])
        allowed, reason = self.store._undo_history_detail(self.digest, self.prior_id, self.undo_plan, BOOK)
        self.assertEqual((allowed, reason), (False, "vetoed"))
        self.assertIsNone(self.store.claim_undo_review(self.undo_plan, self.prior_id))

    def test_ordinary_attempt_with_the_same_content_blocks_only_while_unresolved(self):
        for state, effect in (("UNKNOWN", "unknown"), ("DISPATCHING", ""), ("HISTORY_PENDING", "applied")):
            with self.subTest(state=state):
                ordinary = self.store.create_attempt(
                    BOOK, "sheets_write", request_ref="R-" + "3" * 32, proposal_ref=self.digest, state=state
                )
                self.store.db.execute("UPDATE attempts SET effect=? WHERE attempt_id=?", (effect, ordinary))
                self.store.db.commit()
                self.assertIsNone(self.store.claim_undo_review(self.undo_plan, self.prior_id))
                self.store.db.execute(
                    "UPDATE attempts SET state='APPLIED',effect='applied' WHERE attempt_id=?", (ordinary,)
                )
                self.store.db.commit()
                self.assertTrue(self.store._undo_history_detail(self.digest, self.prior_id, self.undo_plan, BOOK)[0])

    def test_unlinked_legacy_declined_attempt_allows_reclaim(self):
        legacy = self.store.create_attempt(
            BOOK, "sheets_write", request_ref="R-" + "4" * 32, proposal_ref=self.digest, state="DECLINED"
        )
        self.store.db.execute("UPDATE attempts SET effect='none' WHERE attempt_id=?", (legacy,))
        self.store.db.commit()
        self.assertIsNotNone(self.store.claim_undo_review(self.undo_plan, self.prior_id))

    def test_different_prior_applied_ignored_but_unresolved_blocks(self):
        other_id = self.prior_attempt(ref="R-" + "5" * 32)
        _digest, attempt_id = self.undo_attempt(other_id, self.undo_plan)
        self.assertTrue(self.store.transition_attempt(attempt_id, "REVIEW", "DISPATCHING"))
        self.store.db.execute("UPDATE attempts SET state='UNKNOWN',effect='unknown' WHERE attempt_id=?", (attempt_id,))
        self.store.db.commit()
        self.assertIsNone(self.store.claim_undo_review(self.undo_plan, self.prior_id))
        self.store.db.execute("UPDATE attempts SET state='APPLIED',effect='applied' WHERE attempt_id=?", (attempt_id,))
        self.store.db.commit()
        self.assertIsNotNone(self.store.claim_undo_review(self.undo_plan, self.prior_id))

    def test_orphan_reservation_without_owner_blocks_reclaim(self):
        # A declined undo leaves its reservation behind; deleting only the
        # owner row strands it. That orphan stays shut, exactly as a normal
        # retry refuses it, instead of being reclaimed without an owner.
        self.declined_undo()
        self.assertFalse(self.store._undo_prior_blocked(self.prior_id))
        with self.store.db:
            self.store.db.execute("DELETE FROM reservation_owners WHERE digest=?", (self.digest,))
        self.assertIsNotNone(
            self.store.db.execute("SELECT 1 FROM reservations WHERE digest=?", (self.digest,)).fetchone()
        )
        self.assertEqual(
            self.store._undo_history_detail(self.digest, self.prior_id, self.undo_plan, BOOK),
            (False, "already_submitted"),
        )
        self.assertFalse(self.store._retry_history_detail(self.digest, self.undo_plan, BOOK)[0])
        self.assertIsNone(self.store.claim_undo_review(self.undo_plan, self.prior_id))

    def test_no_history_is_left_to_the_normal_claim(self):
        self.assertIsNone(self.store.claim_undo_review(self.undo_plan, self.prior_id))

    def test_dispatching_and_unknown_same_prior_block_even_when_fingerprint_differs(self):
        # The link to the prior trial, not the proposal fingerprint, decides:
        # a rebuilt restore plan may hash differently (range spelling, title
        # or other representation changes) and must not slip past the normal
        # claim while an earlier undo for this prior is still unresolved.
        _digest, attempt_id = self.undo_attempt(self.prior_id, self.undo_plan)
        self.assertEqual(self.store.undo_prior_for(attempt_id), self.prior_id)
        self.assertTrue(self.store.transition_attempt(attempt_id, "REVIEW", "DISPATCHING"))
        variant = self.variant_plan()
        self.assertTrue(self.store._undo_prior_blocked(self.prior_id))
        self.assertIsNone(self.store.claim_undo_review(variant, self.prior_id))
        self.store.db.execute("UPDATE attempts SET state='UNKNOWN',effect='unknown' WHERE attempt_id=?", (attempt_id,))
        self.store.db.commit()
        self.assertTrue(self.store._undo_prior_blocked(self.prior_id))
        self.assertIsNone(self.store.claim_undo_review(variant, self.prior_id))
        allowed, reason = self.store._undo_history_detail(engine.fingerprint(variant), self.prior_id, variant, BOOK)
        self.assertEqual((allowed, reason), (False, "already_submitted"))

    def test_declined_same_prior_allows_changed_fingerprint_via_normal_claim(self):
        # A safely stopped earlier undo stays reclaimable when the rebuilt
        # plan hashes differently: the normal claim owns the new fingerprint.
        self.declined_undo()
        variant = self.variant_plan()
        self.assertFalse(self.store._undo_prior_blocked(self.prior_id))
        self.assertIsNone(self.store.claim_undo_review(variant, self.prior_id))
        self.assertIsNotNone(self.store.claim(variant))

    def test_other_prior_unresolved_does_not_block_this_prior_across_fingerprints(self):
        other_id = self.prior_attempt(ref="R-" + "6" * 32)
        _digest, attempt_id = self.undo_attempt(other_id, self.undo_plan)
        self.assertTrue(self.store.transition_attempt(attempt_id, "REVIEW", "DISPATCHING"))
        self.store.db.execute("UPDATE attempts SET state='UNKNOWN',effect='unknown' WHERE attempt_id=?", (attempt_id,))
        self.store.db.commit()
        self.assertTrue(self.store._undo_prior_blocked(other_id))
        self.assertFalse(self.store._undo_prior_blocked(self.prior_id))


class ResolveTargetTest(UndoFlowBase):
    def test_unique_applied_request_ref_resolves(self):
        payload, _undo_plan = applied_payload()
        prior_id = self.prior_attempt(payload=payload)
        by_ref = undo_flow.resolve_undo_target(self.store, request_ref=REF)
        self.assertEqual((by_ref.attempt_id, by_ref.book), (prior_id, BOOK))
        by_attempt = undo_flow.resolve_undo_target(self.store, attempt_id=prior_id)
        self.assertEqual(by_attempt.payload, by_ref.payload)

    def test_duplicate_nonapplied_expired_and_mismatched_are_rejected(self):
        payload, _undo_plan = applied_payload()
        self.prior_attempt(payload=payload)
        self.prior_attempt(ref=REF)  # second row with the same request ref
        with self.assertRaises(ReviewError) as stopped:
            undo_flow.resolve_undo_target(self.store, request_ref=REF)
        self.assertEqual(stopped.exception.reason, "request_invalid")
        self.store.db.execute(
            "DELETE FROM attempts WHERE request_ref=? AND attempt_id NOT IN "
            "(SELECT attempt_id FROM write_attempt_undo_snapshots)",
            (REF,),
        )
        self.store.db.commit()

        pending = self.prior_attempt(ref="R-" + "d" * 32, state="UNKNOWN", payload=payload)
        with self.assertRaises(ReviewError):
            undo_flow.resolve_undo_target(self.store, attempt_id=pending)

        expired = self.prior_attempt(
            ref="R-" + "e" * 32, payload=payload, captured=int(time.time()) - access.UNDO_RETENTION_SECONDS - 5
        )
        with self.assertRaises(ReviewError):
            undo_flow.resolve_undo_target(self.store, attempt_id=expired)

        mismatched = self.prior_attempt(ref="R-" + "f" * 32)
        self.store.db.execute(
            "INSERT INTO write_attempt_undo_snapshots VALUES(?,?,?,?,?,?)",
            (mismatched, "other-book", int(time.time()), payload, len(payload.encode()), 1),
        )
        self.store.db.commit()
        with self.assertRaises(ReviewError) as stopped:
            undo_flow.resolve_undo_target(self.store, attempt_id=mismatched)
        self.assertNotIn(OLD, str(stopped.exception))

    def test_identifier_shape_is_enforced(self):
        for kwargs in ({"request_ref": "att-x"}, {"request_ref": REF, "attempt_id": "att-x"}, {}, {"attempt_id": ""}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ReviewError):
                undo_flow.resolve_undo_target(self.store, **kwargs)


class UndoCheckTest(UndoFlowBase):
    def setUp(self):
        super().setUp()
        self.payload_text, self.undo_plan = applied_payload()
        self.prior_id = self.prior_attempt(payload=self.payload_text)
        self.digest, self.attempt_id = self.undo_attempt(self.prior_id, self.undo_plan)
        self.session = engine.Session(
            self.store,
            self.digest,
            attempt_id=self.attempt_id,
            proposal=self.undo_plan,
            undo_prior=self.prior_id,
            undo_payload=json.loads(self.payload_text),
        )

    def applied_state(self, value="new-value"):
        return reviewed({(0, 1, 1): {"userEnteredValue": {"stringValue": value}}})

    def test_applied_state_passes_and_conflict_stops_without_values(self):
        self.session.undo_check(self.applied_state())
        with self.assertRaises(ReviewError) as stopped:
            self.session.undo_check(self.applied_state("someone-else"))
        self.assertEqual(stopped.exception.reason, "observation_changed")
        self.assertNotIn("someone-else", str(stopped.exception))

    def test_deleted_or_tampered_record_stops(self):
        self.assertTrue(self.store.delete_undo_snapshot(self.prior_id))
        with self.assertRaises(ReviewError) as stopped:
            self.session.undo_check(self.applied_state())
        self.assertEqual(stopped.exception.reason, "observation_changed")

        payload2, _plan2 = applied_payload()
        prior2 = self.prior_attempt(ref="R-" + "1" * 32, payload=payload2)
        session2 = engine.Session(
            self.store,
            "digest-x",
            attempt_id="att-x",
            proposal=self.undo_plan,
            undo_prior=prior2,
            undo_payload=json.loads(payload2),
        )
        tampered = json.loads(payload2)
        tampered["cells"][0][3] = {"stringValue": "forged"}
        self.store.db.execute(
            "UPDATE write_attempt_undo_snapshots SET payload=? WHERE attempt_id=?", (json.dumps(tampered), prior2)
        )
        self.store.db.commit()
        with self.assertRaises(ReviewError) as stopped:
            session2.undo_check(self.applied_state())
        self.assertEqual(stopped.exception.reason, "observation_changed")
        self.assertNotIn("forged", str(stopped.exception))

    def _http(self):
        http = Mock()

        def fetch(_book, *, params):
            result = metadata()
            if "ranges" in params:
                result["sheets"][0]["data"] = [
                    {
                        "startRow": 1,
                        "startColumn": 1,
                        "rowData": [{"values": [{"userEnteredValue": {"stringValue": "new-value"}}]}],
                    }
                ]
            return result

        http.fetch_sheet_metadata.side_effect = fetch
        return http

    def test_apply_once_checks_screen_and_fresh_observations(self):
        http = self._http()
        screen = sheet_review.target(http, self.undo_plan)
        with self.assertRaises(ReviewError) as stopped:
            sheet_review.apply_once(
                http, self.undo_plan, screen, undo_check=self.session.undo_check, approval_origin="policy"
            )
        self.assertEqual(stopped.exception.reason, "manual_review_required")
        http.batch_update.assert_not_called()

        calls = []

        def deleting_check(observed):
            calls.append(observed)
            if len(calls) == 2:  # deleted between the screen and fresh reads
                self.store.delete_undo_snapshot(self.prior_id)
            return self.session.undo_check(observed)

        with self.assertRaises(ReviewError) as stopped:
            sheet_review.apply_once(http, self.undo_plan, screen, undo_check=deleting_check)
        self.assertEqual(stopped.exception.reason, "observation_changed")
        self.assertEqual(len(calls), 2)
        http.batch_update.assert_not_called()

    def test_prepared_plan_is_one_group(self):
        self.assertEqual(approval_groups(self.undo_plan), [list(range(len(self.undo_plan.changes)))])
        self.assertTrue(all(item.get("group") == "取り消し" for item in self.undo_plan.changes))


class ProcessUndoTest(UndoFlowBase):
    def test_unknown_ref_stops_before_any_attempt(self):
        before = self.store.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
        outcome = undo_flow.process_undo(self.store, Mock(), request_ref="R-" + "9" * 32)
        self.assertEqual((outcome.status, outcome.reason, outcome.stage), ("rejected", "request_invalid", "prepare"))
        self.assertNotIn(OLD, outcome.message)
        after = self.store.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
        self.assertEqual(after, before)

    def test_live_tabs_from_metadata(self):
        http = Mock()
        http.fetch_sheet_metadata.return_value = metadata()
        self.assertEqual(undo_flow.live_tabs(http, BOOK), {"明細": 0})


class IntegratedUndoProcessTest(unittest.TestCase):
    """Real process/confirm/send/settle paths against a synthetic sheet and DB."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(access, "home", return_value=self.folder / "state"))
        self.store = engine.Store(self.folder / "history.sqlite")
        self.addCleanup(self.store.db.close)
        self.http = SyntheticSheets(
            {
                (0, 0, 0): {"userEnteredValue": {"formulaValue": OLD_FORMULA}},
                (0, 0, 1): {"userEnteredValue": {"stringValue": OLD}},
                (0, 1, 0): {"userEnteredValue": {"stringValue": OLD_NOTE_CELL}, "note": OLD_NOTE},
            }
        )
        self.connect = lambda: self.http
        self.check_partial_selection = False
        self.partial_rejected = False
        self.partial_sent_nothing = False
        self.undo_plan_seen = None

    def snapshot_row(self, attempt_id):
        return self.store.db.execute(
            "SELECT payload FROM write_attempt_undo_snapshots WHERE attempt_id=?", (attempt_id,)
        ).fetchone()

    def attempt_count(self):
        return self.store.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]

    def _send_on_screen(self, proposal, http, session):
        reviewed = session.reviewed
        if reviewed is None or session.reviewed_plan is not proposal:
            reviewed = write_cli.target(http, proposal)
        gid = write_cli.apply_once(
            http,
            proposal,
            reviewed,
            before_send=session.before_send,
            on_approval=session.on_approval,
            undo_check=session.undo_check if session.undo_prior else None,
        )
        session.applied(gid)
        return 0

    def confirm(self, proposal, http, *, session, project=None):
        # The human decision is simulated with the real approval/dispatch path:
        # ticket approval, session.on_approval/before_send and history settlement.
        if session.undo_prior:
            self.undo_plan_seen = proposal
            if self.check_partial_selection and len(proposal.changes) > 1:
                partial = ChangePlan(
                    proposal.spreadsheet_id,
                    proposal.purpose,
                    dict(proposal.tabs),
                    proposal.changes[:1],
                    proposal.checks,
                )
                before = self.http.send_count
                try:
                    reviewed = write_cli.target(http, partial)
                    # Isolate the approval-time selection gate: the partial
                    # snapshot does not cover every undo cell, so the undo
                    # conflict check would stop it before on_approval ran.
                    write_cli.apply_once(http, partial, reviewed, on_approval=session.on_approval)
                except ReviewError as exc:
                    self.partial_rejected = exc.reason == "selection_changed"
                self.partial_sent_nothing = self.http.send_count == before
        return self._send_on_screen(proposal, http, session)

    def confirm_after_external_edit(self, proposal, http, *, session, project=None):
        self.undo_plan_seen = proposal
        self.http.state[(0, 0, 1)] = {"userEnteredValue": {"stringValue": EXTERNAL_EDIT}}
        return self._send_on_screen(proposal, http, session)

    def apply_original(self):
        proposal = plan(
            change("write", range_text="A1:C1", values=[[42, "new-string", "filled-blank"]]),
            change("write", range_text="A2", values=[["new-note-cell"]]),
            change("note", range_text="A2", text="新メモ"),
        )
        with patch.object(write_cli, "review", self.confirm):
            outcome = engine.process(self.store, proposal, self.connect)
        self.assertEqual(outcome.status, "applied", outcome.message)
        prior_id = outcome.attempt_id
        self.assertIsNotNone(prior_id)
        prior_ref = self.store.attempt(prior_id)[1]
        self.assertRegex(prior_ref, r"^R-[0-9a-f]{32}$")
        self.assertEqual(self.store.attempt(prior_id)[6], "APPLIED")
        self.assertIsNotNone(self.snapshot_row(prior_id))
        self.assertEqual(self.http.send_count, 1)
        return prior_id, prior_ref

    def other_snapshot(self):
        built = undo.build_undo_payload(
            plan(change("write", range_text="A1", values=[["x"]])),
            reviewed({(0, 0, 0): {"userEnteredValue": {"stringValue": "other-old"}}}),
        )
        self.assertIsNotNone(built.payload, built.reason)
        other_id = self.store.create_attempt(
            BOOK, "sheets_write", request_ref="R-" + "2" * 32, proposal_ref="c" * 64, state="APPLIED"
        )
        self.assertTrue(self.store.record_undo_snapshot(other_id, BOOK, built.payload))
        return other_id

    def public_blob(self, outcome):
        projected = outcome.project("write", "R-" + "1" * 32)
        return projected, json.dumps(projected, ensure_ascii=False) + " " + outcome.message

    def test_process_undo_restores_value_formula_note_and_blank_without_leaking(self):
        prior_id, prior_ref = self.apply_original()
        other_id = self.other_snapshot()
        self.check_partial_selection = True
        with patch.object(write_cli, "review", self.confirm):
            outcome = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual(outcome.status, "applied", outcome.message)
        self.assertTrue(self.partial_rejected)
        self.assertTrue(self.partial_sent_nothing)
        self.assertEqual(self.http.send_count, 2)
        # The sheet itself is restored: formula, string, blank and note.
        self.assertEqual(self.http.state[(0, 0, 0)], {"userEnteredValue": {"formulaValue": OLD_FORMULA}})
        self.assertEqual(self.http.state[(0, 0, 1)], {"userEnteredValue": {"stringValue": OLD}})
        self.assertNotIn((0, 0, 2), self.http.state)
        self.assertEqual(
            self.http.state[(0, 1, 0)], {"userEnteredValue": {"stringValue": OLD_NOTE_CELL}, "note": OLD_NOTE}
        )
        # Only the prior trial's undo record is consumed.
        self.assertIsNone(self.snapshot_row(prior_id))
        self.assertIsNone(self.snapshot_row(outcome.attempt_id))
        self.assertIsNotNone(self.snapshot_row(other_id))
        self.assertEqual(self.store.attempt(prior_id)[6], "APPLIED")
        self.assertEqual(self.store.attempt(outcome.attempt_id)[6], "APPLIED")
        self.assertIn("確認して適用", [row[2] for row in self.store.history()])
        # The AI-facing projection carries no old values, formulas, notes or internal IDs.
        projected, blob = self.public_blob(outcome)
        self.assertNotIn("attempt_id", projected)
        for secret in (OLD, OLD_FORMULA, OLD_NOTE_CELL, OLD_NOTE, prior_id, outcome.attempt_id):
            self.assertNotIn(secret, blob)

    def test_forbidden_undo_does_not_read_the_book(self):
        _, prior_ref = self.apply_original()
        self.store.update(BOOK, {"edit": ("禁止", 0)})
        connect = Mock()
        outcome = undo_flow.process_undo(self.store, connect, request_ref=prior_ref)
        self.assertEqual((outcome.status, outcome.reason), ("rejected", "forbidden"))
        connect.assert_not_called()

    def test_external_edit_after_screen_is_not_sent(self):
        prior_id, prior_ref = self.apply_original()
        with patch.object(write_cli, "review", self.confirm_after_external_edit):
            outcome = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual((outcome.status, outcome.reason), ("rejected", "observation_changed"))
        self.assertEqual(self.http.send_count, 1)
        self.assertEqual(self.http.state[(0, 0, 1)], {"userEnteredValue": {"stringValue": EXTERNAL_EDIT}})
        self.assertEqual(self.http.state[(0, 0, 0)], {"userEnteredValue": {"numberValue": 42}})
        self.assertIsNotNone(self.snapshot_row(prior_id))
        self.assertEqual(self.store.attempt(outcome.attempt_id)[6], "ABORTED_PRE_SEND")
        _projected, blob = self.public_blob(outcome)
        self.assertNotIn(EXTERNAL_EDIT, blob)
        self.assertNotIn(OLD, blob)

    def test_unknown_undo_result_blocks_rerequest(self):
        prior_id, prior_ref = self.apply_original()
        self.http.fail_send = True
        with patch.object(write_cli, "review", self.confirm):
            outcome = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual(outcome.status, "unknown", outcome.message)
        self.assertEqual(self.store.attempt(outcome.attempt_id)[6], "UNKNOWN")
        self.assertIsNotNone(self.snapshot_row(prior_id))
        self.assertEqual(self.http.send_count, 2)

        self.http.fail_send = False
        attempts_before = self.attempt_count()
        review = Mock(return_value=1)
        with patch.object(write_cli, "review", review):
            again = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual((again.status, again.reason), ("duplicate", "already_submitted"))
        review.assert_not_called()
        self.assertEqual(self.http.send_count, 2)
        self.assertEqual(self.attempt_count(), attempts_before)
        self.assertIsNotNone(self.snapshot_row(prior_id))
        if self.undo_plan_seen is not None:
            self.assertIsNone(self.store.claim_retry(self.undo_plan_seen))
        _projected, blob = self.public_blob(again)
        self.assertNotIn(OLD, blob)

    def test_declined_undo_can_be_reviewed_again_for_same_prior(self):
        prior_id, prior_ref = self.apply_original()
        with patch.object(write_cli, "review", return_value=None):
            first = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual(first.status, "declined", first.message)
        self.assertEqual(self.store.attempt(first.attempt_id)[6], "DECLINED")
        self.assertIsNotNone(self.snapshot_row(prior_id))
        self.assertEqual(self.http.send_count, 1)

        with patch.object(write_cli, "review", self.confirm):
            again = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual(again.status, "applied", again.message)
        self.assertEqual(self.http.send_count, 2)
        self.assertIsNone(self.snapshot_row(prior_id))
        self.assertEqual(self.store.undo_prior_for(again.attempt_id), prior_id)

    def test_pre_send_stopped_undo_can_be_reviewed_again_for_same_prior(self):
        prior_id, prior_ref = self.apply_original()
        with patch.object(write_cli, "review", self.confirm_after_external_edit):
            first = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual((first.status, first.reason), ("rejected", "observation_changed"))
        self.assertEqual(self.store.attempt(first.attempt_id)[6], "ABORTED_PRE_SEND")
        self.assertIsNotNone(self.snapshot_row(prior_id))

        # The external edit is reverted by hand; the same prior may be reviewed again.
        self.http.state[(0, 0, 1)] = {"userEnteredValue": {"stringValue": "new-string"}}
        with patch.object(write_cli, "review", self.confirm):
            again = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual(again.status, "applied", again.message)
        self.assertEqual(self.http.send_count, 2)
        self.assertIsNone(self.snapshot_row(prior_id))

    def test_rejected_not_applied_undo_can_be_reviewed_again_for_same_prior(self):
        from gspread.exceptions import APIError

        prior_id, prior_ref = self.apply_original()
        response = Mock(status_code=403)
        response.json.return_value = {"error": {"code": 403, "message": "synthetic-refusal"}}
        real_batch_update = self.http.batch_update
        self.http.batch_update = Mock(side_effect=APIError(response))
        try:
            with patch.object(write_cli, "review", self.confirm):
                first = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        finally:
            self.http.batch_update = real_batch_update
        self.assertEqual(first.status, "rejected", first.message)
        self.assertEqual(self.store.attempt(first.attempt_id)[6], "REJECTED_NOT_APPLIED")
        self.assertIsNotNone(self.snapshot_row(prior_id))

        with patch.object(write_cli, "review", self.confirm):
            again = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual(again.status, "applied", again.message)
        self.assertIsNone(self.snapshot_row(prior_id))
        self.assertEqual(self.store.undo_prior_for(again.attempt_id), prior_id)

    def test_unknown_undo_blocks_rerequest_even_when_fingerprint_differs(self):
        prior_id, prior_ref = self.apply_original()
        self.http.fail_send = True
        with patch.object(write_cli, "review", self.confirm):
            first = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual(first.status, "unknown", first.message)
        self.assertEqual(self.store.attempt(first.attempt_id)[6], "UNKNOWN")
        self.assertEqual(self.store.undo_prior_for(first.attempt_id), prior_id)
        self.assertIsNotNone(self.undo_plan_seen)

        # Same restore for the same prior, rebuilt with a range spelling that
        # hashes differently: the normal claim alone would let it through.
        changes = copy.deepcopy(self.undo_plan_seen.changes)
        for item in changes:
            if item.get("range") == "A2":
                item["range"] = "A2:A2"
                break
        variant = ChangePlan(
            BOOK, self.undo_plan_seen.purpose, dict(self.undo_plan_seen.tabs), changes, self.undo_plan_seen.checks
        )
        self.assertNotEqual(engine.fingerprint(variant), engine.fingerprint(self.undo_plan_seen))

        self.http.fail_send = False
        attempts_before = self.attempt_count()
        review = Mock(return_value=1)
        target = undo_flow.resolve_undo_target(self.store, request_ref=prior_ref)
        context = undo_flow.UndoContext(prior_id, BOOK, target.payload)
        with patch.object(write_cli, "review", review):
            again = engine.process(self.store, variant, self.connect, require_review=True, undo_context=context)
        self.assertEqual((again.status, again.reason), ("duplicate", "already_submitted"))
        review.assert_not_called()
        self.assertEqual(self.http.send_count, 2)
        self.assertEqual(self.attempt_count(), attempts_before)
        self.assertIsNotNone(self.snapshot_row(prior_id))

    def test_same_restore_content_for_a_different_prior_applies_again(self):
        prior_id, prior_ref = self.apply_original()
        payload_text = self.snapshot_row(prior_id)[0]
        with patch.object(write_cli, "review", self.confirm):
            first = undo_flow.process_undo(self.store, self.connect, request_ref=prior_ref)
        self.assertEqual(first.status, "applied", first.message)
        self.assertIsNone(self.snapshot_row(prior_id))

        # A different applied trial re-made the same change and holds the same
        # restore content; its undo must not be stopped as a duplicate.
        other_ref = "R-" + "2" * 32
        other_id = self.store.create_attempt(
            BOOK, "sheets_write", request_ref=other_ref, proposal_ref="d" * 64, state="APPLIED"
        )
        self.assertTrue(self.store.record_undo_snapshot(other_id, BOOK, payload_text))
        self.http.state[(0, 0, 0)] = {"userEnteredValue": {"numberValue": 42}}
        self.http.state[(0, 0, 1)] = {"userEnteredValue": {"stringValue": "new-string"}}
        self.http.state[(0, 0, 2)] = {"userEnteredValue": {"stringValue": "filled-blank"}}
        self.http.state[(0, 1, 0)] = {"userEnteredValue": {"stringValue": "new-note-cell"}, "note": "新メモ"}
        with patch.object(write_cli, "review", self.confirm):
            again = undo_flow.process_undo(self.store, self.connect, request_ref=other_ref)
        self.assertEqual(again.status, "applied", again.message)
        self.assertEqual(self.http.send_count, 3)
        self.assertEqual(self.store.undo_prior_for(again.attempt_id), other_id)
        self.assertIsNone(self.snapshot_row(other_id))
        self.assertEqual(self.http.state[(0, 0, 1)], {"userEnteredValue": {"stringValue": OLD}})

    def test_values_written_before_can_be_restored_and_written_again(self):
        # A1: blank -> 1 -> 2, undo to 1, then 2, 1 and 2 once more.
        # Every repeat opens the review screen.
        def write(value, **kwargs):
            proposal = plan(change("write", range_text="A1", values=[[value]]))
            return engine.process(self.store, proposal, self.connect, **kwargs)

        self.http.state = {}
        with patch.object(write_cli, "review", side_effect=self.confirm) as review:
            self.assertEqual(write(1).status, "applied")
            second = write(2)
            self.assertEqual(second.status, "applied")
            undone = undo_flow.process_undo(
                self.store, self.connect, request_ref=self.store.attempt(second.attempt_id)[1]
            )
            self.assertEqual(undone.status, "applied", undone.message)
            self.assertEqual(self.http.state[(0, 0, 0)], {"userEnteredValue": {"numberValue": 1}})
            for value in (2, 1, 2):
                seen = review.call_count
                again = write(value)
                self.assertEqual(again.status, "applied", again.message)
                self.assertEqual(review.call_count, seen + 1)
                self.assertEqual(self.http.state[(0, 0, 0)], {"userEnteredValue": {"numberValue": value}})
            sent = self.http.send_count
            self.assertEqual(write(2).status, "no_change")
            self.assertEqual(self.http.send_count, sent)

            self.http.fail_send = True
            self.assertEqual(write(1).status, "unknown")
            for retry in (False, True):
                shut = write(1, retry=retry)
                self.assertEqual((shut.status, shut.reason), ("duplicate", "already_submitted"))
            self.assertEqual(self.http.send_count, sent + 1)

    def test_content_that_was_never_applied_is_reopened_only_by_a_person(self):
        proposal = plan(change("write", range_text="A1", values=[[1]]))
        self.assertEqual(engine.process(self.store, proposal, Mock(side_effect=OSError("offline"))).status, "rejected")
        with patch.object(write_cli, "review") as review:
            again = engine.process(self.store, proposal, self.connect)
        self.assertEqual((again.status, again.reason), ("duplicate", "retry_available"))
        review.assert_not_called()

    def test_partly_applied_content_does_not_shut_a_later_undo_or_selection(self):
        def two(first, second):
            return plan(
                change("write", range_text="A1", values=[[first]], group="one"),
                change("write", range_text="C3", values=[[second]], group="two"),
            )

        def first_only(proposal, http, *, session, project=None):
            chosen = selected_plan(proposal, approval_groups(proposal), [True, False])
            return self._send_on_screen(chosen, http, session)

        self.http.state = {}
        with patch.object(write_cli, "review", first_only):
            self.assertEqual(engine.process(self.store, two(1, 2), self.connect).status, "applied_subset")
        with patch.object(write_cli, "review", self.confirm):
            other = engine.process(
                self.store, plan(change("write", range_text="A1", values=[[5]], group="one")), self.connect
            )
            undone = undo_flow.process_undo(
                self.store, self.connect, request_ref=self.store.attempt(other.attempt_id)[1]
            )
        self.assertEqual(undone.status, "applied", undone.message)
        self.http.state = {}
        with patch.object(write_cli, "review", first_only):
            # The same proposal, and another one whose chosen part was sent before.
            for proposal in (two(1, 2), two(1, 3)):
                again = engine.process(self.store, proposal, self.connect)
                self.assertEqual((again.status, again.applied_ops), ("applied_subset", [1]), again.message)
                self.http.state = {}


class CliUndoTest(OfflineProject):
    def test_request_undo_excludes_normal_proposal_arguments(self):
        code = write_cli.main(
            ["plan", "--request-undo", REF, "--changes", "draft.json", "-o", "out.json", "--result-format=json"]
        )
        self.assertEqual(code, 2)
        data = self.result("invalid")
        self.assertEqual((data["reason"], data["safe_next"]), ("write_arguments_invalid", "correct_arguments"))

    def test_missing_output_hint_survives_argparse_change(self):
        code = write_cli.main(["plan", "--changes", "draft.json", "--result-format=json"])
        self.assertEqual(code, 2)
        data = self.result("invalid")
        self.assertIn("-o/--output", data["hint"])

    def test_unknown_request_ref_returns_terminal_rejection(self):
        code = write_cli.main(["plan", "--request-undo", "R-" + "9" * 32, "--result-format=json"])
        self.assertEqual(code, 1)
        data = self.result("rejected")
        self.assertEqual((data["reason"], data["stage"]), ("request_invalid", "prepare"))


class ReceiverUndoTest(OfflineProject):
    def test_dispatch_resolves_only_on_receiver_side(self):
        from spsheet_auto import server

        code, text = server.dispatch(
            text_request({"undo_ref": "R-" + "9" * 32, "review": True, "project": None, "file": None})
        )
        self.assertEqual(code, 1)
        self.assertIn("取り消す変更を確認できません", text)

        code, text = server.dispatch(
            text_request({"undo_ref": "R-" + "9" * 32, "review": False, "project": None, "file": None})
        )
        self.assertEqual(code, 2)
        self.assertIn("依頼の形式", text)

        with self.assertRaises(ValueError):
            server.dispatch(text_request({"undo_ref": REF, "review": True, "project": None, "file": None, "write": {}}))


class GuardUndoTest(OfflineProject):
    def test_request_undo_argument_contract(self):
        self.assertEqual(guard.CLI_ARGS["write plan"]["--request-undo"], 1)
        self.assertEqual(list(guard.cli_operands("spsheet-write", ["plan", "--request-undo", "R-" + "0" * 32])), [])
        self.assertIsNone(guard.human_command("spsheet-write", ["plan", "--request-undo", REF]))


class ManagementUndoTest(unittest.TestCase):
    """GUI-gated: the history tab offers undo start and confirmed deletion."""

    def setUp(self):
        import tempfile
        from pathlib import Path

        from tk_support import tk_root

        self.root = tk_root()
        self.addCleanup(self.root.destroy)
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(access, "home", return_value=home))
        self.store = engine.Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.book = BOOK
        self.store.register_book(self.book, "合成台帳")
        payload, _undo_plan = applied_payload()
        self.prior_id = self.store.create_attempt(
            self.book, "sheets_write", request_ref=REF, proposal_ref="b" * 64, state="APPLIED"
        )
        self.assertTrue(self.store.record_undo_snapshot(self.prior_id, self.book, payload))

    def test_history_tab_start_and_delete_undo_record(self):
        from spsheet_auto import cli as auto_cli
        from tk_support import find_named, run_with_driver, select_tab, tree_find

        def mainloop(window):
            notebook = find_named(window, "dashboard_tabs")
            select_tab(notebook, "tab_history")
            window.update()
            history = find_named(window, "history_table")
            iid = tree_find(history, "id", self.book)
            history.selection_set(iid)
            window.update()
            start = find_named(window, "undo_start")
            delete = find_named(window, "undo_delete")
            self.assertTrue(start.instate(["!disabled"]))
            self.assertTrue(delete.instate(["!disabled"]))

            with patch("tkinter.messagebox.askyesno", return_value=False):
                start.invoke()  # cancelling the confirmation starts nothing
            self.assertEqual(window.state(), "normal")

            with (
                patch("tkinter.messagebox.askyesno", return_value=True),
                patch.object(write_cli, "execute_undo_local", return_value=Mock(code=0)) as execute,
            ):
                start.invoke()
                execute.assert_called_once_with(attempt_id=self.prior_id, project=None, report=unittest.mock.ANY)
            self.assertEqual(window.state(), "normal")

            history.selection_set(tree_find(history, "id", self.book))
            window.update()
            with patch("tkinter.messagebox.askyesno", return_value=False):
                delete.invoke()
            self.assertIsNotNone(self.store.undo_snapshot(self.prior_id))
            with patch("tkinter.messagebox.askyesno", return_value=True):
                delete.invoke()
            self.assertIsNone(self.store.undo_snapshot(self.prior_id))
            window.update()
            self.assertTrue(delete.instate(["disabled"]))
            window.destroy()

        run_with_driver(mainloop, lambda: auto_cli.dashboard(self.store, auto_fetch=False))

    def test_lists_refresh_failure_shows_footer_notice(self):
        from spsheet_auto import cli as auto_cli
        from spsheet_core import access_scopes, management_reads
        from tk_support import find_named, run_with_driver, wait_until

        real_overview = management_reads.overview
        calls = []

        def flaky_overview(store):
            calls.append(1)
            if len(calls) == 1:
                return real_overview(store)
            raise sqlite3.Error("synthetic failure")

        def mainloop(window):
            books, status = find_named(window, "book_table"), find_named(window, "dashboard_status")
            before = books.get_children()
            find_named(window, "refetch_book").invoke()
            wait_until(window, lambda: len(calls) > 1, timeout=10)
            window.update()
            self.assertEqual(books.get_children(), before)
            self.assertNotEqual(status.cget("text"), auto_cli.FOOTER_DEFAULT)
            window.destroy()

        with (
            patch.object(management_reads, "overview", side_effect=flaky_overview),
            patch.object(access_scopes, "fetch_book_info", return_value=("合成台帳", [])),
        ):
            run_with_driver(mainloop, lambda: auto_cli.dashboard(self.store, auto_fetch=False))


if __name__ == "__main__":
    unittest.main()
