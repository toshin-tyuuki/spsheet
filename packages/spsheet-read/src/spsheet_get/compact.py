"""Output format v2: the same structure, written for an AI to read.

``to_v2`` rewrites the extractor's raw result without dropping facts:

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

from spsheet_core import column, quote_sheet
from collections import Counter

FORMAT_VERSION = 2
ERROR_RANGE_LIMIT = 20
INLINE_DEPTH = 6  # containers at this nesting depth or deeper are written on one line
INLINE_WIDTH = 80  # shorter containers are written on one line at any depth

LIST_SECTIONS = ("formulas", "dependencies", "dynamic_references", "formula_analysis_issues",
                 "errors", "pivot_tables", "data_validations", "cell_formats", "conditional_formats", "setting_dependencies",
                 "merges", "protected_ranges", "filter_views", "tables", "row_groups", "column_groups",
                 "charts", "banded_ranges")
PROPERTY_KEYS = {"sheetId", "title", "index", "hidden", "sheetType", "gridProperties",
                 "rightToLeft", "tabColorStyle"}
GRID_KEYS = {"rowCount", "columnCount", "frozenRowCount", "frozenColumnCount", "hideGridlines"}
_VERTICAL_RANGE = re.compile(r"([A-Z]{1,3})([0-9]+)(?::([A-Z]{1,3})([0-9]+))?")


def grid_range_coords(grid_range):
    """0-based half-open ``(start_row, end_row, start_col, end_col)`` for an API GridRange.

    A missing start index means 0 and a missing end index means unbounded
    (``None``). Returns ``None`` when the value is not a GridRange dict, holds
    a non-integer or negative index, or is empty (an end at or before its
    start on either axis). This is the one place the half-open meaning is
    interpreted; renderers such as :func:`grid_range_a1` and
    :func:`grid_range_coordinates` only format these coordinates.
    """
    if not isinstance(grid_range, dict):
        return None
    values = [grid_range.get(key) for key in ("startRowIndex", "endRowIndex", "startColumnIndex", "endColumnIndex")]
    if any(value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0) for value in values):
        return None
    row0, row1, col0, col1 = values
    # A GridRange is half-open: an end at or before the start is empty, not "to the end".
    if (row1 is not None and row1 <= (row0 or 0)) or (col1 is not None and col1 <= (col0 or 0)):
        return None
    return (row0 or 0), row1, (col0 or 0), col1


def _coordinates_text(coords) -> str | None:
    """Coordinate part of A1 notation for parsed GridRange coordinates.

    The whole sheet has no coordinate part (``None``), as do open-ended forms
    A1 notation cannot write (``"2:"``, ``"B:"``, ``"B2:"``); callers keep the
    tab in a separate field or retain the raw GridRange for those.
    """
    row0, row1, col0, col1 = coords
    rows_open = row0 == 0 and row1 is None
    cols_open = col0 == 0 and col1 is None
    if rows_open and cols_open:
        return None
    if rows_open:
        return f"{column(col0 + 1)}:{column(col1)}" if col1 else None
    if cols_open:
        return f"{row0 + 1}:{row1}" if row1 else None
    if col1 is None:
        return None
    start = f"{column(col0 + 1)}{row0 + 1}"
    end = f"{column(col1)}{row1 if row1 else ''}"
    return start if end == start else f"{start}:{end}"


def grid_range_coordinates(grid_range) -> str | None:
    """Coordinate part (no sheet name) for an API GridRange, or ``None``.

    ``None`` covers the whole sheet as well as empty, invalid and A1-open
    ranges; use :func:`grid_range_coords` to tell a whole sheet (valid
    coordinates with no coordinate text) from an inexpressible range.
    """
    coords = grid_range_coords(grid_range)
    return _coordinates_text(coords) if coords is not None else None


def grid_range_a1(grid_range, titles: dict) -> str | None:
    """A1 notation (with the quoted sheet name) for an API GridRange, or None if it cannot be resolved."""
    coords = grid_range_coords(grid_range)
    if coords is None:
        return None
    title = titles.get(grid_range.get("sheetId", 0))
    if not isinstance(title, str):
        return None
    name = quote_sheet(title)
    text = _coordinates_text(coords)
    if text is None:
        # A whole sheet is written as its quoted name alone; any other range
        # without coordinate text is left as the raw GridRange by callers.
        return name if coords == (0, None, 0, None) else None
    return f"{name}!{text}"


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
    if props.get("rightToLeft"):
        out["right_to_left"] = True
    if "tabColorStyle" in props and props["tabColorStyle"]:
        out["tab_color"] = props["tabColorStyle"]
    if "rowCount" in grid:
        out["rows"] = grid["rowCount"]
    if "columnCount" in grid:
        out["cols"] = grid["columnCount"]
    if grid.get("frozenRowCount"):
        out["frozen_rows"] = grid["frozenRowCount"]
    if grid.get("frozenColumnCount"):
        out["frozen_cols"] = grid["frozenColumnCount"]
    if grid.get("hideGridlines"):
        out["hide_gridlines"] = True
    extra = {key: value for key, value in props.items() if key not in PROPERTY_KEYS}
    extra_grid = {key: value for key, value in grid.items() if key not in GRID_KEYS}
    if extra_grid:
        extra["gridProperties"] = extra_grid
    if extra:
        out["extra_properties"] = extra
    return out


def _protected_range(item, titles: dict):
    if not isinstance(item, dict):
        return item
    out = {}
    if "protectedRangeId" in item:
        out["protectedRangeId"] = item["protectedRangeId"]
    if "range" in item:
        out["range"] = grid_range_a1(item["range"], titles) or item["range"]
    if "namedRangeId" in item:
        out["namedRangeId"] = item["namedRangeId"]
    if "warningOnly" in item or "warning_only" in item:
        val = item.get("warningOnly", item.get("warning_only"))
        if val:
            out["warning_only"] = True
    if "requestingUserCanEdit" in item or "requesting_user_can_edit" in item:
        out["requesting_user_can_edit"] = bool(item.get("requestingUserCanEdit", item.get("requesting_user_can_edit")))
    unprotected = item.get("unprotectedRanges", item.get("unprotected_ranges"))
    if isinstance(unprotected, list) and unprotected:
        out["unprotected_ranges"] = [grid_range_a1(r, titles) or r for r in unprotected]
    if isinstance(item.get("description"), str) and item["description"]:
        out["description"] = item["description"]
    return out


def _filter_specs(specs):
    out = []
    for spec in specs if isinstance(specs, list) else []:
        if not isinstance(spec, dict):
            continue
        entry = {}
        col = spec.get("columnIndex", spec.get("column_index"))
        if type(col) is int and col >= 0:
            entry["column_index"] = col
        crit = spec.get("filterCriteria")
        cond_type = (crit.get("condition", {}).get("type") if isinstance(crit, dict)
                     and isinstance(crit.get("condition"), dict) else spec.get("condition_type"))
        if isinstance(cond_type, str) and cond_type:
            entry["condition_type"] = cond_type
        if entry:
            out.append(entry)
    return out


def _sort_specs(specs):
    out = []
    for spec in specs if isinstance(specs, list) else []:
        if not isinstance(spec, dict):
            continue
        entry = {}
        dim = spec.get("dimensionIndex", spec.get("dimension_index"))
        if type(dim) is int and dim >= 0:
            entry["dimension_index"] = dim
        order = spec.get("sortOrder", spec.get("sort_order"))
        if isinstance(order, str) and order:
            entry["sort_order"] = order
        if entry:
            out.append(entry)
    return out


def _filter_obj(item, titles: dict, *, is_view: bool = False):
    if not isinstance(item, dict):
        return item
    out = {}
    if is_view:
        if "filterViewId" in item or "filter_view_id" in item:
            out["filter_view_id"] = item.get("filterViewId", item.get("filter_view_id"))
        if isinstance(item.get("title"), str) and item["title"]:
            out["title"] = item["title"]
        if "namedRangeId" in item:
            out["namedRangeId"] = item["namedRangeId"]
    if "range" in item:
        out["range"] = grid_range_a1(item["range"], titles) or item["range"]
    sorts = _sort_specs(item.get("sortSpecs", item.get("sort_specs")))
    if sorts:
        out["sort_specs"] = sorts
    filters = _filter_specs(item.get("filterSpecs", item.get("filter_specs")))
    if filters:
        out["filter_specs"] = filters
    return out


def _table(item, titles: dict):
    if not isinstance(item, dict):
        return item
    out = {}
    if "tableId" in item or "table_id" in item:
        out["table_id"] = item.get("tableId", item.get("table_id"))
    if isinstance(item.get("name"), str) and item["name"]:
        out["name"] = item["name"]
    if "range" in item:
        out["range"] = grid_range_a1(item["range"], titles) or item["range"]
    rows_props = item.get("rowsProperties", item.get("rows_properties"))
    if isinstance(rows_props, dict) and rows_props:
        out["rows_properties"] = rows_props
    cols_props = item.get("columnProperties", item.get("column_properties"))
    if isinstance(cols_props, list) and cols_props:
        cleaned = []
        for col in cols_props:
            if not isinstance(col, dict):
                continue
            entry = {}
            idx = col.get("columnIndex", col.get("column_index"))
            if type(idx) is int and idx >= 0:
                entry["column_index"] = idx
            cname = col.get("columnName", col.get("column_name"))
            if isinstance(cname, str) and cname:
                entry["column_name"] = cname
            ctype = col.get("columnType", col.get("column_type"))
            if isinstance(ctype, str) and ctype:
                entry["column_type"] = ctype
            if entry:
                cleaned.append(entry)
        if cleaned:
            out["column_properties"] = cleaned
    return out


def _dim_group(item):
    if not isinstance(item, dict):
        return item
    out = {}
    rng = item.get("range")
    if isinstance(rng, dict):
        start = rng.get("startIndex")
        end = rng.get("endIndex")
        if type(start) is int and type(end) is int and 0 <= start < end:
            out["start_index"] = start
            out["end_index"] = end
    elif "start_index" in item and "end_index" in item:
        out["start_index"] = item["start_index"]
        out["end_index"] = item["end_index"]
    if "depth" in item:
        out["depth"] = item["depth"]
    if item.get("collapsed"):
        out["collapsed"] = True
    return out


def _chart_sources(value):
    """Every ChartData sourceRange source in a chart spec, at any depth."""
    if isinstance(value, list):
        for member in value:
            yield from _chart_sources(member)
    elif isinstance(value, dict):
        for key, child in value.items():
            if key == "sourceRange" and isinstance(child, dict) \
                    and isinstance(child.get("sources"), list):
                yield from child["sources"]
            else:
                yield from _chart_sources(child)


_CHART_KINDS = {
    "pieChart": "PIE", "histogramChart": "HISTOGRAM", "bubbleChart": "BUBBLE",
    "orgChart": "ORG", "waterfallChart": "WATERFALL", "candlestickChart": "CANDLESTICK",
    "treemapChart": "TREEMAP", "scorecardChart": "SCORECARD",
}


def _chart(item, titles: dict):
    if not isinstance(item, dict):
        return item
    if "chart_id" in item and "spec" not in item:
        return item
    out = {}
    chart_id = item.get("chartId")
    if type(chart_id) is int:
        out["chart_id"] = chart_id
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    if spec:
        for key in ("title", "subtitle"):
            if isinstance(spec.get(key), str) and spec[key]:
                out[key] = spec[key]
        basic = spec.get("basicChart") if isinstance(spec.get("basicChart"), dict) else {}
        kind = basic.get("chartType") if isinstance(basic.get("chartType"), str) else None
        if kind is None:
            kind = next((_CHART_KINDS[key] for key in _CHART_KINDS if key in spec), None)
        if kind:
            out["kind"] = kind
        # legendPosition lives inside the kind body (basicChart, pieChart,
        # histogramChart, ...), never directly on ChartSpec.
        bodies = [basic] + [spec[key] for key in _CHART_KINDS
                            if isinstance(spec.get(key), dict)]
        for body in bodies:
            legend = body.get("legendPosition") if isinstance(body, dict) else None
            if isinstance(legend, str) and legend:
                out["legend_position"] = legend
                break
        domain_titles = [entry["axisTitle"] for entry in basic.get("domains", [])
                         if isinstance(entry, dict) and isinstance(entry.get("axisTitle"), str)]
        if domain_titles:
            out["domain_axis_titles"] = domain_titles
        series_titles = [entry["axisTitle"] for entry in basic.get("series", [])
                         if isinstance(entry, dict) and isinstance(entry.get("axisTitle"), str)]
        if series_titles:
            out["series_axis_titles"] = series_titles
        sources = []
        for source in _chart_sources(spec):
            text = grid_range_a1(source, titles) or source
            if text not in sources:
                sources.append(text)
        if sources:
            out["sources"] = sources
    position = item.get("position") if isinstance(item.get("position"), dict) else {}
    overlay = position.get("overlayPosition") if isinstance(position.get("overlayPosition"), dict) else {}
    anchor = overlay.get("anchorCell") if isinstance(overlay.get("anchorCell"), dict) else None
    if anchor is not None and type(anchor.get("rowIndex", 0)) is int \
            and type(anchor.get("columnIndex", 0)) is int:
        text = grid_range_a1({
            "sheetId": anchor.get("sheetId", 0),
            "startRowIndex": anchor.get("rowIndex", 0), "endRowIndex": anchor.get("rowIndex", 0) + 1,
            "startColumnIndex": anchor.get("columnIndex", 0),
            "endColumnIndex": anchor.get("columnIndex", 0) + 1}, titles)
        if text is not None:
            out["anchor"] = text
    return out


def _banded_range(item, titles: dict):
    if not isinstance(item, dict):
        return item
    if "banded_range_id" in item and "bandedRangeId" not in item:
        return item
    out = {}
    banding_id = item.get("bandedRangeId")
    if type(banding_id) is int:
        out["banded_range_id"] = banding_id
    if "range" in item:
        out["range"] = grid_range_a1(item["range"], titles) or item["range"]
    for api_key, out_key in (("rowProperties", "row_properties"), ("columnProperties", "column_properties")):
        if isinstance(item.get(api_key), dict) and item[api_key]:
            out[out_key] = item[api_key]
    return out


def _sheet(sheet: dict, titles: dict) -> dict:
    out = {}
    for key, value in sheet.items():
        if key == "properties" and isinstance(value, dict):
            out.update(_sheet_properties(value))
        elif key == "basic_filter" and isinstance(value, dict):
            cleaned = _filter_obj(value, titles, is_view=False)
            if cleaned:
                out[key] = cleaned
        elif key in LIST_SECTIONS and isinstance(value, list):
            if not value and key != "pivot_tables":
                continue
            if key == "formulas":
                out[key] = [{k: v for k, v in item.items() if k != "normalized"} if isinstance(item, dict) else item for item in value]
            elif key == "errors":
                out[key] = [_error(item) for item in value]
            elif key == "data_validations":
                out[key] = [_validation(item) for item in value]
            elif key == "conditional_formats":
                out[key] = [_conditional_format(item, titles) for item in value]
            elif key == "merges":
                out[key] = [grid_range_a1(item, titles) or item for item in value]
            elif key == "protected_ranges":
                out[key] = [_protected_range(item, titles) for item in value]
            elif key == "filter_views":
                out[key] = [_filter_obj(item, titles, is_view=True) for item in value]
            elif key == "tables":
                out[key] = [_table(item, titles) for item in value]
            elif key in ("row_groups", "column_groups"):
                out[key] = [_dim_group(item) for item in value]
            elif key == "charts":
                out[key] = [_chart(item, titles) for item in value]
            elif key == "banded_ranges":
                out[key] = [_banded_range(item, titles) for item in value]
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
    if "sheet_id" in sheet:
        item["sheet_id"] = sheet["sheet_id"]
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
