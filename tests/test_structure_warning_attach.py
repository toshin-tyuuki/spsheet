"""Warning attachment for unresolved IMPORTRANGE rows in structure ledgers.

Synthetic documents only. The cases pin the exact rows, warning sets and
order produced for absorbed dynamic cells: overlapping and reversed import
ranges, invalid coordinates, multiple-cause dynamics, duplicates, and
non-string values must behave as they did before the column-indexed
attach was introduced.
"""

import json
import tempfile
import unittest
from pathlib import Path

from spsheet_get import dependencies as dep

SID = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
OTHER = "ZYXWVUTSRQPONMLKJIHGFEDCBA9876543210zyxw"


def load(sheet):
    document = {"format_version": 2, "spreadsheets": [{"spreadsheet_id": SID, "title": "T", "sheets": [sheet]}]}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "structure.json"
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        source, entries, _inventory, _keys = dep.load_structure(path)
    return source, entries


def projection(entries):
    return [
        (entry["api"], entry["range"], entry["detail"].get("category"), entry["detail"].get("warnings"))
        for entry in entries
    ]


def unresolved(ranges):
    return {"reference": {"spreadsheet_id": OTHER, "resolved": False}, "ranges": ranges}


class WarningAttachTest(unittest.TestCase):
    def test_absorbed_warnings_attach_to_each_covering_import_in_order(self):
        sheet = {
            "name": "S1",
            "sheet_id": 1,
            "dependencies": [
                unresolved(["A1:A3"]),
                unresolved(["A2:A4", "B1"]),
                {"reference": {"spreadsheet_id": OTHER, "resolved": True}, "ranges": ["A1:A4"]},
                {"reference": "S2", "ranges": ["D1"]},
            ],
            "dynamic_references": ["A1", "A2", "A4", "B1", "C1", "A2"],
            "formula_analysis_issues": [
                {"cell": "A1", "resolution": "Dynamic", "warnings": ["IMPORTRANGE"]},
                {"cell": "A2", "resolution": "Dynamic", "warnings": ["IMPORTRANGE", "IMPORTRANGE"]},
                {"cell": "A4", "resolution": "Dynamic", "warnings": ["IMPORTRANGE", "INDIRECT"]},
                {"cell": "C1", "resolution": "Resolved", "warnings": []},
            ],
        }
        _source, entries = load(sheet)
        self.assertEqual(
            projection(entries),
            [
                ("IMPORTRANGE", None, "import", ["IMPORTRANGE"]),
                ("IMPORTRANGE", None, "import", ["IMPORTRANGE"]),
                ("IMPORTRANGE", None, "import", None),
                ("formula", None, "reference", None),
                ("dynamic", "A4", "dynamic", ["IMPORTRANGE", "INDIRECT"]),
                ("dynamic", "C1", "dynamic", None),
            ],
        )

    def test_reversed_multicolumn_and_invalid_ranges_and_cells(self):
        sheet = {
            "name": "S1",
            "sheet_id": 1,
            "dependencies": [unresolved(["B7:A5", "bad", "A0", 5, "E1:F2"])],
            "dynamic_references": ["A5", "B6", "F2", "C1", "ZZZ", "A0", "a6", "S1!A7"],
            "formula_analysis_issues": [
                {"cell": "A5", "resolution": "Dynamic", "warnings": ["IMPORTRANGE"]},
                {"cell": "B6", "resolution": "Dynamic", "warnings": ["IMPORTRANGE"]},
                {"cell": "F2", "resolution": "Dynamic", "warnings": ["IMPORTRANGE"]},
                {"cell": "a6", "resolution": "Dynamic", "warnings": ["IMPORTRANGE"]},
                {"cell": "S1!A7", "resolution": "Dynamic", "warnings": ["IMPORTRANGE"]},
            ],
        }
        _source, entries = load(sheet)
        self.assertEqual(
            projection(entries),
            [
                ("IMPORTRANGE", None, "import", ["IMPORTRANGE"]),
                ("dynamic", "C1", "dynamic", None),
                ("dynamic", "ZZZ", "dynamic", None),
                ("dynamic", "A0", "dynamic", None),
            ],
        )
        # Non-string range entries are dropped from the recorded ranges.
        self.assertEqual(entries[0]["detail"]["ranges"], ["B7:A5", "bad", "A0", "E1:F2"])

    def test_nonstring_values_and_issue_only_rows(self):
        sheet = {
            "name": "S1",
            "sheet_id": 1,
            "dependencies": [unresolved([5, None, "A1"])],
            "dynamic_references": [5, None, "A1"],
            "formula_analysis_issues": [
                {"cell": "A1", "resolution": "Dynamic", "warnings": "IMPORTRANGE"},
                {"cell": "A9", "resolution": "Ambiguous", "warnings": [5, "W"]},
                {"cell": 5, "warnings": ["nowhere"]},
            ],
        }
        _source, entries = load(sheet)
        self.assertEqual(
            projection(entries),
            [
                ("IMPORTRANGE", None, "import", None),
                ("formula", "A9", "formula-issue", ["W"]),
                ("formula", None, "formula-issue", ["nowhere"]),
            ],
        )

    def test_unknown_items_still_reported_by_load_structure(self):
        sheet = {
            "name": "S1",
            "sheet_id": 1,
            "bogus_key": 1,
            "dependencies": [unresolved(["A1"])],
            "dynamic_references": ["A1"],
            "formula_analysis_issues": [{"cell": "A1", "resolution": "Dynamic", "warnings": ["IMPORTRANGE"]}],
        }
        source, entries = load(sheet)
        self.assertEqual(source["unknown_items"], ["シート内の項目 bogus_key"])
        self.assertEqual(projection(entries), [("IMPORTRANGE", None, "import", ["IMPORTRANGE"])])


if __name__ == "__main__":
    unittest.main()
