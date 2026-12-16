import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from spsheet_write import engine
from spsheet_core import access
from spsheet_write import cli
from spsheet_write.changes import ChangePlan, ReviewError, approval_groups, selected_plan
from test_changes import ADD, op, plan, existing
from test_write import PLAN, SID, metadata


class AutoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        # Diagnostics written by the engine must stay in the temporary home.
        self.enterContext(patch.object(access, "home", return_value=self.home / "state"))
        self.store = engine.Store(self.home / "history.sqlite")
        self.addCleanup(self.store.db.close)
        self.http = Mock()
        self.http.fetch_sheet_metadata.return_value = metadata()
        self.connect = Mock(return_value=self.http)

    def allow(self, *actions):
        self.store.update(SID, {a: ("許可", 0) for a in actions})

    def process(self, proposal):
        return engine.process(self.store, proposal, self.connect)

    def test_project_label_is_only_used_for_display(self):
        with patch.object(cli, "review", return_value=1) as review:
            engine.process(self.store, PLAN, self.connect, require_review=True, project="売上（12月）")
        self.assertEqual(review.call_args.kwargs["project"], "売上（12月）")
        self.http.batch_update.assert_not_called()

    def test_default_manual_and_no_grant_on_cancel(self):
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(self.process(PLAN), "見送り")
            review.assert_called_once()
        self.assertEqual(self.store.rules(SID), {})
        self.http.batch_update.assert_not_called()

    def test_known_manual_selection_precedes_target_reads(self):
        proposal = plan(op("write", group="入力1", range="A1", values=[["x"]]),
                        op("write", group="入力2", range="B1", values=[["y"]]))
        events = []
        original_target = cli.target

        def fetch(_book, params):
            if "ranges" in params:
                return {"sheets": [{"properties": {"sheetId": 0, "title": "明細"},
                                     "data": [{"startRow": 0, "startColumn": 0,
                                               "rowData": [{"values": [{}]}]}]}]}
            return metadata()

        self.http.fetch_sheet_metadata.side_effect = fetch

        def target(*args, **kwargs):
            events.append("target")
            return original_target(*args, **kwargs)

        shell = type("Shell", (), {"destroy": lambda _self: None})()

        def details(selected, http, **_kwargs):
            target(http, selected)
            return 1

        with patch.object(cli, "choose_changes", side_effect=lambda *a, **k: (events.append("selection") or [True, False])), \
                patch.object(cli, "review_details", side_effect=details), \
                patch.object(cli, "_new_task_review_shell", return_value=shell), \
                patch.object(cli, "target", side_effect=target):
            result = engine.process(self.store, proposal, self.connect)
        self.assertIn(result.status, ("declined", "rejected"))
        self.assertLess(events.index("selection"), events.index("target"))
        self.assertEqual(self.http.fetch_sheet_metadata.call_args_list[1].kwargs["params"].get("ranges"),
                         ["'明細'!A1"])

    def test_human_retry_rechecks_only_known_pre_send_outcomes(self):
        with patch.object(cli, "review", return_value=1):
            self.assertEqual(self.process(PLAN), "見送り")
        self.assertEqual(self.store.history()[0][2], "見送り")
        self.allow("create")
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(engine.process(self.store, PLAN, self.connect, retry=True), "見送り")
            review.assert_called_once()
        self.assertEqual([row[2] for row in self.store.history()], ["見送り", "見送り"])
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(engine.process(self.store, PLAN, self.connect, retry=True), "見送り")
            review.assert_called_once()
        self.assertEqual(len(self.store.history()), 3)
        self.http.batch_update.assert_not_called()

    def test_retry_is_denied_for_unknown_or_applied_results(self):
        self.allow("create")
        self.http.batch_update.side_effect = TimeoutError()
        self.assertEqual(self.process(PLAN), "結果未確認")
        before = len(self.store.history())
        self.assertEqual(engine.process(self.store, PLAN, self.connect, retry=True),
                         "前回の状態を確認できないため，再確認できません")
        self.assertEqual(len(self.store.history()), before)
        self.http.batch_update.side_effect = None
        self.http.batch_update.reset_mock()
        self.assertEqual(self.process(PLAN), "受付済み")
        self.assertEqual(engine.process(self.store, PLAN, self.connect, retry=True),
                         "前回の状態を確認できないため，再確認できません")
        self.http.batch_update.assert_not_called()

    def test_interrupted_review_can_be_retried_only_by_a_human(self):
        # Ctrl+C or a killed process leaves the claim pending; nothing was sent.
        with patch.object(cli, "review", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.process(PLAN)
        self.assertEqual(self.store.history()[0][2], "確認中")
        self.assertEqual(self.process(PLAN), "受付済み")
        with patch.object(cli, "review", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.process(self.store, PLAN, self.connect, retry=True)
        self.assertEqual(self.store.history()[0][2], "再確認中")
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(engine.process(self.store, PLAN, self.connect, retry=True), "見送り")
            review.assert_called_once()
        self.http.batch_update.assert_not_called()

    def test_interrupted_send_is_never_retried(self):
        self.allow("create")
        self.http.batch_update.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.process(PLAN)
        self.assertEqual(self.store.history()[0][2], "送信中・結果未確認")
        self.assertEqual(engine.process(self.store, PLAN, self.connect, retry=True),
                         "前回の状態を確認できないため，再確認できません")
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
        self.assertTrue(outcome.startswith("送信拒否"), outcome)
        self.assertIn("HTTP 403", outcome)
        self.assertNotIn("secret-canary", outcome + str(self.store.history()))
        self.assertEqual(self.store.history()[0][2], "送信拒否")
        self.assertEqual(self.process(PLAN), "受付済み")
        self.http.batch_update.side_effect = None
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(engine.process(self.store, PLAN, self.connect, retry=True), "見送り")
            review.assert_called_once()
        self.assertEqual(self.http.batch_update.call_count, 1)

    def test_pre_send_failure_carries_a_fixed_reason_and_points_duplicates_to_retry(self):
        # 2026-12-16: the review-time metadata GET answered HTTP 400 and nothing said why.
        self.http.fetch_sheet_metadata.side_effect = self.rejection(400)
        first = self.process(PLAN)
        self.assertEqual((first.status, first.reason), ("rejected", "google_bad_request"))
        self.assertEqual(self.store.attempt_reason(first.attempt_id), "google_bad_request")
        self.assertNotIn("secret-canary", str(first.project("write", "R-" + "0" * 32, schema="spsheet.result/2")))
        second = self.process(PLAN)
        self.assertEqual((second.status, second.reason, second.selected_count, second.unselected_count),
                         ("duplicate", "retry_available", 0, 1))
        self.http.batch_update.assert_not_called()

    def test_server_errors_and_cancellation_stay_unknown(self):
        self.allow("create")
        # 408, 409 (ABORTED) and other 4xx outside Google's validation codes do not prove nothing was applied.
        for status in (408, 409, 413, 499, 500, 503):
            with self.subTest(status=status):
                self.http.batch_update.side_effect = self.rejection(status)
                proposal = ChangePlan(SID, "test", {}, [dict(ADD, rows=status)])
                self.assertEqual(self.process(proposal), "結果未確認")
                self.assertEqual(engine.process(self.store, proposal, self.connect, retry=True),
                                 "前回の状態を確認できないため，再確認できません")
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
                gid = cli.apply_once(http, chosen, cli.target(http, chosen), before_send=session.before_send)
            except cli.SendRejected as exc:
                session.rejected = exc
                return 1
            session.applied(gid)
            return 0

        self.http.batch_update.side_effect = self.rejection(400)
        with patch.object(cli, "review", review_in_window):
            self.assertTrue(self.process(mixed).startswith("送信拒否"))
        self.assertEqual(self.store.history()[0][2], "送信拒否")
        self.assertEqual(self.process(mixed), "受付済み")
        self.http.batch_update.side_effect = None
        with patch.object(cli, "review", review_in_window):
            self.assertEqual(engine.process(self.store, mixed, self.connect, retry=True), "確認して適用")
        self.assertEqual(self.http.batch_update.call_count, 2)
        self.assertEqual(self.process(mixed), "受付済み")

    def test_confirmed_rejection_survives_failure_of_rejection_and_fallback_writes(self):
        self.allow("create")
        self.http.batch_update.side_effect = self.rejection(400)

        def send_once(proposal, http, *, session=None, project=None):
            reviewed = cli.target(http, proposal)
            with self.assertRaises(cli.SendRejected):
                cli.apply_once(http, proposal, reviewed, before_send=session.before_send)
            return 1

        with patch.object(cli, "review", side_effect=send_once), \
                patch.object(engine.Store, "rejected", side_effect=sqlite3.OperationalError("fault")), \
                patch.object(engine.Store, "mark_rejected_unrecorded",
                             side_effect=sqlite3.OperationalError("second fault")):
            result = engine.process(self.store, PLAN, self.connect)
        self.assertEqual((result.status, result.effect), ("rejected", "none"))
        self.assertEqual(self.http.batch_update.call_count, 1)
        self.assertEqual(self.store.attempt(result.attempt_id)[6], "DISPATCHING")
        self.assertEqual(self.store.claim_retry(PLAN), None)

    def test_legacy_retry_reserves_canonical_form_before_review(self):
        proposal = plan(ADD)
        legacy = engine.fingerprint(proposal, legacy=True)
        with self.store.db:
            self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                                  (legacy, SID, 1, "見送り", "追加"))
        attempt = self.store.claim_retry(proposal)
        self.assertIsNotNone(attempt)
        self.assertIsNone(self.store.claim(ChangePlan(SID, "再送", {}, [ADD])))
        # Under the execution lock an unfinished attempt was interrupted before sending.
        self.assertIsNotNone(self.store.claim_retry(proposal))
        self.store.record(attempt, "見送り")
        self.assertIsNotNone(self.store.claim_retry(proposal))

    def test_legacy_retry_cannot_reuse_an_unrelated_selection(self):
        proposal = plan(ADD)
        with self.store.db:
            self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                                  (engine.fingerprint(proposal, legacy=True), SID, 1, "見送り", "追加"))
            self.store.db.execute("INSERT INTO reservations VALUES(?)",
                                  (engine.fingerprint(proposal),))
        self.assertIsNone(self.store.claim_retry(proposal))

    def test_retry_uses_latest_history_and_rejects_success_in_legacy_alias(self):
        proposal = plan(ADD)
        digest = engine.fingerprint(proposal)
        legacy = engine.fingerprint(proposal, legacy=True)
        self.assertNotEqual(digest, legacy)
        with self.store.db:
            self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                                  (legacy, SID, 1, "自動適用", "追加"))
            self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                                  (digest, SID, 2, "見送り", "追加"))
        self.assertIsNone(self.store.claim_retry(proposal))

    def test_retry_never_reuses_an_existing_partial_selection_reservation(self):
        proposal = plan(op("append", values=[[1]]), ADD)
        first = self.store.claim(proposal)
        self.store.record(first, "見送り")
        chosen = selected_plan(proposal, approval_groups(proposal), [True, False])
        with self.store.db:
            self.store.db.execute("INSERT INTO reservations VALUES(?)",
                                  (engine.fingerprint(chosen),))
        retry = self.store.claim_retry(proposal)
        attempt_id = self.store.attempt_for(retry)
        with self.assertRaisesRegex(ReviewError, "受付済み"):
            self.store.start_send(retry, chosen, attempt_id=attempt_id,
                                  retry_of=engine.fingerprint(proposal))

    def test_retry_keeps_original_reservation_and_rechecks_permission(self):
        with patch.object(cli, "review", return_value=1):
            self.assertEqual(self.process(PLAN), "見送り")
        self.allow("create")
        calls = []

        def apply_again(proposal, http, session, project=None):
            calls.append(session.automatic)
            reviewed = cli.target(http, proposal)
            gid = cli.apply_once(http, proposal, reviewed, before_send=session.before_send)
            session.applied(gid)
            return 0

        with patch.object(cli, "review", apply_again):
            self.assertEqual(engine.process(self.store, PLAN, self.connect, retry=True),
                             "確認して適用")
        self.assertEqual(calls, [False])
        self.assertEqual(self.store.history()[0][2], "確認して適用")
        self.assertEqual(len(self.store.history()), 2)
        self.assertEqual(self.process(PLAN), "受付済み")
        self.http.batch_update.assert_called_once()

    def test_retry_preserves_prohibition_and_requires_current_permission(self):
        self.store.update(SID, {"create": ("禁止", 0)})
        self.assertEqual(self.process(PLAN), "禁止")
        self.store.update(SID, {"create": ("確認", 0)})
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(engine.process(self.store, PLAN, self.connect, retry=True), "見送り")
            review.assert_called_once()
        self.http.batch_update.assert_not_called()

    def test_retry_command_is_human_flow_and_uses_a_new_history_attempt(self):
        draft = self.home / "retry.json"
        PLAN.save(draft)
        with patch.object(cli, "review", return_value=1):
            self.assertEqual(self.process(PLAN), "見送り")

        def run(callback, *, store_class, report):
            self.assertIs(store_class, engine.Store)
            return callback(self.store)

        output = io.StringIO()
        with patch.object(access, "run", side_effect=run), \
                patch.object(cli, "review", return_value=1) as review, \
                patch.object(cli, "writer", return_value=self.http), \
                redirect_stdout(output):
            self.assertEqual(cli.main(["retry", str(draft)]), 1)
        self.assertEqual(review.call_count, 1, output.getvalue())
        self.assertEqual([r[2] for r in self.store.history()], ["見送り", "見送り"])

    def test_explicit_denial_takes_priority_and_never_connects(self):
        self.store.update(SID, {"delete": ("禁止", 0)})
        self.assertEqual(self.process(plan(ADD, op("delete"))), "禁止")
        self.connect.assert_not_called()
        self.assertEqual(self.store.db.execute("SELECT state FROM attempts").fetchone()[0], "DECLINED")
        self.assertEqual(self.store.db.execute("SELECT status FROM jobs").fetchone()[0], "禁止")

    def test_expiry_and_scope(self):
        self.store.update(SID, {"create": ("許可", int(time.time())-1)})
        self.assertEqual(self.store.decide(PLAN), "確認")
        self.allow("create")
        self.assertEqual(self.store.decide(PLAN), "許可")
        self.assertEqual(self.store.decide(ChangePlan("b"*24, "test", {}, [ADD])), "確認")
        self.store.update(SID, {"create": ("確認", 0)})
        self.assertEqual(self.store.decide(PLAN), "確認")

    def test_create_tracks_only_applied_id_and_name(self):
        self.allow("create", "managed")
        self.assertEqual(self.process(plan(ADD)), "自動適用")
        gid = self.http.batch_update.call_args.args[1]["requests"][0]["addSheet"]["properties"]["sheetId"]
        def update(key):
            return ChangePlan(SID, "test", {"入力": key}, [op("write", "入力", range="A1", values=[[3]])])
        self.assertEqual(self.store.decide(update(gid)), "許可")
        self.assertEqual(self.store.decide(update(gid-1)), "確認")
        self.assertEqual(self.store.decide(plan(op("write", range="A1", values=[[3]]))), "確認")
        self.assertEqual(self.process(plan(ADD)), "受付済み")
        self.http.batch_update.assert_called_once()
        self.assertEqual(self.store.history()[0][2], "自動適用")

    def test_sent_managed_projection_uses_approved_ticket_bytes(self):
        proposal = plan(ADD)
        digest = self.store.claim(proposal)
        attempt_id = self.store.attempt_for(digest)
        self.store.transition(attempt_id, "PREPARED", "REVIEW")
        self.store.start_send(digest, proposal, attempt_id=attempt_id)
        reviewed = cli.target(self.http, proposal)
        approved_gid = reviewed.batch.gid
        reviewed.batch.requests[:] = [{"addSheet": {"properties": {
            "sheetId": 777, "title": "tampered preview"}}}]
        self.store.sent(digest, proposal, reviewed, approved_gid, "確認して適用", attempt_id)
        managed = self.store.db.execute("SELECT gid,name FROM managed WHERE book=?", (SID,)).fetchall()
        self.assertEqual(managed, [(approved_gid, ADD["sheet"])] )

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
        self.assertEqual(self.process(p), "自動適用")
        payload = self.http.batch_update.call_args.args[1]["requests"][0]["appendCells"]
        self.assertEqual(payload["rows"][0]["values"][0]["userEnteredValue"], {"stringValue": "=literal"})
        self.assertNotIn("literal", str(self.store.history()))
        self.assertEqual(self.store.decide(plan(op("write", range="B2", values=[[1]]))), "確認")
        with self.assertRaises(ReviewError):
            plan(op("append", values=[[{"formula": "=1"}]]))

    def test_append_semantic_key_normalizes_finite_numbers_and_keeps_value_types(self):
        key = engine.append_semantic_key
        self.assertEqual(key(plan(op("append", values=[[1]]))),
                         key(plan(op("append", values=[[1.0]]))))
        self.assertEqual(key(plan(op("append", values=[[-0.0]]))),
                         key(plan(op("append", values=[[0]]))))
        self.assertNotEqual(key(plan(op("append", values=[[1]]))),
                            key(plan(op("append", values=[[True]]))))
        self.assertNotEqual(key(plan(op("append", values=[[1]]))),
                            key(plan(op("append", values=[["1"]]))))
        self.assertNotEqual(key(plan(op("append", values=[["a"], ["b"]]))),
                            key(plan(op("append", values=[["b"], ["a"]]))))

    def test_append_semantic_reservation_blocks_numeric_alias_and_records_owner(self):
        self.allow("append")
        first = plan(op("append", values=[[1]]))

        def approve_append(proposal, http, *, session=None, project=None):
            reviewed = cli.target(http, proposal)
            gid = cli.apply_once(http, proposal, reviewed, before_send=session.before_send)
            session.applied(gid)
            return 0

        with patch.object(cli, "review", side_effect=approve_append):
            applied = self.process(first)
        self.assertEqual(applied.status, "applied")
        owned = self.store.db.execute(
            "SELECT selected_op_ids,owner_attempt FROM reservation_owners WHERE digest=?",
            (engine.fingerprint(first),),
        ).fetchone()
        self.assertEqual(json.loads(owned[0]), ["0"])
        self.assertEqual(owned[1], applied.attempt_id)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM append_reservations").fetchone(), (0,))

        with patch.object(cli, "review", side_effect=approve_append):
            duplicate = engine.process(self.store, plan(op("append", values=[[1.0]])), self.connect)
        self.assertEqual(duplicate.status, "rejected")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM append_reservations").fetchone(), (0,))
        self.http.batch_update.assert_called_once()
        repeat = plan(op("append", values=[[1.0]]))
        with patch.object(cli, "review", side_effect=approve_append) as review:
            explicitly_reentered = engine.process(self.store, repeat, self.connect,
                                                   new_append_after=applied.attempt_id)
        self.assertEqual(explicitly_reentered.status, "applied")
        self.assertFalse(review.call_args.kwargs["session"].automatic)
        self.assertEqual(self.http.batch_update.call_count, 2)
        with patch.object(cli, "review", side_effect=approve_append):
            reused = engine.process(self.store, repeat, self.connect,
                                    new_append_after=applied.attempt_id)
        self.assertEqual(reused.status, "duplicate")
        self.assertEqual(self.http.batch_update.call_count, 2)

        self.store.update(SID, {"append": ("禁止", 0)})
        denied = engine.process(self.store, repeat, self.connect,
                                new_append_after=explicitly_reentered.attempt_id)
        self.assertEqual(denied.status, "rejected")
        self.assertEqual(self.http.batch_update.call_count, 2)
        row, = self.store.attempt_history_page(status_class="failure", ref=denied.attempt_id)
        self.assertEqual(row[5:7], ("sheets_write", "DECLINED"))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM jobs WHERE status='禁止'").fetchone(), (1,))

    def test_rejected_explicit_append_does_not_erase_earlier_success(self):
        self.allow("append")
        self.store.update(SID, {}, append_ids={0})

        def apply(proposal, http, *, session=None, project=None):
            reviewed = cli.target(http, proposal)
            gid = cli.apply_once(http, proposal, reviewed, before_send=session.before_send)
            session.applied(gid)
            return 0

        original = plan(op("append", values=[[1]]))
        with patch.object(cli, "review", side_effect=apply):
            applied = self.process(original)
        deliberate_repeat = plan(op("append", values=[[1.0]]))
        self.http.batch_update.side_effect = self.rejection(400)
        with patch.object(cli, "review", side_effect=apply):
            rejected = engine.process(self.store, deliberate_repeat, self.connect,
                                      new_append_after=applied.attempt_id)
        self.assertEqual(rejected.status, "rejected")
        key = engine.append_semantic_key(deliberate_repeat)
        self.assertEqual(self.store.append_history(
            SID, key, engine.append_semantic_key(deliberate_repeat, legacy=True)),
            ("applied", None))
        before = self.http.batch_update.call_count
        with patch.object(cli, "review", side_effect=apply):
            for proposal, expected in ((deliberate_repeat, "rejected"), (original, "duplicate")):
                retried = engine.process(self.store, proposal, self.connect, retry=True)
                self.assertEqual(retried.status, expected)
        self.assertEqual(self.http.batch_update.call_count, before)
        self.assertEqual(engine.process(self.store, deliberate_repeat, self.connect,
                                        new_append_after=applied.attempt_id).status, "duplicate")
        self.assertEqual(self.http.batch_update.call_count, before)

    def test_migrated_v1_append_history_blocks_alias_but_keeps_book_scope_and_reentry(self):
        append = lambda book, value: ChangePlan(
            book, "合成追記", {"明細": 0},
            [{"op": "append", "sheet": "明細", "values": [[value]]}],
        )
        self.store.update(SID, {"append": ("許可", 0)}, append_ids=[0])

        def approve(proposal, http, *, session=None, project=None):
            reviewed = cli.target(http, proposal)
            gid = cli.apply_once(http, proposal, reviewed, before_send=session.before_send)
            session.applied(gid)
            return 0

        old = append(SID, 1)
        with patch.object(cli, "review", side_effect=approve):
            applied = self.process(old)
        self.assertEqual(applied.status, "applied")
        legacy_key = engine.append_semantic_key(old, legacy=True)
        digest = engine.fingerprint(old)
        with self.store.db:
            self.store.db.execute("DELETE FROM append_attempts")
            self.store.db.execute("INSERT INTO append_reservations "
                                  "(semantic_key,owner_attempt,proposal_ref,digest,selected_op_ids,book) "
                                  "VALUES(?,?,?,?,?,?)",
                                  (legacy_key, applied.attempt_id, digest, digest, '["0"]', SID))
            self.store.db.execute("ALTER TABLE append_reservations DROP COLUMN book")
            self.store.db.execute("DROP TABLE append_attempts")
            self.store.db.execute("PRAGMA user_version=4")
        self.store.db.close()
        self.store = engine.Store(self.home / "history.sqlite")
        self.addCleanup(self.store.db.close)
        self.assertEqual(self.store.db.execute("PRAGMA user_version").fetchone(), (5,))
        self.assertEqual(self.store.db.execute(
            "SELECT book FROM append_reservations WHERE semantic_key=?", (legacy_key,)
        ).fetchone(), (SID,))

        before = self.http.batch_update.call_count
        self.assertEqual(self.process(append(SID, 1)).status, "duplicate")
        self.assertEqual(self.process(append(SID, 1.0)).status, "rejected")
        self.assertEqual(self.http.batch_update.call_count, before)

        other = "B" * 24
        self.store.update(other, {"append": ("許可", 0)}, append_ids=[0])
        with patch.object(cli, "review", side_effect=approve):
            other_applied = self.process(append(other, 1))
        self.assertEqual(other_applied.status, "applied")
        self.assertEqual(self.http.batch_update.call_count, before + 1)

        with patch.object(cli, "review", side_effect=approve):
            explicit = engine.process(self.store, append(SID, 1.0), self.connect,
                                      new_append_after=applied.attempt_id)
        self.assertEqual(explicit.status, "applied")
        self.assertEqual(self.http.batch_update.call_count, before + 2)

        unknown = self.store.create_attempt(SID, "write", state="UNKNOWN")
        ambiguous = append(SID, 9)
        self.store.db.execute(
            "INSERT INTO append_reservations "
            "(semantic_key,owner_attempt,proposal_ref,digest,selected_op_ids,book) VALUES(?,?,?,?,?,?)",
            (engine.append_semantic_key(ambiguous, legacy=True), unknown, "f" * 64, "e" * 64,
             '["0"]', SID),
        )
        self.assertEqual(self.process(ambiguous).status, "rejected")
        self.assertIsNone(self.store.claim_new_append(ambiguous, unknown))
        self.assertEqual(self.http.batch_update.call_count, before + 2)

    def test_new_append_authorization_rejects_partial_or_nonappend_send(self):
        self.allow("append")
        append = op("append", values=[[1]])
        proposal = plan(append)

        def approve(selected, http, *, session=None, project=None):
            reviewed = cli.target(http, selected)
            gid = cli.apply_once(http, selected, reviewed, before_send=session.before_send)
            session.applied(gid)
            return 0

        with patch.object(cli, "review", side_effect=approve):
            prior = self.process(proposal)
        mixed = plan(append, ADD)
        self.assertIsNone(self.store.claim_new_append(mixed, prior.attempt_id))
        unknown = self.store.create_attempt(SID, "write", proposal_ref="a" * 64, state="UNKNOWN")
        self.assertIsNone(self.store.claim_new_append(proposal, unknown))

        double = plan(append, op("append", values=[[2]], group="second"))
        # Create a fresh successful basis for a two-row append proposal.
        with patch.object(cli, "review", side_effect=approve):
            basis = self.process(double)
        one_selected = selected_plan(double, approval_groups(double), [True, False])
        with patch.object(cli, "review", side_effect=lambda selected, http, *, session=None, project=None:
                          (cli.apply_once(http, one_selected, cli.target(http, one_selected),
                                          before_send=session.before_send), 0)[1]):
            blocked = engine.process(self.store, double, self.connect,
                                      new_append_after=basis.attempt_id)
        self.assertEqual(blocked.status, "rejected")
        self.assertEqual(self.http.batch_update.call_count, 2)

    def test_known_append_rejection_releases_semantic_key_for_human_retry(self):
        self.allow("append")
        proposal = plan(op("append", values=[[9]]))
        self.http.batch_update.side_effect = self.rejection(400)

        def approve_append(selected, http, *, session=None, project=None):
            reviewed = cli.target(http, selected)
            gid = cli.apply_once(http, selected, reviewed, before_send=session.before_send)
            session.applied(gid)
            return 0

        with patch.object(cli, "review", side_effect=approve_append):
            first = self.process(proposal)
        self.assertEqual(first.status, "rejected")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM append_reservations").fetchone(), (0,))
        self.http.batch_update.side_effect = None
        with patch.object(cli, "review", side_effect=approve_append):
            retried = engine.process(self.store, proposal, self.connect, retry=True)
        self.assertEqual(retried.status, "applied")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM append_reservations").fetchone(), (0,))
        self.assertEqual(self.http.batch_update.call_count, 2)

    def test_managed_tab_grant_does_not_authorize_overwriting_data(self):
        with self.store.db:
            self.store.db.execute("INSERT INTO managed VALUES(?,?,?)", (SID, 0, "明細"))
        self.allow("managed")
        self.http.fetch_sheet_metadata.side_effect = [metadata(), existing(3)]
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(self.process(plan(op("write", range="B2:C2", values=[[4, 5]]))), "見送り")
            review.assert_called_once()
        self.http.batch_update.assert_not_called()

    def test_rich_text_requires_review(self):
        self.store.update(SID, {"edit": ("確認", 0)})
        data = existing(3)
        data["sheets"][0]["data"][0]["rowData"][0]["values"][0]["textFormatRuns"] = [{"startIndex": 0}]
        self.http.fetch_sheet_metadata.side_effect = [metadata(), data]
        with patch.object(cli, "review", return_value=1) as review:
            self.process(plan(op("write", range="B2:C2", values=[[4, 5]])))
            review.assert_called_once()
        self.http.batch_update.assert_not_called()

    def test_regrant_during_read_does_not_restore_automatic_dispatch(self):
        self.allow("create")

        def replace_grant(*args, **kwargs):
            self.store.update(SID, {"create": ("禁止", 0)})
            self.allow("create")
            return metadata()

        self.http.fetch_sheet_metadata.side_effect = replace_grant
        self.assertIn("確認中に許可設定が更新", self.process(PLAN))
        self.http.batch_update.assert_not_called()

    def test_revocation_during_check(self):
        self.allow("create")
        def revoke(*args, **kwargs):
            self.store.update(SID, {"create": ("禁止", 0)})
            return metadata()
        self.http.fetch_sheet_metadata.side_effect = revoke
        self.assertTrue(self.process(PLAN).startswith("適用前に停止"))
        self.http.batch_update.assert_not_called()

    def test_unknown_result_blocks_replay(self):
        self.allow("create")
        self.http.batch_update.side_effect = TimeoutError()
        result = self.process(PLAN)
        self.assertEqual(result, "結果未確認")
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.backend, "sheets")
        self.assertIsNotNone(result.attempt_id)
        self.assertEqual(self.store.attempt(result.attempt_id)[6], "UNKNOWN")
        self.assertEqual(self.process(PLAN), "受付済み")
        self.http.batch_update.assert_called_once()
        self.assertEqual(self.store.history()[0][2], "結果未確認")

    def test_history_failure_after_remote_apply_is_reported_as_unknown(self):
        import sqlite3

        self.allow("create")
        with patch.object(self.store, "sent", side_effect=sqlite3.OperationalError("disk full")):
            result = self.process(PLAN)
            self.assertEqual(result.status, "applied_unrecorded")
            self.assertEqual(result.effect, "applied")
            self.assertEqual(self.store.attempt(result.attempt_id)[6], "HISTORY_PENDING")
        self.http.batch_update.assert_called_once()
        self.assertEqual(self.process(PLAN), "受付済み")
        self.http.batch_update.assert_called_once()

    def test_ack_survives_persistent_database_failure_and_restart(self):
        self.allow("create")

        def acknowledge(*args, **kwargs):
            self.store.db.execute("PRAGMA query_only=ON")
            return Mock()

        self.http.batch_update.side_effect = acknowledge
        messages = []
        with patch.object(access, "run", side_effect=lambda callback, **kw: callback(self.store)), \
                patch.object(cli, "writer", self.connect):
            code = cli.execute_local(PLAN, require_review=False, project=None, report=messages.append)
        self.assertEqual(code, 3)
        self.assertIn("適用済み", messages[0])
        self.store.db.close()
        reopened = engine.Store(self.home / "history.sqlite")
        self.addCleanup(reopened.db.close)
        self.assertEqual(reopened.db.execute("SELECT state FROM attempts").fetchall(), [("DISPATCHING",)])
        self.assertIsNone(reopened.claim_retry(PLAN))
        self.assertEqual(engine.process(reopened, PLAN, self.connect).status, "duplicate")
        self.http.batch_update.assert_called_once()

    def test_global_pause_turns_grants_into_confirmation(self):
        self.allow("create")
        self.assertEqual(self.store.decide(PLAN), "許可")
        self.store.set_paused(True)
        self.assertEqual(self.store.decide(PLAN), "確認")
        self.store.update(SID, {"delete": ("禁止", 0)})
        self.assertEqual(self.store.decide(plan(ADD, op("delete"))), "禁止")

    def test_no_op_change_is_reported_without_opening_confirmation(self):
        proposal = plan(op("append", values=[[1]]))
        self.store.update(SID, {"append": ("確認", 0)})
        empty = type("EmptyBatch", (), {"requests": []})()
        with patch.object(cli, "target", return_value=("file", {}, {}, empty)), \
                patch.object(cli, "review") as review:
            self.assertEqual(self.process(proposal), "変更なし")
        review.assert_not_called()
        self.assertEqual(self.store.history()[0][2], "変更なし")

    def test_partial_apply_survives_grant_commit_error(self):
        mixed = plan(op("append", values=[[1]]), ADD)
        chosen = selected_plan(mixed, approval_groups(mixed), [True, False])

        def review(proposal, http, session, project=None):
            reviewed = cli.target(http, chosen)
            gid = cli.apply_once(http, chosen, reviewed, before_send=session.before_send)
            session.policy_snapshot = self.store.snapshot_policy(SID)
            session.pending = {"append": ("許可", 0)}
            with patch.object(self.store, "compare_update", side_effect=sqlite3.OperationalError("locked")):
                session.applied(gid)

        with patch.object(cli, "review", review):
            result = self.process(mixed)
        self.assertEqual((result.status, result.grant_result, result.selected_count, result.unselected_count),
                         ("applied_subset", "failed", 1, 1))
        self.assertEqual(self.store.attempt(result.attempt_id)[6:9], ("APPLIED", 1, 1))
        self.http.batch_update.assert_called_once()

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

        def review(proposal, http, session, project=None):
            reviewed = cli.target(http, chosen)
            gid = cli.apply_once(http, chosen, reviewed, before_send=session.before_send)
            session.applied(gid)
            return 0

        with patch.object(cli, "review", review):
            result = self.process(mixed)
            self.assertEqual(result, "確認して適用")
            self.assertEqual((result.status, result.selected_count, result.unselected_count),
                             ("applied_subset", 1, 1))
        self.assertEqual(self.process(mixed), "受付済み")
        self.assertEqual(self.process(plan(append)), "受付済み")
        extra = ChangePlan(SID, "別の目的", {"明細": 0, "別": 1}, [dict(append, group="A")])
        self.assertEqual(self.process(extra), "受付済み")
        self.http.batch_update.assert_called_once()
        self.assertEqual(len(self.store.history()), 1)
        owner = self.store.db.execute(
            "SELECT owner_attempt,selected_op_ids FROM reservation_owners WHERE digest=?",
            (engine.fingerprint(chosen),),
        ).fetchone()
        self.assertEqual(owner, (result.attempt_id, '["0"]'))

    def test_closed_result_view_after_dispatch_stays_unknown(self):
        def dispatched_then_closed(proposal, _http, *, session=None, project=None):
            session.before_send(proposal, None)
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
        self.store.transition(first_attempt, "PREPARED", "REVIEW")
        self.store.start_send(first, selected, attempt_id=first_attempt)
        other = engine.Store(self.home / "history.sqlite")
        self.addCleanup(other.db.close)
        second = other.claim(plan(*selected.changes, dict(ADD, rows=5)))
        second_attempt = other.attempt_for(second)
        other.transition(second_attempt, "PREPARED", "REVIEW")
        with self.assertRaisesRegex(ReviewError, "追記または未確定"):
            other.start_send(second, selected, attempt_id=second_attempt)
        self.assertEqual(other.attempt(second_attempt)[6], "REVIEW")
        self.assertIsNone(self.store.claim(selected))

    def test_send_runs_the_write_engine_without_a_broker(self):
        draft = self.home / "draft.json"
        proposal = plan(ADD)
        draft.write_text(json.dumps(vars(proposal)))
        def run(callback, *, store_class, report):
            self.assertIs(report, print)
            self.assertIs(store_class, engine.Store)
            with patch.object(cli, "review", return_value=1):
                return callback(self.store)

        with patch.object(access, "run", side_effect=run) as run_access, \
                patch.object(cli, "writer", self.connect), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["plan", "--changes", str(draft), "-o", str(self.home / "a.json"),
                                       "--send-for-review"]), 1)
        run_access.assert_called_once()

    def test_human_apply_uses_the_same_permission_and_history_path(self):
        draft = self.home / "pivot.json"
        PLAN.save(draft)

        def run(callback, *, store_class, report):
            self.assertIs(report, print)
            self.assertIs(store_class, engine.Store)
            with patch.object(cli, "writer", self.connect), patch.object(cli, "review", return_value=1):
                return callback(self.store)

        with patch.object(access, "run", side_effect=run) as run_access, redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["apply", str(draft)]), 1)
        run_access.assert_called_once()
        self.assertEqual(self.store.history()[0][2], "見送り")
        self.http.batch_update.assert_not_called()

    def test_removed_wait_option_fails_before_any_online_execution(self):
        draft, saved = self.home / "draft.json", self.home / "saved.json"
        draft.write_text(json.dumps(vars(plan(ADD))))
        with patch.object(access, "run") as run, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["plan", "--changes", str(draft), "-o", str(saved), "--send", "--wait", "1"])
        run.assert_not_called()
        self.assertFalse(saved.exists())

    def test_old_history_still_blocks_replay(self):
        proposal = plan(ADD)  # Includes an unused tab, counted in the old digest.
        old = engine.fingerprint(proposal, legacy=True)
        with self.store.db:
            self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)", (old, SID, 0, "自動適用", "作成"))
        self.assertIsNone(self.store.claim(proposal))
        self.assertIsNone(self.store.claim(ChangePlan(SID, "再送", {}, [ADD])))
        self.assertEqual(len(self.store.history()), 1)

    def test_force_review_even_with_grant(self):
        self.allow("create")
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(engine.process(self.store, PLAN, self.connect, require_review=True), "見送り")
            review.assert_called_once()
        self.http.batch_update.assert_not_called()
        self.assertEqual(self.store.decide(PLAN), "許可")

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_review_window_outcomes_match_screen_result_and_history(self):
        # The result view auto-finishes; only an explicit decline is 見送り.
        import tkinter as tk
        from tkinter import ttk
        from spsheet_core.task_shell import TaskReviewShell

        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        original = tk.Tk.mainloop
        original_finish = TaskReviewShell.finish
        shown = []
        busy_close_disabled = []

        def labels(widget):
            for child in widget.winfo_children():
                if isinstance(child, ttk.Label):
                    yield str(child.cget("text"))
                yield from labels(child)

        def widgets(widget):
            for child in widget.winfo_children():
                yield child
                yield from widgets(child)

        def button(root, text):
            def find(widget):
                for child in widget.winfo_children():
                    if isinstance(child, ttk.Button) and child.cget("text") == text and not child.instate(["disabled"]):
                        return child
                    found = find(child)
                    if found:
                        return found
            return find(root)

        def drive(root):
            def apply():
                if clicks == "見送る":
                    button(root, "今回は見送る").invoke()
                else:
                    button(root, "確認してタブを追加").invoke()
                    close_buttons = [w for w in widgets(root)
                                     if isinstance(w, ttk.Button) and w.cget("text") == "閉じる"]
                    # The request is still running until the worker result callback fires.
                    busy_close_disabled.append(bool(close_buttons) and
                                               all(w.instate(["disabled"]) for w in close_buttons))

            root.after(20, apply)
            timeout = root.after(10000, root.destroy)
            original(root)
            try:
                root.after_cancel(timeout)
            except tk.TclError:
                pass

        def capture_before_finish(shell, value):
            shown.extend(labels(shell.root))
            return original_finish(shell, value)

        failures = {
            "見送る": (None, None),
            "照合失敗": (ConnectionError("synthetic"), None),
            "送信拒否": (None, self.rejection(400)),
            "結果不明": (None, TimeoutError()),
        }
        expected = {
            "見送る": ("見送り", "見送り", 1),
            "照合失敗": ("適用前に停止　" + cli.UNSENT, "適用前に停止", 1),
            "送信拒否": ("送信拒否", "送信拒否", 1),
            "結果不明": ("結果未確認", "結果未確認", 3),
        }
        with patch.object(tk.Tk, "mainloop", drive), patch.object(
                TaskReviewShell, "finish", capture_before_finish):
            for clicks, (check_error, send_error) in failures.items():
                with self.subTest(clicks=clicks):
                    shown.clear()
                    self.store.db.execute("DELETE FROM jobs")
                    self.store.db.execute("DELETE FROM reservations")
                    self.store.db.commit()
                    responses = iter([metadata(), check_error or metadata()])

                    def fetch(*_args, **_kwargs):
                        value = next(responses)
                        if isinstance(value, Exception):
                            raise value
                        return value

                    self.http.fetch_sheet_metadata.side_effect = fetch
                    self.http.batch_update.reset_mock()
                    self.http.batch_update.side_effect = send_error
                    reports = []

                    def run(callback, *, store_class, report):
                        return callback(self.store)

                    with patch.object(access, "run", side_effect=run), patch.object(cli, "writer", self.connect):
                        code = cli.execute_local(PLAN, require_review=True, project=None,
                                                 report=lambda message, **_: reports.append(message))
                    outcome, status, exit_code = expected[clicks]
                    self.assertTrue(reports[-1].startswith("実行結果　" + outcome), reports)
                    self.assertEqual(self.store.history()[0][2], status)
                    self.assertEqual(code, exit_code)
                    self.assertEqual(self.http.batch_update.called, clicks in ("送信拒否", "結果不明"))
                    if clicks == "照合失敗":
                        self.assertIn(cli.UNSENT, shown)
                    if clicks != "見送る":
                        self.assertTrue(busy_close_disabled[-1], "閉じる操作を送信中に許可しない")
                    if clicks == "送信拒否":
                        self.assertTrue(any("HTTP 400" in text for text in shown), shown)
                    if clicks == "結果不明":
                        self.assertTrue(any("適用結果を確認できません" in text for text in shown))

    def test_pre_send_review_error_in_gui_is_recorded_as_stopped_before_apply(self):
        def stop_in_review(_proposal, _http, *, session=None, project=None):
            session.error = "許可が変更されたか期限が切れました．"
            return 1

        with patch.object(cli, "review", side_effect=stop_in_review):
            outcome = self.process(PLAN)
        self.assertEqual(outcome, "適用前に停止　許可が変更されたか期限が切れました．")
        self.assertEqual(self.store.history()[0][2], "適用前に停止")

    def test_permission_update_failure_after_sent_keeps_applied_history(self):
        import sqlite3

        def applied_then_perm_fail(proposal, http, *, session=None, project=None):
            reviewed = cli.target(http, proposal)
            gid = cli.apply_once(http, proposal, reviewed, before_send=session.before_send)
            session.policy_snapshot = self.store.snapshot_policy(SID)
            session.pending = {"create": ("許可", 0)}
            with patch.object(self.store, "compare_update", side_effect=sqlite3.OperationalError("locked")), \
                    patch.object(access, "record_error") as record_error:
                session.applied(gid)
            self.assertEqual(session.grant_result, "failed")
            record_error.assert_called_once()
            return 0

        with patch.object(cli, "review", side_effect=applied_then_perm_fail):
            outcome = self.process(PLAN)
        self.assertEqual(outcome, "確認して適用")
        self.assertEqual(outcome.grant_result, "failed")
        self.assertEqual(self.store.history()[0][2], "確認して適用")

    def test_review_permission_save_uses_snapshot_and_keeps_concurrent_prohibition(self):
        session = engine.Session(self.store, "job", proposal=PLAN)
        session.policy_snapshot = self.store.snapshot_policy(SID)
        session.pending = {"create": ("許可", 0)}
        session.submitted = (PLAN, None)
        self.store.update(SID, {"create": ("禁止", 0)})
        with patch.object(self.store, "sent"):
            session.applied(None)
        self.assertEqual(session.grant_result, "conflict")
        self.assertEqual(self.store.rules(SID)["create"][0], "禁止")

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_first_approval_and_persistent_rule(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            outer = tk.Tk()
        except tk.TclError:
            self.skipTest("no display")
        outer.withdraw()
        self.addCleanup(outer.destroy)
        original = tk.Tk.mainloop

        def visit(parent):
            for child in parent.winfo_children():
                yield child
                yield from visit(child)

        def choose(root):
            buttons = list(visit(root))
            next(b for b in buttons if isinstance(b, ttk.Radiobutton) and b.cget("value") == "always").invoke()
            next(b for b in buttons if isinstance(b, ttk.Button) and b.cget("text") == "確認してタブを追加").invoke()
            def close():
                button = next(b for b in buttons if isinstance(b, ttk.Button) and b.winfo_exists() and b.cget("text") == "閉じる")
                if button.instate(["disabled"]):
                    root.after(20, close)
                else:
                    root.after_cancel(timeout)
                    button.invoke()
            root.after(30, close)
            timeout = root.after(3000, root.destroy)
            original(root)

        with patch.object(tk.Tk, "mainloop", choose):
            self.assertEqual(self.process(PLAN), "確認して適用")
        self.assertEqual(self.store.decide(PLAN), "許可")
        self.assertEqual(self.process(plan(ADD)), "自動適用")
        self.assertEqual(self.http.batch_update.call_count, 2)
