import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from spsheet_write import changes, cli, sheet_review
from spsheet_write.changes import ChangePlan, ReviewError, compile_changes, describe, load_plan, selected_plan
from test_write import SID, metadata


def plan(*changes):
    return ChangePlan(SID, "入力フォームの準備", {"明細": 0}, list(changes))


def op(action, sheet="明細", **args):
    return dict(op=action, sheet=sheet, **args)


ADD = op("add", "入力", rows=100, cols=10)
WRITE = op("write", range="B2:C3", values=[["=文字", {"formula": "=B2"}], [False, None]])


def existing(number):
    return {
        "spreadsheetId": SID,
        "commentsViewMode": "COMMENTS_VIEW_MODE_INCLUDED",
        "sheets": [
            {
                "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                "data": [
                    {
                        "startRow": 1,
                        "startColumn": 1,
                        "rowData": [
                            {
                                "values": [
                                    {"userEnteredValue": {"numberValue": number}},
                                    {"userEnteredValue": {"formulaValue": "=B1"}},
                                ]
                            }
                        ],
                    }
                ],
            }
        ],
    }


class RemovalObserveTest(unittest.TestCase):
    def test_whole_book_pivot_scan_falls_back_to_one_read_per_tab(self):
        from spsheet_write.changes import INCLUDED, REMOVAL_FIELDS, observe

        pivot = {"pivotTable": {"source": {"sheetId": 0}}}
        calls = []

        def fetch(spreadsheet_id, params):
            calls.append(params)
            if params["fields"] == REMOVAL_FIELDS:
                raise TimeoutError
            if "ranges" in params:
                self.assertEqual(params["ranges"], "'明細'")
                return {
                    "spreadsheetId": SID,
                    "sheets": [
                        {
                            "properties": {"sheetId": 0, "title": "明細"},
                            "data": [{"rowData": [{"values": [{}, pivot]}]}],
                        }
                    ],
                }
            self.assertNotIn("rowData", params["fields"])
            return metadata(INCLUDED)

        http = Mock()
        http.fetch_sheet_metadata.side_effect = fetch
        result = observe(http, SID, removing=True)
        self.assertEqual(len(calls), 3)
        self.assertEqual(result["sheets"][0]["data"][0]["rowData"][0]["values"][1], pivot)

        def renamed(spreadsheet_id, params):
            if params["fields"] == REMOVAL_FIELDS:
                raise TimeoutError
            if "ranges" in params:
                return {"spreadsheetId": SID, "sheets": [{"properties": {"sheetId": 9, "title": "明細"}}]}
            return metadata(INCLUDED)

        http.fetch_sheet_metadata.side_effect = renamed
        with self.assertRaises(ReviewError):
            observe(http, SID, removing=True)
        http.fetch_sheet_metadata.side_effect = ValueError("not a size failure")
        with self.assertRaises(ValueError):
            observe(http, SID, removing=True)


