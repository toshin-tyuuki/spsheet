"""Synthetic regression tests: comparing an unknown undo attempt.

An undo proposal exists only in memory, so the management screen must
rebuild it from the prior trial's saved undo record instead of asking for
a proposal file that was never written. Missing or mismatching
records must stay unconfirmed, with a reason that carries no values.
"""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from spsheet_auto import dashboard_data
from spsheet_core import access
from spsheet_write import engine, undo, undo_flow
from spsheet_write.changes import ChangePlan, Reviewed
from test_write import SID

BOOK = SID
OLD = "旧-秘密の値"
NEW = "新-秘密の値"


def undo_payload_text():
    source = ChangePlan(
        BOOK, "合成目的", {"明細": 0}, [{"op": "write", "sheet": "明細", "range": "B2", "values": [[NEW]]}]
    )
    built = undo.build_undo_payload(
        source,
        Reviewed(
            "合成データ", {}, {(0, 1, 1): {"userEnteredValue": {"stringValue": OLD}}}, None, ticket=Mock(backups=())
        ),
    )
    assert built.payload is not None, built.reason
    return built.payload


def make_unknown_undo(store, *, captured=None, drop_snapshot=False):
    """An APPLIED prior and its UNKNOWN undo attempt at B2, fully synthetic."""
    payload_text = undo_payload_text()
    prior_id = store.create_attempt(BOOK, "sheets_write", state="APPLIED", selected_count=1)
    assert store.record_undo_snapshot(prior_id, BOOK, payload_text, captured=captured)
    if drop_snapshot:
        assert store.delete_undo_snapshot(prior_id)
    target = undo_flow.UndoTarget(prior_id, BOOK, json.loads(payload_text))
    undo_plan = undo_flow.prepare_undo_plan(target, {"明細": 0})
    digest = store.claim(undo_plan)
    assert digest is not None
    undo_id = store.attempt_for(digest)
    assert store.record_undo_link(prior_id, undo_id)
    assert store.transition_attempt(undo_id, "PREPARED", "REVIEW")
    store.start_send(
        digest,
        undo_plan,
        attempt_id=undo_id,
        pre_send_values=json.dumps({"v": 1, "cells": [[0, 1, 1, {"stringValue": NEW}]]}),
    )
    assert store.close_attempt(digest, undo_id, "結果未確認", "UNKNOWN")
    return prior_id, undo_id


def metadata():
    return {"spreadsheetId": BOOK, "sheets": [{"properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"}}]}


def cell_response(value):
    return {
        "spreadsheetId": BOOK,
        "sheets": [
            {
                "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                "data": [
                    {
                        "startRow": 1,
                        "startColumn": 1,
                        "rowData": [{"values": [{"userEnteredValue": {"stringValue": value}}]}],
                    }
                ],
            }
        ],
    }


