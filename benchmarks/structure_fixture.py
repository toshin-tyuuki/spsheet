"""Shared synthetic structure fixture for the benchmarks.

Importing this module only defines constants and a mock client: it reads
no files, touches no paths, and imports no spsheet package, so every
benchmark sees the same fixture regardless of import order. Start the
benchmarks through the workspace environment, for example
``uv run --locked --no-sync python benchmarks/structure_benchmark.py``.
"""

from __future__ import annotations

ROOT_ID = "A" * 25
CHILD_ID = "B" * 25


def sheet_meta(sheet_id: int, title: str, rows: int, cols: int) -> dict:
    return {
        "properties": {
            "sheetId": sheet_id,
            "title": title,
            "index": sheet_id,
            "sheetType": "GRID",
            "gridProperties": {"rowCount": rows, "columnCount": cols},
        }
    }


class SyntheticClient:
    def __init__(self, rows: int):
        self.rows = rows
        self.calls: list[tuple[str, dict]] = []
        self.http_client = self

    def fetch_sheet_metadata(self, spreadsheet_id: str, params: dict):
        self.calls.append((spreadsheet_id, params.copy()))
        if "ranges" not in params:
            if spreadsheet_id == ROOT_ID:
                return {
                    "spreadsheetId": spreadsheet_id,
                    "properties": {"title": "Synthetic root"},
                    "namedRanges": [
                        {
                            "namedRangeId": "nr1",
                            "name": "Metrics",
                            "range": {"sheetId": 1, "startRowIndex": 0, "endRowIndex": 1},
                        }
                    ],
                    "sheets": [sheet_meta(0, "Summary", self.rows, 4), sheet_meta(1, "Data", 8, 3)],
                }
            if spreadsheet_id == CHILD_ID:
                return {
                    "spreadsheetId": spreadsheet_id,
                    "properties": {"title": "Synthetic imported"},
                    "namedRanges": [],
                    "sheets": [sheet_meta(2, "Source", 8, 2)],
                }
            raise AssertionError("unexpected synthetic spreadsheet id")

        # Full synthetic row data deliberately contains ordinary values as canaries.
        # The API field mask in structure.GRID_FIELDS does not request these fields.
        title = params["ranges"].split("'", 2)[1].replace("''", "'")
        if spreadsheet_id == ROOT_ID and title == "Summary":
            row_data = []
            for r in range(self.rows):
                row_data.append(
                    {
                        "values": [
                            {
                                "userEnteredValue": {"formulaValue": f"=Data!A{r + 1}*2"},
                                "effectiveValue": {"numberValue": r * 2},
                                "decoy": "PRIVATE_CANARY",
                            },
                            {
                                "userEnteredValue": {
                                    "formulaValue": f'=IMPORTRANGE("https://docs.google.com/spreadsheets/d/{CHILD_ID}/edit","Source!A1")'
                                },
                                "effectiveValue": {"stringValue": "PRIVATE_CANARY"},
                            },
                            {},
                        ]
                    }
                )
            # A single typed error and one validation applied over a contiguous range.
            row_data[0]["values"][2:3] = [{"effectiveValue": {"errorValue": {"type": "REF"}}}]
            for i in range(min(20, self.rows)):
                row_data[i]["values"].append(
                    {
                        "dataValidation": {
                            "condition": {
                                "type": "ONE_OF_LIST",
                                "values": [{"userEnteredValue": "red"}, {"userEnteredValue": "blue"}],
                            },
                            "strict": True,
                            "showCustomUi": True,
                            "inputMessage": "synthetic help",
                        }
                    }
                )
            return {
                "spreadsheetId": spreadsheet_id,
                "sheets": [
                    {
                        "properties": {"sheetId": 0, "title": "Summary", "sheetType": "GRID"},
                        "data": [{"startRow": 0, "startColumn": 0, "rowData": row_data}],
                    }
                ],
            }
        if spreadsheet_id == ROOT_ID and title == "Data":
            return {
                "spreadsheetId": spreadsheet_id,
                "sheets": [
                    {
                        "properties": {"sheetId": 1, "title": "Data", "sheetType": "GRID"},
                        "data": [
                            {
                                "startRow": 0,
                                "startColumn": 0,
                                "rowData": [{"values": [{"userEnteredValue": {"stringValue": "PRIVATE_CANARY"}}]}],
                            }
                        ],
                    }
                ],
            }
        if spreadsheet_id == CHILD_ID and title == "Source":
            return {
                "spreadsheetId": spreadsheet_id,
                "sheets": [
                    {
                        "properties": {"sheetId": 2, "title": "Source", "sheetType": "GRID"},
                        "data": [
                            {
                                "startRow": 0,
                                "startColumn": 0,
                                "rowData": [{"values": [{"userEnteredValue": {"formulaValue": "=1+1"}}]}],
                            }
                        ],
                    }
                ],
            }
        raise AssertionError(f"unexpected grid request: {spreadsheet_id}, {params}")