class ChangesTest(unittest.TestCase):
    def test_a_formula_may_be_laid_out_over_several_lines(self):
        formula = "=LET(\n\tx, A1,\n\tx*2\n)"
        for change in (
            op("write", range="B2", values=[[{"formula": formula}]]),
            op("conditional", range="A1:A2", formula=formula, style={"bold": True}),
            op("validation", range="A1:A2", type="CUSTOM_FORMULA", values=[formula]),
        ):
            with self.subTest(change["op"]):
                batch = compile_changes(plan(change), metadata())
                self.assertIn(json.dumps(formula), json.dumps(batch.requests))
                self.assertFalse(any("\n" in line for line in batch.lines))
        for bad in ("=A1\r\n", "=A1\u200b", "=\u202eA1"):
            with self.subTest(bad), self.assertRaises(ReviewError):
                plan(op("write", range="B2", values=[[{"formula": bad}]]))

    @staticmethod
    def pivot_metadata(source):
        meta = metadata("COMMENTS_VIEW_MODE_INCLUDED")
        meta["sheets"].append(
            {
                "properties": {
                    "sheetId": 7,
                    "title": "集計",
                    "sheetType": "GRID",
                    "gridProperties": {"rowCount": 10, "columnCount": 5},
                },
                "data": [
                    {"startRow": 2, "startColumn": 1, "rowData": [{"values": [{}, {"pivotTable": {"source": source}}]}]}
                ],
            }
        )
        return meta

    def test_unrestorable_overwrite_adds_a_review_warning(self):
        from spsheet_write.changes import review_rows

        proposal = plan(op("write", range="A1", values=[[1]]))
        batch = compile_changes(proposal, metadata())

        def warnings(number):
            previous = {(0, 0, 0): {"userEnteredValue": {"numberValue": number}}}
            return {
                row.text for row in review_rows(proposal, batch, previous) if row.role == "note" and row.tag == "warn"
            }

        self.assertLess(warnings(2**53 - 1), warnings(2**53))

    def test_pivot_reference_intersections_and_unknown_sources(self):
        from spsheet_write.changes import validate_destructive_structure

        source = {"startRowIndex": 1, "endRowIndex": 3, "startColumnIndex": 2, "endColumnIndex": 4}
        meta = self.pivot_metadata(source)
        for axis, first in (("ROWS", 2), ("COLUMNS", 3)):
            for start in (first - 1, first, first + 1, first + 2):
                proposal = plan(op("remove", axis=axis, start=start, count=1))
                impacts = []
                validate_destructive_structure(meta, compile_changes(proposal, meta), impacts=impacts)
                self.assertEqual(bool(impacts), first <= start < first + 2)
                if impacts:
                    self.assertIn('"集計"!C3', impacts[0][1])
                    self.assertIn('"明細"!C2:D3', impacts[0][1])
        for source in ({}, {"sheetId": 0, "startRowIndex": 1}, {"sheetId": 7}):
            meta = self.pivot_metadata(source)
            impacts = []
            validate_destructive_structure(meta, compile_changes(plan(op("delete")), meta), impacts=impacts)
            self.assertEqual(bool(impacts), source.get("sheetId") != 7)
        for source in (
            None,
            {"sheetId": False},
            {"sheetId": 99},
            {"endRowIndex": 101},
            {"startColumnIndex": 2, "endColumnIndex": 2},
        ):
            http = Mock()
            http.fetch_sheet_metadata.return_value = self.pivot_metadata(source)
            with self.subTest(source=source), self.assertRaises(ReviewError) as stopped:
                cli.target(http, plan(op("delete")))
            self.assertEqual(stopped.exception.reason, "manual_review_required")
            http.batch_update.assert_not_called()

    def test_only_exact_human_impact_approval_can_send(self):
        from dataclasses import replace

        from test_sheets_contract import grid

        proposal = plan(op("remove", axis="ROWS", start=2, count=1))
        meta = self.pivot_metadata({"sheetId": 0})
        meta["namedRanges"] = [{"name": "Sales", "range": {"sheetId": 0}}]
        data = grid(1)
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [meta, data, meta, data]
        reviewed = cli.target(http, proposal)
        ticket = reviewed.ticket
        self.assertEqual(len(ticket.impacts), 2)
        for origin, approval in (("human", None), ("policy", ticket), ("human", replace(ticket))):
            with self.assertRaises(ReviewError) as stopped:
                cli.apply_once(http, proposal, reviewed, approval_origin=origin, impact_ticket=approval)
            self.assertEqual(stopped.exception.reason, "manual_review_required")
        self.assertEqual(http.fetch_sheet_metadata.call_count, 2)
        http.batch_update.assert_not_called()
        cli.apply_once(http, proposal, reviewed, impact_ticket=ticket)
        http.batch_update.assert_called_once_with(SID, json.loads(ticket.payload))

    def test_pivot_added_moved_or_changed_before_send(self):
        from test_sheets_contract import grid

        proposal = plan(op("remove", axis="ROWS", start=2, count=1))
        for initial, final in (({"startRowIndex": 2}, {}), ({}, {"startColumnIndex": 1}), ({}, {})):
            first, second = self.pivot_metadata(initial), self.pivot_metadata(final)
            if initial == final:
                second["sheets"][1]["data"][0]["startRow"] += 1
            http = Mock()
            http.fetch_sheet_metadata.side_effect = [first, grid(1), second, grid(1)]
            reviewed = cli.target(http, proposal)
            before_send = Mock()
            with self.assertRaises(ReviewError) as stopped:
                cli.apply_once(
                    http,
                    proposal,
                    reviewed,
                    before_send=before_send,
                    impact_ticket=reviewed.ticket if reviewed.ticket.impacts else None,
                )
            self.assertEqual(stopped.exception.reason, "observation_changed")
            before_send.assert_not_called()
            http.batch_update.assert_not_called()

    def test_known_cell_and_comment_impacts_do_not_hide_unknowns(self):
        from test_sheets_contract import grid

        proposal = plan(op("remove", axis="ROWS", start=2, count=1))
        meta = metadata("COMMENTS_VIEW_MODE_INCLUDED")
        meta["sheets"][0]["commentAnchors"] = [{"range": {"startRowIndex": 1, "endRowIndex": 2}}]
        data = grid(1)
        tab = data["sheets"][0]
        tab["commentAnchors"] = meta["sheets"][0]["commentAnchors"]
        tab["data"][0]["rowData"] = [{"values": [{"dataValidation": {"condition": {"type": "BOOLEAN"}}}]}]
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [meta, data, meta, data]
        reviewed = cli.target(http, proposal)
        self.assertEqual(len(reviewed.ticket.impacts), 2)
        tab["commentAnchors"] = [{"range": {"startRowIndex": 1, "endRowIndex": 3}}]
        with self.assertRaises(ReviewError):
            cli.apply_once(http, proposal, reviewed, impact_ticket=reviewed.ticket)
        http.batch_update.assert_not_called()

    def test_offline_pipeline(self):
        proposal = plan(ADD, op("write", "入力", range="A1", values=[["項目"]]))
        with tempfile.TemporaryDirectory() as folder, patch("spsheet_core.google.writer") as writer:
            draft = Path(folder) / "draft.json"
            dest = Path(folder) / "out.json"
            draft.write_bytes(json.dumps(vars(proposal)).encode())
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["plan", "--changes", str(draft), "-o", str(dest)]), 0)
            handoff = output.getvalue()
            self.assertIn(str(dest.resolve()), handoff)
            # Two operations, none destructive, whatever the wording around the numbers.
            self.assertIn(["2", "0"], [re.findall(r"\d+", line) for line in handoff.splitlines()])
            self.assertIn("uv run --locked --no-sync spsheet-write apply", handoff)
            self.assertNotIn("項目", handoff)
            self.assertEqual(load_plan(dest), proposal)
            writer.assert_not_called()

    def test_plan_parser_accepts_bom_and_rejects_malformed_or_oversized_input(self):
        from spsheet_write import changes

        proposal = plan(ADD)
        body = json.dumps(vars(proposal), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertEqual(changes.parse_plan(b"\xef\xbb\xbf" + body), proposal)
        malformed = {
            "duplicate_top": body[:-1] + b',"purpose":"duplicate"}',
            "duplicate_nested": body.replace(b'"op":"add"', b'"op":"add","op":"add"', 1),
            "invalid_utf8": body.replace(b'"purpose":"', b'"purpose":"\xff', 1),
        }
        for name, raw in malformed.items():
            with self.subTest(case=name), self.assertRaises(ReviewError) as caught:
                changes.parse_plan(raw)
            self.assertEqual(caught.exception.reason, "request_invalid")
        padded = body + b" " * (changes.LIMIT - len(body))
        self.assertEqual(changes.parse_plan(padded), proposal)
        with self.assertRaises(ReviewError) as caught:
            changes.parse_plan(padded + b" ")
        self.assertEqual(caught.exception.reason, "request_invalid")

    def test_formula_and_tab_mutation_cannot_share_the_initial_catalog(self):
        for mutation in (op("delete"), op("rename", title="改名後")):
            for expr in ("=明細!A1", "=改名後!A1", '=INDIRECT("明細!A1")'):
                write = op("write", "集計", range="A1", values=[[{"formula": expr}]])
                for pair in ([mutation, write], [write, mutation]):
                    with self.subTest(pair=pair), self.assertRaisesRegex(ReviewError, "変更後の参照"):
                        ChangePlan(SID, "参照", {"明細": 0, "集計": 1}, pair)
        ChangePlan(
            SID, "独立した値", {"明細": 0, "集計": 1}, [op("delete"), op("write", "集計", range="A1", values=[[1]])]
        )

    def test_new_tab_blanks_are_not_deletions(self):
        from spsheet_write import changes, engine

        for blank in (None, ""):
            with self.subTest(blank=blank):
                write = op("write", "入力", range="A1:B1", values=[["項目", blank]])
                proposal = plan(ADD, write)
                groups = cli.approval_groups(proposal)
                self.assertEqual(cli.default_choices(proposal, groups), [True])
                self.assertEqual(engine.classify(proposal, set()), ({"create"}, False))
                batch = compile_changes(proposal)
                self.assertFalse(batch.deletions)
                self.assertNotIn("danger", [r.tag for r in changes.review_rows(proposal, batch)])
                http = Mock()
                http.fetch_sheet_metadata.return_value = metadata()
                ticket = cli.target(http, proposal).ticket
                self.assertNotIn("deletion_or_clear", ticket.warnings)
                self.assertNotIn("danger", [r.tag for r in ticket.render_model])
                expected = {} if blank is None else {"userEnteredValue": {"stringValue": ""}}
                self.assertEqual(batch.requests[1]["updateCells"]["rows"][0]["values"][1], expected)

                mixed = plan(dict(ADD, group="組"), write, op("write", group="組", range="A1", values=[[blank]]))
                self.assertEqual(cli.default_choices(mixed, cli.approval_groups(mixed)), [False])
                self.assertIn("delete", engine.classify(mixed, set())[0])
                rows = changes.review_rows(mixed, compile_changes(mixed))
                self.assertEqual([r.op_id for r in rows if r.role == "operation" and r.tag == "danger"], [2])

    def test_clearing_an_existing_value_is_a_deletion_for_null_and_empty_string(self):
        from spsheet_write.changes import omit_unchanged, review_rows

        filled, blank_cell = {"userEnteredValue": {"numberValue": 1}}, {}
        for value in (None, ""):
            for before, cleared in ((filled, True), (blank_cell, False)):
                with self.subTest(value=value, before=before):
                    proposal = plan(op("write", range="A1", values=[[value]]))
                    batch = compile_changes(proposal, metadata())
                    previous = {(0, 0, 0): before}
                    omit_unchanged(proposal, batch, previous)
                    self.assertEqual(bool(batch.deletions), cleared)
                    rows = review_rows(proposal, compile_changes(proposal, metadata()), previous)
                    details = [row for row in rows if row.role == "detail"]
                    self.assertEqual(any(row.text.endswith("消去（空白）") for row in details), cleared)

    def test_adding_an_existing_range_name_is_refused(self):
        meta = metadata()
        meta["namedRanges"] = [{"namedRangeId": "abc", "range": {"sheetId": 0}, "name": "Total"}]
        for name in ("Total", "total"):
            with self.subTest(name=name), self.assertRaises(ReviewError) as stopped:
                compile_changes(plan(op("name", range="A2:B4", name=name)), meta)
            self.assertEqual(stopped.exception.reason, "target_changed")
        compile_changes(plan(op("name", range="A2:B4", name="Other")), meta)

    def test_one_existing_object_is_not_changed_twice(self):
        delete = op("bandingDelete", id=5)
        update = op("bandingUpdate", range="A1:B2", id=5, firstBandColor="#ffffff", secondBandColor="#000000")
        chart = op("chartDelete", id=5)
        for pair in ((delete, delete), (delete, update), (update, delete), (update, update), (chart, chart)):
            with self.subTest(pair=pair), self.assertRaises(ReviewError):
                compile_changes(plan(*pair))
        compile_changes(plan(delete, chart, dict(delete, id=6)))

    def test_new_tab_single_batch(self):
        proposal = plan(
            ADD,
            op("write", "入力", range="A1:B1", values=[["項目", "金額"]]),
            op("format", "入力", range="A1:B1", style={"bold": True, "background": "#abcdef"}),
            op("validation", "入力", range="A2:A50", choices=["未処理", "完了"]),
            op("conditional", "入力", range="B2:B50", formula="=B2>0", style={"bold": True}),
            op("chart", "入力", range="A1:B10", kind="COLUMN", title="比較", anchor="D1"),
            op("name", "入力", range="A2:A50", name="項目一覧"),
        )
        http = Mock()
        http.fetch_sheet_metadata.return_value = metadata()
        reviewed = cli.target(http, proposal)
        gid = cli.apply_once(http, proposal, reviewed)
        self.assertEqual(http.fetch_sheet_metadata.call_count, 2)
        http.batch_update.assert_called_once()
        req = http.batch_update.call_args.args[1]["requests"]
        self.assertEqual(
            [next(iter(r)) for r in req],
            [
                "addSheet",
                "updateCells",
                "repeatCell",
                "setDataValidation",
                "addConditionalFormatRule",
                "addChart",
                "addNamedRange",
            ],
        )
        self.assertEqual(req[0]["addSheet"]["properties"]["sheetId"], gid)
        self.assertEqual(req[-1]["addNamedRange"]["namedRange"]["range"]["sheetId"], gid)
        self.assertTrue(reviewed[3].formulas)

    def test_diff_and_race(self):
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata(), existing(12), metadata(), existing(13)]
        proposal = plan(WRITE)
        reviewed = cli.target(http, proposal)
        self.assertEqual(http.fetch_sheet_metadata.call_args.kwargs["params"]["ranges"], ["'明細'!B2:C3"])
        batch = reviewed[3]
        text = describe(proposal, batch, reviewed[2])
        self.assertIn('B2　12 → "=文字"', text)
        self.assertIn('C2　数式 "=B1" → 数式 "=B2"', text)
        self.assertFalse(batch.deletions)  # C3 is already blank
        rows = batch.requests[0]["updateCells"]["rows"]
        self.assertEqual(rows[0]["values"][0]["userEnteredValue"], {"stringValue": "=文字"})
        self.assertEqual(
            batch.requests[1]["updateCells"]["rows"][0]["values"], [{"userEnteredValue": {"boolValue": False}}]
        )
        with self.assertRaises(ReviewError):
            cli.apply_once(http, proposal, reviewed)
        http.batch_update.assert_not_called()

    def test_dimensions(self):
        for op_name, api in (("insert", "insertDimension"), ("remove", "deleteDimension"), ("move", "moveDimension")):
            args = {"before": 7} if op_name == "move" else {}
            proposal = plan(op(op_name, axis="COLUMNS", start=2, count=2, **args))
            batch = compile_changes(proposal, metadata())
            body = batch.requests[0][api]
            self.assertEqual(
                body.get("range", body.get("source")), dict(sheetId=0, dimension="COLUMNS", startIndex=1, endIndex=3)
            )
            self.assertEqual(bool(batch.deletions), op_name == "remove")
        self.assertIn(
            "appendDimension",
            compile_changes(plan(op("insert", axis="ROWS", start=101, count=1)), metadata()).requests[0],
        )

    def test_sheet_sort_and_named_range(self):
        meta = metadata()
        meta["namedRanges"] = [{"namedRangeId": "abc", "range": {"sheetId": 0}, "name": "単価"}]
        for change, key in [
            (op("rename", title="新明細"), "updateSheetProperties"),
            (op("sort", range="A2:F4", column="C", order="ASCENDING"), "sortRange"),
            (op("redefine", range="A2:B4", name="単価", id="abc"), "updateNamedRange"),
            (op("unname", name="単価", id="abc"), "deleteNamedRange"),
        ]:
            self.assertIn(key, compile_changes(plan(change), meta).requests[0])
        self.assertTrue(compile_changes(plan(ADD, op("delete")), meta).deletions)
        with self.assertRaises(ReviewError):
            compile_changes(plan(op("delete")), meta)

    def test_conflicting_named_range_changes_and_formula_references_stop(self):
        meta = metadata()
        meta["namedRanges"] = [{"namedRangeId": "abc", "range": {"sheetId": 0}, "name": "単価"}]
        redefine = op("redefine", range="A2:B4", name="単価", id="abc")
        unname = op("unname", name="単価", id="abc")
        formula = op("write", range="A1", values=[[{"formula": "=単価"}]])
        with self.assertRaisesRegex(ReviewError, "名前付き範囲"):
            compile_changes(plan(unname, formula), meta)
        create = op("name", range="A2:B4", name="単価")
        for pair in ((redefine, redefine), (create, unname), (unname, create), (create, create)):
            with self.subTest(pair=pair), self.assertRaisesRegex(ReviewError, "複数回"):
                compile_changes(plan(*pair), meta)

    def test_named_range_changes_only_conflict_with_uncertain_indirect_targets(self):
        meta = metadata()
        meta["namedRanges"] = [{"namedRangeId": "abc", "range": {"sheetId": 0}, "name": "単価"}]
        redefine = op("redefine", range="A2:B4", name="単価", id="abc")

        def write(expression):
            return op("write", range="A1", values=[[{"formula": expression}]])

        for expression in ('=INDIRECT("A1")', '=INDIRECT("R1C1",FALSE)', '="INDIRECT(A1)"', "=A1+1"):
            with self.subTest(expression=expression):
                compile_changes(plan(redefine, write(expression)), meta)
        for expression in ("=INDIRECT(A1)", '=INDIRECT("単価")', "=単価", "=A1+"):
            for changes in ((redefine, write(expression)), (write(expression), redefine)):
                with (
                    self.subTest(expression=expression, changes=changes),
                    self.assertRaisesRegex(ReviewError, "名前付き範囲"),
                ):
                    compile_changes(plan(*changes), meta)

    def test_comment_anchor_range_is_checked_directly(self):
        from spsheet_write.changes import validate_destructive_structure

        proposal = plan(op("remove", axis="ROWS", start=2, count=1))
        batch = compile_changes(proposal, metadata())
        meta = metadata()
        meta["sheets"][0]["commentAnchors"] = [
            {"range": {"sheetId": 0, "startRowIndex": 8, "endRowIndex": 9, "startColumnIndex": 0, "endColumnIndex": 1}},
        ]
        validate_destructive_structure(meta, batch)
        meta["sheets"][0]["commentAnchors"][0]["range"]["startRowIndex"] = 1
        meta["sheets"][0]["commentAnchors"][0]["range"]["endRowIndex"] = 2
        with self.assertRaisesRegex(ReviewError, "コメント"):
            validate_destructive_structure(meta, batch)
        meta["sheets"][0]["commentAnchors"][0]["range"]["sheetId"] = 9
        validate_destructive_structure(meta, batch)
        meta["sheets"][0]["commentAnchors"][0]["range"] = None
        with self.assertRaisesRegex(ReviewError, "影響範囲"):
            validate_destructive_structure(meta, batch)

    def test_pivot_and_chart_together(self):
        proposal = plan(
            ADD,
            op("pivot", "入力", source="明細", area="B1:F", groups=["C"], metrics=[["SUM", "F", "金額"]]),
            op("chart", "入力", range="A1:B20", kind="LINE", title="推移", anchor="D2"),
        )
        batch = compile_changes(proposal, metadata())
        self.assertEqual(len(batch.requests), 3)
        self.assertIn("pivotTable", batch.requests[1]["updateCells"]["rows"][0]["values"][0])

    def test_format_compiles_standard_cell_format_fields(self):
        proposal = plan(
            op(
                "format",
                "明細",
                range="A1:B2",
                style={
                    "bold": True,
                    "italic": True,
                    "fontFamily": "Arial",
                    "fontSize": 12,
                    "textColor": "#123456",
                    "background": "#abcdef",
                    "horizontalAlignment": "CENTER",
                    "verticalAlignment": "MIDDLE",
                    "wrap": "WRAP",
                    "pattern": "0.00%",
                },
            )
        )
        request = compile_changes(proposal, metadata()).requests[0]["repeatCell"]
        self.assertEqual(request["fields"].count("userEnteredFormat."), 10)
        self.assertEqual(request["cell"]["userEnteredFormat"]["textFormat"]["fontFamily"], "Arial")
        self.assertEqual(request["cell"]["userEnteredFormat"]["numberFormat"], {"type": "NUMBER", "pattern": "0.00%"})

    def test_theme_border_and_conditional_style_restrictions(self):
        style = {"background": "ACCENT1", "borders": {"bottom": {"style": "SOLID", "color": "#123456"}}}
        request = compile_changes(plan(op("format", range="A1", style=style)), metadata()).requests[0]["repeatCell"]
        self.assertEqual(request["fields"], "userEnteredFormat.backgroundColorStyle,userEnteredFormat.borders.bottom")
        self.assertEqual(request["cell"]["userEnteredFormat"]["backgroundColorStyle"], {"themeColor": "ACCENT1"})
        for invalid in ({"fontFamily": "Arial"}, {"underline": True}, style):
            with self.assertRaises(ReviewError):
                plan(op("conditional", range="A1", formula="=TRUE", style=invalid))

    def test_reject_invalid(self):
        for items in [
            (WRITE, WRITE),
            (op("delete"), WRITE),
            (op("remove", axis="ROWS", start=True, count=2),),
            (op("write", range="A1", values=[[{"formula": "=1", "hidden": 1}]]),),
            (op("write", range="A1:A2", values=[[1]]),),
            (op("delete", extra=True),),
            (op("deleteSheet"),),
            (op("rename", "不明", title="新名称"),),
            (op("format", range="A1", style={"unknown": 1}),),
        ]:
            with self.subTest(items=items), self.assertRaises(ReviewError):
                plan(*items)
        with self.assertRaises(ReviewError):
            compile_changes(plan(op("write", range="H2", values=[[1]])), metadata())

    def test_deletion_snapshot_and_conflict(self):
        for change, expected in [
            (op("remove", axis="ROWS", start=2, count=1), "A2:G2"),
            (op("remove", axis="COLUMNS", start=2, count=2), "B1:C100"),
            (op("delete"), "A1:G100"),
        ]:
            with self.subTest(change=change):
                proposal = plan(ADD, change)
                http = Mock()

                def deleted(number):
                    result = existing(number)
                    result["commentsViewMode"] = "COMMENTS_VIEW_MODE_INCLUDED"
                    block = result["sheets"][0]["data"][0]
                    if expected.startswith("A"):
                        block["startColumn"] = 0
                        block["rowData"][0]["values"].insert(0, {})
                    if expected[1] == "1":
                        block["startRow"] = 0
                        block["rowData"].insert(0, {})
                    return result

                http.fetch_sheet_metadata.side_effect = [
                    metadata("COMMENTS_VIEW_MODE_INCLUDED"),
                    deleted(42),
                    metadata("COMMENTS_VIEW_MODE_INCLUDED"),
                    deleted(43),
                ]
                reviewed = cli.target(http, proposal)
                self.assertEqual(http.fetch_sheet_metadata.call_args.kwargs["params"]["ranges"], ["'明細'!" + expected])
                range_params = http.fetch_sheet_metadata.call_args.kwargs["params"]
                self.assertEqual(range_params["commentsViewMode"], "COMMENTS_VIEW_MODE_INCLUDED")
                text = describe(proposal, reviewed[3], reviewed[2])
                self.assertIn("B2　42", text)
                self.assertIn('C2　数式 "=B1"', text)
                with self.assertRaises(ReviewError):
                    cli.apply_once(http, proposal, reviewed)
                http.batch_update.assert_not_called()

    def test_unchanged_rich_text_splits_update(self):
        proposal = plan(op("write", range="A1:E1", values=[[2, "保持", 4, 5, None]]))
        http = Mock()
        rich = {"userEnteredValue": {"stringValue": "保持"}, "textFormatRuns": [{"startIndex": 0}]}
        data = {
            "spreadsheetId": SID,
            "sheets": [
                {
                    "properties": {"title": "明細", "sheetId": 0, "sheetType": "GRID"},
                    "data": [
                        {
                            "rowData": [
                                {
                                    "values": [
                                        {},
                                        rich,
                                        {},
                                        rich,
                                        rich,
                                    ]
                                }
                            ]
                        }
                    ],
                }
            ],
        }
        http.fetch_sheet_metadata.side_effect = [metadata(), data, metadata(), data]
        reviewed = cli.target(http, proposal)
        self.assertEqual(reviewed[3].rich, ['"明細"!D1', '"明細"!E1'])
        self.assertEqual(len(reviewed[3].deletions), 1)
        cli.apply_once(http, proposal, reviewed)
        sent = [r["updateCells"] for r in http.batch_update.call_args.args[1]["requests"]]
        self.assertEqual(
            [(r["range"]["startColumnIndex"], r["range"]["endColumnIndex"]) for r in sent], [(0, 1), (2, 5)]
        )
        self.assertEqual(sent[-1]["rows"][0]["values"][-1], {})

    def test_all_unchanged_no_call(self):
        proposal = plan(op("write", range="B2:C2", values=[[42, {"formula": "=B1"}]]))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata(), existing(42)]
        reviewed = cli.target(http, proposal)
        self.assertFalse(reviewed[3].formulas)
        self.assertFalse(reviewed[3].requests)
        cli.apply_once(http, proposal, reviewed)
        http.batch_update.assert_not_called()

    def test_selection_omits_delete_before_reading(self):
        proposal = plan(ADD, op("delete"), op("write", "入力", range="A1", values=[["見出し"]]))
        http = Mock()
        http.fetch_sheet_metadata.return_value = metadata()
        groups = cli.approval_groups(proposal)
        self.assertEqual(groups, [[0, 2], [1]])
        defaults = cli.default_choices(proposal, groups)
        self.assertEqual(defaults, [True, False])  # the deletion is opted into, never preselected
        chosen = selected_plan(proposal, groups, defaults)
        self.assertEqual([item["op"] for item in chosen.changes], ["add", "write"])
        self.assertEqual(chosen.tabs, proposal.tabs)
        cli.apply_once(http, chosen, cli.target(http, chosen))
        self.assertEqual(http.fetch_sheet_metadata.call_count, 2)
        requests = http.batch_update.call_args.args[1]["requests"]
        self.assertEqual([next(iter(r)) for r in requests], ["addSheet", "updateCells"])

    def test_feedback_keeps_original_operation_ids_across_group_selection(self):
        original = plan(WRITE, ADD, op("write", "入力", range="A1", values=[[1]]))
        remaining = selected_plan(original, cli.approval_groups(original), [False, True])
        groups = cli.approval_groups(remaining)
        self.assertEqual(groups, [[0, 1]])
        current = sheet_review.ReviewSelection(remaining, groups, [True])
        self.assertEqual(list(current.feedback_labels()), [2, 3])
        current.select([False])
        numbers = [row.op_id + 1 for row in current.rows() if row.role == "operation"]
        self.assertEqual(numbers, list(current.feedback_labels()))
        self.assertEqual(sheet_review.ReviewSelection(original, [], []).feedback_labels(), {})
        meta = metadata()
        meta["sheets"].append({"properties": {"title": "入力", "sheetId": 7}})
        with self.assertRaisesRegex(ReviewError, "^変更 2："):
            compile_changes(remaining, meta)

    def test_feedback_returns_each_original_number_in_one_group(self):
        from spsheet_core import feedback
        from tk_support import tk_root

        root = tk_root()
        self.addCleanup(root.destroy)
        self.addCleanup(feedback.messages.reset, feedback.messages.set(None))
        original = plan(WRITE, ADD, op("write", "入力", range="A1", values=[[1]]))
        remaining = selected_plan(original, cli.approval_groups(original), [False, True])
        current = sheet_review.ReviewSelection(remaining, cli.approval_groups(remaining), [True])
        notes = feedback.Feedback(root, current.feedback_labels())
        for index, text in enumerate(("全体", "作成", "入力")):
            notes.selector.current(index)
            notes._select(None)
            notes.entry.insert(0, text)
        self.assertTrue(notes.commit())
        self.assertEqual(
            feedback.messages.get(),
            [{"target": 0, "text": "全体"}, {"target": 2, "text": "作成"}, {"target": 3, "text": "入力"}],
        )

    def test_selected_diff_and_approval_share_the_current_observation(self):
        proposal = plan(WRITE, ADD)
        groups = cli.approval_groups(proposal)
        current = sheet_review.ReviewSelection(proposal, groups, [True, False])
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata(), existing(12), metadata(), existing(13)]
        first = sheet_review.target(http, current.chosen)
        current.observed(current.generation, first)
        rows = current.rows()
        self.assertTrue(any("B2　12 →" in row.text for row in rows))
        self.assertTrue(any(row.tag == "excluded" and row.op_id == 1 for row in rows))
        self.assertIs(current.approvable()[1], first)

        current.select([False, True])
        self.assertIsNone(current.approvable())
        self.assertFalse(any("B2　12 →" in row.text for row in current.rows()))
        current.select([True, False])
        self.assertFalse(current.observed(0, first))
        latest = sheet_review.target(http, current.chosen)
        current.observed(current.generation, latest)
        chosen, shown = current.approvable()
        self.assertIs(chosen, current.chosen)
        self.assertIs(shown, latest)
        self.assertTrue(any("B2　13 →" in row.text for row in current.rows()))
        http.batch_update.assert_not_called()

    def test_unselected_id_only_tab_shows_the_title_already_read(self):
        proposal = ChangePlan(
            SID, "入力フォームの準備", {"sheet_id:0": 0}, [op("write", "sheet_id:0", range="B2", values=[[1]]), ADD]
        )
        groups = cli.approval_groups(proposal)
        current = sheet_review.ReviewSelection(proposal, groups, [False, True])
        self.assertEqual(current.tab_title("sheet_id:0"), "sheet_id:0")  # nothing read yet
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata(), existing(12)]
        current.observed(current.generation, sheet_review.target(http, current.chosen))
        self.assertEqual(current.tab_title("sheet_id:0"), "明細")
        excluded = [row.text for row in current.rows() if row.tag == "excluded"]
        self.assertTrue(any('"明細"' in text for text in excluded), excluded)

    def test_review_selection_approves_only_the_latest_read(self):
        proposal = plan(ADD, op("delete"), op("write", "入力", range="A1", values=[["見出し"]]))
        groups = cli.approval_groups(proposal)
        current = cli.ReviewSelection(proposal, groups, cli.default_choices(proposal, groups))
        self.assertEqual([item["op"] for item in current.chosen.changes], ["add", "write"])
        self.assertTrue(current.waiting())
        self.assertIsNone(current.approvable())  # nothing read yet
        first = Mock(name="first read")
        self.assertTrue(current.observed(0, first))
        self.assertIs(current.approvable()[1], first)

        stale = current.generation
        latest = current.select([True, True])  # the person adds the deletion while a read runs
        self.assertIsNone(current.approvable())  # the earlier observation never approves the new choice
        self.assertFalse(current.observed(stale, Mock(name="late read for the old choice")))
        self.assertIsNone(current.approvable())
        self.assertIs(current.chosen, proposal)

        error = ReviewError("1 件目　削除範囲に入力規則があります．", reason="manual_review_required")
        self.assertTrue(current.observed(latest, error=error))
        self.assertEqual((current.reason, current.approvable()), ("manual_review_required", None))
        current.select([True, False])  # back to a readable choice: the old reason is gone
        self.assertEqual((current.problem, current.reason), (None, None))
        self.assertTrue(current.observed(current.generation, error=OSError("private")))
        self.assertEqual(current.reason, "local_io")
        self.assertNotIn("private", current.problem)

        current.select([False, False])
        self.assertIsNone(current.chosen)
        self.assertFalse(current.waiting())
        self.assertFalse(current.observed(current.generation, Mock()))
        self.assertIsNone(current.approvable())

    def test_new_named_ranges_and_reference_groups(self):
        for name in ("A1", "R1C1", "123abc", "A B", "false", "TRUE_value", "x" * 251):
            with self.subTest(name=name), self.assertRaises(ReviewError):
                plan(op("name", name=name, range="A1"))
        for name in ("合計額", "_total", "x" * 250):
            plan(op("name", name=name, range="A1"))
        for formula, groups in [('="入力!A1"', [[0], [1]]), ("=INDIRECT(A1)", [[0, 1]])]:
            proposal = plan(ADD, op("write", range="A1", values=[[{"formula": formula}]]))
            self.assertEqual(cli.approval_groups(proposal), groups)

    def test_reference_to_a_tab_created_later_in_the_same_plan_is_rejected(self):
        duplicate = op("duplicate", "入力", source="明細")
        early = [
            op("write", range="A1", values=[[{"formula": "='入力'!A1"}]]),
            op("conditional", range="A1", formula="='入力'!A1>0", style={"bold": True}),
            op("validation", range="A1", type="ONE_OF_RANGE", source="='入力'!A1:A2"),
            op("validation", range="A1", type="CUSTOM_FORMULA", values=["='入力'!A1>0"]),
            op("conditional", range="A1", type="ONE_OF_RANGE", values=["='入力'!A1:A2"], style={"bold": True}),
        ]
        for change in early:
            with (
                self.subTest(creator="add", change=change["op"]),
                self.assertRaisesRegex(ReviewError, "で作成されます"),
            ):
                plan(change, ADD)
        # The same references are fine once the tab already exists in
        # the plan, and references to an existing tab are unaffected.
        for change in early:
            plan(ADD, change)
            plan(duplicate, change)
        # Duplicate creation is checked the same way, on a referencing op
        # whose own tab is not the duplicate source (that case is already
        # stopped by the duplicate-before-edits rule).
        for change in early:
            other = dict(change, sheet="別表")
            with (
                self.subTest(creator="duplicate", change=change["op"]),
                self.assertRaisesRegex(ReviewError, "で作成されます"),
            ):
                ChangePlan(SID, "入力フォームの準備", {"明細": 0, "別表": 1}, [other, duplicate])
            ChangePlan(SID, "入力フォームの準備", {"明細": 0, "別表": 1}, [duplicate, other])
        plan(op("write", range="A1", values=[[{"formula": "='明細'!A1"}]]), ADD)
        # A dynamic reference does not certainly resolve to the new tab.
        plan(op("write", range="A1", values=[[{"formula": "=INDIRECT(\"'入力'!A1\")"}]]), ADD)

    def test_group_dependencies(self):
        proposal = plan(ADD, op("write", range="B2", values=[[{"formula": "='入力'!B1"}]]))
        self.assertEqual(cli.approval_groups(proposal), [[0, 1]])
        proposal = plan(dict(ADD, group="組"), op("write", range="B2", values=[[None]], group="組"))
        self.assertEqual(cli.approval_groups(proposal), [[0, 1]])
        self.assertEqual(cli.default_choices(proposal, [[0, 1]]), [False])  # a clear joins its group's opt-in

    def test_grouping_reuses_formula_analysis_within_one_proposal(self):
        from spsheet_get import formula

        expression = "='入力'!B1"
        proposal = plan(
            ADD,
            op("write", range="A1", values=[[{"formula": expression}]]),
            op("write", range="A2", values=[[{"formula": expression}]]),
        )
        with patch.object(formula, "analyze", wraps=formula.analyze) as analyze:
            self.assertEqual(cli.approval_groups(proposal), [[0, 1, 2]])
        analyze.assert_called_once_with(expression, decimal_comma=None)

    def test_review_selection_reuses_formula_analysis_across_choices(self):
        from spsheet_get import formula

        expression = "='入力'!B1"
        proposal = plan(
            ADD,
            op("write", range="A1", values=[[{"formula": expression}]]),
            op("write", group="独立", range="B1", values=[[1]]),
        )
        with patch.object(formula, "analyze", wraps=formula.analyze) as analyze:
            analyses = {}
            groups = cli.approval_groups(proposal, _analysis_cache=analyses)
            self.assertEqual(groups, [[0, 1], [2]])
            current = cli.ReviewSelection(proposal, groups, [True, True], analyses)
            current.select([True, False])
            current.select([False, True])
            analyze.assert_called_once_with(expression, decimal_comma=None)
            proposal.changes[1]["values"][0][0]["formula"] = "=1"
            with self.assertRaises(ReviewError):
                current.select([True, False])
            self.assertEqual(analyze.call_count, 2)

    def test_append_cannot_mix_with_fixed_operations_in_either_order(self):
        append = op("append", values=[["追加"]])
        write = op("write", range="A1", values=[["固定"]])
        for changes in ((append, write), (write, append)):
            with self.subTest(changes=changes), self.assertRaises(ReviewError):
                compile_changes(plan(*changes))
        self.assertEqual(len(compile_changes(plan(append, op("append", values=[["次"]]))).requests), 2)

    def test_overwrite_count_includes_false_and_zero_and_excludes_empty(self):
        from spsheet_write.changes import Batch, changed_runs

        update = {
            "range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 5},
            "rows": [
                {
                    "values": [
                        {"userEnteredValue": {"numberValue": 1}},
                        {"userEnteredValue": {"boolValue": True}},
                        {"userEnteredValue": {"stringValue": "x"}},
                        {"userEnteredValue": {"numberValue": 2}},
                        {"userEnteredValue": {"numberValue": 3}},
                    ]
                }
            ],
        }
        previous = {
            (0, 0, 0): {"userEnteredValue": {"numberValue": 0}},
            (0, 0, 1): {"userEnteredValue": {"boolValue": False}},
            (0, 0, 2): {"userEnteredValue": {"stringValue": ""}},
            (0, 0, 3): {},
        }
        batch = Batch()
        list(changed_runs(update, previous, "明細", batch))
        self.assertEqual(batch.overwrites, 3)

    def test_review_ticket_freezes_proposal_and_payload(self):
        from dataclasses import replace

        from spsheet_write.approval import approve, validate

        proposal = plan(op("write", range="A1", values=[["approved"]]))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [
            metadata(),
            {
                "spreadsheetId": SID,
                "sheets": [
                    {
                        "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                        "data": [{"startRow": 0, "startColumn": 0, "rowData": [{"values": [{}]}]}],
                    }
                ],
            },
        ]
        reviewed = cli.target(http, proposal)
        ticket = reviewed.ticket
        payload = validate(approve(ticket), proposal, reviewed)
        self.assertIn(b"approved", payload)
        with self.assertRaises(ValueError):
            validate(approve(replace(ticket, payload=b'{"requests":[]}')), proposal, reviewed)
        reviewed.batch.requests[0]["updateCells"]["rows"][0]["values"][0]["userEnteredValue"]["stringValue"] = "changed"
        self.assertEqual(validate(approve(ticket), proposal, reviewed), payload)
        proposal.changes[0]["values"][0][0] = "changed"
        with self.assertRaises(ValueError):
            validate(approve(ticket), proposal, reviewed)

    def test_send_uses_ticket_bytes_after_mutable_preview_changes(self):
        proposal = plan(ADD)
        http = Mock()
        http.fetch_sheet_metadata.return_value = metadata()
        reviewed = cli.target(http, proposal)
        approved = reviewed.ticket.payload
        reviewed.batch.requests[0]["addSheet"]["properties"]["title"] = "preview mutation"
        cli.apply_once(http, proposal, reviewed)
        import json

        sent = json.dumps(
            http.batch_update.call_args.args[1], ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        self.assertEqual(sent, approved)

    def test_compiled_batch_obeys_two_megabyte_budget(self):
        oversized = [op("write", range=f"A{i}", values=[["x" * 50000]]) for i in range(1, 42)]
        with self.assertRaisesRegex(ReviewError, "2,000,000 B"):
            plan(*oversized)

    def test_large_update_and_append_encoding_preserves_canonical_json(self):
        from spsheet_write.changes import Batch, check_batch_budget

        rows = [{"values": [{"userEnteredValue": {"stringValue": "値"}} for _ in range(20)]} for _ in range(101)]
        requests = [
            {
                "updateCells": {
                    "range": {
                        "sheetId": 0,
                        "startRowIndex": 0,
                        "endRowIndex": len(rows),
                        "startColumnIndex": 0,
                        "endColumnIndex": 20,
                    },
                    "rows": rows,
                    "fields": "userEnteredValue",
                }
            },
            {"appendCells": {"sheetId": 0, "rows": rows, "fields": "userEnteredValue"}},
        ]
        for request in requests:
            with self.subTest(kind=next(iter(request))):
                body = check_batch_budget(Batch(requests=[request]))
                self.assertEqual(json.loads(body), {"requests": [request]})
                self.assertEqual(
                    body,
                    json.dumps(
                        {"requests": [request]},
                        ensure_ascii=False,
                        allow_nan=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                )

    def test_removal_checks_object_position_and_independent_data_range(self):
        from spsheet_write.changes import validate_destructive_structure

        meta = metadata()
        anchor = {"sheetId": 0, "rowIndex": 1, "columnIndex": 2}
        source = {"sheetId": 0, "startRowIndex": 4, "endRowIndex": 6, "startColumnIndex": 0, "endColumnIndex": 1}
        position = {"overlayPosition": {"anchorCell": anchor}}
        chart = {
            "position": position,
            "spec": {
                "basicChart": {
                    "domains": [{"domain": {"sourceRange": {"sources": [source]}}}],
                    "series": [{"series": {"sourceRange": {"sources": [source]}}}],
                }
            },
        }
        meta["sheets"][0]["charts"] = [chart]
        batch = compile_changes(plan(op("remove", axis="ROWS", start=2, count=1)), meta)
        with self.assertRaisesRegex(ReviewError, "グラフ"):
            validate_destructive_structure(meta, batch)
        anchor["rowIndex"] = 3
        validate_destructive_structure(meta, batch)
        source["startRowIndex"] = 1
        meta["sheets"][0]["charts"] = []
        meta["sheets"][0]["slicers"] = [{"position": position, "spec": {"dataRange": source}}]
        with self.assertRaisesRegex(ReviewError, "スライサー"):
            validate_destructive_structure(meta, batch)
        del meta["sheets"][0]["slicers"]
        anchor["sheetId"] = 1
        meta["sheets"].append({"properties": {"sheetId": 1, "title": "グラフ"}, "charts": [chart]})
        for change in (op("delete"), op("remove", axis="ROWS", start=2, count=1)):
            with self.subTest(change=change), self.assertRaisesRegex(ReviewError, "グラフ"):
                validate_destructive_structure(meta, compile_changes(plan(change), meta))

    def test_chart_after_anchor_is_a_potential_impact_of_row_and_column_removal(self):
        from spsheet_write.changes import validate_destructive_structure

        meta = metadata()
        source = {"sheetId": 0, "startRowIndex": 40, "endRowIndex": 42, "startColumnIndex": 0, "endColumnIndex": 1}
        meta["sheets"][0]["charts"] = [
            {
                "position": {
                    "overlayPosition": {
                        "anchorCell": {"sheetId": 0, "rowIndex": 1, "columnIndex": 1},
                        "widthPixels": 600,
                        "heightPixels": 400,
                    }
                },
                "spec": {
                    "basicChart": {
                        "domains": [{"domain": {"sourceRange": {"sources": [source]}}}],
                        "series": [{"series": {"sourceRange": {"sources": [source]}}}],
                    }
                },
            }
        ]
        # Deleting after the anchor row or column can still hit the chart
        # body, whose extent row heights / column widths do not give here.
        for change in (op("remove", axis="ROWS", start=5, count=1), op("remove", axis="COLUMNS", start=3, count=1)):
            impacts = []
            validate_destructive_structure(meta, compile_changes(plan(change), meta), impacts=impacts)
            self.assertEqual(len(impacts), 1, impacts)
            self.assertIn("位置や大きさが変わる可能性", impacts[0][1])
        # Deleting the anchor cell keeps the single existing impact line.
        impacts = []
        validate_destructive_structure(
            meta, compile_changes(plan(op("remove", axis="ROWS", start=2, count=1)), meta), impacts=impacts
        )
        self.assertEqual(len([text for _, text in impacts if "グラフ" in text]), 1)
        self.assertNotIn("位置や大きさが変わる可能性", impacts[0][1])
        # Deleting entirely before the anchor keeps the current behaviour.
        before = metadata()
        before["sheets"][0]["charts"] = [
            {
                "position": {"overlayPosition": {"anchorCell": {"sheetId": 0, "rowIndex": 4, "columnIndex": 1}}},
                "spec": meta["sheets"][0]["charts"][0]["spec"],
            }
        ]
        impacts = []
        validate_destructive_structure(
            before, compile_changes(plan(op("remove", axis="ROWS", start=2, count=1)), before), impacts=impacts
        )
        self.assertEqual(impacts, [])

    def test_dimension_groups_use_half_open_intervals_on_the_same_axis(self):
        from spsheet_write.changes import validate_destructive_structure

        meta = metadata()
        for key, axis, other in (("rowGroups", "ROWS", "COLUMNS"), ("columnGroups", "COLUMNS", "ROWS")):
            span = {"dimension": axis, "sheetId": 0, "startIndex": 2, "endIndex": 4}
            meta["sheets"][0][key] = [{"range": span, "depth": 1}]
            for dimension, start in ((axis, 2), (axis, 5), (other, 3)):
                batch = compile_changes(plan(op("remove", axis=dimension, start=start, count=1)), meta)
                validate_destructive_structure(meta, batch)
            for start in (3, 4):
                batch = compile_changes(plan(op("remove", axis=axis, start=start, count=1)), meta)
                with self.assertRaisesRegex(ReviewError, "グループ"):
                    validate_destructive_structure(meta, batch)
            del meta["sheets"][0][key]

    def test_cell_projection_detects_pivot_and_validation_in_deleted_rows(self):
        for artifact in ("pivotTable", "dataValidation"):
            proposal = plan(op("remove", axis="ROWS", start=1, count=1))
            http = Mock()
            http.fetch_sheet_metadata.side_effect = [
                metadata("COMMENTS_VIEW_MODE_INCLUDED"),
                {
                    "spreadsheetId": SID,
                    "commentsViewMode": "COMMENTS_VIEW_MODE_INCLUDED",
                    "sheets": [
                        {
                            "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                            "data": [
                                {
                                    "startRow": 0,
                                    "startColumn": 0,
                                    "rowData": [{"values": [{artifact: {"synthetic": True}}]}],
                                }
                            ],
                        }
                    ],
                },
            ]
            with self.subTest(artifact=artifact), self.assertRaises(ReviewError) as caught:
                cli.target(http, proposal)
            self.assertEqual(caught.exception.reason, "manual_review_required")

    def test_deletion_stops_if_comment_inclusion_is_not_observed(self):
        proposal = plan(op("remove", axis="ROWS", start=2, count=1))
        meta = metadata()
        meta["commentsViewMode"] = "COMMENTS_VIEW_MODE_OMITTED"
        http = Mock()
        http.fetch_sheet_metadata.return_value = meta
        with self.assertRaisesRegex(ReviewError, "コメント"):
            cli.target(http, proposal)
        http.fetch_sheet_metadata.assert_called_once()
        http.batch_update.assert_not_called()

    def test_ranged_deletion_stops_if_comment_mode_is_not_echoed(self):
        proposal = plan(op("remove", axis="ROWS", start=2, count=1))
        ranged = existing(42)
        ranged["commentsViewMode"] = "COMMENTS_VIEW_MODE_OMITTED"
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata("COMMENTS_VIEW_MODE_INCLUDED"), ranged]
        with self.assertRaisesRegex(ReviewError, "コメント"):
            cli.target(http, proposal)
        self.assertEqual(http.fetch_sheet_metadata.call_count, 2)
        http.batch_update.assert_not_called()

    def test_multiple_new_tab_ids_are_frozen_independently(self):
        proposal = plan(ADD, op("add", "別入力", rows=20, cols=5))
        http = Mock()
        http.fetch_sheet_metadata.return_value = metadata()
        reviewed = cli.target(http, proposal)
        self.assertEqual({name for name, _ in reviewed.ticket.allocations}, {"入力", "別入力"})
        ids = [gid for _, gid in reviewed.ticket.allocations]
        self.assertEqual(len(ids), len(set(ids)))
        cli.apply_once(http, proposal, reviewed)
        sent = http.batch_update.call_args.args[1]["requests"]
        self.assertEqual([r["addSheet"]["properties"]["sheetId"] for r in sent], ids)

    def test_explicit_groups_can_split_existing_tab_but_not_creation(self):
        proposal = plan(
            op("write", group="初期化", range="A1", values=[[None]]),
            op("write", group="見出し", range="B1", values=[["名前"]]),
            dict(ADD, group="作成"),
            op("write", "入力", group="入力", range="A2", values=[[3]]),
        )
        groups = cli.approval_groups(proposal)
        self.assertEqual(groups, [[0], [1], [2, 3]])
        selected = selected_plan(proposal, groups, [False, True, False])
        self.assertEqual(selected.changes, [proposal.changes[1]])
        self.assertEqual(selected._op_ids, (1,))
        for invalid, choices in [
            ([[0], [1], [2], [3]], [False, False, True, False]),
            ([[0], [1], [2, 2]], [True, False, False]),
            (groups, [False, 1, False]),
        ]:
            with self.assertRaises(ValueError):
                selected_plan(proposal, invalid, choices)

    def test_large_deletion_is_read_in_bands_and_every_cell_is_rechecked(self):
        import re

        from spsheet_write import changes

        grid = {(y, x): {"userEnteredValue": {"numberValue": y * 10 + x}} for y in range(100) for x in range(7)}
        requests = []

        def fetch(_sid, params):
            if "ranges" not in params:
                return metadata("COMMENTS_VIEW_MODE_INCLUDED")
            requests.append(params["ranges"])
            data = []
            for text in params["ranges"]:
                a, top, b, bottom = re.fullmatch(r"'明細'!([A-Z])(\d+):([A-Z])(\d+)", text).groups()
                left, right = ord(a) - 65, ord(b) - 65
                rows = [
                    {"values": [grid.get((y, x), {}) for x in range(left, right + 1)]}
                    for y in range(int(top) - 1, int(bottom))
                ]
                data.append({"startRow": int(top) - 1, "startColumn": left, "rowData": rows})
            return {
                "spreadsheetId": SID,
                "commentsViewMode": "COMMENTS_VIEW_MODE_INCLUDED",
                "sheets": [{"properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"}, "data": data}],
            }

        proposal = plan(ADD, op("delete"))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = fetch
        with patch.object(changes, "RANGE_CELLS", 70), patch.object(changes, "REQUEST_CELLS", 140):
            reviewed = cli.target(http, proposal)
            # 100 rows of 7 columns in bands of 10 rows, two bands per request.
            self.assertEqual(len(requests), 5)
            self.assertEqual([r for batch in requests for r in batch][:2], ["'明細'!A1:G10", "'明細'!A11:G20"])
            self.assertEqual(len(reviewed.previous), changes.SHOWN_REMOVED)
            text = describe(proposal, reviewed.batch, reviewed.previous, reviewed.removed)
            self.assertIn("ほか 500 セル", text)
            # A change far outside the displayed cells still stops the deletion.
            grid[99, 6] = {"userEnteredValue": {"numberValue": -1}}
            with self.assertRaises(ReviewError):
                cli.apply_once(http, proposal, reviewed)
            http.batch_update.assert_not_called()
            grid[99, 6] = {"userEnteredValue": {"numberValue": 996}}
            cli.apply_once(http, proposal, reviewed)
        http.batch_update.assert_called_once()

        for axis, start, expected in [
            ("ROWS", 100, [f"{c}100" for c in "ABCDEFG"]),
            ("COLUMNS", 7, [f"G{i}" for i in range(1, 101)]),
        ]:
            proposal = ChangePlan(
                SID,
                "削除",
                {"明細": 0},
                [op("remove", axis=axis, start=start, count=1)],
                [{"sheet": "明細", "range": "A1:F40"}],
            )
            reviewed = cli.target(http, proposal)
            rows = changes.review_rows(proposal, reviewed.batch, reviewed.previous, reviewed.removed)
            self.assertEqual([r.text.split()[0] for r in rows if r.role == "detail"], expected)

    def test_missing_block_stops_deletion(self):
        proposal = plan(op("remove", axis="ROWS", start=2, count=1))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [
            metadata("COMMENTS_VIEW_MODE_INCLUDED"),
            metadata("COMMENTS_VIEW_MODE_INCLUDED"),
        ]
        with self.assertRaises(ReviewError) as caught:
            cli.target(http, proposal)
        self.assertEqual(caught.exception.reason, "target_changed")
        http.batch_update.assert_not_called()

    def test_note_only_change_stops_deletion(self):
        proposal = plan(op("remove", axis="ROWS", start=1, count=1))
        http = Mock()

        def note(text):
            return {
                "spreadsheetId": SID,
                "commentsViewMode": "COMMENTS_VIEW_MODE_INCLUDED",
                "sheets": [
                    {
                        "properties": {"title": "明細", "sheetId": 0, "sheetType": "GRID"},
                        "data": [{"rowData": [{"values": [{"note": text}]}]}],
                    }
                ],
            }

        http.fetch_sheet_metadata.side_effect = [
            metadata("COMMENTS_VIEW_MODE_INCLUDED"),
            note("確認中"),
            metadata("COMMENTS_VIEW_MODE_INCLUDED"),
            note("変更"),
        ]
        reviewed = cli.target(http, proposal)
        self.assertIn("確認中", describe(proposal, reviewed[3], reviewed[2]))
        with self.assertRaises(ReviewError):
            cli.apply_once(http, proposal, reviewed)
        http.batch_update.assert_not_called()

    def test_proto3_default_sheet_id_zero_named_range_blocks_removal(self):
        from spsheet_write import changes

        proposal = plan(op("remove", axis="ROWS", start=1, count=1))
        for named_range in ({}, {"startRowIndex": 0, "endRowIndex": 2}):
            with self.subTest(named_range=named_range):
                meta = {
                    "properties": {"title": "売上表"},
                    "sheets": [
                        {
                            "properties": {
                                "title": "明細",
                                "sheetType": "GRID",
                                "gridProperties": {"rowCount": 5, "columnCount": 5},
                            }
                        }
                    ],
                    "namedRanges": [{"namedRangeId": "nr-0", "name": "AllZero", "range": named_range}],
                }
                batch = compile_changes(proposal, meta)
                with self.assertRaises(ReviewError) as caught:
                    changes.validate_destructive_structure(meta, batch)
                self.assertEqual(caught.exception.reason, "manual_review_required")


