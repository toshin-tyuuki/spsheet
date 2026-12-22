"""Identity and bounds checks for one observed Sheets grid response."""

from dataclasses import dataclass

from spsheet_core.google import sheet_id

GRID_EXTRACTION_STATES = frozenset(
    {
        "complete",
        "metadata_only_object",
        "metadata_only_data_source",
        "metadata_only_unknown_type",
        "metadata_only_missing_type",
        "unavailable_grid_dimensions",
        "unavailable_grid_identity",
    }
)


@dataclass(frozen=True, slots=True)
class GridReadSpec:
    book_id: str
    sheet_id: int
    expected_title: str
    box: tuple[int, int, int, int]
    projection: tuple[str, ...]
    epoch: str

    def __post_init__(self):
        if (
            not isinstance(self.book_id, str)
            or not self.book_id
            or isinstance(self.sheet_id, bool)
            or not isinstance(self.sheet_id, int)
            or self.sheet_id < 0
        ):
            raise ValueError("invalid grid identity")
        if (
            not isinstance(self.expected_title, str)
            or not self.expected_title
            or not isinstance(self.epoch, str)
            or not self.epoch
            or not isinstance(self.projection, tuple)
            or not self.projection
            or any(not isinstance(item, str) or not item for item in self.projection)
        ):
            raise ValueError("invalid grid read metadata")
        if (
            not isinstance(self.box, tuple)
            or len(self.box) != 4
            or any(isinstance(value, bool) or not isinstance(value, int) for value in self.box)
        ):
            raise ValueError("invalid grid read bounds")
        r0, c0, r1, c1 = self.box
        if r0 < 0 or c0 < 0 or r1 <= r0 or c1 <= c0:
            raise ValueError("invalid grid read bounds")


def validate_grid_response(spec: GridReadSpec, response: dict) -> dict:
    """Reject a response that cannot be bound to the requested grid rectangle."""
    if not isinstance(response, dict) or response.get("spreadsheetId") != spec.book_id:
        raise ValueError("grid response book does not match request")
    sheets = response.get("sheets")
    if not isinstance(sheets, list) or len(sheets) != 1:
        raise ValueError("grid response must contain exactly one sheet")
    sheet = sheets[0]
    props = sheet.get("properties") if isinstance(sheet, dict) else None
    if not isinstance(props, dict) or (sheet_id(props), props.get("title"), props.get("sheetType")) != (
        spec.sheet_id,
        spec.expected_title,
        "GRID",
    ):
        raise ValueError("grid response identity does not match request")

    r0, c0, r1, c1 = spec.box
    if "data" not in sheet:
        raise ValueError("invalid grid response blocks")
    blocks = sheet.get("data")
    if not isinstance(blocks, list) or len(blocks) != 1:
        raise ValueError("invalid grid response blocks")
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError("invalid grid response block")
        br = block.get("startRow", 0)
        bc = block.get("startColumn", 0)
        rows = block.get("rowData", [])
        if (
            isinstance(br, bool)
            or not isinstance(br, int)
            or isinstance(bc, bool)
            or not isinstance(bc, int)
            or not isinstance(rows, list)
            or br != r0
            or bc != c0
            or br + len(rows) > r1
            or (rows and br == r1)
        ):
            raise ValueError("grid response block is outside request")
        for row in rows:
            values = row.get("values", []) if isinstance(row, dict) else None
            if not isinstance(values, list) or bc + len(values) > c1:
                raise ValueError("grid response row is outside request")
    return response


def grid_cells(sheet):
    """Yield the 1-based coordinate and value of each cell in a sheet payload."""
    for block in sheet.get("data", []):
        col = block.get("startColumn", 0) + 1
        for y, row in enumerate(block.get("rowData", []), block.get("startRow", 0) + 1):
            for x, value in enumerate(row.get("values", []), col):
                yield y, x, value
