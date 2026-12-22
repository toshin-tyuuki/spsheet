"""Project only structural pivot fields, never labels, formulas or selected values."""

import math
import re

DATE_TYPES = set(
    """DATE_TIME_RULE_TYPE_UNSPECIFIED SECOND MINUTE HOUR HOUR_MINUTE HOUR_MINUTE_AMPM
DAY_OF_WEEK DAY_OF_YEAR DAY_OF_MONTH DAY_MONTH MONTH QUARTER YEAR YEAR_MONTH YEAR_QUARTER YEAR_MONTH_DAY""".split()
)
CONDITIONS = set(
    """CONDITION_TYPE_UNSPECIFIED NUMBER_GREATER NUMBER_GREATER_THAN_EQ NUMBER_LESS
NUMBER_LESS_THAN_EQ NUMBER_EQ NUMBER_NOT_EQ NUMBER_BETWEEN NUMBER_NOT_BETWEEN TEXT_CONTAINS
TEXT_NOT_CONTAINS TEXT_STARTS_WITH TEXT_ENDS_WITH TEXT_EQ TEXT_IS_EMAIL TEXT_IS_URL DATE_EQ DATE_BEFORE
DATE_AFTER DATE_ON_OR_BEFORE DATE_ON_OR_AFTER DATE_BETWEEN DATE_NOT_BETWEEN DATE_IS_VALID ONE_OF_RANGE
ONE_OF_LIST BLANK NOT_BLANK CUSTOM_FORMULA BOOLEAN TEXT_NOT_EQ DATE_NOT_EQ FILTER_EXPRESSION""".split()
)
GROUP = {
    "sourceColumnOffset": int,
    "showTotals": bool,
    "repeatHeadings": bool,
    "sortOrder": {"SORT_ORDER_UNSPECIFIED", "ASCENDING", "DESCENDING"},
    "valueBucket": {"valuesIndex": int},
    "groupLimit": {"countLimit": int, "applyOrder": int},
    "groupRule": {"dateTimeRule": {"type": DATE_TYPES}, "histogramRule": {"interval": float}},
}
SCHEMA = {
    "source": dict.fromkeys(("sheetId", "startRowIndex", "endRowIndex", "startColumnIndex", "endColumnIndex"), int),
    "rows": [GROUP],
    "columns": [GROUP],
    "values": [
        {
            "sourceColumnOffset": int,
            "summarizeFunction": {
                "SUM",
                "COUNTA",
                "COUNT",
                "COUNTUNIQUE",
                "AVERAGE",
                "MAX",
                "MIN",
                "MEDIAN",
                "PRODUCT",
                "STDEV",
                "STDEVP",
                "VAR",
                "VARP",
                "CUSTOM",
                "NONE",
                "PIVOT_STANDARD_VALUE_FUNCTION_UNSPECIFIED",
            },
            "calculatedDisplayType": {
                "PIVOT_VALUE_CALCULATED_DISPLAY_TYPE_UNSPECIFIED",
                "PERCENT_OF_ROW_TOTAL",
                "PERCENT_OF_COLUMN_TOTAL",
                "PERCENT_OF_GRAND_TOTAL",
            },
        }
    ],
    "filterSpecs": [
        {"columnOffsetIndex": int, "filterCriteria": {"visibleByDefault": bool, "condition": {"type": CONDITIONS}}}
    ],
    "valueLayout": {"HORIZONTAL", "VERTICAL"},
}


def _fields(schema):
    if isinstance(schema, list):
        return _fields(schema[0])
    if isinstance(schema, dict):
        return "(" + ",".join(key + _fields(spec) for key, spec in schema.items()) + ")"
    return ""


FIELDS = "pivotTable" + _fields(SCHEMA)


def project(value, schema=SCHEMA):
    if isinstance(schema, dict) and isinstance(value, dict):
        result = {key: project(value[key], spec) for key, spec in schema.items() if key in value}
        if schema is SCHEMA and "source" in result:
            source = result["source"]
            for axis in ("Row", "Column"):
                end = source.get(f"end{axis}Index")
                if end is not None and end <= source.get(f"start{axis}Index", 0):
                    raise ValueError("ピボットの元範囲が空または逆順です")
        return result
    if isinstance(schema, list) and isinstance(value, list):
        return [project(item, schema[0]) for item in value]
    if isinstance(schema, set) and isinstance(value, str):
        # Future enum names must not expose arbitrary text or break unrelated sheets.
        return value if value in schema else "UNSUPPORTED"
    if schema is float and type(value) in (float, int) and 0 < value < math.inf:
        return value
    if (schema is int and type(value) is int and value >= 0) or (schema is bool and type(value) is bool):
        return value
    raise ValueError("ピボットテーブルの設定が不正または未対応です")


def record(item):
    if (
        not isinstance(item, dict)
        or not isinstance(item.get("cell"), str)
        or not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,7}", item["cell"])
    ):
        raise ValueError("ピボットテーブルの位置が不正です")
    if item.get("unsupported") is True:
        return {"cell": item["cell"], "unsupported": True}
    return {"cell": item["cell"], **project(item)}


def located(cell, raw):
    """One unreadable pivot is marked in place instead of failing the whole workbook."""
    try:
        return {"cell": cell, **project(raw)}
    except ValueError:
        return {"cell": cell, "unsupported": True}
