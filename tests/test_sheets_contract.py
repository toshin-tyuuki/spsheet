"""Offline contract: Sheets v4 Discovery revision 20261209 and the locked gspread transport."""
import ast
import json
from pathlib import Path
import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import requests

from spsheet_core import access_scopes, google
from spsheet_get import review_cells, structure
from spsheet_write import cli
from spsheet_write.changes import ChangePlan, ReviewError
from test_changes import op, plan
from test_write import PLAN, SID, metadata

# Projected from Google, not from spsheet's masks. See docs/audit/2026-12-16-reliability-api.md.
DISCOVERY = json.loads((Path(__file__).parent / "fixtures/sheets-get-20261209.json").read_text("utf-8"))
INCLUDED = "COMMENTS_VIEW_MODE_INCLUDED"
REMOVE = op("remove", axis="ROWS", start=1, count=1)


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


def grid():
    # Google may omit startRow/startColumn=0 and trailing empty rows.
    return {"spreadsheetId": SID, "commentsViewMode": INCLUDED, "sheets": [
        {"properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"}, "data": [{}]}]}


class SheetsContract(unittest.TestCase):
    def transport(self, *responses):
        # Use the real gspread GET and requests URL encoder, but never dispatch to a network.
        session = self.enterContext(requests.Session())
        session.trust_env = False
        queue = iter(responses)

        def send(request, **kwargs):
            self.assertEqual(kwargs["timeout"], google.TIMEOUT)
            self.assertEqual(request.method, "GET")
            self.assertEqual(urlsplit(request.url).path, "/v4/spreadsheets/" + SID)
            payload = next(queue)
            reply = requests.Response()
            reply.status_code = payload if type(payload) is int else 200
            if reply.status_code != 200:
                payload = {"error": {"code": reply.status_code, "message": "synthetic"}}
            reply._content = json.dumps(payload).encode()
            return reply

        session.send = Mock(side_effect=send)
        http = google.HTTPClient(auth=None, session=session)
        http.auth = Mock()
        http.set_timeout(google.TIMEOUT)
        return http

    def test_discovery_masks_and_actual_get_parameters(self):
        for fields in (structure.META_FIELDS, structure.HEADER_FIELDS, structure.GRID_FIELDS,
                       structure.GRID_FIELDS.replace("dataValidation(", "dataValidation(inputMessage,"),
                       review_cells.FIELDS, review_cells.SHEET_FIELDS,
                       access_scopes.BOOK_FIELDS, access_scopes.TAB_FIELDS):
            with self.subTest(fields=fields):
                self.assertIn("sheets.properties.sheetId", projection(fields))
        write = plan(op("write", range="A1", values=[[1]]))
        for proposal, removing, count in ((PLAN, False, 1), (write, False, 2), (plan(REMOVE), True, 2)):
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
                    self.assertEqual("sheets.data" in paths, bool(index))
                    if removing:
                        self.assertIn(INCLUDED, DISCOVERY["query"]["commentsViewMode"])
                        self.assertEqual(query["commentsViewMode"], [INCLUDED])
                        self.assertTrue({"sheets.commentAnchors", "commentsViewMode"} <= paths)
                        if not index:
                            self.assertTrue({"sheets.drawings", "sheets.embeddedImages"} <= paths)
                        else:
                            self.assertIn("sheets.data.rowMetadata.developerMetadata.metadataId", paths)
                    else:
                        self.assertNotIn("commentsViewMode", query)
                        self.assertFalse(paths & {"sheets.drawings", "sheets.embeddedImages",
                                                  "sheets.commentAnchors", "commentsViewMode"})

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
        meta["sheets"].extend([{"properties": {"sheetId": 0, "title": "一"}},
                               {"properties": {"title": "二", "sheetType": "GRID"}}])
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
        proposal = ChangePlan(SID, "範囲", {title: 0},
                              [op("write", title, range=f"A{i}", values=[[i]]) for i in range(1, 31)])
        calls = []

        def fetch(book, params):
            if "ranges" not in params:
                return meta
            url = requests.Request("GET", "https://example.invalid/" + book, params=params).prepare().url
            self.assertLess(len(url), 16_384)
            starts = [{"startRow": int(value.rsplit("!A", 1)[1]) - 1} for value in params["ranges"]]
            calls.extend(parse_qs(urlsplit(url).query)["ranges"])
            return {"spreadsheetId": book, "sheets": [{"properties": {"title": title, "sheetId": 0, "sheetType": "GRID"},
                                                        "data": starts}]}

        http = Mock()
        http.fetch_sheet_metadata.side_effect = fetch
        cli.target(http, proposal)
        self.assertEqual(calls, ["'" + "例" * 98 + "''表'!A" + str(i) for i in range(1, 31)])
