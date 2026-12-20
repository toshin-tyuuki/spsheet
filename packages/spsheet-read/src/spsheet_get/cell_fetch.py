"""Non-Tk Sheets fetch and response conversion for the cell review screen.

Automatic header approval and other headless paths import this module so they
do not load Tk. ``review_cells`` re-exports the same names for compatibility.
"""
from __future__ import annotations

import math

from .cell_selection import MAX_COLUMN, MAX_FETCH_CELLS, Candidate, CellRange, SheetInfo, cell
from .grid_read import GridReadSpec, grid_cells, metadata_sheets, sheet_id, validate_grid_response

FIELDS = (
    "spreadsheetId,sheets(properties(sheetId,title,sheetType),data(startRow,startColumn,rowData(values("
    "userEnteredValue(stringValue,numberValue,boolValue,formulaValue),"
    "effectiveValue(stringValue,numberValue,boolValue,errorValue(type)),formattedValue))))"
)
SHEET_FIELDS = "properties(title),sheets(properties(sheetId,title,hidden,sheetType,gridProperties(rowCount,columnCount)))"


def typed_value(value: dict) -> tuple[str, str | float | bool | None]:
    for key, type_name in (
        ("stringValue", "string"),
        ("numberValue", "number"),
        ("boolValue", "boolean"),
    ):
        if key in value:
            item = value[key]
            if ((type_name == "number" and (type(item) not in (int, float) or not math.isfinite(item)))
                    or (type_name == "string" and not isinstance(item, str))
                    or (type_name == "boolean" and type(item) is not bool)):
                return "unsupported", None
            return type_name, item
    return ("unsupported" if value else "blank"), None


def candidates_from_response(response: dict, requested: CellRange, expected_gid: int | None = None) -> list[Candidate]:
    candidates = []
    matched = False
    for sheet in response.get("sheets", []):
        properties = sheet.get("properties", {})
        title = properties.get("title")
        if title != requested.sheet:
            continue
        if expected_gid is not None and sheet_id(properties) != expected_gid:
            continue
        matched = True
        for row, col, data in grid_cells(sheet):
            if not requested.contains((title, row, col)):
                continue
            entered = data.get("userEnteredValue", {})
            effective = data.get("effectiveValue", {})
            error = effective.get("errorValue")
            source = ("formula" if "formulaValue" in entered else "input" if entered
                      else "calculated" if effective else "blank")
            if error is not None:
                value_type, value, error_type = "error", None, error.get("type", "ERROR_TYPE_UNSPECIFIED")
            else:
                value_type, value = typed_value(effective)
                error_type = None
                if value_type == "blank" and source == "input":
                    value_type, value = typed_value(entered)
                elif value_type == "blank" and source == "formula":
                    value_type = "uncalculated"
            display = str(data.get("formattedValue", ""))
            candidates.append(Candidate(title, cell(row, col), source, value_type, value, display, error_type))
    if expected_gid is not None and not matched:
        raise ValueError("取得対象のタブが変わりました．許可範囲とタブを確認してください．")
    return candidates


def fetch_candidates(client, spreadsheet_id: str, requested: CellRange, *, expected_gid, epoch: str) -> list[Candidate]:
    if requested.size > MAX_FETCH_CELLS:
        raise ValueError(f"一度に取得できる上限は{MAX_FETCH_CELLS:,}セルです")
    spec = GridReadSpec(spreadsheet_id, expected_gid, requested.sheet,
                        (requested.first_row - 1, requested.first_col - 1,
                         requested.last_row, requested.last_col),
                        ("userEnteredValue", "effectiveValue", "formattedValue"), epoch)
    response = client.http_client.fetch_sheet_metadata(
        spreadsheet_id, params={"ranges": requested.a1, "includeGridData": True, "fields": FIELDS},
    )
    return candidates_from_response(validate_grid_response(spec, response), requested, expected_gid)


def _sheets_from_response(response: dict, spreadsheet_id: str) -> list[SheetInfo]:
    sheets = []
    for item in metadata_sheets(response, spreadsheet_id):
        props = item["properties"]
        title = props["title"]
        grid = props.get("gridProperties") or {}
        rows, cols = grid.get("rowCount", 0), grid.get("columnCount", 0)
        if type(rows) is not int or type(cols) is not int or rows < 1 or not 1 <= cols <= MAX_COLUMN:
            rows = cols = 0
        sheets.append(SheetInfo(
            title=title,
            rows=rows,
            cols=cols,
            hidden=bool(props.get("hidden", False)),
            has_grid=props.get("sheetType") == "GRID" and rows > 0,
            id=sheet_id(props),
        ))
    return sheets


def fetch_book_sheets(client, spreadsheet_id: str) -> tuple[str, list[SheetInfo]]:
    """Fetch spreadsheet title and sheet list in one lightweight metadata call."""
    response = client.http_client.fetch_sheet_metadata(
        spreadsheet_id, params={"fields": "spreadsheetId," + SHEET_FIELDS})
    title = response.get("properties", {}).get("title", "")
    if not isinstance(title, str):
        title = ""
    return title, _sheets_from_response(response, spreadsheet_id)
