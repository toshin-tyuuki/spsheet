"""Human-readable parsing and metadata lookup for automatic read and append scopes."""

import re

from . import MAX_COLUMN, column, column_number, google

_TABS = "sheets(properties(sheetId,title,sheetType,gridProperties(rowCount,columnCount)))"
TAB_FIELDS = "spreadsheetId," + _TABS
BOOK_FIELDS = "spreadsheetId,properties(title)," + _TABS


def parse_header_range(value):
    """Return (row, first_column, last_column) for one A1 header row."""
    match = re.fullmatch(r"\s*\$?([A-Za-z]+)\$?([1-9][0-9]*)\s*(?::\s*\$?([A-Za-z]+)\$?([1-9][0-9]*))?\s*", value)
    if not match:
        raise ValueError("B1:D1 のように，1行分の範囲をA1形式で指定してください．")
    first = column_number(match[1].upper())
    last = column_number((match[3] or match[1]).upper())
    row = int(match[2])
    if int(match[4] or match[2]) != row or first > last or last > MAX_COLUMN:
        raise ValueError("開始列から終了列まで，同じ行の範囲を指定してください．")
    return row, first, last


column_label = column


def parse_tabs(response, spreadsheet_id, *, grids_only=False, sort_by_name=False):
    """Normalize sheet metadata from one response into tab records.

    Sizes outside the Sheets grid limits (rows >= 1, 1 <= columns <= MAX_COLUMN)
    are reported as 0 with ``has_grid`` false, so callers can either drop such
    tabs (``grids_only``, for scope granting) or keep them listed as unusable.
    The default order is the book order; ``sort_by_name`` is for choosers.
    """
    tabs = []
    for sheet in google.metadata_sheets(response, spreadsheet_id):
        props = sheet["properties"]
        grid = props.get("gridProperties")
        if not isinstance(grid, dict):
            grid = {}
        rows, columns = grid.get("rowCount"), grid.get("columnCount")
        if type(rows) is not int or type(columns) is not int or rows < 1 or not 1 <= columns <= MAX_COLUMN:
            rows = columns = 0
        has_grid = props.get("sheetType") == "GRID" and rows > 0
        if grids_only and not has_grid:
            continue
        tabs.append(
            {
                "id": props["sheetId"],
                "name": props["title"],
                "rows": rows,
                "columns": columns,
                "hidden": bool(props.get("hidden", False)),
                "has_grid": has_grid,
            }
        )
    if sort_by_name:
        tabs.sort(key=lambda tab: (tab["name"].casefold(), tab["id"]))
    return tabs


def _grantable_tabs(response, spreadsheet_id):
    return [
        {"id": tab["id"], "name": tab["name"], "rows": tab["rows"], "columns": tab["columns"]}
        for tab in parse_tabs(response, spreadsheet_id, grids_only=True, sort_by_name=True)
    ]


def fetch_tabs(spreadsheet_id):
    """Fetch tab labels and bounds (read-only metadata)."""
    response = google.reader().http_client.fetch_sheet_metadata(
        spreadsheet_id,
        params={"fields": TAB_FIELDS},
    )
    return _grantable_tabs(response, spreadsheet_id)


def fetch_book_info(spreadsheet_id):
    """Fetch spreadsheet title and tab bounds in one lightweight read-only metadata call."""
    response = google.reader().http_client.fetch_sheet_metadata(
        spreadsheet_id,
        params={"fields": BOOK_FIELDS},
    )
    tabs = _grantable_tabs(response, spreadsheet_id)
    properties = response.get("properties")
    title = properties.get("title") if isinstance(properties, dict) else None
    return (title if isinstance(title, str) else ""), tabs
