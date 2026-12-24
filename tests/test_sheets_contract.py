"""Offline contract: Sheets v4 Discovery revision 20261209 and the locked gspread transport."""

import ast
import json
import math
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
from spsheet_auto import inventory_fetch, inventory_headings
from spsheet_core import access_scopes, google
from spsheet_get import structure
from spsheet_get.cell_fetch import FIELDS, SHEET_FIELDS
from spsheet_write import cli, sheet_review
from spsheet_write.changes import ChangePlan, ReviewError, SendRejected, observe
from test_changes import ADD, WRITE, op, plan
from test_write import PLAN, SID, metadata

# Projections from Google's published Discovery document, not from spsheet's masks.
FIXTURES = Path(__file__).parent / "fixtures"
DISCOVERY = json.loads((FIXTURES / "sheets-get-20261209.json").read_text("utf-8"))
BATCH = json.loads((FIXTURES / "sheets-batch-20261209.json").read_text("utf-8"))
INCLUDED = "COMMENTS_VIEW_MODE_INCLUDED"
REMOVE = op("remove", axis="ROWS", start=1, count=1)
MIXED = plan(
    ADD,
    op("name", "入力", range="A1", name="Unit"),
    op("chart", "入力", range="A1:C10", kind="LINE", title="折れ線", anchor="E1"),
    dict(WRITE, sheet="入力"),
)


def projection(fields):
    """Validate the name and parent of every selected field in our parenthesized subset."""
    paths = set()

    def visit(nodes, schema, prefix):
        for node in nodes:
            name = node.func.id if isinstance(node, ast.Call) else node.id
            child = DISCOVERY["properties"][schema][name]
            paths.add(prefix + name)
            if isinstance(node, ast.Call):
                if node.keywords or not node.args:
                    raise ValueError("invalid selector")
                visit(node.args, child, prefix + name + ".")

    # Only parse a tuple of names/calls. No evaluation or execution.
    visit(ast.parse(f"({fields},)", mode="eval").body.elts, "Spreadsheet", "")
    return paths


def grid(start_row=0, start_col=0):
    # Google may omit startRow/startColumn=0 and trailing empty rows.
    block = {}
    if start_row:
        block["startRow"] = start_row
    if start_col:
        block["startColumn"] = start_col
    return {
        "spreadsheetId": SID,
        "commentsViewMode": INCLUDED,
        "sheets": [{"properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"}, "data": [block]}],
    }


def ack(request):
    if "duplicateSheet" in request:
        body = request["duplicateSheet"]
        return {"duplicateSheet": {"properties": dict(sheetId=body["newSheetId"], title=body["newSheetName"])}}
    if "addSheet" in request:
        return request
    if "addNamedRange" in request:
        return {"addNamedRange": {"namedRange": dict(request["addNamedRange"]["namedRange"], namedRangeId="nr")}}
    if "addChart" in request:
        return {"addChart": {"chart": dict(request["addChart"]["chart"], chartId=7)}}
    if "addBanding" in request:
        # bandedRangeId is an integer; 0 is a valid ID.
        return {"addBanding": {"bandedRange": dict(request["addBanding"]["bandedRange"], bandedRangeId=0)}}
    if "addProtectedRange" in request:
        added = dict(request["addProtectedRange"]["protectedRange"], protectedRangeId=5)
        return {"addProtectedRange": {"protectedRange": added}}
    if "addDimensionGroup" in request:
        return {
            "addDimensionGroup": {"dimensionGroups": [{"range": request["addDimensionGroup"]["range"], "depth": 1}]}
        }
    if "deleteDimensionGroup" in request:
        # Deleting the last group omits the now-empty dimensionGroups field.
        return {"deleteDimensionGroup": {}}
    # updateBanding, deleteBanding, updateDimensionGroup and the other
    # empty-response operations reply with {} (handled by the fallthrough).
    if "deleteConditionalFormatRule" in request:
        return {
            "deleteConditionalFormatRule": {
                "rule": {
                    "ranges": [{"sheetId": 0}],
                    "booleanRule": {
                        "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": "=A1>0"}]},
                        "format": {"textFormat": {"bold": True}},
                    },
                }
            }
        }
    if "updateConditionalFormatRule" in request:
        body = request["updateConditionalFormatRule"]
        rule = body["rule"]
        return {"updateConditionalFormatRule": {"newIndex": body["index"], "oldRule": rule, "newRule": rule}}
    if "updateEmbeddedObjectPosition" in request:
        body = request["updateEmbeddedObjectPosition"]
        overlay = body["newPosition"]["overlayPosition"]
        anchor = overlay.get("anchorCell") if isinstance(overlay.get("anchorCell"), dict) else {}
        position = {"overlayPosition": overlay}
        if "sheetId" in anchor:
            position = {"sheetId": anchor["sheetId"], **position}
        return {"updateEmbeddedObjectPosition": {"position": position}}
    return {}