class Stage1OperationsTest(unittest.TestCase):
    @staticmethod
    def meta_with(frozen_rows=0, frozen_cols=0, merges=None):
        meta = metadata()
        meta["sheets"][0]["properties"]["gridProperties"].update(
            frozenRowCount=frozen_rows, frozenColumnCount=frozen_cols
        )
        if merges is not None:
            meta["sheets"][0]["merges"] = merges
        return meta

    @staticmethod
    def ranged(values, start_row=0, start_col=0):
        return {
            "spreadsheetId": SID,
            "sheets": [
                {
                    "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                    "data": [{"startRow": start_row, "startColumn": start_col, "rowData": [{"values": values}]}],
                }
            ],
        }

    def test_freeze_compiles_classifies_and_detects_change(self):
        from spsheet_write import engine

        proposal = plan(op("freeze", frozenRows=2, frozenCols=1))
        request = compile_changes(proposal, self.meta_with(1, 0)).requests[0]["updateSheetProperties"]
        self.assertEqual(request["fields"], "gridProperties.frozenRowCount,gridProperties.frozenColumnCount")
        self.assertEqual(request["properties"]["gridProperties"], {"frozenRowCount": 2, "frozenColumnCount": 1})
        self.assertEqual(engine.classify(proposal, set()), ({"edit"}, True))
        for bad in (
            dict(op="freeze", sheet="明細", frozenRows=101, frozenCols=0),
            dict(op="freeze", sheet="明細", frozenRows=-1, frozenCols=0),
            dict(op="freeze", sheet="明細", frozenRows=True, frozenCols=0),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                compile_changes(ChangePlan(SID, "固定", {"明細": 0}, [bad]), self.meta_with())
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [self.meta_with(1, 0), self.meta_with(3, 0)]
        reviewed = cli.target(http, proposal)
        self.assertEqual(reviewed.batch.before_lines[1], "固定　行 1 → 2，列 0 → 1")
        with self.assertRaises(ReviewError) as caught:
            cli.apply_once(http, proposal, reviewed)
        self.assertEqual(caught.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def test_merge_unmerge_compile_and_overlap_rejection(self):
        existing = {"sheetId": 0, "startRowIndex": 4, "endRowIndex": 5, "startColumnIndex": 0, "endColumnIndex": 3}
        meta = self.meta_with(merges=[existing])
        batch = compile_changes(plan(op("merge", range="A1:C1", mode="MERGE_ROWS")), meta)
        self.assertEqual(batch.requests[0]["mergeCells"]["mergeType"], "MERGE_ROWS")
        for area in ("A1:B2", "A1:C1", "A1:A3"):
            batch = compile_changes(plan(op("merge", range=area, mode="MERGE_ALL")), meta)
            self.assertIn("全体を結合", batch.lines[0])
        batch = compile_changes(plan(op("unmerge", range="A5:C5")), meta)
        self.assertEqual(batch.requests[0]["unmergeCells"]["range"]["endRowIndex"], 5)
        for change, probe_meta in (
            (op("merge", range="A1:C1", mode="ALL"), meta),
            (op("merge", range="A1", mode="MERGE_ALL"), meta),
            (op("merge", range=None, mode="MERGE_ALL"), meta),
            (op("merge", range="A5:C6", mode="MERGE_ROWS"), meta),
            (op("unmerge", range="A1:C1"), meta),
        ):
            with self.subTest(change=change), self.assertRaises(ReviewError):
                compile_changes(plan(change), probe_meta)
        with self.assertRaises(ReviewError) as caught:
            compile_changes(plan(op("merge", range="A5:C6", mode="MERGE_ROWS")), meta)
        self.assertEqual(caught.exception.reason, "target_changed")
        with self.assertRaises(ReviewError):
            plan(op("merge", range="A1:C1", mode="MERGE_ROWS"), op("write", range="A1", values=[[1]]))
        new_tab = plan(ADD, op("merge", "入力", range="A1:C1", mode="MERGE_ROWS"))
        self.assertIn("mergeCells", compile_changes(new_tab, metadata()).requests[1])
        with self.assertRaises(ReviewError):
            plan(
                ADD,
                op("merge", "入力", range="A1:C1", mode="MERGE_ROWS"),
                op("merge", "入力", range="B1:D1", mode="MERGE_ROWS"),
            )
        with self.assertRaises(ReviewError):
            plan(
                ADD,
                op("merge", "入力", range="A1:C1", mode="MERGE_ROWS"),
                op("write", "入力", range="B1", values=[[1]]),
            )

    def test_new_tab_merge_protects_each_anchor_in_both_orders(self):
        for mode, anchor, lost in (
            ("MERGE_ROWS", "A2", "B2"),
            ("MERGE_COLUMNS", "B1", "B2"),
            ("MERGE_ALL", "A1", "A2"),
        ):
            merge = op("merge", "入力", range="A1:B2", mode=mode)
            for kind, args in (("write", dict(values=[[1]])), ("note", dict(text="記録"))):
                safe = op(kind, "入力", range=anchor, **args)
                unsafe = op(kind, "入力", range=lost, **args)
                with self.subTest(mode=mode, kind=kind):
                    compile_changes(plan(ADD, merge, safe))
                    compile_changes(plan(ADD, safe, merge))
                    for pair in ((merge, unsafe), (unsafe, merge)):
                        with self.assertRaises(ReviewError):
                            compile_changes(plan(ADD, *pair))

    def test_existing_merge_protects_non_anchor_cells_for_write_note_runs_and_sort(self):
        existing = {"sheetId": 0, "startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 1, "endColumnIndex": 3}
        meta = self.meta_with(merges=[existing])
        # The anchor itself and cells outside the merge stay editable.
        compile_changes(plan(op("write", range="B2", values=[[1]])), meta)
        compile_changes(plan(op("write", range="A1", values=[[1]])), meta)
        compile_changes(plan(op("note", range="B2", text="記録")), meta)
        compile_changes(plan(op("textFormatRuns", range="B2", runs=[{"startIndex": 0, "style": {"bold": True}}])), meta)
        compile_changes(plan(op("sort", range="A1:A3", column="A", order="ASCENDING")), meta)
        rejected = [
            op("write", range="C2", values=[[1]]),
            # A multi-cell write covering the merge is rejected as a whole,
            # matching writes against a merge created by the same plan.
            op("write", range="B2:C2", values=[[1, 2]]),
            op("write", range="C2", values=[[None]]),
            op("note", range="C2", text="記録"),
            op("note", range="B2:C2", text=None),
            op("textFormatRuns", range="C2", runs=[{"startIndex": 0, "style": {"bold": True}}]),
            op("sort", range="B1:C3", column="B", order="ASCENDING"),
            op("sort", range="A2:C2", column="A", order="DESCENDING"),
        ]
        for change in rejected:
            with self.subTest(change=change), self.assertRaises(ReviewError):
                compile_changes(plan(change), meta)
        # Without a fetched state the draft itself still compiles; the
        # snapshot at review (and again before sending) is what rejects.
        compile_changes(plan(op("write", range="C2", values=[[1]])))

    def test_existing_merge_snapshot_fetches_merges_only_when_needed(self):
        existing = {"sheetId": 0, "startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 1, "endColumnIndex": 3}
        meta = self.meta_with(merges=[existing])
        proposal = plan(op("write", range="C2", values=[[1]]))
        http = Mock()
        http.fetch_sheet_metadata.return_value = meta
        with self.assertRaises(ReviewError) as caught:
            cli.target(http, proposal)
        self.assertEqual(caught.exception.reason, "target_changed")
        self.assertIn("merges", http.fetch_sheet_metadata.call_args_list[0].kwargs["params"]["fields"])
        http.batch_update.assert_not_called()
        # A write on a tab created by the same plan needs no merge read.
        new_tab = plan(ADD, op("write", "入力", range="A1", values=[[1]]))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata(), self.ranged([{}])]
        cli.target(http, new_tab)
        self.assertNotIn("merges", http.fetch_sheet_metadata.call_args_list[0].kwargs["params"]["fields"])

    def test_existing_merge_appearing_before_send_stops_the_send(self):
        existing = {"sheetId": 0, "startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 1, "endColumnIndex": 3}
        proposal = plan(op("write", range="C2", values=[[1]]))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata(), self.ranged([{}], 1, 2), self.meta_with(merges=[existing])]
        reviewed = cli.target(http, proposal)
        with self.assertRaises(ReviewError):
            cli.apply_once(http, proposal, reviewed)
        http.batch_update.assert_not_called()

    def test_directional_merge_keeps_each_row_or_column_anchor(self):
        for mode, kept, lost in (("MERGE_ROWS", (1, 0), (0, 1)), ("MERGE_COLUMNS", (0, 1), (1, 0))):
            proposal = plan(op("merge", range="A1:B2", mode=mode))
            for (row, col), expected in ((kept, False), (lost, True)):
                data = self.ranged([{}, {}])
                rows = [{"values": [{}, {}]} for _ in range(2)]
                rows[row]["values"][col] = {"note": "確認"}
                data["sheets"][0]["data"][0]["rowData"] = rows
                http = Mock()
                http.fetch_sheet_metadata.side_effect = [metadata(), data]
                self.assertEqual(bool(cli.target(http, proposal).batch.merge_losses), expected)

    def test_merge_loss_is_a_deletion_only_when_a_value_is_lost(self):
        proposal = plan(op("merge", range="A1:C1", mode="MERGE_ROWS"))

        def cells(second):
            return self.ranged([{"userEnteredValue": {"stringValue": "見出し"}}, second, {}])

        lost = self.ranged(
            [{"userEnteredValue": {"stringValue": "見出し"}}, {"userEnteredValue": {"stringValue": "消失値"}}, {}]
        )
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata(), lost, metadata(), lost]
        reviewed = cli.target(http, proposal)
        text = describe(proposal, reviewed.batch, reviewed.previous)
        self.assertIn("B1", text)
        self.assertIn("失われます", text)
        self.assertTrue(reviewed.batch.merge_losses[1])
        self.assertTrue(any("B1" in line for line in reviewed.batch.deletions))
        rows = changes_review_rows(proposal, reviewed)
        self.assertTrue(any(row.role == "operation" and row.tag == "danger" for row in rows))
        cli.apply_once(http, proposal, reviewed)
        http.batch_update.assert_called_once()

        empty = cells({})
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata(), empty]
        reviewed = cli.target(http, proposal)
        self.assertFalse(reviewed.batch.merge_losses)
        self.assertFalse(reviewed.batch.deletions)

    def test_dimension_variants_snapshot_and_race(self):
        from spsheet_write import engine

        meta = metadata()
        size = plan(op("dimension", axis="COLUMNS", start=3, count=1, size=180))
        request = compile_changes(size, meta).requests[0]["updateDimensionProperties"]
        self.assertEqual(request["properties"], {"pixelSize": 180})
        self.assertEqual(request["fields"], "pixelSize")
        self.assertEqual(request["range"], dict(sheetId=0, dimension="COLUMNS", startIndex=2, endIndex=3))
        hidden = plan(op("dimension", axis="ROWS", start=5, count=4, hidden=True))
        request = compile_changes(hidden, meta).requests[0]["updateDimensionProperties"]
        self.assertEqual(request["properties"], {"hiddenByUser": True})
        auto = plan(op("dimension", axis="COLUMNS", start=2, count=2))
        self.assertEqual(
            compile_changes(auto, meta).requests[0]["autoResizeDimensions"]["dimensions"],
            dict(sheetId=0, dimension="COLUMNS", startIndex=1, endIndex=3),
        )
        self.assertIn("列 C の幅 180 px", compile_changes(size, meta).lines[0])
        self.assertIn("行 5〜8 を非表示にする", compile_changes(hidden, meta).lines[0])
        self.assertEqual(engine.classify(size, set()), ({"edit"}, True))
        for bad in (
            op("dimension", axis="COLUMNS", start=3, count=1, size=0),
            op("dimension", axis="COLUMNS", start=3, count=1, size=180, hidden=True),
            op("dimension", axis="COLUMNS", start=8, count=1, size=180),
            op("dimension", axis="BAD", start=1, count=1, size=180),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                compile_changes(plan(bad), meta)

        def dimension_response(px, hidden_by_user=False):
            return {
                "spreadsheetId": SID,
                "sheets": [
                    {
                        "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                        "data": [
                            {
                                "startRow": 0,
                                "startColumn": 2,
                                "columnMetadata": [{"pixelSize": px, "hiddenByUser": hidden_by_user}],
                            }
                        ],
                    }
                ],
            }

        http = Mock()
        http.fetch_sheet_metadata.side_effect = [
            metadata(),
            dimension_response(100),
            metadata(),
            dimension_response(120),
        ]
        reviewed = cli.target(http, size)
        self.assertEqual(reviewed.batch.before_lines[1], "列 C の幅 100 → 180 px")
        with self.assertRaises(ReviewError) as caught:
            cli.apply_once(http, size, reviewed)
        self.assertEqual(caught.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def test_note_overwrite_display_clear_and_race(self):
        from spsheet_write import engine
        from spsheet_write.changes import destructive

        proposal = plan(op("note", range="A2", text="新メモ"))
        request = compile_changes(proposal, metadata()).requests[0]["repeatCell"]
        self.assertEqual(request["fields"], "note")
        self.assertEqual(request["cell"], {"note": "新メモ"})
        self.assertFalse(destructive(proposal.changes[0], proposal.tabs))
        clear = plan(op("note", range="A2", text=None))
        self.assertEqual(compile_changes(clear, metadata()).requests[0]["repeatCell"]["cell"], {})
        self.assertTrue(destructive(clear.changes[0], clear.tabs))
        required, manual = engine.classify(clear, set())
        self.assertEqual(required, {"delete", "edit"})
        self.assertTrue(manual)
        self.assertEqual(engine.classify(proposal, set()), ({"edit"}, True))
        for bad in (op("note", range="A2", text=123), op("note", range="A2", text="x" * 50001)):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(ReviewError):
                plan(bad)
        with self.assertRaises(ReviewError):
            plan(op("note", range="A2", text="一"), op("note", range="A2", text="二"))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [
            metadata(),
            self.ranged([{"note": "旧"}], 1, 0),
            metadata(),
            self.ranged([{"note": "変更"}], 1, 0),
        ]
        reviewed = cli.target(http, proposal)
        self.assertIn('"旧" → "新メモ"', describe(proposal, reviewed.batch, reviewed.previous))
        with self.assertRaises(ReviewError) as caught:
            cli.apply_once(http, proposal, reviewed)
        self.assertEqual(caught.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def test_chart_kinds_compile(self):
        def spec_for(kind, rng):
            proposal = plan(op("chart", range=rng, kind=kind, title="題", anchor="E1"))
            return compile_changes(proposal, metadata()).requests[0]["addChart"]["chart"]["spec"]

        pie = spec_for("PIE", "A1:B10")["pieChart"]
        self.assertEqual(set(pie), {"domain", "series"})
        self.assertEqual(pie["series"]["sourceRange"]["sources"][0]["startColumnIndex"], 1)
        self.assertEqual(pie["domain"]["sourceRange"]["sources"][0]["startColumnIndex"], 0)
        self.assertEqual(spec_for("SCATTER", "A1:B10")["basicChart"]["chartType"], "SCATTER")
        combo = spec_for("COMBO", "A1:C10")["basicChart"]
        self.assertEqual(combo["chartType"], "COMBO")
        self.assertEqual([s["type"] for s in combo["series"]], ["COLUMN", "LINE"])
        histogram = spec_for("HISTOGRAM", "A2:A10")["histogramChart"]
        self.assertEqual(set(histogram), {"series"})
        self.assertEqual(len(histogram["series"]), 1)
        self.assertEqual(set(histogram["series"][0]), {"data"})
        self.assertEqual(len(spec_for("HISTOGRAM", "A1:B10")["histogramChart"]["series"]), 2)
        for kind, rng in (("PIE", "A1:C10"), ("DOUGHNUT", "A1:B10"), ("LINE", "A1:A10")):
            with self.subTest(kind=kind), self.assertRaises(ReviewError):
                spec_for(kind, rng)


def changes_review_rows(proposal, reviewed):
    from spsheet_write.changes import review_rows

    return list(review_rows(proposal, reviewed.batch, reviewed.previous))


class Stage2ObjectsTest(unittest.TestCase):
    """Existing chart / pivot / banding / dimension-group operations (stage 2)."""

    def meta_with_objects(self):
        meta = metadata()
        sheet = meta["sheets"][0]

        def source(column):
            return {
                "sheetId": 0,
                "startRowIndex": 0,
                "endRowIndex": 11,
                "startColumnIndex": column,
                "endColumnIndex": column + 1,
            }

        def data(column):
            return {"sourceRange": {"sources": [source(column)]}}

        sheet["charts"] = [
            {
                "chartId": 7,
                "spec": {
                    "title": "旧題名",
                    "subtitle": "副題",
                    "fields": "title",
                    "backgroundColorStyle": {"themeColor": "BACKGROUND"},
                    "basicChart": {
                        "chartType": "COLUMN",
                        "headerCount": 1,
                        "legendPosition": "BOTTOM_LEGEND",
                        "stackedType": "NOT_STACKED",
                        "domains": [{"domain": data(0)}],
                        "series": [{"series": data(1), "targetAxis": "RIGHT_AXIS"}],
                    },
                },
                "position": {
                    "overlayPosition": {
                        "anchorCell": {"sheetId": 0, "rowIndex": 0, "columnIndex": 3},
                        "offsetXPixels": 12,
                        "offsetYPixels": 34,
                        "widthPixels": 600,
                        "heightPixels": 400,
                    }
                },
            }
        ]
        sheet["bandedRanges"] = [
            {
                "bandedRangeId": 42,
                "range": {
                    "sheetId": 0,
                    "startRowIndex": 0,
                    "endRowIndex": 20,
                    "startColumnIndex": 0,
                    "endColumnIndex": 6,
                },
                "rowProperties": {
                    "firstBandColorStyle": {"rgbColor": {"red": 1}},
                    "secondBandColorStyle": {"rgbColor": {"green": 1}},
                },
            }
        ]
        sheet["rowGroups"] = [
            {
                "range": {"sheetId": 0, "dimension": "ROWS", "startIndex": 4, "endIndex": 9},
                "depth": 1,
                "collapsed": True,
            }
        ]
        return meta

    def test_chart_update_and_delete(self):
        from spsheet_write import engine

        meta = self.meta_with_objects()
        update = plan(op("chartUpdate", id=7, range="A1:B11", kind="COLUMN", title="新題名"))
        batch = compile_changes(update, meta)
        request = batch.requests[0]["updateChartSpec"]
        self.assertEqual(request["chartId"], 7)
        self.assertNotIn("fields", request)
        spec = request["spec"]
        self.assertEqual(spec["basicChart"]["chartType"], "COLUMN")
        # fields-less full replacement preserves unrelated existing settings
        # and drops the stray existing fields key instead of sending it back.
        self.assertEqual(spec["subtitle"], "副題")
        self.assertEqual(spec["backgroundColorStyle"], {"themeColor": "BACKGROUND"})
        self.assertNotIn("fields", spec)
        self.assertEqual(spec["basicChart"]["legendPosition"], "BOTTOM_LEGEND")
        self.assertEqual(spec["basicChart"]["stackedType"], "NOT_STACKED")
        self.assertEqual(spec["basicChart"]["series"][0]["targetAxis"], "RIGHT_AXIS")
        text = "\n".join(batch.lines)
        self.assertIn("グラフ 1", text)
        self.assertIn("題名 旧題名 → 新題名", text)
        self.assertEqual(engine.classify(update, set()), ({"edit"}, True))

        delete = plan(op("chartDelete", id=7))
        batch = compile_changes(delete, meta)
        self.assertEqual(batch.requests[0], {"deleteEmbeddedObject": {"objectId": 7}})
        self.assertIn("グラフ 1「旧題名」を削除します", batch.lines[0])
        self.assertTrue(cli.destructive(delete.changes[0]))
        self.assertEqual(engine.classify(delete, set()), ({"delete"}, True))
        self.assertEqual(cli.default_choices(delete, cli.approval_groups(delete)), [False])

        pie_meta = self.meta_with_objects()

        def pie_source(column):
            return {
                "sourceRange": {
                    "sources": [
                        {
                            "sheetId": 0,
                            "startRowIndex": 0,
                            "endRowIndex": 11,
                            "startColumnIndex": column,
                            "endColumnIndex": column + 1,
                        }
                    ]
                }
            }

        pie_meta["sheets"][0]["charts"][0]["spec"] = {
            "title": "円",
            "pieChart": {"domain": pie_source(0), "series": pie_source(1)},
        }
        pie_update = compile_changes(
            plan(op("chartUpdate", id=7, range="A1:B11", kind="PIE", title="新しい円")), pie_meta
        )
        self.assertIn("pieChart", pie_update.requests[0]["updateChartSpec"]["spec"])
        for bad, meta_arg in (
            (op("chartUpdate", id=7, range="A1:B11", kind="LINE", title="x"), pie_meta),
            (op("chartUpdate", id=7, range="A1:B11", kind="LINE", title="x"), meta),
            (op("chartUpdate", id=99, range="A1:B11", kind="COLUMN", title="x"), meta),
            (op("chartDelete", id=True), meta),
            (op("chartUpdate", id=7, range="A1:C11", kind="PIE", title="x"), None),
            (op("chartUpdate", id=7, range="A1", kind="LINE", title="x"), None),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                compile_changes(plan(bad), meta_arg)

    def test_chart_update_preserves_settings_and_series_for_all_eight_kinds(self):
        def data(column, aggregate=None):
            built = {
                "sourceRange": {
                    "sources": [
                        {
                            "sheetId": 0,
                            "startRowIndex": 0,
                            "endRowIndex": 11,
                            "startColumnIndex": column,
                            "endColumnIndex": column + 1,
                        }
                    ]
                }
            }
            if aggregate:
                built["aggregateType"] = aggregate
            return built

        cases = []
        for kind in ("LINE", "COLUMN", "BAR", "AREA", "SCATTER", "COMBO"):
            count = 2 if kind == "COMBO" else 1
            body = {
                "chartType": kind,
                "headerCount": 1,
                "legendPosition": "BOTTOM_LEGEND",
                "stackedType": "STACKED",
                "threeDimensional": True,
                "domains": [{"domain": data(0, "SUM"), "reversed": True}],
                "series": [
                    {
                        "series": data(i + 1, "AVERAGE"),
                        "targetAxis": "RIGHT_AXIS",
                        "colorStyle": {"themeColor": "ACCENT1"},
                        **({"type": "COLUMN" if i == 0 else "LINE"} if count == 2 else {}),
                    }
                    for i in range(count)
                ],
            }
            shifted = "B1:D11" if count == 2 else "B1:C11"
            cases.append((kind, shifted, {"basicChart": body}, "basicChart"))
        cases.append(
            (
                "PIE",
                "B1:C11",
                {
                    "pieChart": {
                        "legendPosition": "RIGHT_LEGEND",
                        "threeDimensional": True,
                        "domain": data(0, "SUM"),
                        "series": data(1, "MAX"),
                    }
                },
                "pieChart",
            )
        )
        cases.append(
            (
                "HISTOGRAM",
                "B1:B11",
                {
                    "histogramChart": {
                        "legendPosition": "BOTTOM_LEGEND",
                        "series": [{"data": data(0, "COUNT"), "barColorStyle": {"themeColor": "ACCENT2"}}],
                    }
                },
                "histogramChart",
            )
        )
        kind_keys = {
            "basicChart",
            "pieChart",
            "bubbleChart",
            "candlestickChart",
            "orgChart",
            "histogramChart",
            "waterfallChart",
            "treemapChart",
            "scorecardChart",
        }
        for kind, shifted, body_spec, body_key in cases:
            with self.subTest(kind=kind):
                meta = self.meta_with_objects()
                meta["sheets"][0]["charts"][0]["spec"] = {
                    "title": "旧題名",
                    "subtitle": "副題",
                    "fontName": "Arial",
                    "backgroundColorStyle": {"themeColor": "BACKGROUND"},
                    "sortSpecs": [{"dimensionIndex": 0, "sortOrder": "ASCENDING"}],
                    **body_spec,
                }
                request = compile_changes(
                    plan(op("chartUpdate", id=7, range=shifted, kind=kind, title="新題名")), meta
                ).requests[0]["updateChartSpec"]
                self.assertNotIn("fields", request)  # fields-less whole-spec replacement
                spec = request["spec"]
                self.assertEqual(spec["title"], "新題名")
                self.assertEqual(spec["subtitle"], "副題")
                self.assertEqual(spec["fontName"], "Arial")
                self.assertEqual(spec["backgroundColorStyle"], {"themeColor": "BACKGROUND"})
                self.assertEqual(spec["sortSpecs"], [{"dimensionIndex": 0, "sortOrder": "ASCENDING"}])
                self.assertEqual(set(spec) & kind_keys, {body_key})
                self.assertNotIn("fields", spec)
                body = spec[body_key]

                def source_column(chart_data):
                    return chart_data["sourceRange"]["sources"][0]["startColumnIndex"]

                if kind == "PIE":
                    self.assertTrue(body["threeDimensional"])
                    self.assertEqual(body["legendPosition"], "RIGHT_LEGEND")
                    self.assertNotIn("headerCount", body)
                    self.assertEqual(source_column(body["domain"]), 1)
                    self.assertEqual(body["domain"]["aggregateType"], "SUM")
                    self.assertEqual(source_column(body["series"]), 2)
                    self.assertEqual(body["series"]["aggregateType"], "MAX")
                elif kind == "HISTOGRAM":
                    self.assertEqual(body["legendPosition"], "BOTTOM_LEGEND")
                    self.assertNotIn("headerCount", body)
                    self.assertEqual(len(body["series"]), 1)
                    self.assertEqual(source_column(body["series"][0]["data"]), 1)
                    self.assertEqual(body["series"][0]["data"]["aggregateType"], "COUNT")
                    self.assertEqual(body["series"][0]["barColorStyle"], {"themeColor": "ACCENT2"})
                else:
                    self.assertEqual(body["chartType"], kind)
                    self.assertEqual(body["legendPosition"], "BOTTOM_LEGEND")
                    self.assertEqual(body["stackedType"], "STACKED")
                    self.assertTrue(body["threeDimensional"])
                    self.assertTrue(body["domains"][0]["reversed"])
                    self.assertEqual(source_column(body["domains"][0]["domain"]), 1)
                    self.assertEqual(body["domains"][0]["domain"]["aggregateType"], "SUM")
                    self.assertEqual(source_column(body["series"][0]["series"]), 2)
                    self.assertEqual(body["series"][0]["series"]["aggregateType"], "AVERAGE")
                    self.assertEqual(body["series"][0]["targetAxis"], "RIGHT_AXIS")
                    self.assertEqual(body["series"][0]["colorStyle"], {"themeColor": "ACCENT1"})
                    if kind == "COMBO":
                        self.assertEqual([s["type"] for s in body["series"]], ["COLUMN", "LINE"])
                        self.assertEqual(body["series"][1]["targetAxis"], "RIGHT_AXIS")
                # Carrying settings over must not mutate the observed spec.
                self.assertEqual(meta["sheets"][0]["charts"][0]["spec"]["title"], "旧題名")

    def test_chart_update_rejects_unknown_existing_kind(self):
        for old_spec in (
            {"title": "旧"},
            {},
            {"basicChart": {}},
            {"basicChart": {"chartType": "BASIC_CHART_TYPE_UNSPECIFIED"}},
            {"title": "旧", "pieChart": "文字列"},
            {"scatterChart": {}},
            {"geoChart": {}},
            {"bubbleChart": {}},
            {"scorecardChart": {}},
            {"orgChart": {}},
            {"waterfallChart": {}},
            {"candlestickChart": {}},
            {"treemapChart": {}},
        ):
            with self.subTest(old_spec=old_spec):
                meta = self.meta_with_objects()
                meta["sheets"][0]["charts"][0]["spec"] = old_spec
                with self.assertRaises(ReviewError) as stopped:
                    compile_changes(plan(op("chartUpdate", id=7, range="A1:B11", kind="LINE", title="新題名")), meta)
                self.assertEqual(stopped.exception.reason, "manual_review_required")

    def test_chart_update_rejects_inexpressible_references(self):
        def source(column, sheet=0, top=0, bottom=11):
            return {
                "sheetId": sheet,
                "startRowIndex": top,
                "endRowIndex": bottom,
                "startColumnIndex": column,
                "endColumnIndex": column + 1,
            }

        def data(*sources):
            return {"sourceRange": {"sources": list(sources)}}

        variants = {
            "cross-tab": [data(source(0)), {"series": data(source(1, sheet=1))}],
            "gapped columns": [data(source(0)), {"series": data(source(2))}],
            "split rows": [data(source(0, bottom=6)), {"series": data(source(1))}],
            "multi-source node": [data(source(0), source(0, top=6)), {"series": data(source(1))}],
            "swapped roles": [data(source(1)), {"series": data(source(0))}],
        }
        for label, nodes in variants.items():
            with self.subTest(label=label):
                meta = self.meta_with_objects()
                domain, series = nodes
                meta["sheets"][0]["charts"][0]["spec"] = {
                    "title": "旧題名",
                    "basicChart": {
                        "chartType": "COLUMN",
                        "headerCount": 1,
                        "domains": [{"domain": domain["domain"] if "domain" in domain else domain}],
                        "series": [series["series"] if "series" in series else series],
                    },
                }
                with self.assertRaises(ReviewError) as stopped:
                    compile_changes(plan(op("chartUpdate", id=7, range="A1:C11", kind="COLUMN", title="旧題名")), meta)
                self.assertEqual(stopped.exception.reason, "manual_review_required")

    def test_chart_update_rejects_missing_or_malformed_existing_references(self):
        def source(column, rows=11):
            return {
                "sheetId": 0,
                "startRowIndex": 0,
                "endRowIndex": rows,
                "startColumnIndex": column,
                "endColumnIndex": column + 1,
            }

        def data(column, rows=11):
            return {"sourceRange": {"sources": [source(column, rows)]}}

        def basic(domains, series):
            return {
                "title": "旧題名",
                "basicChart": {"chartType": "COLUMN", "headerCount": 1, "domains": domains, "series": series},
            }

        valid_domain = [{"domain": data(0)}]
        valid_series = [{"series": data(1)}]
        variants = {
            "no domains or series": (
                {"title": "旧題名", "basicChart": {"chartType": "COLUMN", "headerCount": 1}},
                "COLUMN",
                "A1:B11",
            ),
            "domains missing": (basic(None, valid_series), "COLUMN", "A1:B11"),
            "series missing": (basic(valid_domain, None), "COLUMN", "A1:B11"),
            "domains empty": (basic([], valid_series), "COLUMN", "A1:B11"),
            "domains two": (
                basic([{"domain": data(0)}, {"domain": data(1)}], [{"series": data(2)}]),
                "COLUMN",
                "A1:C11",
            ),
            "series empty": (basic(valid_domain, []), "COLUMN", "A1:B11"),
            "domains not a list": (basic({"domain": data(0)}, valid_series), "COLUMN", "A1:B11"),
            "series not a list": (basic(valid_domain, {"series": data(1)}), "COLUMN", "A1:B11"),
            "domain entry not a dict": (basic(["x"], valid_series), "COLUMN", "A1:B11"),
            "series entry not a dict": (basic(valid_domain, ["x"]), "COLUMN", "A1:B11"),
            "domain key missing": (basic([{}], valid_series), "COLUMN", "A1:B11"),
            "series key missing": (basic(valid_domain, [{}]), "COLUMN", "A1:B11"),
            "chart data not a dict": (basic([{"domain": "x"}], valid_series), "COLUMN", "A1:B11"),
            "all sourceRange missing": (basic([{"domain": {}}], [{"series": {}}]), "COLUMN", "A1:B11"),
            "one sourceRange missing": (basic(valid_domain, [{"series": {}}]), "COLUMN", "A1:B11"),
            "sourceRange not a dict": (basic([{"domain": {"sourceRange": "x"}}], valid_series), "COLUMN", "A1:B11"),
            "sources empty": (basic([{"domain": {"sourceRange": {"sources": []}}}], valid_series), "COLUMN", "A1:B11"),
            "sources not a list": (
                basic([{"domain": {"sourceRange": {"sources": {}}}}], valid_series),
                "COLUMN",
                "A1:B11",
            ),
            "basic body not a dict": ({"title": "旧題名", "basicChart": "文字列"}, "COLUMN", "A1:B11"),
            "pie empty": ({"title": "旧題名", "pieChart": {}}, "PIE", "A1:B11"),
            "pie series missing": ({"title": "旧題名", "pieChart": {"domain": data(0)}}, "PIE", "A1:B11"),
            "pie sources empty": (
                {"title": "旧題名", "pieChart": {"domain": {"sourceRange": {"sources": []}}, "series": data(1)}},
                "PIE",
                "A1:B11",
            ),
            "histogram series missing": ({"title": "旧題名", "histogramChart": {}}, "HISTOGRAM", "A1:A11"),
            "histogram series empty": ({"title": "旧題名", "histogramChart": {"series": []}}, "HISTOGRAM", "A1:A11"),
            "histogram entry not a dict": (
                {"title": "旧題名", "histogramChart": {"series": ["x"]}},
                "HISTOGRAM",
                "A1:A11",
            ),
            "histogram data missing": ({"title": "旧題名", "histogramChart": {"series": [{}]}}, "HISTOGRAM", "A1:A11"),
        }
        for label, (old_spec, kind, rng) in variants.items():
            with self.subTest(label=label):
                meta = self.meta_with_objects()
                meta["sheets"][0]["charts"][0]["spec"] = old_spec
                with self.assertRaises(ReviewError) as stopped:
                    compile_changes(plan(op("chartUpdate", id=7, range=rng, kind=kind, title="旧題名")), meta)
                self.assertEqual(stopped.exception.reason, "manual_review_required")

    def test_chart_update_keeps_header_count_and_combo_series_types(self):
        def data(column):
            return {
                "sourceRange": {
                    "sources": [
                        {
                            "sheetId": 0,
                            "startRowIndex": 0,
                            "endRowIndex": 11,
                            "startColumnIndex": column,
                            "endColumnIndex": column + 1,
                        }
                    ]
                }
            }

        meta = self.meta_with_objects()
        meta["sheets"][0]["charts"][0]["spec"] = {
            "title": "旧題名",
            "basicChart": {
                "chartType": "COMBO",
                "headerCount": 2,
                "domains": [{"domain": data(0)}],
                "series": [{"series": data(1), "type": "LINE"}, {"series": data(2), "type": "COLUMN"}],
            },
        }
        batch = compile_changes(plan(op("chartUpdate", id=7, range="A1:C11", kind="COMBO", title="旧題名")), meta)
        body = batch.requests[0]["updateChartSpec"]["spec"]["basicChart"]
        self.assertEqual(body["headerCount"], 2)
        self.assertEqual([series["type"] for series in body["series"]], ["LINE", "COLUMN"])
        # Identical range, title and series: nothing changes, and it says so.
        self.assertIn("変更なし", batch.lines[-1])

        # An unspecified headerCount stays unspecified instead of gaining 1.
        meta = self.meta_with_objects()
        meta["sheets"][0]["charts"][0]["spec"] = {
            "title": "旧題名",
            "basicChart": {"chartType": "COLUMN", "domains": [{"domain": data(0)}], "series": [{"series": data(1)}]},
        }
        batch = compile_changes(plan(op("chartUpdate", id=7, range="A1:B11", kind="COLUMN", title="旧題名")), meta)
        self.assertNotIn("headerCount", batch.requests[0]["updateChartSpec"]["spec"]["basicChart"])

        # No sourceRange anywhere: rejected, not silently replaced.
        meta = self.meta_with_objects()
        meta["sheets"][0]["charts"][0]["spec"] = {
            "title": "旧題名",
            "basicChart": {"chartType": "LINE", "headerCount": 1},
        }
        with self.assertRaises(ReviewError) as stopped:
            compile_changes(plan(op("chartUpdate", id=7, range="A1:B11", kind="LINE", title="旧題名")), meta)
        self.assertEqual(stopped.exception.reason, "manual_review_required")

        # A COMBO series without a type stays unspecified; a specified type
        # at the same position is kept.
        meta = self.meta_with_objects()
        meta["sheets"][0]["charts"][0]["spec"] = {
            "title": "旧題名",
            "basicChart": {
                "chartType": "COMBO",
                "headerCount": 2,
                "domains": [{"domain": data(0)}],
                "series": [{"series": data(1), "type": "LINE"}, {"series": data(2)}],
            },
        }
        batch = compile_changes(plan(op("chartUpdate", id=7, range="A1:C11", kind="COMBO", title="旧題名")), meta)
        combo_series = batch.requests[0]["updateChartSpec"]["spec"]["basicChart"]["series"]
        self.assertEqual(combo_series[0]["type"], "LINE")
        self.assertNotIn("type", combo_series[1])
        self.assertEqual(batch.requests[0]["updateChartSpec"]["spec"]["basicChart"]["headerCount"], 2)

    def test_chart_update_omitted_sheet_id_means_sheet_zero(self):
        import copy

        meta = self.meta_with_objects()
        meta["sheets"][0]["properties"]["sheetId"] = 5

        def located(sheet_id):
            def source(column):
                built = {
                    "startRowIndex": 0,
                    "endRowIndex": 11,
                    "startColumnIndex": column,
                    "endColumnIndex": column + 1,
                }
                if sheet_id is not None:
                    built["sheetId"] = sheet_id
                return {"sourceRange": {"sources": [built]}}

            return {
                "title": "旧題名",
                "basicChart": {
                    "chartType": "COLUMN",
                    "headerCount": 1,
                    "domains": [{"domain": source(0)}],
                    "series": [{"series": source(1)}],
                },
            }

        on_this_sheet = ChangePlan(
            SID, "グラフ更新", {"明細": 5}, [op("chartUpdate", id=7, range="A1:B11", kind="COLUMN", title="旧題名")]
        )
        meta["sheets"][0]["charts"][0]["spec"] = located(5)
        compile_changes(on_this_sheet, copy.deepcopy(meta))
        # Omitting sheetId refers to sheet 0, not to this chart's sheet 5.
        meta["sheets"][0]["charts"][0]["spec"] = located(None)
        with self.assertRaises(ReviewError) as stopped:
            compile_changes(on_this_sheet, meta)
        self.assertEqual(stopped.exception.reason, "manual_review_required")

    def test_chart_update_series_count_change_is_reported(self):
        def data(column):
            return {
                "sourceRange": {
                    "sources": [
                        {
                            "sheetId": 0,
                            "startRowIndex": 0,
                            "endRowIndex": 11,
                            "startColumnIndex": column,
                            "endColumnIndex": column + 1,
                        }
                    ]
                }
            }

        meta = self.meta_with_objects()
        meta["sheets"][0]["charts"][0]["spec"] = {
            "title": "旧題名",
            "basicChart": {
                "chartType": "COLUMN",
                "headerCount": 1,
                "domains": [{"domain": data(0)}],
                "series": [
                    {"series": data(1), "targetAxis": "RIGHT_AXIS"},
                    {"series": data(2), "targetAxis": "RIGHT_AXIS", "colorStyle": {"themeColor": "ACCENT1"}},
                ],
            },
        }
        batch = compile_changes(plan(op("chartUpdate", id=7, range="A1:B11", kind="COLUMN", title="旧題名")), meta)
        body = batch.requests[0]["updateChartSpec"]["spec"]["basicChart"]
        self.assertEqual(len(body["series"]), 1)
        # The surviving series keeps its settings; the removed one is named.
        self.assertEqual(body["series"][0]["targetAxis"], "RIGHT_AXIS")
        self.assertIn("系列数 2 → 1", batch.lines[-1])
        self.assertIn("消える系列 2の設定は保持されません", batch.lines[-1])

        meta = self.meta_with_objects()
        meta["sheets"][0]["charts"][0]["spec"]["basicChart"]["series"] = [
            {"series": data(1), "targetAxis": "RIGHT_AXIS"}
        ]
        batch = compile_changes(plan(op("chartUpdate", id=7, range="A1:C11", kind="COLUMN", title="旧題名")), meta)
        body = batch.requests[0]["updateChartSpec"]["spec"]["basicChart"]
        self.assertEqual(len(body["series"]), 2)
        self.assertIn("系列数 1 → 2（追加される系列は既定の設定です）", batch.lines[-1])

    def test_chart_change_stops_before_send(self):
        import copy

        meta = self.meta_with_objects()
        proposal = plan(op("chartUpdate", id=7, range="A1:B11", kind="COLUMN", title="新題名"))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [copy.deepcopy(meta)]
        reviewed = cli.target(http, proposal)
        changed = copy.deepcopy(meta)
        changed["sheets"][0]["charts"][0]["spec"]["title"] = "第三者の題名"
        http.fetch_sheet_metadata.side_effect = [changed]
        with self.assertRaises(ReviewError) as stopped:
            cli.apply_once(http, proposal, reviewed)
        self.assertEqual(stopped.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def test_chart_position_keeps_same_tab_and_unspecified_parts(self):
        from spsheet_write import engine

        meta = self.meta_with_objects()
        move = plan(op("chartPosition", id=7, anchor="F2", width=800))
        batch = compile_changes(move, meta)
        request = batch.requests[0]["updateEmbeddedObjectPosition"]
        self.assertEqual(request["objectId"], 7)
        # UpdateEmbeddedObjectPositionRequest is objectId/newPosition/fields
        # only: newPosition holds just overlayPosition, with no root sheetId
        # (that would create a new sheet). The target tab is named by
        # anchorCell.sheetId, and fields is rooted at OverlayPosition, so it
        # names only the specified parts without an overlayPosition. prefix.
        # Unspecified parts and offsets are not resent, so the server keeps
        # them (height 400, offsets 12/34).
        self.assertEqual(set(request), {"objectId", "newPosition", "fields"})
        self.assertEqual(set(request["newPosition"]), {"overlayPosition"})
        self.assertEqual(request["fields"], "anchorCell,widthPixels")
        overlay = request["newPosition"]["overlayPosition"]
        self.assertEqual(overlay, {"anchorCell": {"sheetId": 0, "rowIndex": 1, "columnIndex": 5}, "widthPixels": 800})
        self.assertNotIn("heightPixels", overlay)
        self.assertNotIn("offsetXPixels", overlay)
        self.assertNotIn("offsetYPixels", overlay)
        width_only = compile_changes(plan(op("chartPosition", id=7, width=900)), meta).requests[0][
            "updateEmbeddedObjectPosition"
        ]
        self.assertEqual(set(width_only), {"objectId", "newPosition", "fields"})
        self.assertEqual(set(width_only["newPosition"]), {"overlayPosition"})
        self.assertEqual(width_only["fields"], "widthPixels")
        self.assertEqual(width_only["newPosition"]["overlayPosition"], {"widthPixels": 900})
        text = "\n".join(batch.lines)
        self.assertIn("位置 D1 → F2", text)
        self.assertIn("幅 600 → 800 px", text)
        self.assertEqual(engine.classify(move, set()), ({"edit"}, True))

        both = plan(op("chartPosition", id=7, anchor="F2"), op("chartPosition", id=7, height=500))
        both_requests = compile_changes(both, meta).requests
        self.assertEqual(both_requests[0]["updateEmbeddedObjectPosition"]["fields"], "anchorCell")
        self.assertEqual(
            both_requests[0]["updateEmbeddedObjectPosition"]["newPosition"],
            {"overlayPosition": {"anchorCell": {"sheetId": 0, "rowIndex": 1, "columnIndex": 5}}},
        )
        second = both_requests[1]["updateEmbeddedObjectPosition"]
        # The second request carries only its own part; the anchor from the
        # first request stands on the server, it is not resent here.
        self.assertEqual(set(second), {"objectId", "newPosition", "fields"})
        self.assertEqual(second["fields"], "heightPixels")
        self.assertEqual(second["newPosition"]["overlayPosition"], {"heightPixels": 500})

        other_tab = self.meta_with_objects()
        other_tab["sheets"][0]["charts"][0]["position"]["sheetId"] = 9
        for bad, meta_arg in (
            (op("chartPosition", id=99, anchor="F2"), meta),
            (op("chartPosition", id=7, anchor="A1:B2"), meta),
            (op("chartPosition", id=7, width=0), meta),
            (op("chartPosition", id=7, height=100001), meta),
            (op("chartPosition", id=7, anchor="F2"), other_tab),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                compile_changes(plan(bad), meta_arg)
        with self.assertRaises(ReviewError):
            plan(op("chartPosition", id=7))

    def test_duplicate_chart_and_book_specifications_rejected(self):
        meta = self.meta_with_objects()
        update = op("chartUpdate", id=7, range="A1:B11", kind="COLUMN", title="新題名")
        # Spec and position are separate requests, so combining them is fine.
        self.assertEqual(len(compile_changes(plan(update, op("chartPosition", id=7, anchor="F2")), meta).requests), 2)
        for changes in (
            (update, op("chartUpdate", id=7, range="A1:C11", kind="COLUMN", title="別題名")),
            (update, op("chartDelete", id=7)),
            (op("chartDelete", id=7), update),
            (op("chartDelete", id=7), op("chartPosition", id=7, anchor="F2")),
            (op("chartPosition", id=7, anchor="F2"), op("chartDelete", id=7)),
            (op("chartPosition", id=7, anchor="F2"), op("chartPosition", id=7, anchor="G3")),
            (op("chartPosition", id=7, width=800), op("chartPosition", id=7, width=900, height=500)),
        ):
            with self.subTest(changes=changes), self.assertRaises(ReviewError):
                compile_changes(plan(*changes), meta)
        # Book properties: disjoint fields in two operations compose, the
        # same field twice does not.
        disjoint = compile_changes(
            plan(op("spreadsheetProperties", locale="en_US"), op("spreadsheetProperties", timeZone="UTC")), meta
        )
        self.assertEqual(
            [r["updateSpreadsheetProperties"]["fields"] for r in disjoint.requests], ["locale", "timeZone"]
        )
        with self.assertRaises(ReviewError):
            compile_changes(
                plan(op("spreadsheetProperties", locale="en_US"), op("spreadsheetProperties", locale="ja_JP")), meta
            )

    def test_chart_position_change_stops_before_send(self):
        import copy

        meta = self.meta_with_objects()
        proposal = plan(op("chartPosition", id=7, anchor="F2"))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [copy.deepcopy(meta)]
        reviewed = cli.target(http, proposal)
        changed = copy.deepcopy(meta)
        changed["sheets"][0]["charts"][0]["position"]["overlayPosition"]["widthPixels"] = 999
        http.fetch_sheet_metadata.side_effect = [changed]
        with self.assertRaises(ReviewError) as stopped:
            cli.apply_once(http, proposal, reviewed)
        self.assertEqual(stopped.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def test_spreadsheet_properties_only_specified_fields(self):
        from spsheet_write import engine
        from spsheet_write.changes import review_rows

        meta = self.meta_with_objects()
        meta["properties"] = {"title": "合成データ", "locale": "ja_JP", "timeZone": "Asia/Tokyo"}
        proposal = plan(op("spreadsheetProperties", locale="en_US"))
        batch = compile_changes(proposal, meta)
        self.assertEqual(
            batch.requests[0], {"updateSpreadsheetProperties": {"properties": {"locale": "en_US"}, "fields": "locale"}}
        )
        text = "\n".join(batch.lines)
        self.assertIn("地域 ja_JP → en_US", text)
        self.assertIn("ブック全体の日付・数値の解釈が変わります", text)
        rows = [row.text for row in review_rows(proposal, batch, {})]
        self.assertTrue(any("スプレッドシート全体の地域・時刻の設定が変わります" in row for row in rows))
        self.assertEqual(engine.classify(proposal, set()), ({"edit"}, True))
        self.assertFalse(cli.destructive(proposal.changes[0]))

        both = compile_changes(plan(op("spreadsheetProperties", locale="en_US", timeZone="UTC")), meta)
        self.assertEqual(both.requests[0]["updateSpreadsheetProperties"]["fields"], "locale,timeZone")
        for bad in (
            op("spreadsheetProperties"),
            op("spreadsheetProperties", locale="ja-JP!"),
            op("spreadsheetProperties", timeZone="Asia Tokyo"),
            op("spreadsheetProperties", locale="en_US", title="x"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                plan(bad)

    def test_spreadsheet_properties_change_stops_before_send(self):
        import copy

        meta = self.meta_with_objects()
        meta["properties"] = {"title": "合成データ", "locale": "ja_JP", "timeZone": "Asia/Tokyo"}
        proposal = plan(op("spreadsheetProperties", timeZone="UTC"))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [copy.deepcopy(meta)]
        reviewed = cli.target(http, proposal)
        changed = copy.deepcopy(meta)
        changed["properties"]["locale"] = "en_US"
        http.fetch_sheet_metadata.side_effect = [changed]
        with self.assertRaises(ReviewError) as stopped:
            cli.apply_once(http, proposal, reviewed)
        self.assertEqual(stopped.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def _runs_http(self, holder):
        def fetch(_book, *, params):
            if "ranges" not in params:
                return metadata()
            return {
                "spreadsheetId": SID,
                "sheets": [
                    {
                        "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                        "data": [{"startRow": 0, "startColumn": 0, "rowData": [{"values": [holder[0]]}]}],
                    }
                ],
            }

        http = Mock()
        http.fetch_sheet_metadata.side_effect = fetch
        return http

    def test_text_format_runs_apply_to_existing_string(self):
        from spsheet_write import engine

        cell = {
            "userEnteredValue": {"stringValue": "あいうABC"},
            "textFormatRuns": [{"startIndex": 0, "format": {"bold": True}, "text": "あい"}],
        }
        proposal = plan(
            op(
                "textFormatRuns",
                range="A1",
                runs=[
                    {"startIndex": 0, "style": {"bold": True}},
                    {"startIndex": 3, "style": {"italic": True, "textColor": "#ff0000"}},
                ],
            )
        )
        batch = compile_changes(proposal)
        update = batch.requests[0]["updateCells"]
        self.assertEqual(update["fields"], "textFormatRuns")
        runs = update["rows"][0]["values"][0]["textFormatRuns"]
        self.assertEqual(
            runs[1]["format"]["foregroundColorStyle"], {"rgbColor": {"red": 1.0, "green": 0.0, "blue": 0.0}}
        )
        self.assertEqual(engine.classify(proposal, set()), ({"edit"}, True))

        reviewed = cli.target(self._runs_http([cell]), proposal)
        self.assertEqual(reviewed.previous[(0, 0, 0)]["textFormatRuns"], cell["textFormatRuns"])
        self.assertEqual(reviewed.batch.rich, ['"明細"!A1'])
        rendered = "\n".join(row.text for row in reviewed.ticket.render_model)
        self.assertIn("部分書式の変更", rendered)
        self.assertIn("あいう", rendered)
        self.assertIn("ABC", rendered)

    def test_text_format_runs_fetches_entered_value_and_warns_on_smart_chip(self):
        seen = []
        holder = [
            {"userEnteredValue": {"stringValue": "保持"}, "chipRuns": [{"startIndex": 0, "chip": {"richTextId": "x"}}]}
        ]

        def fetch(_book, *, params):
            seen.append(params)
            if "ranges" not in params:
                return metadata()
            return {
                "spreadsheetId": SID,
                "sheets": [
                    {
                        "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                        "data": [{"startRow": 0, "startColumn": 0, "rowData": [{"values": [holder[0]]}]}],
                    }
                ],
            }

        http = Mock()
        http.fetch_sheet_metadata.side_effect = fetch
        proposal = plan(op("textFormatRuns", range="A1", runs=[{"startIndex": 0, "style": {"bold": True}}]))
        reviewed = cli.target(http, proposal)
        ranged = [params for params in seen if "ranges" in params]
        self.assertTrue(ranged)
        # The entered string drives boundary checks and the before/after
        # display, so a runs-only plan must request it alongside the runs.
        for field in ("userEnteredValue", "textFormatRuns", "chipRuns"):
            self.assertIn(field, ranged[0]["fields"])
        self.assertEqual(reviewed.batch.rich, ['"明細"!A1'])
        rendered = "\n".join(row.text for row in reviewed.ticket.render_model)
        self.assertIn("スマートチップがあります", rendered)
        self.assertIn("部分書式やリンク，スマートチップが失われる可能性があります", rendered)
        holder[0] = {
            "userEnteredValue": {"stringValue": "保持"},
            "chipRuns": [{"startIndex": 0, "chip": {"richTextId": "別"}}],
        }
        with self.assertRaises(ReviewError) as stopped:
            cli.apply_once(http, proposal, reviewed)
        self.assertEqual(stopped.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def test_text_format_runs_reject_bad_boundaries_and_conflicts(self):
        holder = [{"userEnteredValue": {"stringValue": "😀ab"}}]
        ok = plan(
            op(
                "textFormatRuns",
                range="A1",
                runs=[{"startIndex": 0, "style": {"bold": True}}, {"startIndex": 2, "style": {"italic": True}}],
            )
        )
        cli.target(self._runs_http(holder), ok)  # 😀 occupies UTF-16 units 0-1
        split = plan(
            op(
                "textFormatRuns",
                range="A1",
                runs=[{"startIndex": 0, "style": {"bold": True}}, {"startIndex": 1, "style": {"italic": True}}],
            )
        )
        with self.assertRaises(ReviewError):
            cli.target(self._runs_http(holder), split)
        beyond = plan(
            op(
                "textFormatRuns",
                range="A1",
                runs=[{"startIndex": 0, "style": {"bold": True}}, {"startIndex": 99, "style": {"italic": True}}],
            )
        )
        with self.assertRaises(ReviewError):
            cli.target(self._runs_http(holder), beyond)
        for bad_cell in ({"userEnteredValue": {"numberValue": 3}}, {}):
            with self.subTest(bad_cell=bad_cell), self.assertRaises(ReviewError):
                cli.target(self._runs_http([bad_cell]), ok)
        for bad in (
            op("textFormatRuns", range="A1", runs=[{"startIndex": 1, "style": {"bold": True}}]),
            op(
                "textFormatRuns",
                range="A1",
                runs=[{"startIndex": 2, "style": {"bold": True}}, {"startIndex": 2, "style": {"italic": True}}],
            ),
            op("textFormatRuns", range="A1", runs=[{"startIndex": 0, "style": {"background": "#ffffff"}}]),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                plan(bad)
        with self.assertRaises(ReviewError):
            plan(
                op("write", range="A1", values=[["置換"]]),
                op("textFormatRuns", range="A1", runs=[{"startIndex": 0, "style": {"bold": True}}]),
            )
        with self.assertRaises(ReviewError):
            plan(
                op("textFormatRuns", range="A1", runs=[{"startIndex": 0, "style": {"bold": True}}]),
                op("format", range="A1", style={"bold": True}),
            )
        with self.assertRaises(ReviewError):
            plan(
                op("textFormatRuns", range="A1", runs=[{"startIndex": 0, "style": {"bold": True}}]),
                op("textFormatRuns", range="A1", runs=[{"startIndex": 0, "style": {"italic": True}}]),
            )

    def test_text_format_runs_clear_is_destructive_and_change_stops_send(self):
        cell = {
            "userEnteredValue": {"stringValue": "保持"},
            "textFormatRuns": [{"startIndex": 0, "format": {"bold": True}, "text": "保持"}],
        }
        clearing = plan(op("textFormatRuns", range="A1", runs=[]))
        self.assertTrue(cli.destructive(clearing.changes[0]))
        self.assertEqual(cli.default_choices(clearing, cli.approval_groups(clearing)), [False])
        holder = [cell]
        http = self._runs_http(holder)
        reviewed = cli.target(http, clearing)
        self.assertEqual(reviewed.batch.requests[0]["updateCells"]["rows"][0]["values"][0], {"textFormatRuns": []})
        holder[0] = {"userEnteredValue": {"stringValue": "別人"}}
        with self.assertRaises(ReviewError) as stopped:
            cli.apply_once(http, clearing, reviewed)
        self.assertEqual(stopped.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def test_banding_add_update_delete(self):
        from spsheet_write import engine

        meta = self.meta_with_objects()
        add = plan(op("bandingAdd", range="A1:F20", firstBandColor="#ffffff", secondBandColor="#eeeeee"))
        batch = compile_changes(add, metadata())
        banded = batch.requests[0]["addBanding"]["bandedRange"]
        self.assertEqual(banded["range"]["endRowIndex"], 20)
        self.assertEqual(
            banded["rowProperties"]["firstBandColorStyle"], {"rgbColor": {"red": 1.0, "green": 1.0, "blue": 1.0}}
        )
        self.assertIn("交互の背景色を追加", batch.lines[0])
        self.assertEqual(engine.classify(add, set()), ({"edit"}, True))

        update = plan(op("bandingUpdate", id=42, range="A1:F10", firstBandColor="#ffffff", secondBandColor="#eeeeee"))
        batch = compile_changes(update, meta)
        request = batch.requests[0]["updateBanding"]
        self.assertEqual(request["bandedRange"]["bandedRangeId"], 42)
        self.assertEqual(
            request["fields"], "range,rowProperties.firstBandColorStyle,rowProperties.secondBandColorStyle"
        )
        text = "\n".join(batch.lines)
        self.assertIn("範囲 A1:F20 → A1:F10", text)
        self.assertIn("最初の帯の色 #ff0000 → #ffffff", text)
        self.assertEqual(engine.classify(update, set()), ({"edit"}, True))

        delete = plan(op("bandingDelete", id=42))
        batch = compile_changes(delete, meta)
        self.assertEqual(batch.requests[0], {"deleteBanding": {"bandedRangeId": 42}})
        self.assertIn("交互の背景色 A1:F20 を削除します", batch.lines[0])
        self.assertEqual(engine.classify(delete, set()), ({"delete"}, True))

        for bad, meta_arg in (
            (
                op("bandingUpdate", id="missing", range="A1:F10", firstBandColor="#ffffff", secondBandColor="#eeeeee"),
                meta,
            ),
            (op("bandingDelete", id="missing"), meta),
            (op("bandingAdd", range="A1:F2", firstBandColor="red", secondBandColor="#eeeeee"), None),
            (op("bandingAdd", range="A1:F2", firstBandColor="#ffffff"), None),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                compile_changes(plan(bad), meta_arg)

    def test_protection_add_and_remove(self):
        import copy

        from spsheet_write import engine

        meta = metadata()
        meta["sheets"][0]["protectedRanges"] = [
            {"protectedRangeId": 5, "range": {"sheetId": 0}, "description": "合成の説明"}
        ]
        warn = plan(op("protect", range="A1:F1", warningOnly=True))
        batch = compile_changes(warn, metadata())
        added = batch.requests[0]["addProtectedRange"]["protectedRange"]
        self.assertEqual((added["range"]["endColumnIndex"], added["warningOnly"]), (6, True))
        self.assertNotIn("editors", added)
        # Editing rights are named in the review, and nobody is added silently.
        lock = plan(op("protect", warningOnly=False, editors=["person@example.com"]))
        batch = compile_changes(lock, metadata())
        self.assertEqual(
            batch.requests[0]["addProtectedRange"]["protectedRange"],
            {
                "range": {"sheetId": 0},
                "warningOnly": False,
                "editors": {"users": ["person@example.com"], "domainUsersCanEdit": False},
            },
        )
        text = "\n".join(row.text for row in changes.review_rows(lock, batch))
        for expected in ("タブ全体", "オーナーとspsheetの接続アカウント，person@example.com", "編集できなくなります"):
            self.assertIn(expected, text)
        for proposal in (warn, lock):
            self.assertEqual(engine.classify(proposal, {(0, "明細")}), ({"managed"}, True))  # always asks a person

        remove = plan(op("unprotect", id=5))
        batch = compile_changes(remove, meta)
        self.assertEqual(batch.requests[0], {"deleteProtectedRange": {"protectedRangeId": 5}})
        self.assertIn("解除する保護　タブ全体（編集できる人を制限）", batch.lines[0])
        self.assertEqual(engine.classify(remove, set()), ({"delete"}, True))
        # A protection backed by a named range is never shown as the whole tab.
        backed = copy.deepcopy(meta)
        backed["sheets"][0]["protectedRanges"] = [{"protectedRangeId": 5, "namedRangeId": "n1"}]
        with self.assertRaises(ReviewError) as unknown:
            compile_changes(remove, backed)
        self.assertEqual(unknown.exception.reason, "manual_review_required")
        area = dict(sheetId=0, startRowIndex=0, endRowIndex=2, startColumnIndex=0, endColumnIndex=1)
        backed["namedRanges"] = [{"namedRangeId": "n1", "name": "Total", "range": area}]
        line = compile_changes(remove, backed).lines[0]
        self.assertIn("Total", line)
        self.assertIn("A1:A2", line)
        self.assertNotIn("タブ全体", line)
        for grid, shown in (
            (dict(startColumnIndex=2, endColumnIndex=3), "C1:C"),
            (dict(startRowIndex=1, endRowIndex=5), "A2:5"),
            (dict(startRowIndex=1), "A2:"),
            (dict(endRowIndex=1, endColumnIndex=1), "A1"),
        ):
            self.assertEqual(changes._range_a1(grid), shown)
        self.assertEqual(cli.default_choices(remove, cli.approval_groups(remove)), [False])

        for bad in (
            op("protect", range="A1"),
            op("protect", warningOnly="yes"),
            op("protect", warningOnly=True, editors=["person@example.com"]),
            op("protect", warningOnly=False, editors=["person"]),
            # The reviewed address must look like the one that is sent.
            op("protect", warningOnly=False, editors=["a@\u202emoc.example"]),
            op("protect", warningOnly=False, editors=["a@example.com", "a@example.com\u200b"]),
            op("protect", warningOnly=False, editors=["a@\x1b[31mexample.com"]),
            op("unprotect", id=6),
            op("unprotect", id="5"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                compile_changes(plan(bad), meta)

        http = Mock()
        http.fetch_sheet_metadata.side_effect = [copy.deepcopy(meta)]
        reviewed = cli.target(http, remove)
        meta["sheets"][0]["protectedRanges"][0]["warningOnly"] = True
        http.fetch_sheet_metadata.side_effect = [meta]
        with self.assertRaises(ReviewError) as stopped:
            cli.apply_once(http, remove, reviewed)
        self.assertEqual(stopped.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def test_banding_change_stops_before_send(self):
        import copy

        meta = self.meta_with_objects()
        proposal = plan(op("bandingDelete", id=42))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [copy.deepcopy(meta)]
        reviewed = cli.target(http, proposal)
        changed = copy.deepcopy(meta)
        changed["sheets"][0]["bandedRanges"] = []
        http.fetch_sheet_metadata.side_effect = [changed]
        with self.assertRaises(ReviewError):
            cli.apply_once(http, proposal, reviewed)
        http.batch_update.assert_not_called()

    def test_group_add_then_delete_or_update_of_same_range_is_rejected(self):
        add = op("groupAdd", axis="ROWS", start=5, count=5)
        for follow in (
            op("groupDelete", axis="ROWS", start=5, count=5),
            op("groupUpdate", axis="ROWS", start=5, count=5, collapsed=True),
        ):
            with self.subTest(follow=follow["op"]), self.assertRaises(ReviewError):
                plan(add, follow)
        # Adding the same existing range again, recreating a deleted group,
        # and a different tab/axis/range are unchanged.
        plan(add, dict(add))
        plan(op("groupDelete", axis="ROWS", start=5, count=5), add)
        plan(add, op("groupDelete", axis="COLUMNS", start=5, count=5))
        plan(add, op("groupDelete", axis="ROWS", start=6, count=5))
        other_tab = ChangePlan(
            SID, "グループ", {"明細": 0, "集計": 1}, [add, op("groupDelete", "集計", axis="ROWS", start=5, count=5)]
        )
        self.assertEqual(len(other_tab.changes), 2)

    def test_dimension_groups(self):
        from spsheet_write import engine

        meta = self.meta_with_objects()
        add = plan(op("groupAdd", axis="ROWS", start=5, count=5))
        batch = compile_changes(add, metadata())
        self.assertEqual(
            batch.requests[0],
            {"addDimensionGroup": {"range": {"sheetId": 0, "dimension": "ROWS", "startIndex": 4, "endIndex": 9}}},
        )
        self.assertIn("行 5～9をグループ化", batch.lines[0])
        self.assertEqual(engine.classify(add, set()), ({"edit"}, True))

        update = plan(op("groupUpdate", axis="ROWS", start=5, count=5, collapsed=False))
        batch = compile_changes(update, meta)
        self.assertEqual(
            batch.requests[0],
            {
                "updateDimensionGroup": {
                    "dimensionGroup": {
                        "range": {"sheetId": 0, "dimension": "ROWS", "startIndex": 4, "endIndex": 9},
                        "depth": 1,
                        "collapsed": False,
                    },
                    "fields": "collapsed",
                }
            },
        )
        self.assertIn("行 5～9のグループ　折りたたみ中 → 展開する", batch.lines[0])
        self.assertEqual(engine.classify(update, set()), ({"edit"}, True))

        delete = plan(op("groupDelete", axis="COLUMNS", start=2, count=2))
        batch = compile_changes(delete)
        self.assertEqual(batch.requests[0]["deleteDimensionGroup"]["range"]["dimension"], "COLUMNS")
        self.assertIn("列 2～3のグループ化を解除", batch.lines[0])
        self.assertTrue(cli.destructive(delete.changes[0]))
        self.assertEqual(engine.classify(delete, set()), ({"delete"}, True))

        for bad, meta_arg in (
            (op("groupDelete", axis="ROWS", start=6, count=5), meta),
            (op("groupUpdate", axis="ROWS", start=5, count=5, collapsed="yes"), meta),
            (op("groupAdd", axis="ROWS", start=100, count=5), meta),
            (op("groupAdd", axis="SHEET", start=1, count=1), None),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                compile_changes(plan(bad), meta_arg)

    def test_group_collapse_change_stops_before_send(self):
        import copy

        meta = self.meta_with_objects()
        proposal = plan(op("groupUpdate", axis="ROWS", start=5, count=5, collapsed=False))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [copy.deepcopy(meta)]
        reviewed = cli.target(http, proposal)
        changed = copy.deepcopy(meta)
        changed["sheets"][0]["rowGroups"][0]["collapsed"] = False
        http.fetch_sheet_metadata.side_effect = [changed]
        with self.assertRaises(ReviewError) as stopped:
            cli.apply_once(http, proposal, reviewed)
        self.assertEqual(stopped.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def test_banding_id_must_be_an_integer(self):
        import copy

        meta = self.meta_with_objects()
        # 0 is a valid bandedRangeId; strings, bools and negatives are not.
        zero_meta = copy.deepcopy(meta)
        zero_meta["sheets"][0]["bandedRanges"][0]["bandedRangeId"] = 0
        batch = compile_changes(plan(op("bandingDelete", id=0)), zero_meta)
        self.assertEqual(batch.requests[0], {"deleteBanding": {"bandedRangeId": 0}})
        for bad_id in ("42", True, -1, 42.0, None):
            with self.subTest(bad_id=bad_id), self.assertRaises(ReviewError):
                compile_changes(plan(op("bandingDelete", id=bad_id)), meta)
        # A bool in the fetched state must not match the integer 1.
        bool_meta = copy.deepcopy(meta)
        bool_meta["sheets"][0]["bandedRanges"][0]["bandedRangeId"] = True
        with self.assertRaises(ReviewError):
            compile_changes(plan(op("bandingDelete", id=1)), bool_meta)

    def test_dimension_group_depth_is_strict(self):
        import copy

        meta = self.meta_with_objects()
        update = op("groupUpdate", axis="ROWS", start=5, count=5, collapsed=False)
        # Without a fetched state the draft names no depth; the payload path
        # (snapshot at review and again before sending) always carries it.
        draft = compile_changes(plan(update)).requests[0]["updateDimensionGroup"]
        self.assertEqual(draft["fields"], "collapsed")
        self.assertNotIn("depth", draft["dimensionGroup"])
        # Two groups sharing one range at different depths cannot be named.
        ambiguous = copy.deepcopy(meta)
        ambiguous["sheets"][0]["rowGroups"].append(
            {
                "range": {"sheetId": 0, "dimension": "ROWS", "startIndex": 4, "endIndex": 9},
                "depth": 2,
                "collapsed": False,
            }
        )
        for change in (update, op("groupDelete", axis="ROWS", start=5, count=5)):
            with self.subTest(change=change), self.assertRaises(ReviewError) as caught:
                compile_changes(plan(change), ambiguous)
            self.assertEqual(caught.exception.reason, "manual_review_required")
        # A missing or non-integer existing depth stops the update.
        for broken in ({}, {"depth": True}, {"depth": "1"}):
            broken_meta = copy.deepcopy(meta)
            broken_meta["sheets"][0]["rowGroups"] = [
                {
                    "range": {"sheetId": 0, "dimension": "ROWS", "startIndex": 4, "endIndex": 9},
                    "collapsed": True,
                    **broken,
                }
            ]
            with self.subTest(broken=broken), self.assertRaises(ReviewError) as caught:
                compile_changes(plan(update), broken_meta)
            self.assertEqual(caught.exception.reason, "manual_review_required")

    def test_group_depth_change_stops_before_send(self):
        import copy

        meta = self.meta_with_objects()
        proposal = plan(op("groupUpdate", axis="ROWS", start=5, count=5, collapsed=False))
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [copy.deepcopy(meta)]
        reviewed = cli.target(http, proposal)
        changed = copy.deepcopy(meta)
        changed["sheets"][0]["rowGroups"][0]["depth"] = 2
        http.fetch_sheet_metadata.side_effect = [changed]
        with self.assertRaises(ReviewError) as stopped:
            cli.apply_once(http, proposal, reviewed)
        self.assertEqual(stopped.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

    def pivot_meta(self):
        meta = metadata()
        meta["sheets"].append(
            {
                "properties": {
                    "sheetId": 1,
                    "title": "集計",
                    "sheetType": "GRID",
                    "gridProperties": {"rowCount": 10, "columnCount": 5},
                }
            }
        )
        return meta

    def pivot_plan(self, *changes):
        return ChangePlan(SID, "ピボット更新", {"明細": 0, "集計": 1}, list(changes))

    def old_pivot(self, func="SUM"):
        return {
            "source": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 50, "startColumnIndex": 0, "endColumnIndex": 3},
            "rows": [{"sourceColumnOffset": 0, "showTotals": True}],
            "values": [{"sourceColumnOffset": 2, "summarizeFunction": func, "name": "合計"}],
            "valueLayout": "HORIZONTAL",
        }

    def test_pivot_update_and_delete_compile(self):
        from spsheet_write import engine

        update = self.pivot_plan(
            op(
                "pivotUpdate",
                "集計",
                range="B2",
                source="明細",
                area="A1:C50",
                groups=["A"],
                metrics=[["AVERAGE", "C", "合計"]],
            )
        )
        batch = compile_changes(update)
        cells = batch.requests[0]["updateCells"]
        self.assertEqual(cells["start"], {"sheetId": 1, "rowIndex": 1, "columnIndex": 1})
        self.assertEqual(cells["fields"], "pivotTable")
        pivot = cells["rows"][0]["values"][0]["pivotTable"]
        self.assertEqual(pivot["values"][0]["summarizeFunction"], "AVERAGE")
        self.assertEqual(engine.classify(update, set()), ({"edit"}, True))
        # The source tab stays in the same approval group as the pivot update.
        mixed = self.pivot_plan(
            op("write", range="A1", values=[[1]]),
            op(
                "pivotUpdate",
                "集計",
                range="B2",
                source="明細",
                area="A1:C50",
                groups=["A"],
                metrics=[["SUM", "C", "合計"]],
            ),
        )
        self.assertEqual(cli.approval_groups(mixed), [[0, 1]])

        delete = self.pivot_plan(op("pivotDelete", "集計", range="B2"))
        batch = compile_changes(delete)
        self.assertEqual(batch.requests[0]["updateCells"]["rows"], [{"values": [{}]}])
        self.assertTrue(cli.destructive(delete.changes[0]))
        self.assertEqual(engine.classify(delete, set()), ({"delete"}, True))
        self.assertEqual(cli.default_choices(delete, cli.approval_groups(delete)), [False])

        for bad in (
            op(
                "pivotUpdate",
                "集計",
                range="B2:C2",
                source="明細",
                area="A1:C50",
                groups=["A"],
                metrics=[["SUM", "C", "合計"]],
            ),
            op(
                "pivotUpdate",
                "集計",
                range="B2",
                source="不明",
                area="A1:C50",
                groups=["A"],
                metrics=[["SUM", "C", "合計"]],
            ),
            op(
                "pivotUpdate",
                "明細",
                range="B2",
                source="明細",
                area="A1:C50",
                groups=["A"],
                metrics=[["SUM", "C", "合計"]],
            ),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                compile_changes(self.pivot_plan(bad))

    def test_pivot_update_groups_metrics_type_validation_matches_creation(self):
        # pivotUpdate must apply the same list-typed groups/metrics check as
        # pivot creation: a string such as "AB" or tuples must not be read
        # as column letters / metric triples by Pivot itself.
        bad_shapes = [
            ("AB", [["SUM", "C", "合計"]]),
            ("A", [["SUM", "C", "合計"]]),
            (("A", "B"), [["SUM", "C", "合計"]]),
            (None, [["SUM", "C", "合計"]]),
            (["A"], (["SUM", "C", "合計"],)),
            (["A"], [("SUM", "C", "合計")]),
            (["A"], "SUM"),
            (["A"], ["SUM"]),
            (["A"], None),
        ]
        for groups, metrics in bad_shapes:
            with self.subTest(groups=groups, metrics=metrics):
                update = op(
                    "pivotUpdate", "集計", range="B2", source="明細", area="A1:C50", groups=groups, metrics=metrics
                )
                with self.assertRaises(ReviewError):
                    compile_changes(self.pivot_plan(update))
                # The creation path rejects the same shapes.
                with self.assertRaises(ReviewError):
                    compile_changes(
                        ChangePlan(
                            SID,
                            "ピボット作成",
                            {"明細": 0},
                            [
                                op("add", "集計", rows=10, cols=5),
                                op("pivot", "集計", source="明細", area="A1:C50", groups=groups, metrics=metrics),
                            ],
                        )
                    )
        # The list-typed form still compiles.
        batch = compile_changes(
            self.pivot_plan(
                op(
                    "pivotUpdate",
                    "集計",
                    range="B2",
                    source="明細",
                    area="A1:C50",
                    groups=["A"],
                    metrics=[["SUM", "C", "合計"]],
                )
            )
        )
        self.assertEqual(batch.requests[0]["updateCells"]["fields"], "pivotTable")

    def test_writes_overlapping_pivot_output_quadrant_are_rejected(self):
        pivot = op("pivot", "入力", source="明細", area="B1:F", groups=["C"], metrics=[["SUM", "F", "金額"]])
        # A pivot created on a tab added by the same plan anchors at A1, so
        # every cell is at or below-right of the anchor.
        for changes in (
            (ADD, pivot, op("write", "入力", range="B2", values=[[1]])),
            (ADD, op("write", "入力", range="B2", values=[[1]]), pivot),
            (ADD, pivot, op("write", "入力", range="A1", values=[[1]])),
        ):
            with self.subTest(changes=[c["op"] for c in changes]), self.assertRaises(ReviewError):
                plan(*changes)
        # On an existing tab the anchor is the pivotUpdate cell (B2 here):
        # cells wholly above it or wholly to its left are outside the
        # output quadrant, cells at or below-right of it are rejected.
        update = op(
            "pivotUpdate",
            "集計",
            range="B2",
            source="明細",
            area="A1:C50",
            groups=["A"],
            metrics=[["SUM", "C", "合計"]],
        )
        for cell_ref in ("A1", "A5", "E1", "B1", "A2"):
            with self.subTest(allowed=cell_ref):
                compile_changes(self.pivot_plan(update, op("write", "集計", range=cell_ref, values=[[1]])))
                compile_changes(self.pivot_plan(op("write", "集計", range=cell_ref, values=[[1]]), update))
        for cell_ref in ("C3", "B5", "E2"):
            with self.subTest(rejected=cell_ref):
                with self.assertRaises(ReviewError):
                    compile_changes(self.pivot_plan(update, op("write", "集計", range=cell_ref, values=[[1]])))
                with self.assertRaises(ReviewError):
                    compile_changes(self.pivot_plan(op("write", "集計", range=cell_ref, values=[[1]]), update))
        with self.assertRaises(ReviewError):
            compile_changes(self.pivot_plan(update, op("write", "集計", range="A1:B2", values=[[1, 2], [3, 4]])))
        # Another pivot on the same tab is not a cell write, in either order.
        other = {**update, "range": "H1"}
        compile_changes(self.pivot_plan(update, other))
        compile_changes(self.pivot_plan(other, update))
        compile_changes(self.pivot_plan(op("pivotDelete", "集計", range="H2"), update))

    def test_pivot_snapshot_review_and_race(self):
        current = {"pivot": self.old_pivot()}
        meta = self.pivot_meta()

        def fetch(_sid, params):
            if "ranges" in params:
                self.assertIn("pivotTable", params["fields"])
                values = [{"pivotTable": current["pivot"]}] if current["pivot"] else [{}]
                return {
                    "spreadsheetId": SID,
                    "sheets": [
                        {
                            "properties": {"sheetId": 1, "title": "集計", "sheetType": "GRID"},
                            "data": [{"startRow": 1, "startColumn": 1, "rowData": [{"values": values}]}],
                        }
                    ],
                }
            return meta

        http = Mock()
        http.fetch_sheet_metadata.side_effect = fetch
        proposal = self.pivot_plan(
            op(
                "pivotUpdate",
                "集計",
                range="B2",
                source="明細",
                area="A1:C50",
                groups=["A"],
                metrics=[["AVERAGE", "C", "合計"]],
            )
        )
        reviewed = cli.target(http, proposal)
        text = "\n".join(row.text for row in reviewed.ticket.render_model)
        self.assertIn("変更前のピボットテーブル", text)
        self.assertIn("集計結果が変わります", text)
        self.assertIn("C列の合計", text)
        current["pivot"] = self.old_pivot("MAX")
        with self.assertRaises(ReviewError) as stopped:
            cli.apply_once(http, proposal, reviewed)
        self.assertEqual(stopped.exception.reason, "observation_changed")
        http.batch_update.assert_not_called()

        # A deleted pivot cannot be updated or deleted again.
        current["pivot"] = None
        with self.assertRaises(ReviewError) as stopped:
            cli.target(http, proposal)
        self.assertEqual(stopped.exception.reason, "target_changed")
        http.batch_update.assert_not_called()

    def rich_pivot(self):
        return {
            "source": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 50, "startColumnIndex": 0, "endColumnIndex": 3},
            "rows": [{"sourceColumnOffset": 0, "showTotals": False, "sortOrder": "DESCENDING"}],
            "columns": [{"sourceColumnOffset": 1, "showTotals": True, "sortOrder": "ASCENDING"}],
            "filterSpecs": [{"columnOffsetIndex": 2, "filterCriteria": {"visibleByDefault": True}}],
            "values": [
                {
                    "sourceColumnOffset": 2,
                    "summarizeFunction": "SUM",
                    "name": "合計",
                    "calculatedDisplayType": "PERCENT_OF_GRAND_TOTAL",
                }
            ],
            "valueLayout": "VERTICAL",
        }

    def pivot_meta_with_data(self, pivot):
        meta = self.pivot_meta()
        meta["sheets"][1]["data"] = [
            {"startRow": 1, "startColumn": 1, "rowData": [{"values": [{"pivotTable": pivot}]}]}
        ]
        return meta

    def test_pivot_update_keeps_unexpressed_settings(self):
        import copy

        meta = self.pivot_meta_with_data(self.rich_pivot())
        proposal = self.pivot_plan(
            op(
                "pivotUpdate",
                "集計",
                range="B2",
                source="明細",
                area="A1:C50",
                groups=["A"],
                metrics=[["SUM", "C", "合計"]],
            )
        )
        batch = compile_changes(proposal, meta)
        pivot = batch.requests[0]["updateCells"]["rows"][0]["values"][0]["pivotTable"]
        self.assertEqual(pivot["valueLayout"], "VERTICAL")
        self.assertEqual(pivot["rows"][0]["showTotals"], False)
        self.assertEqual(pivot["rows"][0]["sortOrder"], "DESCENDING")
        self.assertEqual(pivot["columns"], [{"sourceColumnOffset": 1, "showTotals": True, "sortOrder": "ASCENDING"}])
        self.assertEqual(pivot["filterSpecs"][0]["columnOffsetIndex"], 2)
        self.assertEqual(pivot["values"][0]["calculatedDisplayType"], "PERCENT_OF_GRAND_TOTAL")
        text = "\n".join(batch.lines)
        for kept in (
            "列分類を保持",
            "フィルタを保持",
            "値のレイアウト VERTICAL を保持",
            "並びを保持",
            "総計の設定を保持",
            "集計表示の設定を保持",
        ):
            self.assertIn(kept, text)
        # Carrying settings over must not mutate the observed pivot.
        self.assertEqual(
            meta["sheets"][1]["data"][0]["rowData"][0]["values"][0]["pivotTable"]["rows"][0]["sortOrder"], "DESCENDING"
        )

        # A shifted source rectangle remaps offsets by absolute column.
        shifted_meta = self.pivot_meta_with_data(copy.deepcopy(self.rich_pivot()))
        shifted = self.pivot_plan(
            op(
                "pivotUpdate",
                "集計",
                range="B2",
                source="明細",
                area="B1:D50",
                groups=["B"],
                metrics=[["SUM", "C", "合計"]],
            )
        )
        batch = compile_changes(shifted, shifted_meta)
        pivot = batch.requests[0]["updateCells"]["rows"][0]["values"][0]["pivotTable"]
        self.assertEqual(pivot["columns"][0]["sourceColumnOffset"], 0)
        self.assertEqual(pivot["filterSpecs"][0]["columnOffsetIndex"], 1)
        self.assertEqual(pivot["values"][0]["calculatedDisplayType"], "PERCENT_OF_GRAND_TOTAL")
        # The old A-column group leaves the proposal, so its settings are named as lost.
        self.assertIn("消える分類の設定は保持されません", "\n".join(batch.lines))

        # A column group outside the new source cannot be remapped: reject.
        narrow_meta = self.pivot_meta_with_data(copy.deepcopy(self.rich_pivot()))
        narrow = self.pivot_plan(
            op(
                "pivotUpdate",
                "集計",
                range="B2",
                source="明細",
                area="A1:B50",
                groups=["A"],
                metrics=[["SUM", "B", "合計"]],
            )
        )
        with self.assertRaises(ReviewError) as stopped:
            compile_changes(narrow, narrow_meta)
        self.assertEqual(stopped.exception.reason, "manual_review_required")

    def test_pivot_update_preservation_survives_snapshot_and_recompile(self):
        from spsheet_write.changes import omit_unchanged

        current = {"pivot": self.rich_pivot()}
        meta = self.pivot_meta()

        def fetch(_sid, params):
            if "ranges" in params:
                values = [{"pivotTable": current["pivot"]}] if current["pivot"] else [{}]
                return {
                    "spreadsheetId": SID,
                    "sheets": [
                        {
                            "properties": {"sheetId": 1, "title": "集計", "sheetType": "GRID"},
                            "data": [{"startRow": 1, "startColumn": 1, "rowData": [{"values": values}]}],
                        }
                    ],
                }
            return meta

        http = Mock()
        http.fetch_sheet_metadata.side_effect = fetch
        proposal = self.pivot_plan(
            op(
                "pivotUpdate",
                "集計",
                range="B2",
                source="明細",
                area="A1:C50",
                groups=["A"],
                metrics=[["SUM", "C", "合計"]],
            )
        )
        reviewed = cli.target(http, proposal)
        pivot = reviewed.batch.requests[0]["updateCells"]["rows"][0]["values"][0]["pivotTable"]
        self.assertEqual(pivot["valueLayout"], "VERTICAL")
        self.assertEqual(pivot["columns"][0]["sourceColumnOffset"], 1)
        self.assertIn(b"VERTICAL", reviewed.batch.payload)
        text = "\n".join(row.text for row in reviewed.ticket.render_model)
        self.assertIn("列分類を保持", text)
        self.assertIn("フィルタを保持", text)
        self.assertIn("列分類 B列", text)
        self.assertIn("値のレイアウト VERTICAL", text)
        # Approval validation recompiles with the catalog meta; the payload
        # must still carry the preserved settings instead of diverging.
        fresh = compile_changes(proposal, reviewed.meta)
        omit_unchanged(proposal, fresh, reviewed.previous or {})
        self.assertEqual(fresh.payload, reviewed.batch.payload)

    def test_pivot_update_blocks_later_structural_operation_on_source(self):
        update = op(
            "pivotUpdate",
            "集計",
            range="B2",
            source="明細",
            area="A1:C50",
            groups=["A"],
            metrics=[["SUM", "C", "合計"]],
        )
        for later in (
            op("insert", "明細", axis="ROWS", start=2, count=1),
            op("remove", "明細", axis="COLUMNS", start=2, count=1),
        ):
            with self.subTest(later=later["op"]), self.assertRaises(ReviewError):
                compile_changes(self.pivot_plan(update, later))
