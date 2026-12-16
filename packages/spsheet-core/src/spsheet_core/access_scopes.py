"""Human-readable parsing and metadata lookup for automatic read and append scopes."""
import re

from . import column, column_number, google

MAX_COLUMN = 18_278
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


def _parse_tabs(response, spreadsheet_id):
    tabs = []
    for sheet in google.metadata_sheets(response, spreadsheet_id):
        props = sheet["properties"]
        grid = props.get("gridProperties")
        if (props.get("sheetType") == "GRID" and isinstance(grid, dict)
                and all(type(grid.get(key)) is int and grid[key] > 0 for key in ("rowCount", "columnCount"))):
            tabs.append({"id": props["sheetId"], "name": props["title"],
                         "rows": grid["rowCount"], "columns": grid["columnCount"]})
    return sorted(tabs, key=lambda tab: (tab["name"].casefold(), tab["id"]))


def fetch_tabs(spreadsheet_id):
    """Fetch tab labels and bounds (read-only metadata)."""
    response = google.reader().http_client.fetch_sheet_metadata(
        spreadsheet_id,
        params={"fields": TAB_FIELDS},
    )
    return _parse_tabs(response, spreadsheet_id)


def fetch_book_info(spreadsheet_id):
    """Fetch spreadsheet title and tab bounds in one lightweight read-only metadata call."""
    response = google.reader().http_client.fetch_sheet_metadata(
        spreadsheet_id,
        params={"fields": BOOK_FIELDS},
    )
    tabs = _parse_tabs(response, spreadsheet_id)
    properties = response.get("properties")
    title = properties.get("title") if isinstance(properties, dict) else None
    return (title if isinstance(title, str) else ""), tabs