class UnknownUndoCompareTest(unittest.TestCase):
    def fresh_store(self):
        store = engine.Store(":memory:")
        self.addCleanup(store.db.close)
        return store

    def test_rebuilds_in_memory_without_a_proposal_file(self):
        store = self.fresh_store()
        _prior_id, undo_id = make_unknown_undo(store)
        # The defect: no proposal file was ever recorded for an undo attempt.
        self.assertIsNone(store.attempt_proposal(undo_id))
        with patch("spsheet_core.google.reader", side_effect=AssertionError("no network")):
            plan, selected = dashboard_data.prepare_unresolved_undo(store, undo_id)
        self.assertEqual(selected, (0,))
        self.assertEqual(plan.spreadsheet_id, BOOK)
        self.assertEqual(set(plan.tabs.values()), {0})
        self.assertEqual(plan.changes[0]["values"], [[OLD]])
        self.assertEqual(engine.fingerprint(plan), store.attempt(undo_id)[2])
        with patch("spsheet_write.changes.observe", side_effect=[metadata(), cell_response(OLD)]) as observe:
            result = dashboard_data.compare_prepared_write(
                plan, selected, object(), pre_values=store.pre_send_values(undo_id)
            )
        self.assertEqual(result, [(1, "B2", dashboard_data.PRE_APPLIED_LABEL)])
        self.assertIs(dashboard_data.resolution_verdict(result), True)
        self.assertEqual(observe.call_args_list[1].kwargs["ranges"], ["'明細'!B2"])

    def test_verified_recording_settles_prior_and_drops_evidence(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(access, "home", return_value=Path(folder)))
        store = self.fresh_store()
        prior_id, undo_id = make_unknown_undo(store)
        self.assertIsNotNone(store.undo_snapshot(prior_id))
        plan, selected = dashboard_data.prepare_unresolved_undo(store, undo_id)
        with patch("spsheet_write.changes.observe", side_effect=[metadata(), cell_response(OLD)]):
            result = dashboard_data.compare_prepared_write(
                plan, selected, object(), pre_values=store.pre_send_values(undo_id)
            )
        self.assertIs(dashboard_data.resolution_verdict(result), True)
        self.assertTrue(dashboard_data.record_resolution(store, undo_id, "UNKNOWN", applied=True))
        self.assertEqual(store.attempt(undo_id)[6], "APPLIED")
        self.assertIsNone(store.undo_snapshot(prior_id))
        self.assertIsNone(store.pre_send_values(undo_id))
        # Recording is one-shot: a stale second decision changes nothing.
        self.assertFalse(dashboard_data.record_resolution(store, undo_id, "UNKNOWN", applied=False))
        self.assertEqual(store.attempt(undo_id)[6], "APPLIED")

    def test_compare_offered_for_unknown_undo_but_file_review_is_not(self):
        store = self.fresh_store()
        _prior_id, undo_id = make_unknown_undo(store)
        row = store.attempt(undo_id)
        states = dashboard_data.history_action_states(undo_id, row, has_refs=True, comparing=False, undo=True)
        self.assertTrue(states["compare_result"])
        self.assertFalse(states["review_again"])
        self.assertFalse(dashboard_data.retry_offered(row[5], "DECLINED", undo=True))

    def assert_refused_without_values(self, store, undo_id, mutate):
        mutate(store, undo_id)
        with self.assertRaises(ValueError) as caught:
            dashboard_data.prepare_unresolved_undo(store, undo_id)
        message = str(caught.exception)
        self.assertNotIn(OLD, message)
        self.assertNotIn(NEW, message)
        self.assertEqual(store.attempt(undo_id)[6], "UNKNOWN")
        return message

    def test_the_record_an_unknown_undo_needs_outlives_expiry_and_the_total_cap(self):
        store = self.fresh_store()
        old = int(time.time()) - access.UNDO_RETENTION_SECONDS - 1
        prior_id, undo_id = make_unknown_undo(store, captured=old)
        self.assertTrue(store.undo_unresolved(prior_id))
        other = store.create_attempt(BOOK, "sheets_write", state="APPLIED", selected_count=1)
        with patch.object(access, "UNDO_TOTAL_MAX_BYTES", 1):
            self.assertTrue(store.record_undo_snapshot(other, BOOK, undo_payload_text()))
        self.assertTrue(store.has_undo_snapshot(prior_id))
        dashboard_data.prepare_unresolved_undo(store, undo_id)
        # Once the outcome is known the usual retention applies again.
        with store.db:
            store.db.execute("UPDATE attempts SET state='REJECTED_NOT_APPLIED' WHERE attempt_id=?", (undo_id,))
        self.assertFalse(store.undo_unresolved(prior_id))
        self.assertIsNone(store.undo_snapshot(prior_id))

    def test_an_unknown_undo_can_be_settled_by_hand_after_its_record_is_deleted(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(access, "home", return_value=Path(folder)))
        for applied, state in ((True, "APPLIED"), (False, "REJECTED_NOT_APPLIED")):
            with self.subTest(applied=applied):
                store = self.fresh_store()
                prior_id, undo_id = make_unknown_undo(store)
                self.assertTrue(store.delete_undo_snapshot(prior_id))
                with self.assertRaises(dashboard_data.UndoRecordMissing):
                    dashboard_data.prepare_unresolved_undo(store, undo_id)
                self.assertTrue(dashboard_data.record_resolution(store, undo_id, "UNKNOWN", applied=applied))
                self.assertEqual(store.attempt(undo_id)[6], state)

    def test_clearing_an_empty_string_is_not_confirmed_by_an_empty_cell(self):
        plan = ChangePlan(
            BOOK, "合成目的", {"明細": 0}, [{"op": "write", "sheet": "明細", "range": "B2", "values": [[None]]}]
        )
        empty = cell_response("")
        empty["sheets"][0]["data"][0]["rowData"] = [{"values": [{}]}]
        with patch("spsheet_write.changes.observe", side_effect=[metadata(), empty]):
            result = dashboard_data.compare_prepared_write(
                plan, (0,), object(), pre_values={"v": 1, "cells": [[0, 1, 1, {"stringValue": ""}]]}
            )
        self.assertIsNone(dashboard_data.resolution_verdict(result))

    def test_missing_or_mismatched_record_never_confirms(self):
        cases = []

        def missing(_store, _undo_id):
            pass

        cases.append(("missing", {"drop_snapshot": True}, missing))

        def tampered(store, undo_id):
            with store.db:
                store.db.execute(
                    "UPDATE reservation_owners SET proposal_ref=? WHERE owner_attempt=?", ("0" * 64, undo_id)
                )

        cases.append(("fingerprint-mismatch", {}, tampered))
        for name, kwargs, mutate in cases:
            with self.subTest(name=name):
                store = engine.Store(":memory:")
                self.addCleanup(store.db.close)
                if name == "fingerprint-mismatch":
                    _prior_id, undo_id = make_unknown_undo(store)
                else:
                    _prior_id, undo_id = make_unknown_undo(store, **kwargs)
                message = self.assert_refused_without_values(store, undo_id, mutate)
                self.assertIn("比較しません", message)

    def test_non_undo_attempt_is_refused(self):
        store = self.fresh_store()
        normal_id = store.create_attempt(BOOK, "sheets_write", proposal_ref="a" * 64, state="UNKNOWN", selected_count=1)
        with self.assertRaises(ValueError) as caught:
            dashboard_data.prepare_unresolved_undo(store, normal_id)
        self.assertNotIn(OLD, str(caught.exception))
        self.assertEqual(store.attempt(normal_id)[6], "UNKNOWN")


if __name__ == "__main__":
    unittest.main()
