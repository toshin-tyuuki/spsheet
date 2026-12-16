"""Output format v2: the same structure, written for an AI to read.

``to_v2`` rewrites the extractor's raw result (v1) without dropping facts:

- the comparison key ``normalized`` is left out (it is derived from ``formula``);
- each spreadsheet gets an ``overview``: one line per sheet (size, formula and
  error counts, what it refers to), so a reader can pick the sheets to open;
- sheet properties are flattened to ``name``/``rows``/``cols`` plus the few that differ from the default;
- data validations and conditional formats lose the API's nesting, and their
  ranges become A1 notation with the sheet name;
- named ranges become A1 notation;
- an error type with many scattered ranges keeps the widest ones and adds
  ``ranges_omitted`` and ``by_column`` (``count`` is always the full count);
- empty sections are left out, so a missing section means "none found";
- anything this module does not know is copied unchanged.

``dumps`` writes the result as JSON with one line per item.
Both functions accept v2 input and return it unchanged.
"""

from __future__ import annotations

import json
import re

from spsheet_core import column
from collections import Counter

FORMAT_VERSION = 2
ERROR_RANGE_LIMIT = 20
INLINE_DEPTH = 6  # containers at this nesting depth or deeper are written on one line
INLINE_WIDTH = 80  # shorter containers are written on one line at any depth

LIST_SECTIONS = ("formulas", "dependencies", "dynamic_references", "formula_analysis_issues",
                 "errors", "data_validations", "cell_formats", "conditional_formats", "setting_dependencies")
PROPERTY_KEYS = {"sheetId", "title", "index", "hidden", "sheetType", "gridProperties"}
GRID_KEYS = {"rowCount", "columnCount", "frozenRowCount", "frozenColumnCount"}
_VERTICAL_RANGE = re.compile(r"([A-Z]{1,3})([0-9]+)(?::([A-Z]{1,3})([0-9]+))?")


def grid_range_a1(grid_range, titles: dict) -> str | None:
    """A1 notation (with the quoted sheet name) for an API GridRange, or None if it cannot be resolved."""
    if not isinstance(grid_range, dict):
        return None
    title = titles.get(grid_range.get("sheetId", 0))
    if not isinstance(title, str):
        return None
    name = "'" + title.replace("'", "''") + "'"
    values = [grid_range.get(key) for key in ("startRowIndex", "endRowIndex", "startColumnIndex", "endColumnIndex")]
    if any(value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0) for value in values):
        return None
    row0, row1, col0, col1 = values
    # A GridRange is half-open: an end at or before the start is empty, not "to the end".
    if (row1 is not None and row1 <= (row0 or 0)) or (col1 is not None and col1 <= (col0 or 0)):
        return None
    rows_open = (row0 or 0) == 0 and row1 is None
    cols_open = (col0 or 0) == 0 and col1 is None
    if rows_open and cols_open:
        return name
    # Open-ended forms A1 notation cannot write ("2:", "B:", "B2:", "B2:5") are left as the raw GridRange.
    if rows_open:
        return f"{name}!{column((col0 or 0) + 1)}:{column(col1)}" if col1 else None
    if cols_open:
        return f"{name}!{(row0 or 0) + 1}:{row1}" if row1 else None
    if col1 is None:
        return None
    start = f"{column((col0 or 0) + 1)}{(row0 or 0) + 1}"
    end = f"{column(col1)}{row1 if row1 else ''}"
    return f"{name}!{start}" if end == start else f"{name}!{start}:{end}"


def _value(item):
    if isinstance(item, dict) and set(item) == {"userEnteredValue"} and isinstance(item["userEnteredValue"], str):
        return item["userEnteredValue"]
    if isinstance(item, dict) and set(item) == {"relativeDate"}:
        return {"relative_date": item["relativeDate"]}
    return item


def _condition(condition) -> dict:
    if not isinstance(condition, dict):
        return {"condition": condition}
    out = {}
    if "type" in condition:
        out["type"] = condition["type"]
    if isinstance(condition.get("values"), list):
        out["values"] = [_value(item) for item in condition["values"]]
    extra = {key: value for key, value in condition.items() if key not in ("type", "values")}
    if "values" in condition and not isinstance(condition["values"], list):
        extra["values"] = condition["values"]
    if extra:
        out["extra"] = extra
    return out


def _validation(item):
    rule = item.get("rule") if isinstance(item, dict) else None
    if not isinstance(rule, dict) or "condition" not in rule:
        return item
    out = _condition(rule["condition"])
    if rule.get("strict"):
        out["strict"] = True
    if "showCustomUi" in rule:
        out["dropdown"] = rule["showCustomUi"]
    if "inputMessage" in rule:
        out["input_message"] = rule["inputMessage"]
    extra = {key: value for key, value in rule.items() if key not in ("condition", "strict", "showCustomUi", "inputMessage")}
    if extra:
        out.setdefault("extra", {}).update(extra)
    out.update({key: value for key, value in item.items() if key != "rule"})
    return out


