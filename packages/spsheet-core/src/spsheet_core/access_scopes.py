"""Human-readable parsing and explicit lookup for automatic read and append scopes."""
import re

from . import column, column_number, google

MAX_COLUMN = 18_278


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


def fetch_tabs(spreadsheet_id):
    """Fetch tab labels and bounds only after a human explicitly requests it."""
    response = google.reader().http_client.fetch_sheet_metadata(
        spreadsheet_id,
        params={"fields": "sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))"},
    )
    tabs = []
    for sheet in response.get("sheets", []):
        props = sheet.get("properties", {})
        grid = props.get("gridProperties", {})
        if type(props.get("sheetId")) is int and isinstance(props.get("title"), str):
            tabs.append({
                "id": props["sheetId"],
                "name": props["title"],
                "rows": grid.get("rowCount", 0),
                "columns": grid.get("columnCount", 0),
            })
    return sorted(tabs, key=lambda tab: (tab["name"].casefold(), tab["id"]))