class SheetsContract(unittest.TestCase):
    def transport(self, *responses, post=None):
        # Keep gspread, AuthorizedSession and requests. Fake credentials and stop at the wire.
        with (
            patch.object(google, "os", SimpleNamespace(environ={})),
            patch.object(google.gspread, "service_account") as account,
        ):
            client = google.HTTPClient(auth=None, session=Mock())
            client.auth = Mock()
            account.return_value.http_client = client
            http = google.writer()
        session = self.enterContext(http.session)
        session.trust_env = False
        queue = iter(responses)

        def send(request, **kwargs):
            self.assertEqual(kwargs["timeout"], google.TIMEOUT)
            if request.method == "GET":
                self.assertEqual(urlsplit(request.url).path, "/v4/spreadsheets/" + SID)
                payload = next(queue)
            else:
                body, payload = post
                self.assertEqual(request.method, BATCH["method"])
                self.assertEqual(request.url, BATCH["url"].format(spreadsheetId=SID))
                self.assertEqual(request.headers["Content-Type"], "application/json")
                self.assertEqual(request.body, body)
                self.assertFalse(kwargs["allow_redirects"])
                self.assertEqual(session.get_adapter(request.url).max_retries.total, 0)
            if payload is None:
                raise TimeoutError
            reply = requests.Response()
            reply.status_code = payload if type(payload) is int else 200
            if reply.status_code != 200:
                payload = {"error": {"code": reply.status_code, "message": "synthetic"}}
            reply._content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            return reply

        session.send = Mock(side_effect=send)
        return http

    def test_discovery_batch_update(self):
        schemas, visited = BATCH["schemas"], set()
        primitives = {"integer": (int,), "number": (int, float), "boolean": (bool,), "string": (str,)}

        def check(schema, value):
            if isinstance(schema, list):  # enum
                self.assertIn(value, schema)
            elif schema.endswith("[]"):
                self.assertIsInstance(value, list)
                for item in value:
                    check(schema[:-2], item)
            elif schema in primitives:
                self.assertIn(type(value), primitives[schema])  # False is not the integer 0.
                if schema == "integer":
                    self.assertTrue(-(2**31) <= value < 2**31, value)
                if schema == "number":
                    self.assertTrue(math.isfinite(value))
            else:
                visited.add(schema)
                self.assertIsInstance(value, dict)
                for key, child in value.items():
                    self.assertIn(key, schemas[schema], schema)
                    check(schemas[schema][key], child)

        # FieldMask roots are implicit per the REST method descriptions. Check intent as well
        # as existence: another valid field (or *) could silently overwrite unrelated data.
        masks = {
            "appendCells": ("CellData", ["userEnteredValue"]),
            "updateCells": ("CellData", ["userEnteredValue"]),
            "repeatCell": (
                "CellData",
                [
                    "userEnteredFormat.textFormat.bold",
                    "userEnteredFormat.textFormat.foregroundColorStyle",
                    "userEnteredFormat.backgroundColorStyle",
                    "userEnteredFormat.numberFormat",
                    "userEnteredFormat.borders.bottom",
                ],
            ),
            "updateSheetProperties": ("SheetProperties", ["title"]),
            "updateNamedRange": ("NamedRange", ["range"]),
            "updateDimensionProperties": ("DimensionProperties", ["pixelSize"]),
            "updateDimensionGroup": ("DimensionGroup", ["collapsed"]),
            # Rooted at OverlayPosition (the newPosition value): only
            # the specified parts are updated.
            "updateEmbeddedObjectPosition": ("OverlayPosition", ["anchorCell", "widthPixels"]),
        }
        # Every request kind the body can emit in a batch. A kind added to
        # the body without a case (or a fixture schema) fails below.
        generated_kinds = {
            "addBanding",
            "addChart",
            "addConditionalFormatRule",
            "addDimensionGroup",
            "addNamedRange",
            "addProtectedRange",
            "addSheet",
            "appendCells",
            "appendDimension",
            "autoResizeDimensions",
            "deleteBanding",
            "deleteConditionalFormatRule",
            "deleteDimension",
            "deleteDimensionGroup",
            "deleteEmbeddedObject",
            "deleteNamedRange",
            "deleteProtectedRange",
            "deleteSheet",
            "duplicateSheet",
            "insertDimension",
            "mergeCells",
            "moveDimension",
            "repeatCell",
            "setDataValidation",
            "sortRange",
            "unmergeCells",
            "updateBanding",
            "updateBorders",
            "updateCells",
            "updateChartSpec",
            "updateConditionalFormatRule",
            "updateDimensionGroup",
            "updateDimensionProperties",
            "updateEmbeddedObjectPosition",
            "updateNamedRange",
            "updateSheetProperties",
            "updateSpreadsheetProperties",
        }
        self.assertEqual(set(schemas["Request"]), generated_kinds)
        self.assertLessEqual(set(schemas["Response"]), generated_kinds)
        actual_kinds = set()
        cases = {
            "addSheet addNamedRange addChart updateCells": MIXED,
            "addSheet updateCells": PLAN,
            "deleteDimension": plan(REMOVE),
            "updateSheetProperties": plan(op("rename", title="別名")),
            "deleteSheet": plan(op("delete")),
            "appendCells": plan(op("append", values=[["x", 1, False]])),
            "insertDimension": plan(op("insert", axis="ROWS", start=1, count=1)),
            "appendDimension": plan(op("insert", axis="ROWS", start=101, count=1)),
            "moveDimension": plan(op("move", axis="ROWS", start=1, count=1, before=4)),
            "repeatCell": plan(
                op(
                    "format",
                    range="A1",
                    style={
                        "bold": False,
                        "textColor": None,
                        "background": "#438DEF",
                        "number": "CURRENCY",
                        "borders": {"bottom": {"style": "SOLID", "color": "#123456"}},
                    },
                )
            ),
            "updateBorders": plan(
                op(
                    "format",
                    range="A1:C5",
                    style={"borders": {"outer": {"style": "SOLID", "color": "#123456"}, "inner": {"style": "DOTTED"}}},
                )
            ),
            "addConditionalFormatRule": plan(op("conditional", range="A1", formula="=A1>1", style={"bold": True})),
            "updateConditionalFormatRule": plan(
                dict(op("conditional", range="A1", index=0, formula="=A1>2", style={"bold": True}), action="update")
            ),
            "deleteConditionalFormatRule": plan(dict(op("conditional", range="A1", index=0), action="delete")),
            "setDataValidation": plan(op("validation", range="C2:C5", choices=["1", "2"], filteredRowsIncluded=True)),
            "setDataValidation#boolean": plan(
                op("validation", range="C2:C5", type="BOOLEAN", filteredRowsIncluded=False)
            ),
            "setDataValidation#range": plan(
                op("validation", range="C2:C5", type="ONE_OF_RANGE", source="=明細!A2:A10")
            ),
            "setDataValidation#clear": plan(op("validation", range="C2:C5", clear=True, filteredRowsIncluded=True)),
            "sortRange": plan(op("sort", range="B2:C20", column="C", order="ASCENDING")),
            "updateNamedRange": plan(op("redefine", range="A2", name="合計", id="orig")),
            "deleteNamedRange": plan(op("unname", name="合計", id="orig")),
            "updateChartSpec": plan(op("chartUpdate", id=7, range="A1:B3", kind="LINE", title="推移")),
            "updateChartSpec#pie": plan(op("chartUpdate", id=7, range="A1:B11", kind="PIE", title="円")),
            "updateChartSpec#histogram": plan(op("chartUpdate", id=7, range="A1:A11", kind="HISTOGRAM", title="分布")),
            "addChart#pie": plan(op("chart", range="A1:B10", kind="PIE", title="円", anchor="E1")),
            "addChart#histogram": plan(op("chart", range="A1:B10", kind="HISTOGRAM", title="分布", anchor="E1")),
            "addChart#column": plan(op("chart", range="A1:B10", kind="COLUMN", title="棒", anchor="E1")),
            "addChart#bar": plan(op("chart", range="A1:B10", kind="BAR", title="横棒", anchor="E1")),
            "addChart#area": plan(op("chart", range="A1:B10", kind="AREA", title="面", anchor="E1")),
            "addChart#scatter": plan(op("chart", range="A1:B10", kind="SCATTER", title="散布", anchor="E1")),
            "addChart#combo": plan(op("chart", range="A1:C10", kind="COMBO", title="複合", anchor="E1")),
            "duplicateSheet updateSheetProperties": plan(op("duplicate", "部門別", source="明細")),
            "deleteEmbeddedObject": plan(op("chartDelete", id=7)),
            "updateEmbeddedObjectPosition": plan(op("chartPosition", id=7, anchor="E1", width=800)),
            "updateSpreadsheetProperties": plan(op("spreadsheetProperties", locale="en_US", timeZone="UTC")),
            "updateCells#textFormatRuns": plan(
                op("textFormatRuns", range="A1", runs=[{"startIndex": 0, "style": {"bold": True}}])
            ),
            "updateDimensionProperties": plan(op("dimension", axis="COLUMNS", start=2, count=1, size=120)),
            "autoResizeDimensions": plan(op("dimension", axis="ROWS", start=2, count=2)),
            "mergeCells": plan(op("merge", range="A1:B2", mode="MERGE_ALL")),
            "unmergeCells": plan(op("unmerge", range="A1:B2")),
            "addBanding": plan(op("bandingAdd", range="A1:B3", firstBandColor="#ffffff", secondBandColor="#eeeeee")),
            "updateBanding": plan(
                op("bandingUpdate", id=42, range="A1:B3", firstBandColor="#ffffff", secondBandColor="#eeeeee")
            ),
            "deleteBanding": plan(op("bandingDelete", id=42)),
            "addProtectedRange": plan(op("protect", range="A1:B3", warningOnly=False, editors=["a@example.com"])),
            "addProtectedRange#tab": plan(op("protect", warningOnly=True)),
            "deleteProtectedRange": plan(op("unprotect", id=5)),
            "addDimensionGroup": plan(op("groupAdd", axis="ROWS", start=2, count=2)),
            "updateDimensionGroup": plan(op("groupUpdate", axis="ROWS", start=2, count=2, collapsed=True)),
            "deleteDimensionGroup": plan(op("groupDelete", axis="ROWS", start=2, count=2)),
            "updateCells#pivotUpdate": ChangePlan(
                SID,
                "ピボット更新",
                {"明細": 0, "集計": 1},
                [
                    op(
                        "pivotUpdate",
                        "集計",
                        range="A1",
                        source="明細",
                        area="A1:B3",
                        groups=["A"],
                        metrics=[["SUM", "B", "合計"]],
                    )
                ],
            ),
            "addConditionalFormatRule#gradient": plan(
                op(
                    "conditional",
                    range="A1",
                    gradient={
                        "minpoint": {"type": "NUMBER", "value": "0", "color": "#f8696b"},
                        "maxpoint": {"type": "NUMBER", "value": "100", "color": "#63be7b"},
                    },
                )
            ),
            "setDataValidation#number": plan(op("validation", range="C2:C5", type="NUMBER_GREATER", values=["0"])),
        }
        for kinds, proposal in cases.items():
            expected_kinds = [k.split("#", 1)[0] for k in kinds.split()]
            actual_kinds.update(expected_kinds)
            with self.subTest(kinds=kinds):
                meta = metadata(INCLUDED)
                if kinds == "deleteSheet":
                    meta["sheets"].append({"properties": {"sheetId": 1, "title": "残り", "sheetType": "GRID"}})
                if kinds in ("updateNamedRange", "deleteNamedRange"):
                    meta["namedRanges"] = [{"namedRangeId": "orig", "name": "合計", "range": {"sheetId": 0}}]
                if kinds in ("updateConditionalFormatRule", "deleteConditionalFormatRule"):
                    meta["sheets"][0]["conditionalFormats"] = [
                        {
                            "ranges": [
                                {
                                    "sheetId": 0,
                                    "startRowIndex": 0,
                                    "endRowIndex": 1,
                                    "startColumnIndex": 0,
                                    "endColumnIndex": 1,
                                }
                            ],
                            "booleanRule": {
                                "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": "=A1>0"}]},
                                "format": {"textFormat": {"bold": True}},
                            },
                        }
                    ]
                if kinds.startswith("updateChartSpec") or kinds in (
                    "deleteEmbeddedObject",
                    "updateEmbeddedObjectPosition",
                ):

                    def chart_source(column, bottom=3):
                        return {
                            "sourceRange": {
                                "sources": [
                                    {
                                        "sheetId": 0,
                                        "startRowIndex": 0,
                                        "endRowIndex": bottom,
                                        "startColumnIndex": column,
                                        "endColumnIndex": column + 1,
                                    }
                                ]
                            }
                        }

                    if kinds == "updateChartSpec#pie":
                        old_spec = {
                            "title": "旧円",
                            "pieChart": {
                                "legendPosition": "RIGHT_LEGEND",
                                "threeDimensional": True,
                                "domain": chart_source(0, 11),
                                "series": chart_source(1, 11),
                            },
                        }
                    elif kinds == "updateChartSpec#histogram":
                        old_spec = {
                            "title": "旧分布",
                            "histogramChart": {
                                "legendPosition": "BOTTOM_LEGEND",
                                "series": [{"data": chart_source(0, 11), "barColorStyle": {"themeColor": "ACCENT2"}}],
                            },
                        }
                    else:
                        old_spec = {
                            "title": "旧",
                            "basicChart": {
                                "chartType": "LINE",
                                "headerCount": 1,
                                "domains": [{"domain": chart_source(0)}],
                                "series": [{"series": chart_source(1)}],
                            },
                        }
                    meta["sheets"][0]["charts"] = [{"chartId": 7, "spec": old_spec}]
                if kinds in ("updateBanding", "deleteBanding"):
                    meta["sheets"][0]["bandedRanges"] = [
                        {
                            "bandedRangeId": 42,
                            "range": {
                                "sheetId": 0,
                                "startRowIndex": 0,
                                "endRowIndex": 3,
                                "startColumnIndex": 0,
                                "endColumnIndex": 2,
                            },
                        }
                    ]
                if kinds == "deleteProtectedRange":
                    meta["sheets"][0]["protectedRanges"] = [{"protectedRangeId": 5, "range": {"sheetId": 0}}]
                if kinds == "unmergeCells":
                    meta["sheets"][0]["merges"] = [
                        {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 2, "startColumnIndex": 0, "endColumnIndex": 2}
                    ]
                if kinds in ("updateDimensionGroup", "deleteDimensionGroup"):
                    meta["sheets"][0]["rowGroups"] = [
                        {
                            "range": {"sheetId": 0, "dimension": "ROWS", "startIndex": 1, "endIndex": 3},
                            "depth": 1,
                            "collapsed": False,
                        }
                    ]
                pivot_ranged = None
                if kinds == "updateCells#textFormatRuns":
                    pivot_ranged = {
                        "spreadsheetId": SID,
                        "sheets": [
                            {
                                "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                                "data": [{"rowData": [{"values": [{"userEnteredValue": {"stringValue": "合成"}}]}]}],
                            }
                        ],
                    }
                if kinds == "updateDimensionProperties":
                    pivot_ranged = {
                        "spreadsheetId": SID,
                        "sheets": [
                            {
                                "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                                "data": [{"startRow": 0, "startColumn": 1, "columnMetadata": [{"pixelSize": 100}]}],
                            }
                        ],
                    }
                if kinds == "autoResizeDimensions":
                    pivot_ranged = {
                        "spreadsheetId": SID,
                        "sheets": [
                            {
                                "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                                "data": [
                                    {
                                        "startRow": 1,
                                        "startColumn": 0,
                                        "rowMetadata": [{"pixelSize": 21}, {"pixelSize": 21}],
                                    }
                                ],
                            }
                        ],
                    }
                if kinds == "updateCells#pivotUpdate":
                    meta["sheets"].append(
                        {
                            "properties": {
                                "sheetId": 1,
                                "title": "集計",
                                "sheetType": "GRID",
                                "gridProperties": {"rowCount": 10, "columnCount": 3},
                            }
                        }
                    )
                    pivot_ranged = {
                        "spreadsheetId": SID,
                        "commentsViewMode": INCLUDED,
                        "sheets": [
                            {
                                "properties": {"sheetId": 1, "title": "集計", "sheetType": "GRID"},
                                "data": [
                                    {
                                        "rowData": [
                                            {
                                                "values": [
                                                    {
                                                        "pivotTable": {
                                                            "source": {
                                                                "sheetId": 0,
                                                                "startRowIndex": 0,
                                                                "endRowIndex": 3,
                                                                "startColumnIndex": 0,
                                                                "endColumnIndex": 2,
                                                            },
                                                            "rows": [{"sourceColumnOffset": 0}],
                                                            "values": [
                                                                {"sourceColumnOffset": 1, "summarizeFunction": "SUM"}
                                                            ],
                                                        }
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ],
                            }
                        ],
                    }
                ranged = (
                    pivot_ranged
                    if pivot_ranged is not None
                    else grid(1, 2)
                    if expected_kinds == ["setDataValidation"]
                    else grid(1, 1)
                    if expected_kinds == ["sortRange"]
                    else grid()
                )
                reviewed = cli.target(self.transport(meta, ranged), proposal, allocations={"入力": 99, "部門別": 99})
                payload = reviewed.ticket.payload
                body = json.loads(payload)
                self.assertEqual(body.keys(), {"requests"})
                check(BATCH["request"], body)
                self.assertEqual([list(r) for r in body["requests"]], [[k] for k in expected_kinds])
                replies = []
                for request in body["requests"]:
                    ((kind, data),) = request.items()
                    if kind in masks:
                        root, expected = masks[kind]
                        if kind == "updateCells" and any(
                            change["op"] in ("pivot", "pivotUpdate", "pivotDelete") for change in proposal.changes
                        ):
                            expected = ["pivotTable"]
                        if kind == "updateCells" and any(
                            change["op"] == "textFormatRuns" for change in proposal.changes
                        ):
                            expected = ["textFormatRuns"]
                        if kind == "updateSheetProperties" and any(
                            change["op"] == "duplicate" for change in proposal.changes
                        ):
                            expected = ["hidden"]
                        self.assertIn("fields", data)
                        self.assertCountEqual(data["fields"].split(","), expected)
                        for path in expected:
                            parent = root
                            for field in path.split("."):
                                parent = schemas[parent][field]
                    if kind == "updateChartSpec":
                        # No field mask: the whole merged spec replaces the old one.
                        self.assertNotIn("fields", data)
                    replies.append(ack(request))
                result = {"spreadsheetId": SID, "replies": replies}
                check(BATCH["response"], result)
                http = self.transport(meta, ranged, post=(payload, result))
                cli.apply_once(http, proposal, reviewed)
                self.assertEqual(sum(c.args[0].method == "POST" for c in http.session.send.call_args_list), 1)
                http.auth.refresh.assert_not_called()
        self.assertEqual(actual_kinds, generated_kinds)
        self.assertEqual(visited, schemas.keys())

    def test_unconfirmed_batch_reply_is_not_success_or_retried(self):
        body = cli.target(self.transport(metadata()), MIXED, allocations={"入力": 99}).ticket.payload
        sheet, named, chart, empty = map(ack, json.loads(body)["requests"])

        def result(*replies):
            return {"spreadsheetId": SID, "replies": replies}

        malformed = (
            b"not json",
            {"spreadsheetId": SID},
            result(),
            result(sheet, named, chart, empty) | {"spreadsheetId": "wrong"},
            result(named, sheet, chart, empty),
            result(sheet, named, chart, sheet),
            result({"addSheet": {"properties": {"sheetId": 98}}}, named, chart, empty),
            result(sheet, {"addNamedRange": {"namedRange": {"name": "other", "namedRangeId": "nr"}}}, chart, empty),
            result(sheet, {"addNamedRange": {"namedRange": {"name": "Unit"}}}, chart, empty),
            result(sheet, named, {"addChart": {"chart": {}}}, empty),
            result(sheet, named, {"addChart": {"chart": {"chartId": False}}}, empty),
        )
        for error, cases in (
            (RuntimeError, malformed),
            (SendRejected, (401, 429)),
            (google.APIError, (307, 500)),
            (TimeoutError, (None,)),
        ):
            for reply in cases:
                with self.subTest(reply=reply):
                    http = self.transport(post=(body, reply))
                    with self.assertRaises(error):
                        sheet_review.send_batch(http, SID, body)
                    http.session.send.assert_called_once()
                    http.auth.refresh.assert_not_called()

    def test_no_response_batch_reply_names_share_one_constant(self):
        self.assertIsInstance(google.NO_RESPONSE, frozenset)
        # updateEmbeddedObjectPosition replies with a position, not nothing.
        self.assertNotIn("updateEmbeddedObjectPosition", google.NO_RESPONSE)
        # add/deleteDimensionGroup reply with dimensionGroups, not nothing.
        self.assertNotIn("addDimensionGroup", google.NO_RESPONSE)
        self.assertNotIn("deleteDimensionGroup", google.NO_RESPONSE)
        for request_type in (
            "updateBorders",
            "deleteSheet",
            "updateSheetProperties",
            "appendDimension",
            "insertDimension",
            "deleteDimension",
            "moveDimension",
            "sortRange",
            "appendCells",
            "updateCells",
            "repeatCell",
            "addConditionalFormatRule",
            "setDataValidation",
            "updateNamedRange",
            "deleteNamedRange",
            "updateChartSpec",
            "deleteEmbeddedObject",
            "updateDimensionProperties",
            "autoResizeDimensions",
            "mergeCells",
            "unmergeCells",
            "updateBanding",
            "deleteBanding",
            "updateDimensionGroup",
            "updateSpreadsheetProperties",
        ):
            self.assertIn(request_type, google.NO_RESPONSE)
            self.assertTrue(google._matches_batch_reply({request_type: {}}, {}))
        self.assertFalse(google._matches_batch_reply({"unknown": {}}, {}))

    def test_banding_and_dimension_group_ack_shapes(self):
        matches = google._matches_batch_reply
        dim = {"sheetId": 0, "dimension": "ROWS", "startIndex": 1, "endIndex": 3}
        group = {"range": dim, "depth": 1}
        add_group = {"addDimensionGroup": {"range": dim}}
        delete_group = {"deleteDimensionGroup": {"range": dim}}
        # Zero-valued range fields may be omitted, as may collapsed=false.
        defaulted = {"range": {"dimension": "ROWS", "endIndex": 3}, "depth": 1}
        for reply in (
            {"addDimensionGroup": {"dimensionGroups": [group]}},
            {"addDimensionGroup": {"dimensionGroups": [group, group]}},
            {"addDimensionGroup": {"dimensionGroups": [defaulted]}},
            {
                "addDimensionGroup": {
                    "dimensionGroups": [dict(group, range=dict(dim, sheetId=0, startIndex=0), collapsed=True)]
                }
            },
        ):
            self.assertTrue(matches(add_group, reply), reply)
        bad_groups = [
            {"junk": 1},
            {},
            1,
            {"depth": 1},
            {"range": dim},
            dict(group, depth=0),
            dict(group, depth=True),
            dict(group, depth="1"),
            dict(group, collapsed=1),
            dict(group, extra={}),
            {"range": dict(dim, dimension="DIMENSION_UNSPECIFIED"), "depth": 1},
            {"range": dict(dim, sheetId=True), "depth": 1},
            {"range": dict(dim, startIndex=-1), "depth": 1},
            {"range": {"sheetId": 0, "dimension": "ROWS", "startIndex": 1}, "depth": 1},
            {"range": dict(dim, endIndex=1), "depth": 1},
            {"range": dict(dim, extra=1), "depth": 1},
        ]
        for reply in (
            {},
            {"addDimensionGroup": {}},
            {"dimensionGroups": [group]},
            {"addDimensionGroup": {"dimensionGroups": None}},
            {"addDimensionGroup": {"dimensionGroups": []}},
            {"addDimensionGroup": {"dimensionGroups": [group], "extra": {}}},
            {"addDimensionGroup": {"dimensionGroups": [group]}, "deleteDimensionGroup": {"dimensionGroups": [group]}},
            *({"addDimensionGroup": {"dimensionGroups": [bad]}} for bad in bad_groups),
        ):
            self.assertFalse(matches(add_group, reply), reply)
        # Deleting the last group may omit the empty dimensionGroups field,
        # and deleting one of several returns the remaining groups. An
        # explicit null is not that omission.
        for reply in (
            {"deleteDimensionGroup": {}},
            {"deleteDimensionGroup": {"dimensionGroups": []}},
            {"deleteDimensionGroup": {"dimensionGroups": [group]}},
            {"deleteDimensionGroup": {"dimensionGroups": [defaulted]}},
        ):
            self.assertTrue(matches(delete_group, reply), reply)
        for reply in (
            {},
            {"dimensionGroups": []},
            {"deleteDimensionGroup": {"dimensionGroups": None}},
            {"deleteDimensionGroup": {"dimensionGroups": "none"}},
            {"deleteDimensionGroup": {"dimensionGroups": [{}]}},
            {"deleteDimensionGroup": {"dimensionGroups": [{"junk": 1}]}},
            {"deleteDimensionGroup": {"bogus": []}},
        ):
            self.assertFalse(matches(delete_group, reply), reply)

        add_banding = {"addBanding": {"bandedRange": {"range": {"sheetId": 0}}}}
        for banded_id in (0, 42):
            self.assertTrue(
                matches(
                    add_banding, {"addBanding": {"bandedRange": {"bandedRangeId": banded_id, "range": {"sheetId": 0}}}}
                ),
                banded_id,
            )
        for reply in (
            {},
            {"addBanding": {}},
            {"addBanding": {"bandedRange": {}}},
            {"addBanding": {"bandedRange": {"bandedRangeId": True}}},
            {"addBanding": {"bandedRange": {"bandedRangeId": "42"}}},
            {"addBanding": {"bandedRange": {"bandedRangeId": 42}, "extra": {}}},
            {"bandedRange": {"bandedRangeId": 42}},
        ):
            self.assertFalse(matches(add_banding, reply), reply)

        # These operations reply with an empty object only.
        for request_type in (
            "updateDimensionProperties",
            "autoResizeDimensions",
            "mergeCells",
            "unmergeCells",
            "updateBanding",
            "deleteBanding",
            "updateDimensionGroup",
        ):
            request = {request_type: {}}
            self.assertTrue(matches(request, {}), request_type)
            for reply in (
                {request_type: {}},
                {request_type: {"bandedRangeId": 42}},
                {"addChart": {"chart": {"chartId": 7}}},
            ):
                self.assertFalse(matches(request, reply), (request_type, reply))

    def test_duplicate_sheet_ack_must_match_requested_identity(self):
        request = {"duplicateSheet": {"sourceSheetId": 4, "newSheetId": 98, "newSheetName": "_BACKUP_売上"}}
        self.assertTrue(
            google._matches_batch_reply(
                request, {"duplicateSheet": {"properties": {"sheetId": 98, "title": "_BACKUP_売上"}}}
            )
        )
        for reply in (
            {"duplicateSheet": {"properties": {"sheetId": 99, "title": "_BACKUP_売上"}}},
            {"duplicateSheet": {"properties": {"sheetId": 98, "title": "_BACKUP_別"}}},
            {"duplicateSheet": {"properties": {"title": "_BACKUP_売上"}}},
            {"duplicateSheet": {"properties": {"sheetId": 98}}},
            {"duplicateSheet": {"properties": {"sheetId": True, "title": "_BACKUP_売上"}}},
            {
                "duplicateSheet": {"properties": {"sheetId": 98, "title": "_BACKUP_売上"}},
                "addSheet": {"properties": {"sheetId": 98}},
            },
        ):
            with self.subTest(reply=reply):
                self.assertFalse(google._matches_batch_reply(request, reply))

    def test_embedded_object_position_ack_must_match_requested_overlay(self):
        requested_overlay = {"anchorCell": {"sheetId": 0, "rowIndex": 0, "columnIndex": 4}, "widthPixels": 800}
        request = {
            "updateEmbeddedObjectPosition": {
                "objectId": 7,
                "newPosition": {"overlayPosition": requested_overlay},
                "fields": "anchorCell,widthPixels",
            }
        }
        # Unspecified parts (height, offsets) are kept by the server.
        good_overlay = dict(requested_overlay, offsetXPixels=12, offsetYPixels=34, heightPixels=400)
        good_position = {"sheetId": 0, "overlayPosition": good_overlay}

        def reply(position):
            return {"updateEmbeddedObjectPosition": {"position": position}}

        self.assertTrue(google._matches_batch_reply(request, reply(good_position)))
        # Zero-valued anchorCell fields and a zero sheetId may be omitted.
        self.assertTrue(
            google._matches_batch_reply(
                request, reply({"overlayPosition": dict(good_overlay, anchorCell={"columnIndex": 4})})
            )
        )
        # Width-only: an unspecified anchorCell may come back, but only as a
        # GridCoordinate (sheetId/rowIndex/columnIndex integers).
        width_request = {
            "updateEmbeddedObjectPosition": {
                "objectId": 7,
                "newPosition": {"overlayPosition": {"widthPixels": 900}},
                "fields": "widthPixels",
            }
        }
        width_overlay = dict(good_overlay, widthPixels=900)
        self.assertTrue(
            google._matches_batch_reply(width_request, reply({"sheetId": 0, "overlayPosition": width_overlay}))
        )
        self.assertFalse(
            google._matches_batch_reply(
                width_request,
                reply(
                    {
                        "sheetId": 0,
                        "overlayPosition": dict(
                            width_overlay, anchorCell={"sheetId": 0, "rowIndex": 0, "columnIndex": 4, "bogus": 1}
                        ),
                    }
                ),
            )
        )
        for bad_reply in (
            {},
            {"updateEmbeddedObjectPosition": {}},
            reply({}),
            reply({"sheetId": 0}),
            reply({"sheetId": 9, "overlayPosition": good_overlay}),
            reply({"sheetId": 0, "newSheet": True, "overlayPosition": good_overlay}),
            reply({"sheetId": 0, "newSheet": 0, "overlayPosition": good_overlay}),
            reply({"sheetId": 0, "overlayPosition": good_overlay, "bogus": 1}),
            reply({"sheetId": 0, "overlayPosition": dict(good_overlay, widthPixels=801)}),
            reply({"sheetId": 0, "overlayPosition": dict(good_overlay, widthPixels=False)}),
            reply(
                {
                    "sheetId": 0,
                    "overlayPosition": dict(good_overlay, anchorCell={"sheetId": 0, "rowIndex": 1, "columnIndex": 4}),
                }
            ),
            reply(
                {
                    "sheetId": 0,
                    "overlayPosition": dict(good_overlay, anchorCell={"sheetId": 9, "rowIndex": 0, "columnIndex": 4}),
                }
            ),
            reply({"sheetId": 0, "overlayPosition": {k: v for k, v in good_overlay.items() if k != "widthPixels"}}),
            reply({"sheetId": 0, "overlayPosition": dict(good_overlay, bogus=1)}),
            reply({"sheetId": 0, "overlayPosition": dict(good_overlay, offsetXPixels="12")}),
            {"updateEmbeddedObjectPosition": {"position": good_position, "extra": {}}},
            {**reply(good_position), "addChart": {"chart": {"chartId": 7}}},
            {"addChart": {"chart": {"chartId": 7}}},
        ):
            with self.subTest(reply=bad_reply):
                self.assertFalse(google._matches_batch_reply(request, bad_reply))
        # The old request forms (position/sheetId at the root and prefixed
        # field names) are not accepted against a well-formed reply either.
        for bad_request in (
            {
                "updateEmbeddedObjectPosition": {
                    "objectId": 7,
                    "position": {"sheetId": 0, "overlayPosition": requested_overlay},
                    "fields": "overlayPosition.anchorCell,overlayPosition.widthPixels",
                }
            },
            {
                "updateEmbeddedObjectPosition": {
                    "objectId": 7,
                    "newPosition": {"overlayPosition": requested_overlay},
                    "fields": "overlayPosition.anchorCell,overlayPosition.widthPixels",
                }
            },
        ):
            with self.subTest(request=bad_request):
                self.assertFalse(google._matches_batch_reply(bad_request, reply(good_position)))

    def test_discovery_masks_and_actual_get_parameters(self):
        for fields in (
            structure.META_FIELDS,
            structure.HEADER_FIELDS,
            structure.GRID_FIELDS,
            structure.GRID_FIELDS_NO_FORMAT,
            structure.FORMAT_FIELDS,
            structure.GRID_FIELDS.replace("dataValidation(", "dataValidation(inputMessage,"),
            FIELDS,
            SHEET_FIELDS,
            access_scopes.BOOK_FIELDS,
            access_scopes.TAB_FIELDS,
            inventory_fetch._HEADING_SIGNALS,
            inventory_headings.FIELDS,
        ):
            with self.subTest(fields=fields):
                self.assertIn("sheets.properties.sheetId", projection(fields))
        write = plan(op("write", range="A1", values=[[1]]))
        fmt = plan(op("format", range="A1", style={"bold": True, "borders": {"bottom": {"style": "SOLID"}}}))
        cond = plan(op("conditional", range="A1", formula="=A1>0", style={"bold": True}))
        for proposal, removing, count in (
            (PLAN, False, 1),
            (write, False, 2),
            (fmt, False, 2),
            (cond, False, 1),
            (plan(REMOVE), True, 2),
        ):
            with self.subTest(proposal=proposal):
                meta, data = metadata(INCLUDED), grid()
                if not removing:
                    del meta["commentsViewMode"], data["commentsViewMode"]
                http = self.transport(meta, data)
                cli.target(http, proposal)
                self.assertEqual(http.session.send.call_count, count)
                for index, call in enumerate(http.session.send.call_args_list):
                    query = parse_qs(urlsplit(call.args[0].url).query)
                    self.assertLessEqual(query.keys(), DISCOVERY["query"].keys())
                    paths = projection(query["fields"][0])
                    self.assertIn("spreadsheetId", paths)
                    self.assertNotIn("comments", paths)  # No comment threads or authors.
                    self.assertEqual("sheets.data" in paths, bool(index) or removing)
                    if removing:
                        self.assertIn(INCLUDED, DISCOVERY["query"]["commentsViewMode"])
                        self.assertEqual(query["commentsViewMode"], [INCLUDED])
                        self.assertTrue({"sheets.commentAnchors", "commentsViewMode"} <= paths)
                        if not index:
                            self.assertTrue({"sheets.drawings", "sheets.embeddedImages"} <= paths)
                            self.assertEqual(
                                {p for p in paths if p.startswith("sheets.data.rowData.values.")},
                                {
                                    "sheets.data.rowData.values.pivotTable" + suffix
                                    for suffix in ("", ".source", ".dataSourceId")
                                },
                            )
                        else:
                            self.assertIn("sheets.data.rowMetadata.developerMetadata.metadataId", paths)
                    else:
                        self.assertNotIn("commentsViewMode", query)
                        self.assertFalse(
                            paths
                            & {"sheets.drawings", "sheets.embeddedImages", "sheets.commentAnchors", "commentsViewMode"}
                        )

    def test_actual_read_masks_get_whole_chart_and_book_properties(self):
        # The snapshot read must return whole charts (spec and position) for
        # chart operations and the book locale/timeZone for book operations,
        # also on the removing path where the removal field set is used.
        cases = (
            (dict(objects=True), {"sheets.charts"}),
            (dict(book=True), {"properties.locale", "properties.timeZone"}),
            (dict(objects=True, book=True), {"sheets.charts", "properties.locale", "properties.timeZone"}),
            (
                dict(removing=True, objects=True, book=True),
                {"sheets.charts", "properties.locale", "properties.timeZone"},
            ),
            (dict(removing=True, book=True), {"sheets.charts", "properties.locale", "properties.timeZone"}),
        )
        for kwargs, expected in cases:
            with self.subTest(kwargs=kwargs):
                seen = []

                def fetch(_spreadsheet_id, params, seen=seen):
                    seen.append(params)
                    return metadata(INCLUDED)

                http = Mock()
                http.fetch_sheet_metadata.side_effect = fetch
                observe(http, SID, **kwargs)
                self.assertEqual(len(seen), 1)
                paths = projection(seen[0]["fields"])
                self.assertTrue(expected <= paths)
                # Selecting the parent alone returns the whole chart object;
                # a sub-selection would appear as deeper paths instead.
                self.assertNotIn("sheets.charts.spec", paths)
                self.assertNotIn("sheets.charts.position", paths)

    def test_refused_removal_does_not_retry_with_fewer_fields(self):
        for code in (400, 403):
            for responses in ([code], [metadata(INCLUDED), code]):
                with self.subTest(code=code, calls=len(responses)):
                    http = self.transport(*responses)
                    with self.assertRaises(google.APIError) as exc:
                        cli.target(http, plan(REMOVE))
                    self.assertEqual(exc.exception.response.status_code, code)
                    self.assertEqual(http.session.send.call_count, len(responses))

    def test_default_zero_does_not_substitute_for_missing_identity(self):
        proposal = plan(op("write", range="A1", values=[[1]]))
        meta, ranged = metadata(), grid()
        del meta["sheets"][0]["properties"]["sheetId"]
        del ranged["sheets"][0]["properties"]["sheetId"]
        observed = cli.target(self.transport(meta, ranged), proposal)
        self.assertEqual(observed.batch.requests[0]["updateCells"]["range"]["sheetId"], 0)
        meta = metadata()
        meta["sheets"][0]["properties"]["sheetId"] = 9
        ranged = grid()
        del ranged["sheets"][0]["properties"]["sheetId"]
        with self.assertRaises(ReviewError):
            cli.target(self.transport(meta, ranged), ChangePlan(SID, "照合", {"明細": 9}, proposal.changes))
        meta["sheets"].extend(
            [{"properties": {"sheetId": 0, "title": "一"}}, {"properties": {"title": "二", "sheetType": "GRID"}}]
        )
        with self.assertRaises(ReviewError):
            cli.target(self.transport(meta), ChangePlan(SID, "照合", {"明細": 9}, [op("append", values=[[1]])]))

    def test_failed_recheck_cannot_reserve_dispatch(self):
        proposal = plan(REMOVE)
        for case in ("book", "absent-id", "anchor", "dimension", "unconfirmed"):
            with self.subTest(case=case):
                after = grid()
                tab = after["sheets"][0]
                if case == "book":
                    after["spreadsheetId"] = "B" * 24
                elif case == "absent-id":
                    del tab["properties"]["sheetId"]
                    del tab["properties"]["sheetType"]
                elif case == "anchor":
                    tab["commentAnchors"] = [{"range": {"sheetId": 0, "endRowIndex": 1, "endColumnIndex": 1}}]
                elif case == "dimension":
                    tab["data"][0]["rowMetadata"] = [{"developerMetadata": [{"metadataId": 7}]}]
                else:
                    del after["commentsViewMode"]
                http = self.transport(metadata(INCLUDED), grid(), metadata(INCLUDED), after)
                reviewed = cli.target(http, proposal)
                before = Mock()
                with self.assertRaises(ReviewError):
                    cli.apply_once(http, proposal, reviewed, before_send=before)
                before.assert_not_called()
                self.assertEqual(http.session.send.call_count, 4)

    def test_encoded_ranges_have_a_byte_budget_and_exact_a1_names(self):
        title = "例" * 98 + "'表"
        meta = metadata()
        meta["sheets"][0]["properties"]["title"] = title
        proposal = ChangePlan(
            SID, "範囲", {title: 0}, [op("write", title, range=f"A{i}", values=[[i]]) for i in range(1, 31)]
        )
        calls = []

        def fetch(book, params):
            if "ranges" not in params:
                return meta
            url = requests.Request("GET", "https://example.invalid/" + book, params=params).prepare().url
            self.assertLess(len(url), 16_384)
            starts = [{"startRow": int(value.rsplit("!A", 1)[1]) - 1} for value in params["ranges"]]
            calls.extend(parse_qs(urlsplit(url).query)["ranges"])
            return {
                "spreadsheetId": book,
                "sheets": [{"properties": {"title": title, "sheetId": 0, "sheetType": "GRID"}, "data": starts}],
            }

        http = Mock()
        http.fetch_sheet_metadata.side_effect = fetch
        cli.target(http, proposal)
        self.assertEqual(calls, ["'" + "例" * 98 + "''表'!A" + str(i) for i in range(1, 31)])
