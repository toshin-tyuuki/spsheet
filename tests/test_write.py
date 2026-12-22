import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import as_person  # noqa: F401
from spsheet_core import access
from spsheet_get import compact
from spsheet_write import cli
from spsheet_write.changes import ChangePlan, selected_plan

SID = "abcdefghijklmnopqrstuv"
PLAN = ChangePlan(
    SID,
    "予算の確認",
    {"明細": 0},
    [
        dict(op="add", sheet="部門別", rows=1000, cols=26),
        dict(
            op="pivot",
            sheet="部門別",
            source="明細",
            area="B3:G",
            groups=["B", "D"],
            metrics=[["SUM", "G", "金額"], ["COUNTA", "C", "件数"]],
        ),
    ],
)


def pivot_plan(**change):
    return replace(PLAN, changes=[PLAN.changes[0], {**PLAN.changes[1], **change}])


def metadata(comments_view_mode="COMMENTS_VIEW_MODE_OMITTED"):
    return {
        "spreadsheetId": SID,
        "properties": {"title": "合成データ"},
        "commentsViewMode": comments_view_mode,
        "sheets": [
            {
                "properties": {
                    "sheetId": 0,
                    "sheetType": "GRID",
                    "title": "明細",
                    "gridProperties": {"rowCount": 100, "columnCount": 7},
                }
            }
        ],
    }


