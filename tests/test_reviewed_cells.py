import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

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
    def write_document(self, directory, cells, spreadsheet_id=SPREADSHEET_ID):
        path = Path(directory) / "reviewed.json"
        path.write_text(json.dumps({"format_version": 2, "spreadsheet_id": spreadsheet_id, "cells": cells}), encoding="utf-8")
        return path

    def test_load_preserves_typed_values_and_metadata(self):
        records = [
            record("A1", "input", "string", "reviewed"),
            record("B2", "calculated", "number", 12.5),
            record("C3", "input", "boolean", False),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_document(directory, records)
            self.assertEqual(s.load_reviewed_cells_document(path, SPREADSHEET_ID)["cells"], records)

    def test_rejects_wrong_spreadsheet_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_document(directory, [], "zyxwvutsrqponmlkjihgfe")
            with self.assertRaisesRegex(ValueError, "spreadsheet ID"):
                s.load_reviewed_cells_document(path, SPREADSHEET_ID)

    def test_rejects_bad_cell_addresses_and_duplicates(self):
        for address in ("A0", "$A$1", "A1:B2", "AAAA1"):
            with self.subTest(address=address), tempfile.TemporaryDirectory() as directory:
                path = self.write_document(directory, [record(address, "input", "string", "x")])
                with self.assertRaisesRegex(ValueError, "A1 cell"):
                    s.load_reviewed_cells_document(path, SPREADSHEET_ID)
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_document(directory, [record("A1", "input", "string", "x")] * 2)
            with self.assertRaisesRegex(ValueError, "duplicate cells"):
                s.load_reviewed_cells_document(path, SPREADSHEET_ID)

    def test_rejects_mismatched_value_types_and_non_finite_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_document(directory, [record("A1", "input", "boolean", 1)])
            with self.assertRaisesRegex(ValueError, "declared type"):
                s.load_reviewed_cells_document(path, SPREADSHEET_ID)
            path.write_text('{"spreadsheet_id":"' + SPREADSHEET_ID + '","cells":[{"sheet":"S","cell":"A1","source":"input","value_type":"number","value":NaN,"display_value":"NaN"}]}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "valid UTF-8 JSON"):
                s.load_reviewed_cells_document(path, SPREADSHEET_ID)

    def test_a_bad_reviewed_cells_file_is_explained_and_exits_with_the_usage_code(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_document(directory, [record("A1", "input", "boolean", 1)])
            err = io.StringIO()
            with mock.patch.object(s.google, "reader") as account, \
                 mock.patch.object(s.sys, "stderr", err), self.assertRaises(SystemExit) as raised:
                s.main([SPREADSHEET_ID, "--reviewed-cells", str(path)])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--reviewed-cells: reviewed-cells value does not match its declared type", err.getvalue())
        account.assert_not_called()

    def test_main_merges_reviewed_cells_without_cell_fetch_and_keeps_headers(self):
        http = FakeHTTP()
        client = type("Client", (), {"http_client": http})()
        reviewed = [record("Z20", "input", "number", 3)]
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_document(directory, reviewed)
            output = io.BytesIO()
            text_output = io.TextIOWrapper(output, encoding="utf-8", write_through=True)
            with mock.patch.object(s.sys, "stdout", text_output), mock.patch.object(
                s.sys, "argv", ["structure", SPREADSHEET_ID, "--reviewed-cells", str(path), "--header", "'明細'!A2:A2"]
            ), mock.patch.object(s.google, "reader", return_value=client):
                s.main()
            result = json.loads(output.getvalue().decode("utf-8"))
        self.assertEqual(result["reviewed_cells"], reviewed)
        self.assertEqual(result["spreadsheets"][0]["headers"], [{"sheet": "明細", "cell": "A2", "value": "見出し"}])
        self.assertEqual([call["fields"] for call in http.calls].count(s.GRID_FIELDS), 1)
        self.assertEqual([call["fields"] for call in http.calls].count(s.HEADER_FIELDS), 1)


if __name__ == "__main__":
    unittest.main()