def _conditional_format(item, titles: dict):
    if not isinstance(item, dict):
        return item
    out = {"ranges": [grid_range_a1(r, titles) or r for r in item["ranges"]]} if isinstance(item.get("ranges"), list) else {}
    boolean = item.get("booleanRule")
    if isinstance(boolean, dict):
        out.update(_condition(boolean.get("condition")))
        if "format" in boolean:
            out["format"] = boolean["format"]
        extra = {key: value for key, value in boolean.items() if key not in ("condition", "format")}
        if extra:
            out.setdefault("extra", {}).update(extra)
    elif "booleanRule" in item:
        out["booleanRule"] = boolean
    if "gradientRule" in item:
        out["gradient"] = item["gradientRule"]
    out.update({key: value for key, value in item.items() if key not in ("ranges", "booleanRule", "gradientRule")})
    return out


def _error(item):
    ranges = item.get("ranges") if isinstance(item, dict) else None
    if not isinstance(ranges, list) or len(ranges) <= ERROR_RANGE_LIMIT:
        return item
    sizes, columns = [], []
    for text in ranges:
        match = _VERTICAL_RANGE.fullmatch(text) if isinstance(text, str) else None
        if not match or (match.group(3) and match.group(3) != match.group(1)):
            return item
        sizes.append(int(match.group(4)) - int(match.group(2)) + 1 if match.group(3) else 1)
        columns.append(match.group(1))
    widest = sorted(range(len(ranges)), key=lambda i: (-sizes[i], i))[:ERROR_RANGE_LIMIT]
    kept = [ranges[i] for i in sorted(widest)]
    by_column = Counter()
    for column, size in zip(columns, sizes):
        by_column[column] += size
    out = dict(item)
    out["ranges"] = kept
    out["ranges_omitted"] = len(ranges) - len(kept)
    out["by_column"] = {column: by_column[column] for column in sorted(by_column, key=lambda c: (len(c), c))}
    return out


def _sheet_properties(props: dict) -> dict:
    out = {"name": props.get("title"), "sheet_id": props.get("sheetId", 0)}
    grid = props.get("gridProperties") if isinstance(props.get("gridProperties"), dict) else {}
    if props.get("sheetType") not in (None, "GRID"):
        out["type"] = props["sheetType"]
    if props.get("hidden"):
        out["hidden"] = True
    if "rowCount" in grid:
        out["rows"] = grid["rowCount"]
    if "columnCount" in grid:
        out["cols"] = grid["columnCount"]
    if grid.get("frozenRowCount"):
        out["frozen_rows"] = grid["frozenRowCount"]
    if grid.get("frozenColumnCount"):
        out["frozen_cols"] = grid["frozenColumnCount"]
    extra = {key: value for key, value in props.items() if key not in PROPERTY_KEYS}
    extra_grid = {key: value for key, value in grid.items() if key not in GRID_KEYS}
    if extra_grid:
        extra["gridProperties"] = extra_grid
    if extra:
        out["extra_properties"] = extra
    return out


def _sheet(sheet: dict, titles: dict) -> dict:
    out = {}
    for key, value in sheet.items():
        if key == "properties" and isinstance(value, dict):
            out.update(_sheet_properties(value))
        elif key in LIST_SECTIONS and isinstance(value, list):
            if not value:
                continue
            if key == "formulas":
                out[key] = [{k: v for k, v in item.items() if k != "normalized"} if isinstance(item, dict) else item for item in value]
            elif key == "errors":
                out[key] = [_error(item) for item in value]
            elif key == "data_validations":
                out[key] = [_validation(item) for item in value]
            elif key == "conditional_formats":
                out[key] = [_conditional_format(item, titles) for item in value]
            else:
                out[key] = value
        else:
            out[key] = value
    return out


def _total(items, key: str) -> int:
    return sum(item[key] for item in items if isinstance(item, dict) and isinstance(item.get(key), int) and not isinstance(item[key], bool))


