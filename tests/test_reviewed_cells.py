import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import as_person  # noqa: F401
from spsheet_get import structure as s
from test_structure import FakeHTTP

SPREADSHEET_ID = "abcdefghijklmnopqrstuv"


def record(cell, source, value_type, value, display_value=""):
    return {
        "sheet": "明細",
        "cell": cell,
        "source": source,
        "value_type": value_type,
        "value": value,
        "display_value": display_value,
    }


class ReviewedCellsTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write_document(self, cells, spreadsheet_id=SPREADSHEET_ID):
        path = self.folder / "reviewed.json"
        path.write_text(
            json.dumps({"format_version": 2, "spreadsheet_id": spreadsheet_id, "cells": cells}), encoding="utf-8"
        )
        return path

    def test_load_preserves_typed_values_and_metadata(self):
        records = [
            record("A1", "input", "string", "reviewed"),
            record("B2", "calculated", "number", 12.5),
            record("C3", "input", "boolean", False),
        ]
        path = self.write_document(records)
        self.assertEqual(s.load_reviewed_cells_document(path, SPREADSHEET_ID)["cells"], records)

    def test_rejects_invalid_documents_with_reason(self):
        cases = [("wrong spreadsheet ID", [], "zyxwvutsrqponmlkjihgfe", "spreadsheet ID")]
        for address in ("A0", "$A$1", "A1:B2", "AAAA1"):
            cases.append(("bad address", [record(address, "input", "string", "x")], SPREADSHEET_ID, "A1 cell"))
        cases.append(("duplicate cells", [record("A1", "input", "string", "x")] * 2, SPREADSHEET_ID, "duplicate cells"))
        cases.append(("mismatched value type", [record("A1", "input", "boolean", 1)], SPREADSHEET_ID, "declared type"))
        for case, cells, spreadsheet_id, message in cases:
            with self.subTest(case=case, cells=cells[:2]):
                path = self.write_document(cells, spreadsheet_id)
                with self.assertRaisesRegex(ValueError, message):
                    s.load_reviewed_cells_document(path, SPREADSHEET_ID)
        path = self.folder / "reviewed.json"
        path.write_text(
            '{"spreadsheet_id":"'
            + SPREADSHEET_ID
            + '","cells":[{"sheet":"S","cell":"A1","source":"input","value_type":"number","value":NaN,"display_value":"NaN"}]}',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "valid UTF-8 JSON"):
            s.load_reviewed_cells_document(path, SPREADSHEET_ID)

    def test_a_bad_reviewed_cells_file_is_explained_and_exits_with_the_usage_code(self):
        path = self.write_document([record("A1", "input", "boolean", 1)])
        err = io.StringIO()
        with (
            mock.patch.object(s.google, "reader") as account,
            mock.patch.object(s.sys, "stderr", err),
            self.assertRaises(SystemExit) as raised,
        ):
            s.main([SPREADSHEET_ID, "--reviewed-cells", str(path)])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--reviewed-cells: reviewed-cells value does not match its declared type", err.getvalue())
        account.assert_not_called()

    def test_main_merges_reviewed_cells_without_cell_fetch_and_keeps_headers(self):
        http = FakeHTTP()
        client = type("Client", (), {"http_client": http})()
        reviewed = [record("Z20", "input", "number", 3)]
        path = self.write_document(reviewed)
        output = io.BytesIO()
        text_output = io.TextIOWrapper(output, encoding="utf-8", write_through=True)
        with (
            mock.patch.object(s.sys, "stdout", text_output),
            mock.patch.object(
                s.sys, "argv", ["structure", SPREADSHEET_ID, "--reviewed-cells", str(path), "--header", "'明細'!A2:A2"]
            ),
            mock.patch.object(s.google, "reader", return_value=client),
        ):
            s.main()
        result = json.loads(output.getvalue().decode("utf-8"))
        self.assertEqual(result["reviewed_cells"], reviewed)
        self.assertEqual(result["spreadsheets"][0]["headers"], [{"sheet": "明細", "cell": "A2", "value": "見出し"}])
        self.assertEqual([call["fields"] for call in http.calls].count(s.GRID_FIELDS), 1)
        self.assertEqual([call["fields"] for call in http.calls].count(s.HEADER_FIELDS), 1)


if __name__ == "__main__":
    unittest.main()