class WriteTest(unittest.TestCase):
    def test_backup_is_grouped_and_hidden_before_original_changes(self):
        from spsheet_write.changes import approval_groups, default_choices
        from spsheet_write.engine import classify, fingerprint

        copy = dict(op="duplicate", source="明細", sheet="_BACKUP_明細", hidden=True, group="保全")
        plan = replace(
            PLAN,
            changes=[
                copy,
                dict(op="rename", sheet="明細", title="新明細", group="保全"),
                dict(op="add", sheet="別表", rows=2, cols=2),
            ],
        )
        groups = approval_groups(plan)
        chosen = selected_plan(plan, groups, [True, False])
        self.assertEqual(chosen.changes, plan.changes[:2])
        self.assertEqual(
            default_choices(replace(PLAN, changes=[copy, dict(op="delete", sheet="明細", group="保全")]), [groups[0]]),
            [False],
        )
        only = replace(PLAN, changes=[copy])
        self.assertEqual(classify(only, set()), ({"create"}, True))
        self.assertEqual(
            fingerprint(only),
            fingerprint(replace(only, tabs={"sheet_id:0": 0}, changes=[dict(copy, source="sheet_id:0")])),
        )
        self.assertNotEqual(fingerprint(only), fingerprint(replace(only, tabs={"明細": 1})))
        review = cli.target(self.http, chosen, allocations={"_BACKUP_明細": 7})
        self.assertIn("非表示", review.batch.lines[0])
        cli.apply_once(self.http, chosen, review)
        duplicate, hide, rename = self.http.batch_update.call_args.args[1]["requests"]
        self.assertEqual(
            duplicate["duplicateSheet"],
            dict(sourceSheetId=0, newSheetId=7, newSheetName="_BACKUP_明細", insertSheetIndex=1),
        )
        self.assertEqual(
            hide["updateSheetProperties"], {"fields": "hidden", "properties": {"sheetId": 7, "hidden": True}}
        )
        self.assertEqual(rename["updateSheetProperties"]["properties"]["sheetId"], 0)

    def test_pivot_update_source_spelling_does_not_change_the_fingerprint(self):
        from spsheet_write.engine import fingerprint

        update = dict(op="pivotUpdate", sheet="集計", range="A1", source="明細", area="B3:G", groups=["B"])
        update["metrics"] = [["SUM", "G", "金額"]]
        by_name = replace(PLAN, tabs={"明細": 0, "集計": 1}, changes=[update])
        by_id = replace(by_name, tabs={"sheet_id:0": 0, "集計": 1}, changes=[dict(update, source="sheet_id:0")])
        self.assertEqual(fingerprint(by_name), fingerprint(by_id))

    def test_tab_placement_uses_live_indices_and_prior_insertions(self):
        meta = metadata()
        meta["sheets"].insert(
            0, {"properties": dict(meta["sheets"][0]["properties"], sheetId=3, index=1, title="末尾")}
        )
        self.http.fetch_sheet_metadata.side_effect = lambda *a, **k: meta
        add = dict(op="add", sheet="先頭", position="first", rows=1, cols=1)
        copy = dict(op="duplicate", sheet="複製", source="明細", position={"after": 0})
        plan = replace(
            PLAN, tabs={"明細": 0, "末尾": 3}, changes=[add, copy, dict(add, sheet="追加", position={"before": 3})]
        )
        review = cli.target(self.http, plan)
        first, second, show, third = review.batch.requests
        self.assertEqual(first["addSheet"]["properties"]["index"], 0)
        self.assertEqual(second["duplicateSheet"]["insertSheetIndex"], 2)
        self.assertFalse(show["updateSheetProperties"]["properties"]["hidden"])
        self.assertEqual(third["addSheet"]["properties"]["index"], 3)
        for bad in (
            dict(copy, source="不明"),
            dict(copy, hidden=1),
            dict(copy, position={"after": False}),
            dict(add, position={"before": 99}),
            dict(copy, sheet="明細"),
        ):
            with self.subTest(bad=bad), self.assertRaises(cli.ReviewError):
                replace(plan, changes=[bad])
        meta["sheets"][0]["properties"]["index"] = 0
        meta["sheets"][1]["properties"]["index"] = 1
        with self.assertRaises(cli.ReviewError):
            cli.apply_once(self.http, plan, review)
        self.http.batch_update.assert_not_called()

    def test_tab_properties_use_narrow_masks_and_preserve_a_visible_tab(self):
        from spsheet_write.changes import compile_changes
        from spsheet_write.engine import classify

        meta = metadata()
        meta["sheets"].append(
            {"properties": dict(meta["sheets"][0]["properties"], sheetId=4, title="補助", hidden=True)}
        )
        hide = dict(op="visibility", sheet="sheet_id:0", hidden=True)
        show = dict(op="visibility", sheet="補助", hidden=False)
        color = dict(op="tabColor", sheet="補助", color="#ff0000")
        plan = ChangePlan(SID, "整理", {"sheet_id:0": 0, "補助": 4}, [show, hide, color])
        batch = compile_changes(plan, meta)
        self.assertEqual(
            [r["updateSheetProperties"] for r in batch.requests],
            [
                {"fields": "hidden", "properties": {"sheetId": 4, "hidden": False}},
                {"fields": "hidden", "properties": {"sheetId": 0, "hidden": True}},
                {
                    "fields": "tabColorStyle",
                    "properties": {"sheetId": 4, "tabColorStyle": {"rgbColor": {"red": 1, "green": 0, "blue": 0}}},
                },
            ],
        )
        self.assertIn("非表示", batch.lines[1])
        self.assertIn("#ff0000", batch.lines[2])
        for item in (show, color):
            self.assertEqual(classify(replace(plan, changes=[item]), set()), ({"edit"}, True))
        clear = compile_changes(replace(plan, changes=[dict(color, color=None)]), meta)
        self.assertEqual(
            clear.requests, [{"updateSheetProperties": {"fields": "tabColorStyle", "properties": {"sheetId": 4}}}]
        )
        for changes in ([hide], [hide, show], [dict(show, hidden=1)], [dict(color, color="red")]):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                compile_changes(replace(plan, changes=changes), meta)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "proposal.json"
        self.http = Mock()
        self.http.fetch_sheet_metadata.side_effect = lambda *a, **k: metadata()

    def test_review_search_paginates_at_100_without_dropping_matches(self):
        lines = [f"行 {i:03d}　旧{i} → 新{i}" for i in range(205)]
        first, start, total, pages, page = cli.review_page(lines)
        self.assertEqual((len(first), start, total, pages, page), (100, 0, 205, 3, 0))
        last, start, total, pages, page = cli.review_page(lines, page=2)
        self.assertEqual((len(last), start, total, pages, page), (5, 200, 205, 3, 2))
        matched, start, total, pages, page = cli.review_page(lines, "行 104", page=9)
        self.assertEqual((matched, start, total, pages, page), ([lines[104]], 0, 1, 1, 0))

    def test_read_exports_tab_id(self):
        meta = metadata()
        meta["sheets"][0]["properties"]["sheetId"] = 137
        doc = compact.to_v2({"spreadsheets": [meta]})
        self.assertEqual(doc["spreadsheets"][0]["sheets"][0]["sheet_id"], 137)

    @patch("spsheet_core.google.writer")
    def test_plan_and_preview_are_offline(self, writer):
        with redirect_stdout(io.StringIO()):
            draft = self.file.with_name("draft.json")
            PLAN.save(draft)
            cli.main(["plan", "--changes", str(draft), "-o", str(self.file)])
        with patch.object(cli, "review") as review:
            cli.main(["review", str(self.file)])
            review.assert_called_once_with(PLAN, None, project=None)
        writer.assert_not_called()
        with self.assertRaises(FileExistsError):
            PLAN.save(self.file)

    def test_retired_pivot_arguments_and_file_cannot_send(self):
        with patch.object(cli, "send") as send, redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(
                    [
                        "plan",
                        "--id",
                        SID,
                        "--source-id",
                        "0",
                        "--source",
                        "明細",
                        "--range",
                        "B3:G",
                        "--title",
                        "部門別",
                        "--purpose",
                        "予算の確認",
                        "--group",
                        "B",
                        "--metric",
                        "SUM",
                        "G",
                        "金額",
                        "-o",
                        str(self.file),
                        "--send",
                    ]
                )
            self.assertFalse(self.file.exists())
            self.file.write_text(
                json.dumps(
                    dict(
                        spreadsheet_id=SID,
                        source_id=0,
                        source="明細",
                        area="B3:G",
                        title="部門別",
                        purpose="予算の確認",
                        groups=["B"],
                        metrics=[["SUM", "G", "金額"]],
                    )
                )
            )
            with self.assertRaises(cli.ReviewError):
                cli.load_plan(self.file)
            send.assert_not_called()

    def test_untrusted_proposal(self):
        for change in (
            dict(groups=["A"]),
            dict(area="A5:B5"),
            dict(area="A1:ZZZ0"),
            dict(sheet="明細"),
            dict(metrics=[["FORMULA", "D", "集計"]]),
            dict(groups=["B", "B"]),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                pivot_plan(**change)
        PLAN.save(self.file)
        data = json.loads(self.file.read_bytes())
        data["requests"] = []
        self.file.write_text(json.dumps(data))
        with (
            patch("spsheet_core.google.writer") as writer,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            cli.main(["apply", str(self.file)])
        writer.assert_not_called()

    def test_only_new_tab_receives_pivot(self):
        reviewed = cli.target(self.http, PLAN)
        gid = cli.apply_once(self.http, PLAN, reviewed)
        self.http.batch_update.assert_called_once()
        sid, batch = self.http.batch_update.call_args.args
        self.assertEqual(sid, SID)
        add, update = batch["requests"]
        self.assertEqual(
            add,
            {
                "addSheet": {
                    "properties": {
                        "sheetId": gid,
                        "title": "部門別",
                        "gridProperties": {"rowCount": 1000, "columnCount": 26},
                    }
                }
            },
        )
        cells = update["updateCells"]
        self.assertEqual(cells["start"]["sheetId"], gid)
        self.assertEqual(cells["fields"], "pivotTable")
        pivot = cells["rows"][0]["values"][0]["pivotTable"]
        self.assertEqual(pivot["source"], dict(sheetId=0, startRowIndex=2, startColumnIndex=1, endColumnIndex=7))
        self.assertEqual([r["sourceColumnOffset"] for r in pivot["rows"]], [0, 2])
        self.assertEqual([v["sourceColumnOffset"] for v in pivot["values"]], [5, 1])
        self.assertEqual(self.http.fetch_sheet_metadata.call_count, 2)
        self.assertNotIn("rowData", self.http.fetch_sheet_metadata.call_args.kwargs["params"]["fields"])

    def test_pivot_id_collision_is_rejected_and_allocation_frozen(self):
        meta = metadata()
        meta["sheets"].append(
            {
                "properties": {
                    "sheetId": 1,
                    "sheetType": "GRID",
                    "title": "既存",
                    "gridProperties": {"rowCount": 10, "columnCount": 3},
                }
            }
        )
        # setUp installs a side_effect, which takes precedence over return_value in Mock.
        self.http.fetch_sheet_metadata.side_effect = None
        self.http.fetch_sheet_metadata.return_value = meta
        with self.assertRaises(cli.ReviewError):
            cli.target(self.http, PLAN, allocations={"部門別": 1})
        reviewed = cli.target(self.http, PLAN, allocations={"部門別": 2})
        cli.apply_once(self.http, PLAN, reviewed)
        update = self.http.batch_update.call_args.args[1]["requests"][0]["addSheet"]
        self.assertEqual(update["properties"]["sheetId"], 2)

    def test_named_range_review_rows_keep_source_ids_through_partial_apply(self):
        from spsheet_write.changes import approval_groups

        meta = metadata()
        meta["namedRanges"] = [
            {
                "namedRangeId": key,
                "name": name,
                "range": {
                    "sheetId": 0,
                    "startRowIndex": 0,
                    "endRowIndex": 1,
                    "startColumnIndex": index,
                    "endColumnIndex": index + 1,
                },
            }
            for index, (key, name) in enumerate((("first", "One"), ("second", "Two"), ("third", "Three")))
        ]
        cases = [
            [
                dict(op="redefine", sheet="明細", id="first", name="One", range="A2:B3", group="a"),
                dict(op="unname", sheet="明細", id="second", name="Two", group="b"),
                dict(op="redefine", sheet="明細", id="third", name="Three", range="C2:D3", group="c"),
            ],
            [
                dict(op="unname", sheet="明細", id="second", name="Two", group="b"),
                dict(op="redefine", sheet="明細", id="first", name="One", range="A2:B3", group="a"),
            ],
        ]
        for changes in cases:
            with self.subTest(changes=[item["op"] for item in changes]):
                self.http.fetch_sheet_metadata.side_effect = None
                self.http.fetch_sheet_metadata.return_value = meta
                proposal = ChangePlan(SID, "名前付き範囲を整理する", {"明細": 0}, changes)
                groups = approval_groups(proposal)
                selected = selected_plan(proposal, groups, [False, True, True][: len(groups)])
                reviewed = cli.target(self.http, selected)
                operation_rows = [row for row in reviewed.ticket.render_model if row.role == "operation"]
                detail_rows = [row for row in reviewed.ticket.render_model if row.text.startswith("    変更前")]
                expected_ids = list(selected._op_ids)
                self.assertEqual([row.op_id for row in operation_rows], expected_ids)
                self.assertEqual([row.op_id for row in detail_rows], expected_ids)
                self.assertEqual([row.role for row in operation_rows], ["operation"] * len(expected_ids))
                expected_tags = {
                    original_id: ("danger" if changes[original_id]["op"] == "unname" else "heading")
                    for original_id in expected_ids
                }
                self.assertEqual({row.op_id: row.tag for row in operation_rows}, expected_tags)
                self.assertEqual(
                    {row.op_id: row.tag for row in detail_rows},
                    {key: ("danger" if value == "danger" else "") for key, value in expected_tags.items()},
                )
                cli.apply_once(self.http, selected, reviewed)
                requests = self.http.batch_update.call_args.args[1]["requests"]
                expected_requests = [
                    {"deleteNamedRange": {"namedRangeId": changes[i]["id"]}}
                    if changes[i]["op"] == "unname"
                    else {
                        "updateNamedRange": {
                            "namedRange": {
                                "namedRangeId": changes[i]["id"],
                                "range": {
                                    "sheetId": 0,
                                    "startRowIndex": 1,
                                    "endRowIndex": 3,
                                    "startColumnIndex": 2 if changes[i]["id"] == "third" else 0,
                                    "endColumnIndex": 4 if changes[i]["id"] == "third" else 2,
                                },
                            },
                            "fields": "range",
                        }
                    }
                    for i in expected_ids
                ]
                self.assertEqual(requests, expected_requests)

    def test_timeout_does_not_retry_or_reload_plan(self):
        PLAN.save(self.file)
        reviewed_plan = cli.load_plan(self.file)
        self.file.write_text("{}", encoding="utf-8")
        self.http.batch_update.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            cli.apply_once(self.http, reviewed_plan, cli.target(self.http, reviewed_plan))
        self.http.batch_update.assert_called_once()

    def test_bounded_source(self):
        plan = pivot_plan(area="B3:G100")
        source = cli.target(self.http, plan).batch.requests[1]["updateCells"]["rows"][0]["values"][0]["pivotTable"][
            "source"
        ]
        self.assertEqual(source["endRowIndex"], 100)
        with self.assertRaises(cli.ReviewError):
            cli.target(self.http, pivot_plan(area="B3:G101"))

    def test_conflicts(self):
        reviewed = cli.target(self.http, PLAN)
        for change in (
            dict(title="別名"),
            dict(sheetId=3),
            dict(title="部門別"),
            dict(gridProperties=dict(rowCount=99, columnCount=7)),
        ):
            meta = metadata()
            meta["sheets"][0]["properties"].update(change)
            self.http.fetch_sheet_metadata.side_effect = None
            self.http.fetch_sheet_metadata.return_value = meta
            with self.assertRaises(cli.ReviewError):
                cli.apply_once(self.http, PLAN, reviewed)
        self.http.batch_update.assert_not_called()

    @patch("spsheet_write.cli.choose_plan", return_value="")
    @patch("spsheet_core.google.writer")
    def test_picker_cancel_never_connects(self, writer, picker):
        self.assertEqual(cli.main(["apply"]), 1)
        writer.assert_not_called()

    def test_shared_key_clients(self):
        from spsheet_core import google

        with patch("gspread.service_account") as auth:
            http = google.writer()
            self.assertEqual(auth.call_args.kwargs, {"scopes": [google.EDIT]})
            http.set_timeout.assert_called_once_with(google.TIMEOUT)
            google.reader()
            self.assertEqual(auth.call_args.kwargs, {"scopes": [google.READONLY], "http_client": google.RetryingReader})

    def test_a_saved_sign_in_is_never_the_default_account(self):
        from google.auth.exceptions import RefreshError, TransportError
        from spsheet_core import google, outcome

        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(access, "home", return_value=home))
        token = home / "inventory" / "token.json"
        token.parent.mkdir()
        scopes = ["https://www.googleapis.com/auth/drive.metadata.readonly", google.READONLY]
        saved = dict(client_id="synthetic", client_secret="synthetic", refresh_token="synthetic", scopes=scopes)
        token.write_text(json.dumps(saved), encoding="utf-8")
        with patch("gspread.service_account") as service:
            google.reader()
            google.writer()
            self.assertEqual(service.call_count, 2)
            http = google.signed_in_reader(google.inventory_sign_in()).http_client
            self.assertEqual((http.auth.refresh_token, http.auth.scopes), ("synthetic", [google.READONLY]))
            self.assertEqual(service.call_count, 2)
        for broken in (dict(scopes=google.READONLY), dict(scopes={google.READONLY: 1}), dict(refresh_token=None)):
            token.write_text(json.dumps(saved | broken), encoding="utf-8")
            self.assertIsNone(google.inventory_sign_in())
        self.assertEqual(outcome.reason_for(RefreshError("synthetic")), "google_auth")
        self.assertEqual(outcome.reason_for(TransportError("synthetic")), "connection")

    def test_reader_retries_only_transient_errors(self):
        from gspread.exceptions import APIError
        from spsheet_core import google

        def error(code):
            response = Mock(status_code=code)
            response.json.return_value = {"error": {"code": code, "message": "synthetic", "status": "X"}}
            return APIError(response)

        reader = google.RetryingReader.__new__(google.RetryingReader)
        reader.sleep = Mock()
        with patch.object(google.HTTPClient, "request", side_effect=[error(429), error(500), "ok"]) as send:
            self.assertEqual(reader.request("get", "u"), "ok")
            self.assertEqual(send.call_count, 3)
        # Non-JSON 502 sets APIError.code = -1 in gspread; retry must inspect response.status_code.
        html_502 = Mock(status_code=502, text="<html>502 Bad Gateway</html>")
        html_502.json.side_effect = ValueError("not json")
        with patch.object(google.HTTPClient, "request", side_effect=[APIError(html_502), "ok"]) as send:
            self.assertEqual(reader.request("get", "u"), "ok")
            self.assertEqual(send.call_count, 2)
        waits = [call.args[0] for call in reader.sleep.call_args_list]
        self.assertTrue(2 <= waits[0] < 3 and 4 <= waits[1] < 5)
        for code in (503, 403):
            with self.subTest(code=code), patch.object(google.HTTPClient, "request", side_effect=error(code)) as send:
                with self.assertRaises(APIError):
                    reader.request("get", "u")
                send.assert_called_once()
        reader.sleep.reset_mock()
        with patch.object(google.HTTPClient, "request", side_effect=error(429)) as send, self.assertRaises(APIError):
            reader.request("get", "u")
        self.assertEqual(send.call_count, google.RETRIES + 1)
        self.assertLessEqual(max(call.args[0] for call in reader.sleep.call_args_list), google.MAX_WAIT)