def overview_item(sheet: dict) -> dict:
    """One line about a v2 sheet: size, how many formulas and errors, and what it refers to."""
    def listed(key):  # a value that is not a list counts as empty; review_output reports it as unknown
        value = sheet.get(key)
        return value if isinstance(value, list) else []

    formulas = listed("formulas")
    item = {"sheet": sheet.get("name")}
    for key in ("rows", "cols"):
        if key in sheet:
            item[key] = sheet[key]
    item["formula_groups"] = len(formulas)
    item["formula_cells"] = _total(formulas, "count")
    item["error_cells"] = _total(listed("errors"), "count")
    references = [dep.get("reference") for dep in listed("dependencies") if isinstance(dep, dict)]
    refers_to = list(dict.fromkeys(ref for ref in references if isinstance(ref, str)))
    if refers_to:
        item["refers_to"] = refers_to
    imports = sum(isinstance(ref, dict) for ref in references)
    if imports:
        item["imports"] = imports
    if listed("dynamic_references"):
        item["dynamic_cells"] = len(listed("dynamic_references"))
    unparsed = [issue for issue in listed("formula_analysis_issues")
                if isinstance(issue, dict) and issue.get("unparsed") is True]
    if unparsed:
        item["unparsed_cells"] = len(unparsed)
    for resolution, key in (("Unresolved", "unresolved_cells"), ("Ambiguous", "ambiguous_cells")):
        count = sum(issue.get("unparsed") is not True and issue.get("resolution") == resolution
                    for issue in listed("formula_analysis_issues") if isinstance(issue, dict))
        if count:
            item[key] = count
    return item


def _spreadsheet(spreadsheet: dict) -> dict:
    titles = {}
    for sheet in spreadsheet.get("sheets", []) if isinstance(spreadsheet.get("sheets"), list) else []:
        props = sheet.get("properties") if isinstance(sheet, dict) else None
        if isinstance(props, dict) and isinstance(props.get("title"), str):
            sid = props.get("sheetId", 0)
            titles[sid] = props["title"] if sid not in titles else None
    sheets = [_sheet(sheet, titles) if isinstance(sheet, dict) else sheet for sheet in spreadsheet.get("sheets", [])] \
        if isinstance(spreadsheet.get("sheets"), list) else None
    out = {}
    for key, value in spreadsheet.items():
        if key in ("named_ranges", "sheets") and sheets is not None and "overview" not in out:
            out["overview"] = [overview_item(sheet) for sheet in sheets if isinstance(sheet, dict)]
        if key == "named_ranges" and isinstance(value, list):
            if value:
                out[key] = [
                    {**item, "range": grid_range_a1(item["range"], titles) or item["range"]}
                    if isinstance(item, dict) and "range" in item else item
                    for item in value
                ]
        elif key == "sheets" and sheets is not None:
            out[key] = sheets
        else:
            out[key] = value
    return out


def to_v2(document):
    if not isinstance(document, dict) or document.get("format_version") == FORMAT_VERSION:
        return document
    out = {"format_version": FORMAT_VERSION}
    for key, value in document.items():
        if key == "spreadsheets" and isinstance(value, list):
            out[key] = [_spreadsheet(item) if isinstance(item, dict) else item for item in value]
        elif key in ("unfollowed_import_ids", "failed_imports") and not value:
            continue
        else:
            out[key] = value
    return out


def flat(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))


def _min_flat_len(value, limit: int) -> int:
    """Lower bound on len(_flat(value)), stopping once it exceeds limit."""
    if isinstance(value, str):
        return len(value) + 2
    if isinstance(value, list):
        if not value:
            return 2
        total = 2 + (len(value) - 1) * 2
        if total > limit:
            return total
        for item in value:
            total += _min_flat_len(item, limit - total)
            if total > limit:
                return total
        return total
    if isinstance(value, dict):
        if not value:
            return 2
        total = 2 + (len(value) - 1) * 2
        if total > limit:
            return total
        for key, item in value.items():
            total += len(str(key)) + 4
            if total > limit:
                return total
            total += _min_flat_len(item, limit - total)
            if total > limit:
                return total
        return total
    return 1


def _dump(value, depth: int) -> str:
    if not isinstance(value, (dict, list)) or not value or depth >= INLINE_DEPTH:
        return flat(value)
    if _min_flat_len(value, INLINE_WIDTH) <= INLINE_WIDTH:
        rendered = flat(value)
        if len(rendered) <= INLINE_WIDTH:
            return rendered
    pad, close = "  " * (depth + 1), "  " * depth
    if isinstance(value, dict):
        body = ",\n".join(f"{pad}{json.dumps(key, ensure_ascii=False)}: {_dump(item, depth + 1)}" for key, item in value.items())
        return "{\n" + body + "\n" + close + "}"
    return "[\n" + ",\n".join(pad + _dump(item, depth + 1) for item in value) + "\n" + close + "]"


def dumps(document, depth: int = 0) -> str:
    """JSON text with one line per item (valid JSON, ends with a newline).

    ``depth`` is where ``document`` sits in a full output (a sheet is at 4), so that a part
    is laid out the same way as it is inside the whole.
    """
    return _dump(document, depth) + "\n"
