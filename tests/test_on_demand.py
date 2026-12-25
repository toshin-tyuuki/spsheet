"""Exercise the real command dispatch and persistence with isolated clients."""

import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

from offline import OfflineProject
from spsheet_core import access
from spsheet_get import cli as read
from spsheet_get import execution, review_cells
from spsheet_write import cli as write
from spsheet_write import engine
from test_changes import ADD, op, plan
from test_write import PLAN, SID, metadata
from tk_support import close_on_failure, find_named, raise_first, run_with_driver, tk_root, wait_until, widgets

# Also the reason shown in the user-guide image of the structure screen.
STRUCTURE_REASON = "月次合計の集計範囲に返品の行が含まれていないか確認するため，数式の参照先を調べます．"


class OnDemandTest(OfflineProject):
    def setUp(self):
        super().setUp()
        self.reader = self.enterContext(patch("spsheet_core.google.reader"))
        self.writer = self.enterContext(patch("spsheet_core.google.writer"))
        self.writer.return_value.fetch_sheet_metadata.return_value = metadata()
        self.store = self.history(engine.Store)
        self.request = ["request", "structure", SID, "--project", "demo"]

    def test_offline_plan_and_protected_paths_never_connect(self):
        plan(ADD).save(Path("draft.json"))
        self.warning.return_value = "開発用の環境です．"
        self.assertEqual(write.main(["plan", "--changes", "draft.json", "-o", "plan.json"]), 0)
        self.warning.assert_not_called()
        self.assertEqual(write.main(["apply", "plan.json"]), 1)
        self.assertEqual(read.main(self.request), 1)
        self.warning.return_value = None
        self.store.update(SID, {"create": ("禁止", 0), "structure": ("禁止", 0)})
        self.assertEqual(read.main(self.request), 1)
        self.assertEqual(write.main(["apply", "plan.json"]), 1)
        self.reader.assert_not_called()
        self.writer.assert_not_called()

    def test_forced_review_apply_and_retry_share_local_policy_but_get_distinct_attempts(self):
        self.store.update(SID, {"create": ("許可", 0)})
        plan(ADD).save(Path("draft.json"))
        PLAN.save(Path("pivot.json"))
        with patch("spsheet_core.receiver.submit") as submit, patch.object(write, "review", return_value=1) as review:
            for argv in (
                ["plan", "--changes", "draft.json", "-o", "plan.json", "--send-for-review"],
                ["apply", "pivot.json"],
                ["retry", "pivot.json"],
            ):
                with self.subTest(command=argv[0]):
                    self.assertEqual(write.main(argv), 1)
                    review.assert_called_once()
                    self.assertFalse(review.call_args.kwargs["session"].automatic)
                    review.reset_mock()
        submit.assert_not_called()
        self.writer.return_value.batch_update.assert_not_called()
        self.assertEqual([row[2] for row in self.store.history()], ["見送り"] * 3)
        self.assertEqual(
            self.store.db.execute("SELECT count(DISTINCT attempt_id) FROM attempts WHERE state='DECLINED'").fetchone(),
            (3,),
        )

    def test_send_binds_saved_plan_json_result_ledger_and_one_batch(self):
        # Use a managed tab; general edits always need a human. Do not mock the
        # lock, ledger, preflight or dispatch when substituting the Google client.
        with self.store.db:
            self.store.db.execute("INSERT INTO managed VALUES(?,?,?)", (SID, 0, "明細"))
        self.store.update(SID, {"managed": ("許可", 0)})
        proposal = plan(op("write", range="A1", values=[["private-canary"]]))
        proposal.save(Path("draft.json"))
        http = self.writer.return_value

        def fetch(book, *, params):
            self.assertEqual(book, SID)
            self.assertNotIn("commentsViewMode", params)
            self.assertNotIn("commentAnchors", params["fields"])
            if "ranges" not in params:
                return metadata()
            self.assertEqual(params["ranges"], ["'明細'!A1"])
            return {
                "spreadsheetId": SID,
                "sheets": [{"properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"}, "data": [{}]}],
            }

        http.fetch_sheet_metadata.side_effect = fetch
        with patch.object(write, "review") as review:
            code = write.main(["plan", "--changes", "draft.json", "-o", "plan.json", "--send", "--result-format=json"])
        review.assert_not_called()
        self.assertEqual(write.load_plan(Path("plan.json")), proposal)
        result = self.result("applied", SID)
        self.assertEqual((code, result["effect"], result["history"]), (0, "applied", "recorded"))
        self.assertEqual((result["selected_count"], result["unselected_count"]), (1, 0))
        row = self.store.find_attempt(result["request_ref"])
        self.assertEqual((row[2], row[3], *row[6:9]), (engine.fingerprint(proposal), SID, "APPLIED", 1, 0))
        self.assertEqual(sum("ranges" in c.kwargs["params"] for c in http.fetch_sheet_metadata.call_args_list), 2)
        http.batch_update.assert_called_once()
        book, body = http.batch_update.call_args.args
        self.assertEqual(book, SID)
        (request,) = body["requests"]
        update = request["updateCells"]
        self.assertEqual(
            update["range"], dict(sheetId=0, startRowIndex=0, endRowIndex=1, startColumnIndex=0, endColumnIndex=1)
        )
        self.assertEqual(update["rows"], [{"values": [{"userEnteredValue": {"stringValue": "private-canary"}}]}])
        self.assertEqual(update["fields"], "userEnteredValue")

    def test_impact_approval_cannot_override_delete_prohibition(self):
        from test_sheets_contract import grid

        proposal = plan(op("remove", axis="ROWS", start=1, count=1))
        proposal.save(Path("draft.json"))
        meta = metadata("COMMENTS_VIEW_MODE_INCLUDED")
        meta["namedRanges"] = [{"name": "private-canary", "range": {"sheetId": 0}}]
        http = self.writer.return_value
        http.fetch_sheet_metadata.side_effect = [meta, grid(), meta, grid()]

        def review(chosen, client, *, session, project):
            reviewed = write.target(client, chosen)
            self.assertTrue(reviewed.ticket.impacts)

            def after_approval(approved):
                session.on_approval(approved)
                self.store.update(SID, {"delete": ("禁止", 0)})

            write.apply_once(
                client,
                chosen,
                reviewed,
                impact_ticket=reviewed.ticket,
                on_approval=after_approval,
                before_send=session.before_send,
            )

        with patch.object(write, "review", side_effect=review) as screen:
            code = write.main(["plan", "--changes", "draft.json", "-o", "plan.json", "--send", "--result-format=json"])
        screen.assert_called_once()
        self.assertEqual(code, 1)
        self.assertEqual(self.result("rejected", SID)["reason"], "forbidden")
        http.batch_update.assert_not_called()

    def test_manual_replay_refused_after_remote_success_but_failed_record(self):
        self.store.update(SID, {"create": ("許可", 0)})
        plan(ADD).save(Path("draft.json"))
        with patch.object(engine.Store, "sent", side_effect=sqlite3.OperationalError("synthetic-private")):
            self.assertEqual(write.main(["plan", "--changes", "draft.json", "-o", "plan.json", "--send"]), 3)
        self.assertEqual(write.main(["apply", "plan.json"]), 1)
        self.assertIn("受付済み", self.out.getvalue())
        self.writer.return_value.batch_update.assert_called_once()
        self.assertNotIn("synthetic-private", self.out.getvalue() + self.err.getvalue())

    def test_pause_during_check_and_cross_tab_append(self):
        self.store.update(SID, {"append": ("許可", 0)}, append_ids=[3])
        proposal = plan(op("append", values=[[123]]))
        self.assertEqual(self.store.decide(proposal), "確認")
        self.store.update(SID, {}, append_ids=[0])
        self.assertEqual(self.store.decide(proposal), "許可")

        def pause(*args, **kwargs):
            self.store.set_paused(True)
            return metadata()

        self.writer.return_value.fetch_sheet_metadata.side_effect = pause
        self.assertEqual(write.send(proposal).code, 1)
        self.writer.return_value.batch_update.assert_not_called()
        self.assertTrue(self.store.paused())

    def test_detail_reason_required(self):
        with self.assertRaises(execution.Rejected):
            execution.read_request("structure", self.request[2:] + ["--request-detail"])
        for reason in (" ", "a\nb", "a" * 601):
            with self.subTest(kind="structure", reason=reason), self.assertRaises(execution.Rejected):
                execution.read_request("structure", self.request[2:] + ["--reason", reason])
            with self.subTest(kind="gas", reason=reason), self.assertRaises(execution.Rejected):
                execution.read_request("gas", ["--project", "demo", "--id", SID, "--reason", reason])
        with self.assertRaises(execution.Rejected):
            execution.read_request("gas", ["--project", "demo", "--id", SID, "--verify", "--reason", "照合理由"])

    def test_detail_request_confirms_once_without_grant(self):
        from spsheet_auto.dashboard_data import attempt_notes

        self.store.update(SID, {"structure": ("許可", 0)})
        request = self.request + ["--request-detail", "--reason", "比較文字列の確認"]
        decision = dict(disclosure="full", grant=None)
        with (
            patch.object(execution, "_choose_structure_disclosure", return_value=decision) as choose,
            patch.object(execution.structure, "extract", return_value=("{}", 0)) as fetch,
        ):
            self.assertEqual(read.main(request), 0)
            self.assertEqual(choose.call_args.args, ("demo", SID))
            self.assertEqual(choose.call_args.kwargs["reason"], request[-1])
            self.assertTrue(choose.call_args.kwargs["detail_requested"])
            self.assertFalse(choose.call_args.kwargs["allow_manage"])
            self.assertEqual(fetch.call_args.args[1].disclosure, "full")
            attempt, encoded = self.store.db.execute("SELECT attempt_id,basis FROM publication_intents").fetchone()
            basis = json.loads(encoded)
            self.assertEqual(basis["disclosure"], "full")
            self.assertTrue(basis["confirmed"])
            self.assertTrue(basis["detail_requested"])
            self.assertNotIn(request[-1], json.dumps(basis, ensure_ascii=False))
            self.assertIn("シート名や文字も共有（人が確認", attempt_notes(self.store, attempt))
            # A plain --reason without --request-detail keeps auto-approval behavior.
            self.assertEqual(read.main(self.request + ["--reason", "通常の確認"]), 0)
            self.assertEqual(fetch.call_args.args[1].disclosure, "limited")
            (automatic,) = self.store.db.execute(
                "SELECT attempt_id FROM publication_intents WHERE attempt_id<>?", (attempt,)
            ).fetchone()
            self.assertIn("シート名や文字を伏せる（確認なしで取得", attempt_notes(self.store, automatic))
            choose.return_value = None
            self.assertNotEqual(read.main(request), 0)
            self.store.update(SID, {"structure": ("禁止", 0)})
            self.assertNotEqual(read.main(request), 0)
            self.assertEqual(choose.call_count, 2)
            self.assertEqual(fetch.call_count, 2)

    def test_the_persons_sign_in_is_used_only_after_approval_of_each_request(self):
        from unittest.mock import Mock

        from spsheet_core import google

        self.store.update(SID, {"structure": ("許可", 0), "header": ("許可", 0)})
        probe = self.reader.return_value.http_client.fetch_sheet_metadata
        signed_in = self.enterContext(patch.object(google, "signed_in_reader"))
        signed_in.return_value.http_client.fetch_sheet_metadata.return_value = {"properties": {"title": "合成台帳"}}
        extract = self.enterContext(patch.object(execution.structure, "extract", return_value=("{}", 0)))
        ask = self.enterContext(patch.object(execution, "approve_sign_in", return_value=False))

        def failing(status):
            error = RuntimeError("synthetic")
            error.response = Mock(status_code=status)
            return error

        probe.side_effect = failing(403)
        token = execution.access.home() / "inventory" / "token.json"
        token.parent.mkdir(parents=True, exist_ok=True)
        # Nothing to offer without a sign-in that may read spreadsheets.
        complete = dict(client_id="synthetic", client_secret="synthetic", refresh_token="synthetic")
        metadata = json.dumps(complete | {"scopes": ["https://www.googleapis.com/auth/drive.metadata.readonly"]})
        for saved in (None, "{", "[]", "{}", metadata, json.dumps({"scopes": [google.READONLY]})):
            if saved:
                token.write_text(saved, encoding="utf-8")
            self.assertEqual(read.main(self.request), 0)
            ask.assert_not_called()
        token.write_text(json.dumps(complete | {"scopes": [google.READONLY]}), encoding="utf-8")
        probe.side_effect = None
        self.assertEqual(read.main(self.request), 0)
        self.assertIs(extract.call_args.args[0], self.reader.return_value)
        extract.reset_mock()
        for error in (failing(500), TimeoutError()):  # retried by the client; not read a second time
            probe.side_effect = error
            self.assertEqual(read.main(self.request), 1)
        ask.assert_not_called()
        extract.assert_not_called()
        for error in (failing(403), failing(404), FileNotFoundError()):
            probe.side_effect = error
            self.assertEqual(read.main(self.request), 1)  # declined, although the file is set to 許可
        for kind in ("header", "cells"):
            self.assertEqual(read.main(["request", kind, "--id", SID, "--suggest", "A!A1:B1", "--project", "demo"]), 1)
        self.assertEqual(ask.call_count, 5)
        signed_in.assert_not_called()
        extract.assert_not_called()
        ask.return_value = True

        def read_after_replacement(client, *_args, **_kwargs):
            token.write_text("{}", encoding="utf-8")  # another sign-in, or none, during the request
            return "{}", 0

        extract.side_effect = read_after_replacement
        self.assertEqual(read.main(self.request), 0)
        extract.side_effect = None
        token.write_text(json.dumps(complete | {"scopes": [google.READONLY]}), encoding="utf-8")
        self.assertEqual(signed_in.call_count, 1)
        self.assertIs(extract.call_args.args[0], signed_in.return_value)
        self.assertIn("自分のGoogleログイン", self.store.history()[0][3])
        self.assertEqual(self.store.book_title(SID), "合成台帳")
        self.assertEqual(read.main(self.request), 0)
        self.assertEqual(ask.call_count, 7)  # an approval does not carry over

        def revoke(*_args, **_kwargs):
            self.store.update(SID, {"structure": ("禁止", 0)})
            return True

        ask.side_effect = revoke
        signed_in.reset_mock()
        self.assertEqual(read.main(self.request), 1)
        signed_in.assert_not_called()
        self.assertIn("自分のGoogleログイン", self.store.history()[0][3])  # recorded although nothing was shared

    def test_sign_in_dialog_approves_only_with_its_button(self):
        tk_root().destroy()
        for button, expected in (("execute", True), ("decline", False), (None, False)):
            with self.subTest(button=button):

                def drive(root, button=button):
                    if button:
                        find_named(root, button).invoke()
                    else:
                        root.event_generate("<Escape>")

                approved = run_with_driver(
                    drive, lambda: execution.approve_sign_in("demo", SID, kind="structure", reason=STRUCTURE_REASON)
                )
                self.assertIs(approved, expected)

    def test_detail_request_can_limit_full_auto_and_rechecks_revocation(self):
        self.store.update(SID, {"structure": ("許可", 0)}, auto_disclosure="full")
        request = self.request + ["--request-detail", "--reason", "比較条件の確認"]
        decision = dict(disclosure="limited", grant=None)

        def revoke(*args, **kwargs):
            self.store.update(SID, {"structure": ("禁止", 0)})
            return dict(decision, disclosure="full")

        with (
            patch.object(execution, "_choose_structure_disclosure", return_value=decision) as choose,
            patch.object(execution.structure, "extract", return_value=("{}", 0)) as fetch,
        ):
            self.assertEqual(read.main(request), 0)
            self.assertEqual(fetch.call_args.args[1].disclosure, "limited")
            self.assertEqual(self.store.snapshot_policy(SID).auto, "full")
            choose.side_effect = revoke
            self.assertNotEqual(read.main(request), 0)
            fetch.assert_called_once()

    def test_detail_request_stops_on_expiry_during_receiver_review(self):
        from spsheet_auto import server
        from spsheet_core import outcome

        request = {
            "schema": outcome.SCHEMA,
            "request_ref": "R-" + "1" * 32,
            "payload": {"read": "structure", "args": self.request[2:] + ["--request-detail", "--reason", "比較条件"]},
        }
        with patch.object(access.time, "time", return_value=1000) as clock:
            self.store.update(SID, {"structure": ("許可", 1010)})

            def expire(*args, **kwargs):
                self.assertEqual(kwargs["reason"], "比較条件")
                self.assertTrue(kwargs["detail_requested"])
                clock.return_value = 1010
                return dict(disclosure="full", grant=None)

            with patch.object(execution, "_choose_structure_disclosure", side_effect=expire) as choose:
                code, wire = server.dispatch(request)
            choose.assert_called_once()
            self.assertNotEqual(code, 0)
            self.assertEqual(json.loads(wire)["reason"], "policy_changed")
            self.reader.assert_not_called()

        # Verify --reason also passes through server.dispatch for GAS requests.
        gas_request = {
            "schema": outcome.SCHEMA,
            "request_ref": "R-" + "2" * 32,
            "payload": {
                "read": "gas",
                "args": ["--project", "demo", "--id", SID, "--reason", "通知条件を確認するため"],
            },
        }
        with patch.object(execution.gas, "review", return_value=None) as gas_review:
            code, _wire = server.dispatch(gas_request)
        gas_review.assert_called_once()
        self.assertEqual(gas_review.call_args.kwargs["reason"], "通知条件を確認するため")
        self.assertNotEqual(code, 0)

    def test_revoke_structure_while_confirming(self):
        def deny(*_, **__):
            self.store.update(SID, {"structure": ("禁止", 0)})
            return {"disclosure": "limited", "grant": None, "auto_disclosure": None, "title": ""}

        with patch.object(execution, "_choose_structure_disclosure", side_effect=deny):
            self.assertEqual(read.main(self.request), 1)
        self.reader.assert_not_called()

    def test_downgrade_during_fetch_discards_full_output(self):
        self.store.update(SID, {"structure": ("許可", 0)}, auto_disclosure="full")

        def downgrade(_client, args, _reviewed, *, titles):
            self.assertEqual(args.disclosure, "full")
            self.store.update(SID, {}, auto_disclosure="limited")
            return "private-canary", 0

        with patch.object(execution.structure, "extract", side_effect=downgrade) as extract:
            self.assertEqual(read.main(self.request), 1)
            extract.assert_called_once()
        self.assertEqual(self.store.auto_disclosure(SID), "limited")
        self.assertEqual(self.store.history()[0][2], "取得中止")
        self.assertNotIn("private-canary", self.out.getvalue() + self.err.getvalue())
        self.assertFalse(list((self.project / "data").iterdir()))

    def test_local_save_and_revocation_never_publish_a_file_name(self):
        request = ["request", "cells", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]
        with patch.object(execution, "_review_cells", return_value={"ok": False, "status": "保存のみ"}):
            self.assertEqual(read.main(request), 1)
        self.assertEqual(self.store.history()[0][2], "保存のみ")

        def revoke(_args, **_):
            self.store.update(SID, {"cells": ("禁止", 0)})
            return {"ok": True, "release": ({"spreadsheet_id": SID, "cells": []}, "private.json")}

        with patch.object(execution, "_review_cells", side_effect=revoke):
            self.assertEqual(read.main(request), 1)
        self.assertNotIn("private.json", self.out.getvalue() + self.err.getvalue())

    def test_manual_cell_review_offers_one_time_sheet_names_without_changing_settings(self):
        # Manual review defaults to pseudonyms plus tab IDs and offers including the
        # real tab names this time only; the stored settings never change either way.
        request = ["request", "cells", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]
        before = self.store.snapshot_policy(SID)
        with patch.object(execution, "_review_cells", return_value={"ok": False, "status": "見送り"}) as review:
            self.assertEqual(read.main(request), 1)
        review.assert_called_once()
        self.assertTrue(review.call_args.kwargs["sheet_name_choice"])
        self.assertTrue(review.call_args.kwargs["mask_sheet_names"])
        after = self.store.snapshot_policy(SID)
        self.assertEqual(after.auto_preference, before.auto_preference)

    def test_header_outside_registered_range_uses_manual_sheet_name_choice(self):
        self.store.update(SID, {"header": ("許可", 0)}, headers=[(0, 1, 1, 2)])
        props = {"title": "Tab", "sheetType": "GRID", "sheetId": 0, "gridProperties": {"rowCount": 1, "columnCount": 3}}
        self.reader.return_value.http_client.fetch_sheet_metadata.return_value = {
            "spreadsheetId": SID,
            "sheets": [{"properties": props}],
        }
        with patch.object(execution, "_review_cells", return_value={"ok": False, "status": "見送り"}) as review:
            self.assertEqual(
                read.main(["request", "header", "--project", "demo", "--id", SID, "--suggest", "Tab!C1"]), 1
            )
        review.assert_called_once()
        self.assertTrue(review.call_args.kwargs["sheet_name_choice"])
        self.assertEqual(self.store.mode(SID, "header"), "許可")

    def test_registered_header_auto_follows_structure_auto(self):
        # The registered auto range shows the real tab name only when the
        # structure grant is effectively allowed with the full auto range.
        self.store.update(SID, {"header": ("許可", 0)}, headers=[(0, 1, 1, 2)])
        request = ["request", "header", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]
        props = {"title": "Tab", "sheetType": "GRID", "sheetId": 0, "gridProperties": {"rowCount": 1, "columnCount": 2}}
        metadata = {"spreadsheetId": SID, "sheets": [{"properties": props}]}
        values = {
            "spreadsheetId": SID,
            "sheets": [
                {
                    "properties": props,
                    "data": [{"rowData": [{"values": [{"userEnteredValue": {"stringValue": "synthetic-heading"}}]}]}],
                }
            ],
        }
        fetch = self.reader.return_value.http_client.fetch_sheet_metadata
        fetch.side_effect = [metadata, values] * 3
        output = self.project / "shared"
        output.mkdir()
        seen = set()
        for structure, auto, real in (
            (("許可", 0), "full", True),
            (("許可", 0), "limited", False),
            (("確認", 0), "full", False),
        ):
            self.store.update(SID, {"structure": structure}, auto_disclosure=auto)
            self.assertEqual(read.main(request), 0)
            (saved,) = [p for p in output.glob("*.json") if p.name not in seen]
            seen.add(saved.name)
            (cell,) = json.loads(saved.read_text(encoding="utf-8"))["cells"]
            self.assertEqual(cell["sheet_id"], 0)
            if real:
                self.assertEqual(cell["sheet"], "Tab")
            else:
                self.assertNotIn('"Tab"', saved.read_text(encoding="utf-8"))

    def test_search_only_request_publishes_only_the_confirmed_cells(self):
        command = [
            "request",
            "cells",
            "--project",
            "demo",
            "--id",
            SID,
            "--search-suggest",
            "Tab!B2:B10000",
            "完全一致",
            "private-canary",
            "F",
            "--result-format=json",
        ]
        cell = dict(
            sheet="Tab", cell="F8001", source="input", value_type="string", value="confirmed", display_value="confirmed"
        )
        payload = dict(format_version=2, spreadsheet_id=SID, cells=[cell])
        for ok, status in ((False, "declined"), (True, "artifact_released")):
            with (
                self.subTest(status=status),
                patch.object(
                    execution,
                    "_review_cells",
                    return_value={
                        "ok": ok,
                        "status": "見送り",
                        "declined": not ok,
                        "release": (payload, None),
                    },
                ) as review,
            ):
                self.assertEqual(read.main(command), 0 if ok else 1)
                proposal = review.call_args.args[0]
                self.assertEqual(proposal.ranges, ())
                self.assertEqual(proposal.search_suggestions[0].area.last_row, 10000)
                result = self.result(status, "F8001")
                self.assertFalse(result.get("proposed_count"))
                self.assertNotIn("skipped_cells", result)
                self.assertNotIn("denied_cells", result)
                files = list((self.project / "shared").glob("*.json"))
                if ok:
                    (saved,) = files
                    self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["cells"], [cell])
                else:
                    self.assertEqual(files, [])

    def test_dismissing_cell_request_auto_loads_without_sharing(self):
        self.reader.return_value.http_client.fetch_sheet_metadata.return_value = {
            "spreadsheetId": SID,
            "properties": {"title": "合成シート"},
            "sheets": [
                {
                    "data": [{}],
                    "properties": {
                        "sheetId": 0,
                        "title": "Tab",
                        "sheetType": "GRID",
                        "gridProperties": {"rowCount": 5, "columnCount": 3},
                    },
                }
            ],
        }
        # A pre-existing interpreter must not capture the request's entry variables.
        other = tk_root()
        other.withdraw()
        self.addCleanup(other.destroy)
        original = review_cells.CellReview
        observed = []
        errors = []

        def build(root, **kwargs):
            app = original(root, **kwargs)
            close_on_failure(root, errors)

            def dismiss():
                wait_until(root, lambda: bool(app.sheets))
                observed.append((app.id_entry.get(), app.id_entry.instate(["readonly"]), len(app.sheets)))
                app.on_close()

            root.after(25, dismiss)
            return app

        try:
            with patch.object(review_cells, "CellReview", build):
                code = read.main(["request", "cells", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"])
        finally:
            raise_first(errors)
        self.assertEqual(code, 1)
        self.assertEqual(observed, [(SID, True, 1)])
        self.reader.assert_called()
        self.assertEqual(self.store.history()[0][2], "見送り")
        self.assertFalse(list((self.project / "shared").glob("*")))

    def test_structure_choice_never_changes_stored_settings(self):
        # A one-time choice, limited or full, changes neither the stored auto
        # preference nor the mode. Only an explicit future grant does.
        def extract(_client, args, _reviewed, *, titles):
            self.assertEqual(args.disclosure, requested)
            titles[SID] = "合成ブック"
            return "{}", 0

        for requested in ("limited", "full"):
            decision = dict(disclosure=requested, grant=None, auto_disclosure=None, title="合成ブック")
            before = self.store.snapshot_policy(SID).auto_preference
            with (
                self.subTest(requested=requested),
                patch.object(execution, "_choose_structure_disclosure", return_value=decision),
                patch.object(execution.structure, "extract", side_effect=extract) as fetch,
            ):
                self.assertEqual(read.main(self.request), 0)
                fetch.assert_called_once()
                self.assertEqual(self.store.snapshot_policy(SID).auto_preference, before)
                self.assertEqual(self.store.mode(SID, "structure"), "確認")
                self.assertEqual(self.store.book_title(SID), "合成ブック")

    def test_explicit_future_auto_full_is_effective_on_the_next_read(self):
        decision = dict(disclosure="limited", grant=("許可", 0), auto_disclosure="full", title="")
        with (
            patch.object(execution, "_choose_structure_disclosure", return_value=decision),
            patch.object(execution.structure, "extract", return_value=("{}", 0)),
        ):
            self.assertEqual(read.main(self.request), 0)
        self.assertEqual(self.store.mode(SID, "structure"), "許可")
        effective = self.store.auto_disclosure(SID)
        self.assertEqual(effective, "full")
        self.assertEqual(self.store.snapshot_policy(SID).auto, "full")
        with patch.object(execution.structure, "extract", return_value=("{}", 0)) as fetch:
            self.assertEqual(read.main(self.request), 0)
            self.assertEqual(fetch.call_args.args[1].disclosure, effective)

    def test_rejected_structure_read_blocks_the_ai_until_released(self):
        with (
            patch.object(execution, "_choose_structure_disclosure", return_value={"rejected": True}),
            patch.object(execution.structure, "extract") as fetch,
        ):
            self.assertNotEqual(read.main(self.request), 0)
        with (
            patch.object(execution, "_choose_structure_disclosure") as dialog,
            patch.object(execution.structure, "extract") as again,
        ):
            self.assertNotEqual(read.main(self.request), 0)
            dialog.assert_not_called()  # Stopped at admission: the person is not asked again.
        fetch.assert_not_called()
        again.assert_not_called()
        self.assertTrue(self.store.read_vetoed(SID, "structure"))

    def test_rejecting_a_detail_request_withdraws_the_standing_permission(self):
        self.store.update(SID, {"structure": ("許可", 0), "header": ("許可", 0)}, auto_disclosure="full")
        request = self.request + ["--request-detail", "--reason", STRUCTURE_REASON]
        with patch.object(execution, "_choose_structure_disclosure", return_value=None) as dialog:
            self.assertEqual(read.main(request), 1)
        self.assertEqual(dialog.call_args.kwargs["granted"], 0)
        self.assertEqual(self.store.mode(SID, "structure"), "許可")  # Only this request was declined.
        revision = self.store.policy_revision(SID)
        with patch.object(execution, "_choose_structure_disclosure", return_value={"rejected": True}):
            self.assertEqual(read.main(request), 1)
        self.assertGreater(self.store.policy_revision(SID), revision)
        self.assertEqual(self.store.rules(SID), {"structure": ("確認", 0), "header": ("許可", 0)})
        # Releasing the rejection does not bring the permission back.
        [(digest, _)] = self.store.list_vetoes(SID)
        self.assertTrue(self.store.restore_veto(SID, digest))
        with patch.object(execution, "_choose_structure_disclosure", return_value=None) as dialog:
            self.assertEqual(read.main(self.request), 1)
        dialog.assert_called_once()
        self.assertIsNone(dialog.call_args.kwargs["granted"])

    def test_rejection_names_the_permission_it_withdraws(self):
        tk_root().destroy()
        for granted in (None, 0, 4102444800):

            def drive(root):
                with patch("tkinter.messagebox.askyesno", return_value=True) as ask:
                    find_named(root, "reject").invoke()
                self.assertEqual("取り消し" in ask.call_args.args[1], granted is not None)

            with self.subTest(granted=granted):
                decision = run_with_driver(
                    drive,
                    lambda: execution._choose_structure_disclosure(
                        "demo", SID, title="合成台帳", auto_fetch_title=False, auto_level="full", granted=granted
                    ),
                )
                self.assertEqual(decision, {"rejected": True})

    def test_structure_dialog_separates_this_read_and_future_grant(self):
        import tkinter as tk
        from tkinter import ttk

        from spsheet_core import permissions as perm

        tk_root().destroy()

        for name, kwargs, grant_auto in (
            ("plain", dict(allow_manage=True), None),
            ("reason", dict(allow_manage=True, reason=STRUCTURE_REASON), None),
            ("grant", dict(allow_manage=True), "full"),
            ("detail", dict(allow_manage=False, reason="あ" * 200, detail_requested=True), None),
        ):
            with self.subTest(name=name):

                def drive(root):
                    root.update()
                    radios = {w.cget("value"): w for w in widgets(root) if isinstance(w, ttk.Radiobutton)}
                    # The default stays on the masked side, whatever was stored before.
                    self.assertTrue(radios["limited"].instate(["selected"]))
                    self.assertFalse([w for w in widgets(root) if isinstance(w, ttk.Checkbutton)])
                    if name == "detail":
                        # A one-time detail request offers no future setting, and the
                        # whole reason is available however long it is.
                        self.assertNotIn("allow", radios)
                        (reason,) = [w for w in widgets(root) if isinstance(w, tk.Text)]
                        self.assertEqual(reason.get("1.0", "end-1c"), "あ" * 200)
                    else:
                        self.assertIn("allow", radios)
                        if name == "reason":
                            (reason,) = [w for w in widgets(root) if isinstance(w, tk.Text)]
                            self.assertEqual(reason.get("1.0", "end-1c"), STRUCTURE_REASON)
                        else:
                            self.assertFalse([w for w in widgets(root) if isinstance(w, tk.Text)])
                    radios["full"].invoke()
                    root.update()
                    if grant_auto:
                        radios["allow"].invoke()
                        root.update()
                        radios[perm.DISCLOSURE_FULL].invoke()
                        root.update()
                    if name == "reason" and os.environ.get("SPSHEET_CAPTURE_TK") == "1" and os.name == "nt":
                        from tk_screenshot import capture_tk_window

                        radios["limited"].invoke()
                        root.title("spsheet-test-structure-review")
                        capture_tk_window(root, "structure-review.png")
                        radios["full"].invoke()
                    find_named(root, "execute").invoke()

                decision = run_with_driver(
                    drive,
                    lambda: execution._choose_structure_disclosure(
                        "demo", SID, title="合成台帳", auto_fetch_title=False, **kwargs
                    ),
                )
                self.assertEqual(decision["disclosure"], "full")
                if grant_auto:
                    self.assertEqual(decision["grant"][0], "許可")
                    self.assertEqual(decision["auto_disclosure"], "full")
                else:
                    self.assertIsNone(decision["grant"])
                    self.assertIsNone(decision["auto_disclosure"])

    def test_declining_the_structure_dialog_with_input_asks_once_and_returns_nothing(self):
        from tkinter import ttk

        from tk_support import find_named

        tk_root().destroy()

        def drive(root):
            radios = {w.cget("value"): w for w in widgets(root) if isinstance(w, ttk.Radiobutton)}
            radios["allow"].invoke()
            root.update()
            with patch("tkinter.messagebox.askokcancel", return_value=True) as confirm:
                find_named(root, "decline").invoke()
                confirm.assert_called_once()

        decision = run_with_driver(
            drive,
            lambda: execution._choose_structure_disclosure(
                "demo",
                SID,
                title="合成台帳",
                auto_fetch_title=False,
                allow_manage=True,
                reason=STRUCTURE_REASON,
                detail_requested=True,
            ),
        )
        self.assertIsNone(decision)

    def test_concurrent_policy_change_aborts_a_confirmed_full_read(self):
        self.store.update(SID, {}, auto_disclosure="full")

        def downgrade_during_confirm(*_args, **_kwargs):
            self.store.update(SID, {}, auto_disclosure="limited")
            return {"disclosure": "full", "grant": None, "auto_disclosure": None, "title": ""}

        with (
            patch.object(execution, "_choose_structure_disclosure", side_effect=downgrade_during_confirm),
            patch.object(execution.structure, "extract", return_value=("{}", 0)) as extract,
        ):
            self.assertEqual(read.main(self.request), 1)
        extract.assert_not_called()
        self.assertEqual(list((self.project / "data").iterdir()), [])

    def test_deferred_auto_grant_is_not_saved_when_structure_fetch_fails(self):
        decision = dict(disclosure="limited", grant=("許可", 0), auto_disclosure="full", title="")
        with (
            patch.object(execution, "_choose_structure_disclosure", return_value=decision),
            patch.object(execution.structure, "extract", side_effect=RuntimeError("synthetic-api-error")),
        ):
            self.assertEqual(read.main(self.request), 1)
        self.assertEqual(self.store.mode(SID, "structure"), "確認")
        self.assertEqual(self.store.auto_disclosure(SID), "limited")
        self.assertEqual(self.store.snapshot_policy(SID).auto, "limited")

    def test_log_failure_after_save_withholds_success(self):
        self.store.update(SID, {"structure": ("許可", 0)})
        with (
            patch.object(execution.structure, "extract", return_value=("{}", 0)),
            patch.object(access.Store, "log", side_effect=sqlite3.OperationalError("private-detail")),
        ):
            self.assertEqual(read.main(self.request), 3)
        (saved,) = (self.project / "data").iterdir()
        self.assertNotIn(saved.name, self.out.getvalue())
        self.assertNotIn("private-detail", self.err.getvalue())

    def test_header_uses_registered_tab_and_rechecks_before_publication(self):
        self.store.update(SID, {"header": ("許可", 0)}, headers=[(0, 1, 1, 2)])
        request = ["request", "header", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]
        props = {"title": "Tab", "sheetType": "GRID", "sheetId": 0, "gridProperties": {"rowCount": 1, "columnCount": 2}}
        metadata = {"spreadsheetId": SID, "sheets": [{"properties": props}]}
        values = {
            "spreadsheetId": SID,
            "sheets": [
                {
                    "properties": props,
                    "data": [{"rowData": [{"values": [{"userEnteredValue": {"stringValue": "synthetic-heading"}}]}]}],
                }
            ],
        }
        fetch = self.reader.return_value.http_client.fetch_sheet_metadata
        output = self.project / "shared"
        output.mkdir()
        with patch.object(execution, "_review_cells", return_value={"ok": False, "status": "見送り"}) as confirm:
            fetch.return_value = metadata
            self.assertEqual(read.main(request + ["--suggest", "Tab!C1"]), 1)
            confirm.assert_called_once()
            fetch.assert_called_once()
            fetch.side_effect = [metadata, {"spreadsheetId": SID, "sheets": [{"properties": dict(props, sheetId=9)}]}]
            self.assertEqual(read.main(request), 1)
            self.assertEqual(list(output.iterdir()), [])

            def revoke(book, params):
                if "ranges" in params:
                    self.store.update(SID, {}, headers=[])
                    return values
                return metadata

            fetch.side_effect = revoke
            self.assertEqual(read.main(request), 1)
            self.assertEqual(list(output.iterdir()), [])
            self.store.update(SID, {}, headers=[(0, 1, 1, 2)])
            fetch.side_effect = [metadata, values]
            self.assertEqual(read.main(request), 0)
            (saved,) = output.iterdir()
            self.assertIn("synthetic-heading", saved.read_text(encoding="utf-8"))
            self.assertIn(saved.name, self.out.getvalue())
            self.assertNotIn("synthetic-heading", self.out.getvalue() + self.err.getvalue())
            confirm.assert_called_once()

    def test_overlapping_header_ranges_are_deduplicated_for_merge(self):
        self.store.update(SID, {"header": ("許可", 0)}, headers=[(0, 1, 1, 3)])
        props = {"title": "Tab", "sheetType": "GRID", "sheetId": 0, "gridProperties": {"rowCount": 1, "columnCount": 3}}
        metadata = {"spreadsheetId": SID, "sheets": [{"properties": props}]}
        ab = {
            "spreadsheetId": SID,
            "sheets": [
                {
                    "properties": props,
                    "data": [
                        {
                            "rowData": [
                                {
                                    "values": [
                                        {"userEnteredValue": {"stringValue": "h1"}},
                                        {"userEnteredValue": {"stringValue": "h2"}},
                                    ]
                                }
                            ]
                        }
                    ],
                }
            ],
        }
        bc = {
            "spreadsheetId": SID,
            "sheets": [
                {
                    "properties": props,
                    "data": [
                        {
                            "startColumn": 1,
                            "rowData": [
                                {
                                    "values": [
                                        {"userEnteredValue": {"stringValue": "h2"}},
                                        {"userEnteredValue": {"stringValue": "h3"}},
                                    ]
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        fetch = self.reader.return_value.http_client.fetch_sheet_metadata
        fetch.side_effect = [metadata, ab, bc]
        output = self.project / "shared"
        output.mkdir()
        with patch.object(access.Store, "headers", autospec=True, side_effect=access.Store.headers) as headers:
            code = read.main(
                [
                    "request",
                    "header",
                    "--project",
                    "demo",
                    "--id",
                    SID,
                    "--suggest",
                    "Tab!A1:B1",
                    "--suggest",
                    "Tab!B1:C1",
                ]
            )
        # Policy snapshot, initial check, one per fetch, final check.
        self.assertEqual(headers.call_count, 5)
        self.assertEqual(code, 0)
        (saved,) = output.iterdir()
        data = json.loads(saved.read_text(encoding="utf-8"))
        self.assertEqual([c["cell"] for c in data["cells"]], ["A1", "B1", "C1"])
