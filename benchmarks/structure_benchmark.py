"""Standalone synthetic benchmark for the structure extraction pipeline.

No credentials, network access, or real spreadsheet data are used.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages" / "spsheet-read" / "src"))
sys.path.insert(0, str(ROOT / "packages" / "spsheet-core" / "src"))

from spsheet_get import structure  # noqa: E402

ROOT_ID = "A" * 25
CHILD_ID = "B" * 25


def vertical_range(column: str, count: int) -> str:
    return f"{column}1" if count == 1 else f"{column}1:{column}{count}"


def sheet_meta(sheet_id: int, title: str, rows: int, cols: int) -> dict:
    return {"properties": {"sheetId": sheet_id, "title": title, "index": sheet_id,
                            "sheetType": "GRID", "gridProperties": {"rowCount": rows, "columnCount": cols}}}


class SyntheticClient:
    def __init__(self, rows: int):
        self.rows = rows
        self.calls: list[tuple[str, dict]] = []
        self.http_client = self

    def fetch_sheet_metadata(self, spreadsheet_id: str, params: dict):
        self.calls.append((spreadsheet_id, params.copy()))
        if "ranges" not in params:
            if spreadsheet_id == ROOT_ID:
                return {"spreadsheetId": spreadsheet_id, "properties": {"title": "Synthetic root"}, "namedRanges": [
                    {"namedRangeId": "nr1", "name": "Metrics", "range": {"sheetId": 1, "startRowIndex": 0, "endRowIndex": 1}}],
                    "sheets": [sheet_meta(0, "Summary", self.rows, 4), sheet_meta(1, "Data", 8, 3)]}
            if spreadsheet_id == CHILD_ID:
                return {"spreadsheetId": spreadsheet_id, "properties": {"title": "Synthetic imported"}, "namedRanges": [],
                        "sheets": [sheet_meta(2, "Source", 8, 2)]}
            raise AssertionError("unexpected synthetic spreadsheet id")

        # Full synthetic row data deliberately contains ordinary values as canaries.
        # The API field mask in structure.GRID_FIELDS does not request these fields.
        title = params["ranges"].split("'", 2)[1].replace("''", "'")
        if spreadsheet_id == ROOT_ID and title == "Summary":
            row_data = []
            for r in range(self.rows):
                row_data.append({"values": [
                    {"userEnteredValue": {"formulaValue": f"=Data!A{r + 1}*2"},
                     "effectiveValue": {"numberValue": r * 2}, "decoy": "PRIVATE_CANARY"},
                    {"userEnteredValue": {"formulaValue": f"=IMPORTRANGE(\"https://docs.google.com/spreadsheets/d/{CHILD_ID}/edit\",\"Source!A1\")"},
                     "effectiveValue": {"stringValue": "PRIVATE_CANARY"}},
                    {},
                ]})
            # A single typed error and one validation applied over a contiguous range.
            row_data[0]["values"][2:3] = [{"effectiveValue": {"errorValue": {"type": "REF"}}}]
            for i in range(min(20, self.rows)):
                row_data[i]["values"].append({"dataValidation": {
                    "condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "red"}, {"userEnteredValue": "blue"}]},
                    "strict": True, "showCustomUi": True, "inputMessage": "synthetic help"}})
            return {"spreadsheetId": spreadsheet_id,
                    "sheets": [{"properties": {"sheetId": 0, "title": "Summary", "sheetType": "GRID"},
                                "data": [{"startRow": 0, "startColumn": 0, "rowData": row_data}]}]}
        if spreadsheet_id == ROOT_ID and title == "Data":
            return {"spreadsheetId": spreadsheet_id,
                    "sheets": [{"properties": {"sheetId": 1, "title": "Data", "sheetType": "GRID"},
                                "data": [{"startRow": 0, "startColumn": 0, "rowData": [
                {"values": [{"userEnteredValue": {"stringValue": "PRIVATE_CANARY"}}]}]}]}]}
        if spreadsheet_id == CHILD_ID and title == "Source":
            return {"spreadsheetId": spreadsheet_id,
                    "sheets": [{"properties": {"sheetId": 2, "title": "Source", "sheetType": "GRID"},
                                "data": [{"startRow": 0, "startColumn": 0, "rowData": [
                {"values": [{"userEnteredValue": {"formulaValue": "=1+1"}}]}]}]}]}
        raise AssertionError(f"unexpected grid request: {spreadsheet_id}, {params}")


def run(rows: int, repeats: int) -> dict:
    args = argparse.Namespace(spreadsheet_id=ROOT_ID, follow_id=[CHILD_ID], header=[],
                              chunk_rows=None, include_setting_values=False, mask_ids=False,
                              disclosure="full")
    durations = []
    final_text = ""
    final_client = None
    for _ in range(repeats):
        client = SyntheticClient(rows)
        started = time.perf_counter()
        final_text, failed = structure.extract(client, args)
        durations.append(time.perf_counter() - started)
        assert failed == 0
        final_client = client

    doc = json.loads(final_text)
    sheets = {s["name"]: s for s in doc["spreadsheets"][0]["sheets"]}
    summary = sheets["Summary"]
    # Structural correctness is checked against known fixture expectations.
    assert len(doc["spreadsheets"]) == 2
    assert len(summary["formulas"]) == 2
    assert sorted(f["count"] for f in summary["formulas"]) == [rows, rows]
    assert sorted(tuple(f["ranges"]) for f in summary["formulas"]) == [
        (vertical_range("A", rows),), (vertical_range("B", rows),)]
    assert summary["errors"] == [{"type": "REF", "count": 1, "ranges": ["C1"]}]
    assert summary["data_validations"][0]["ranges"] == [vertical_range("D", min(20, rows))]
    assert any(CHILD_ID in json.dumps(item) for item in summary["dependencies"])
    assert any(isinstance(item.get("reference"), dict)
               and item["reference"].get("spreadsheet_id") == CHILD_ID
               and item.get("ranges") == [vertical_range("B", rows)] for item in summary["dependencies"])
    assert all("PRIVATE_CANARY" not in call[1].get("fields", "") for call in final_client.calls)
    assert "PRIVATE_CANARY" not in final_text
    assert "synthetic help" not in final_text
    assert "<masked>" in final_text

    formula_records = [
        {"cell": f"A{i}", "formula": f"=Data!A{i}*2"} for i in range(1, rows + 1)
    ] + [
        {"cell": f"B{i}", "formula": f"=IMPORTRANGE(\"https://docs.google.com/spreadsheets/d/{CHILD_ID}/edit\",\"Source!A1\")"}
        for i in range(1, rows + 1)
    ]
    raw_formula_bytes = len(json.dumps(formula_records, separators=(",", ":"), ensure_ascii=False).encode())
    compact_formula_bytes = len(json.dumps(summary["formulas"], separators=(",", ":"), ensure_ascii=False).encode())
    med = statistics.median(durations)
    return {
        "rows_per_formula_family": rows,
        "formula_cells": rows * 2,
        "expected_formula_groups": 2,
        "actual_formula_groups": len(summary["formulas"]),
        "formula_entry_compression_ratio": round((rows * 2) / len(summary["formulas"]), 2),
        "raw_formula_record_bytes": raw_formula_bytes,
        "grouped_formula_bytes": compact_formula_bytes,
        "formula_record_byte_reduction": round(1 - compact_formula_bytes / raw_formula_bytes, 4),
        "output_json_bytes": len(final_text.encode()),
        "ordinary_value_canaries_in_output": final_text.count("PRIVATE_CANARY"),
        "metadata_tabs_expected_actual": [3, len(doc["spreadsheets"][0]["sheets"]) + len(doc["spreadsheets"][1]["sheets"])],
        "imported_spreadsheets_expected_actual": [2, len(doc["spreadsheets"])],
        "validation_ranges": summary["data_validations"][0]["ranges"],
        "error_groups": summary["errors"],
        "api_requests": len(final_client.calls),
        "median_seconds": round(med, 6),
        "min_seconds": round(min(durations), 6),
        "max_seconds": round(max(durations), 6),
        "formula_cells_per_second_median": round(rows * 2 / med),
        "repeats": repeats,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=1000)
    parser.add_argument("--repeats", type=int, default=5)
    opts = parser.parse_args()
    if opts.rows < 1 or opts.repeats < 1:
        parser.error("--rows and --repeats must be positive")
    print(json.dumps(run(opts.rows, opts.repeats), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
