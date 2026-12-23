"""Shared proposal validation and pivot request construction."""

import re
from dataclasses import dataclass, fields

from spsheet_core import MAX_COLUMN, column_number

FUNCTIONS = {
    "SUM": "合計",
    "AVERAGE": "平均",
    "COUNT": "数値の個数",
    "COUNTA": "空白以外の個数",
    "MIN": "最小値",
    "MAX": "最大値",
}
RANGE = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,7}):([A-Z]{1,3})([1-9][0-9]{0,7})?")


class ReviewError(ValueError):
    """Only locally defined messages may be shown to the user."""

    def __init__(self, message, *, reason):
        super().__init__(message)
        self.reason = reason


def check(ok, message="変更案の項目または値が不正です．", reason="request_invalid"):
    if not ok:
        raise ReviewError(message, reason=reason)


LOCAL_TAB_CELLS = 10_000_000
# Largest number magnitude a proposal may write or compare against.
MAX_SAFE_INTEGER = 2**53 - 1


def integer(n, low=1, high=LOCAL_TAB_CELLS):
    return type(n) is int and low <= n <= high


def label(value, size=100):
    return (
        isinstance(value, str)
        and 0 < len(value) <= size
        and value.strip() == value
        and all(c.isprintable() or c == "　" for c in value)
    )


def formula_text(value):
    """A formula. Unlike a label it may be laid out over several lines."""
    return isinstance(value, str) and len(value) > 1 and value[0] == "=" and label(re.sub(r"[\n\t]", " ", value), 50000)


def proposal_fields(plan):
    """Exclude presentation-only metadata, never operation data or reference tabs."""
    data = {f.name: getattr(plan, f.name) for f in fields(plan) if f.name != "purpose"}
    if not data.get("checks"):
        data.pop("checks", None)
    if "changes" in data:
        data["changes"] = [{k: v for k, v in item.items() if k != "group"} for item in plan.changes]
    return data


@dataclass(frozen=True)
class Pivot:
    source_id: int
    area: str
    groups: list
    metrics: list

    def __post_init__(self):
        if not isinstance(self.area, str) or not RANGE.fullmatch(self.area):
            raise ValueError("範囲は見出しを含む B1:F500 または B1:F の形式で指定してください．")
        left, top, right, bottom = self.bounds
        if not left < right <= MAX_COLUMN or not top < (bottom or 10_000_000) <= 10_000_000:
            raise ValueError("見出しとデータ行を含む範囲を指定してください．")
        if not 1 <= len(self.groups) <= 5 or not 1 <= len(self.metrics) <= 20:
            raise ValueError("分類は1～5列，集計項目は1～20件で指定してください．")
        for col in self.groups:
            self.offset(col)
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("分類の列が重複しています．")
        for metric in self.metrics:
            if len(metric) != 3 or metric[0] not in FUNCTIONS or not label(metric[2]):
                raise ValueError("集計方法，列，表示名を確認してください．")
            self.offset(metric[1])

    @property
    def bounds(self):
        a, row, b, end = RANGE.fullmatch(self.area).groups()
        return column_number(a) - 1, int(row), column_number(b), int(end) if end else None

    def offset(self, col):
        if isinstance(col, str) and re.fullmatch("[A-Z]{1,3}", col):
            left, _, right, _ = self.bounds
            if left < column_number(col) <= right:
                return column_number(col) - left - 1
        raise ValueError("分類と集計には範囲内の列記号を指定してください．")

    def request(self, sheet_id):
        left, top, right, bottom = self.bounds
        source = dict(sheetId=self.source_id, startColumnIndex=left, endColumnIndex=right, startRowIndex=top - 1)
        if bottom is not None:
            source["endRowIndex"] = bottom
        pivot = {
            "source": source,
            "rows": [
                dict(sourceColumnOffset=self.offset(col), showTotals=True, sortOrder="ASCENDING") for col in self.groups
            ],
            "values": [
                dict(sourceColumnOffset=self.offset(col), summarizeFunction=op, name=name)
                for op, col, name in self.metrics
            ],
            "valueLayout": "HORIZONTAL",
        }
        return {
            "updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 0},
                "rows": [{"values": [{"pivotTable": pivot}]}],
                "fields": "pivotTable",
            }
        }
