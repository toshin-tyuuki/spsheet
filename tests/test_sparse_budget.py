"""Logical cell equality, independent of the rectangle packing strategy."""

import json
import random
import unittest
from unittest.mock import Mock, patch

from spsheet_core import cell
from spsheet_write import changes as c
from test_changes import metadata, op, plan


class SparseBudgetTest(unittest.TestCase):
    def test_exhausted_chain_budget_withholds_entire_script(self):
        from unittest.mock import patch

        from spsheet_get import gas_redact, gas_scope
        from spsheet_get.redact import Pseudonyms

        ctx = gas_redact.Context(Pseudonyms(b"k" * 32), "limited")
        with patch.object(gas_scope, "MAX_VISITS", 1):
            (result,) = gas_redact.process({"sample.gs": "const x='a'+'private-canary'+'b';"}, ctx)
        self.assertIsNone(result.text)
        self.assertIn("予算", result.reason)
        self.assertNotIn("private-canary", result.reason)

    def test_sparse_round_trip(self):
        rng = random.Random(721)
        values = [None, False, True, 0, 1, "", "名", {"formula": "=A1"}]
        for _ in range(512):
            h, w = rng.randint(1, 9), rng.randint(1, 9)
            data = [[rng.choice(values) for x in range(w)] for y in range(h)]
            proposal = plan(op("write", range="A1:" + cell(h, w), values=data))
            batch = c.compile_changes(proposal, metadata_for(h, w))
            previous, expected = {}, {}
            for y, row in enumerate(data):
                for x, value in enumerate(row):
                    old = c.entered(rng.choice(values))
                    previous[0, y, x] = {"userEnteredValue": old}
                    if c.entered(value) != old:
                        expected[y, x] = c.entered(value)
            c.omit_unchanged(proposal, batch, previous)
            actual = {}
            for request in json.loads(batch.payload)["requests"]:
                update = request["updateCells"]
                area = update["range"]
                self.assertEqual(len(update["rows"]), area["endRowIndex"] - area["startRowIndex"])
                for y, row in enumerate(update["rows"], area["startRowIndex"]):
                    self.assertEqual(len(row["values"]), area["endColumnIndex"] - area["startColumnIndex"])
                    for x, entry in enumerate(row["values"], area["startColumnIndex"]):
                        self.assertNotIn((y, x), actual)
                        actual[y, x] = entry.get("userEnteredValue", {})
            self.assertEqual(actual, expected)

    def test_stripes_and_checkerboard(self):
        for alternating in (False, True):
            proposal = plan(
                op(
                    "write",
                    range="A1:T1000",
                    values=[[1 if (x + alternating * y) % 2 else None for x in range(20)] for y in range(1000)],
                )
            )
            batch = c.compile_changes(proposal, metadata_for(1000, 20))
            if alternating:
                with self.assertRaisesRegex(c.ReviewError, "操作数"):
                    c.omit_unchanged(proposal, batch, {})
            else:
                c.omit_unchanged(proposal, batch, {})
                self.assertEqual(len(batch.requests), 10)
                self.assertLessEqual(len(batch.payload), c.LIMIT)

    def test_exact_utf8_limit(self):
        batch = c.Batch(requests=[{"name": "日本語"}])
        size = len(c.check_batch_budget(batch))
        with patch.object(c, "LIMIT", size):
            self.assertEqual(len(c.check_batch_budget(batch)), size)
            batch.requests[0]["name"] += "x"
            with self.assertRaises(c.ReviewError):
                c.check_batch_budget(batch)

    def test_request_count_limit_is_independent_of_byte_limit(self):
        request = {"deleteSheet": {"sheetId": 0}}
        batch = c.Batch(requests=[request] * 2000)
        body = c.check_batch_budget(batch)
        self.assertLess(len(body), c.LIMIT)
        batch.requests.append(request)
        self.assertLess(len(body) + len(c.canonical(request)) + 1, c.LIMIT)
        with self.assertRaisesRegex(c.ReviewError, "操作数"):
            c.check_batch_budget(batch)

    def test_write_observation_checks_identity_and_extent(self):
        proposal = plan(op("write", range="A1", values=[[1]]))
        for props, data in [
            ({"sheetId": None}, [{}]),
            ({"sheetId": False}, [{}]),
            ({"sheetId": 0}, [{"rowData": [{}, {}]}]),
            ({"sheetId": 0}, [{"rowData": [{"values": [{}, {}]}]}]),
        ]:
            http = Mock()
            http.fetch_sheet_metadata.side_effect = [
                metadata(),
                {
                    "spreadsheetId": proposal.spreadsheet_id,
                    "sheets": [{"properties": dict(props, title="明細", sheetType="GRID"), "data": data}],
                },
            ]
            with self.assertRaises(c.ReviewError):
                c.snapshot(http, proposal)
            http.batch_update.assert_not_called()

    def test_existing_writes_split_before_fetch(self):
        proposal = plan(op("write", range="A1:CV2010", values=[[None] * 100] * 2010))
        http = Mock()

        def fetch(book, params):
            if "ranges" not in params:
                return metadata_for(2010, 100)
            blocks = [{"startRow": int(a1.split("!A")[1].split(":")[0]) - 1} for a1 in params["ranges"]]
            return {
                "spreadsheetId": book,
                "sheets": [{"properties": {"title": "明細", "sheetId": 0, "sheetType": "GRID"}, "data": blocks}],
            }

        http.fetch_sheet_metadata.side_effect = fetch
        reviewed = c.snapshot(http, proposal)
        ranges = [call.kwargs["params"]["ranges"] for call in http.fetch_sheet_metadata.call_args_list[1:]]
        self.assertEqual(
            ranges,
            [
                ["'明細'!A1:CV500", "'明細'!A501:CV1000", "'明細'!A1001:CV1500", "'明細'!A1501:CV2000"],
                ["'明細'!A2001:CV2010"],
            ],
        )
        self.assertEqual(reviewed.batch.requests, [])
        http.batch_update.assert_not_called()


def metadata_for(height, width):
    data = metadata()
    data["sheets"][0]["properties"]["gridProperties"].update(rowCount=height, columnCount=width)
    return data
