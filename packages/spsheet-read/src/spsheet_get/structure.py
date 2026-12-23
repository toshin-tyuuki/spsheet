"""Read-only extraction of structure and error types, without ordinary cell values."""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_bytes
from uuid import uuid4

from spsheet_core import (
    ID,
    MAX_COLUMN,
    cell,
    column,
    google,
    parse_cell,
    projects,
    quote_sheet,
    require_person,
    utf8_stdio,
)
from spsheet_core.google import grid_error_status, is_grid_timeout, is_splittable_grid_error, metadata_sheets

from . import compact, pivot, redact
from .cell_selection import parse_range
from .formula import analyze, bind, catalog_index, derive, uses_decimal_comma, workbook_catalog, workbook_names
from .grid_read import GridReadSpec, grid_cells, validate_grid_response
from .progress import Progress

META_FIELDS = (
    "spreadsheetId,"
    "properties(title,locale,timeZone,autoRecalc,"
    "defaultFormat(backgroundColorStyle,backgroundColor,borders,horizontalAlignment,verticalAlignment,"
    "wrapStrategy,textRotation,textDirection,padding,numberFormat(type,pattern),"
    "textFormat(fontFamily,fontSize,bold,italic,underline,strikethrough,foregroundColorStyle,foregroundColor)),"
    "spreadsheetTheme(primaryFontFamily,themeColors(colorType,color))),"
    "namedRanges(namedRangeId,name,range),"
    "sheets("
    "properties(sheetId,title,index,hidden,sheetType,rightToLeft,tabColorStyle,"
    "gridProperties(rowCount,columnCount,frozenRowCount,frozenColumnCount,hideGridlines)),"
    "merges,"
    "protectedRanges(protectedRangeId,range,namedRangeId,warningOnly,requestingUserCanEdit,unprotectedRanges),"
    "basicFilter(range,sortSpecs(dimensionIndex,sortOrder),filterSpecs(columnIndex,filterCriteria(condition(type)))),"
    "filterViews(filterViewId,title,range,namedRangeId,sortSpecs(dimensionIndex,sortOrder),filterSpecs(columnIndex,filterCriteria(condition(type)))),"
    "tables(tableId,name,range,rowsProperties(headerColorStyle,firstBandColorStyle,secondBandColorStyle,footerColorStyle),columnProperties(columnIndex,columnType)),"
    "rowGroups(range,depth,collapsed),"
    "columnGroups(range,depth,collapsed),"
    "charts,"
    "bandedRanges,"
    "conditionalFormats)"
)
# Request direct styles only. Effective styles can reveal conditional results, and textFormat.link contains URLs.
_FORMAT_FIELDS_PART = (
    "userEnteredFormat(backgroundColorStyle,backgroundColor,borders,horizontalAlignment,verticalAlignment,"
    "wrapStrategy,textRotation,textDirection,padding,numberFormat(type,pattern),"
    "textFormat(fontFamily,fontSize,bold,italic,underline,strikethrough,foregroundColorStyle,foregroundColor))"
)
_DIM_METADATA_PART = (
    "rowMetadata(pixelSize,hiddenByUser,hiddenByFilter),columnMetadata(pixelSize,hiddenByUser,hiddenByFilter)"
)
GRID_FIELDS = (
    "spreadsheetId,sheets(properties(sheetId,title,sheetType),data(startRow,startColumn,"
    f"{_DIM_METADATA_PART},"
    "rowData(values("
    f"userEnteredValue(formulaValue),effectiveValue(errorValue(type)),{pivot.FIELDS},{_FORMAT_FIELDS_PART},"
    "dataValidation(condition(type,values(userEnteredValue,relativeDate)),strict,showCustomUi)))))"
)
GRID_FIELDS_NO_FORMAT = (
    "spreadsheetId,sheets(properties(sheetId,title,sheetType),data(startRow,startColumn,"
    f"{_DIM_METADATA_PART},"
    "rowData(values("
    f"userEnteredValue(formulaValue),effectiveValue(errorValue(type)),{pivot.FIELDS},"
    "dataValidation(condition(type,values(userEnteredValue,relativeDate)),strict,showCustomUi)))))"
)
FORMAT_FIELDS = (
    "spreadsheetId,sheets(properties(sheetId,title,sheetType),data(startRow,startColumn,rowData(values("
    f"{_FORMAT_FIELDS_PART}))))"
)
HEADER_FIELDS = "spreadsheetId,sheets(properties(sheetId,title,sheetType),data(startRow,startColumn,rowData(values(userEnteredValue(stringValue),effectiveValue(stringValue)))))"
URL_ID = re.compile(r"(?<=/spreadsheets/d/)[a-zA-Z0-9_-]{20,}")
DEFAULT_CHUNK_ROWS = 500


def _runs(indices):
    """Yield (start, end) for each run of consecutive values in sorted distinct order."""
    ordered = sorted(set(indices))
    if not ordered:
        return
    start = end = ordered[0]
    for idx in ordered[1:]:
        if idx == end + 1:
            end = idx
        else:
            yield start, end
            start = end = idx
    yield start, end


def ranges(cells: list[tuple[int, int]]) -> list[str]:
    """Compress contiguous cells vertically, without implying other cells are populated."""
    by_col = defaultdict(list)
    for row, col in cells:
        by_col[col].append(row)
    result = []
    for col, rows in sorted(by_col.items()):
        for start, end in _runs(rows):
            result.append(cell(start, col) if start == end else f"{cell(start, col)}:{cell(end, col)}")
    return result


def mask_settings(value, unmask: bool):
    """Mask validation help text while retaining rule values and formulas."""
    if isinstance(value, list):
        return [mask_settings(item, unmask) for item in value]
    if isinstance(value, dict):
        return {
            key: (
                "<masked>"
                if not unmask and key == "inputMessage" and isinstance(item, str)
                else mask_settings(item, unmask)
            )
            for key, item in value.items()
        }
    return value


def setting_formulas(value, key=None, parent=None):
    """Formulas written in a validation, conditional format or filter (see compact.holds_input)."""
    if isinstance(value, dict):
        for child_key, item in value.items():
            yield from setting_formulas(item, child_key, key)
    elif isinstance(value, list):
        for item in value:
            yield from setting_formulas(item, key, parent)
    elif isinstance(value, str) and value.startswith("=") and compact.holds_input(parent, key):
        yield value


def fetch(client, spreadsheet_id: str, fields: str, a1_range: str | None = None):
    params = {"fields": fields}
    if a1_range is not None:
        params["ranges"] = a1_range
    return client.http_client.fetch_sheet_metadata(spreadsheet_id, params=params)


def parse_format_range(value: str) -> tuple[str | None, int | None, tuple[int, int, int, int] | None]:
    """Parse one --format-range selector: sheet name or sheet_id:<id>, with optional A1 rectangle."""
    whole_sheet = "!" not in value
    area = parse_range(value.strip() + "!A1" if whole_sheet else value, max_cells=None)
    rect = None if whole_sheet else (area.first_row, area.first_col, area.last_row, area.last_col)
    return area.sheet or None, area.sheet_id, rect


def _compress_indices(indices: list[int], *, is_col: bool) -> list[str]:
    fmt = column if is_col else str
    return [fmt(start) if start == end else f"{fmt(start)}:{fmt(end)}" for start, end in _runs(indices)]


def _summarize_dim_metadata(entries: dict[int, dict], *, is_col: bool) -> dict:
    hidden_user = []
    hidden_filter = []
    sizes: dict[int, list[int]] = defaultdict(list)
    for idx, item in entries.items():
        if not isinstance(item, dict):
            continue
        if item.get("hiddenByUser") is True:
            hidden_user.append(idx)
        if item.get("hiddenByFilter") is True:
            hidden_filter.append(idx)
        px = item.get("pixelSize")
        if type(px) is int and px > 0:
            sizes[px].append(idx)
    out = {}
    if hidden_user:
        out["hidden_by_user"] = _compress_indices(hidden_user, is_col=is_col)
    if hidden_filter:
        out["hidden_by_filter"] = _compress_indices(hidden_filter, is_col=is_col)
    if sizes:
        out["pixel_sizes"] = [
            {"size": px, "ranges": _compress_indices(idxs, is_col=is_col)} for px, idxs in sorted(sizes.items())
        ]
    return out


def grid_payloads(client, spec: GridReadSpec, chunk_rows: int | None):
    """Read a whole sheet once, splitting only after eligible large-range failures."""
    row_count = spec.box[2] - spec.box[0]
    if row_count < 1:
        return

    def read(first: int, last: int):
        request = GridReadSpec(
            spec.book_id,
            spec.sheet_id,
            spec.expected_title,
            (first - 1, spec.box[1], last, spec.box[3]),
            spec.projection,
            spec.epoch,
        )
        fields = GRID_FIELDS if "userEnteredFormat" in spec.projection else GRID_FIELDS_NO_FORMAT
        if "inputMessage" in spec.projection:
            fields = fields.replace("dataValidation(", "dataValidation(inputMessage,")
        payload = fetch(client, spec.book_id, fields, f"{quote_sheet(spec.expected_title)}!{first}:{last}")
        return validate_grid_response(request, payload)

    if chunk_rows is not None:
        for first in range(1, row_count + 1, chunk_rows):
            yield read(first, min(first + chunk_rows - 1, row_count))
        return

    try:
        yield read(1, row_count)
        return
    except Exception as exc:
        if not is_splittable_grid_error(exc) or row_count <= DEFAULT_CHUNK_ROWS:
            raise
        if grid_error_status(exc) == 503:
            try:
                yield read(1, row_count)
                return
            except Exception as retry_exc:
                if not is_splittable_grid_error(retry_exc):
                    raise

    for first in range(1, row_count + 1, DEFAULT_CHUNK_ROWS):
        yield read(first, min(first + DEFAULT_CHUNK_ROWS - 1, row_count))


def formula_groups(sheet, rows, names=None, decimal_comma=False, *, catalog=None, sheet_id=None, _index=None):
    grouped = {}
    links = []
    dynamic = []
    issues = []
    # One workbook index for every formula in this book, instead of letting
    # bind() hash the whole catalog again for each cell.
    index = _index if _index is not None else catalog_index(catalog) if catalog is not None else None
    for row, col, formula in rows:
        analysis = analyze(formula, decimal_comma)
        bound = bind(
            formula,
            row,
            col,
            sheet_id=sheet_id,
            names=names,
            catalog=catalog,
            decimal_comma=decimal_comma,
            _analysis=analysis,
            _index=index,
        )
        key = bound.normal_form
        dep = derive(bound)
        shape = tuple(t.type for t in analysis.tokens)
        refs = tuple((ref.kind, ref.identity, ref.relative_anchor, ref.resolution) for ref in bound.references)
        group_key = (key, shape, refs) if key is not None else (None, shape, row, col)
        group = grouped.setdefault(group_key, {"formula": formula, "normalized": key, "cells": []})
        group["cells"].append((row, col))
        for ref in dep.get("sheets", []):
            links.append((ref, row, col))
        for item in dep.get("imports", []):
            links.append((item, row, col))
        if dep.get("dynamic"):
            dynamic.append(cell(row, col))
        if dep.get("parse_status") != "parsed" or dep.get("resolution") != "Resolved":
            warnings = dep.get("parse_warnings") or dep.get("dynamic_references") or [dep["resolution"].casefold()]
            issues.append(
                {
                    "cell": cell(row, col),
                    "unparsed": bool(dep.get("unparsed")),
                    "warnings": warnings,
                    "resolution": dep["resolution"],
                    "classification": dep["parse_status"],
                }
            )
    sheet["formulas"] = [
        {
            "formula": item["formula"],
            "normalized": item["normalized"],
            "count": len(item["cells"]),
            "ranges": ranges(item["cells"]),
        }
        for item in grouped.values()
    ]
    sheet["formula_analysis_issues"] = issues
    return links, dynamic


def inspect_one(client, spreadsheet_id, args, progress=None):
    meta = fetch(client, spreadsheet_id, META_FIELDS)
    sheets = metadata_sheets(meta, spreadsheet_id)
    meta = meta | {"sheets": sheets}
    include_help = args.include_setting_values and getattr(args, "disclosure", "full") == "full"
    no_formats = bool(getattr(args, "no_formats", False))
    raw_format_ranges = list(getattr(args, "format_range", None) or [])
    if no_formats and raw_format_ranges:
        raise ValueError("--no-formats と --format-range は同時に指定できません")
    scoped_formats = bool(raw_format_ranges)
    include_grid_formats = not no_formats and not scoped_formats
    projection = (
        ("formula", "error", "data_validation", "pivotTable")
        + (("userEnteredFormat",) if include_grid_formats else ())
        + (("inputMessage",) if include_help else ())
    )
    format_targets: dict[int, list[tuple[int, int, int, int]]] = defaultdict(list)
    if scoped_formats:
        by_title = {info["properties"]["title"]: info["properties"] for info in sheets}
        by_gid = {info["properties"]["sheetId"]: info["properties"] for info in sheets}
        for raw in raw_format_ranges:
            s_name, s_gid, rect = parse_format_range(raw)
            props = by_gid.get(s_gid) if s_gid is not None else by_title.get(s_name)
            if not props or props.get("sheetType") != "GRID":
                raise ValueError("書式取得の対象タブを確認できません")
            grid = props.get("gridProperties") or {}
            max_r, max_c = grid.get("rowCount", 0), grid.get("columnCount", 0)
            if not (isinstance(max_r, int) and isinstance(max_c, int) and max_r > 0 and max_c > 0):
                raise ValueError("書式取得の対象シートの大きさを確認できません")
            if rect is None:
                rect = (1, 1, max_r, max_c)
            elif rect[2] > max_r or rect[3] > max_c:
                raise ValueError("書式取得範囲がシートの大きさを超えています")
            targets = format_targets[props["sheetId"]]
            if rect not in targets:
                targets.append(rect)

    names = workbook_names(meta)
    catalog = workbook_catalog(meta)
    shared_index = catalog_index(catalog)
    book_props = meta.get("properties", {}) if isinstance(meta.get("properties"), dict) else {}
    decimal_comma = uses_decimal_comma(book_props.get("locale", ""))
    if progress:
        progress.begin([info["properties"].get("gridProperties", {}).get("rowCount", 1) for info in sheets])
    result = {
        "spreadsheet_id": spreadsheet_id,
        "title": book_props.get("title"),
        "named_ranges": meta.get("namedRanges", []),
        "sheets": [],
    }
    for api_key, out_key in (
        ("locale", "locale"),
        ("timeZone", "time_zone"),
        ("autoRecalc", "auto_recalc"),
        ("defaultFormat", "default_format"),
        ("spreadsheetTheme", "theme"),
    ):
        if book_props.get(api_key):
            result[out_key] = book_props[api_key]
    if decimal_comma is not False:
        result["_decimal_comma"] = decimal_comma  # True, or None for an unknown locale; extract removes it
    imports = set()
    read_epoch = uuid4().hex
    for number, info in enumerate(sheets):
        props = info["properties"]
        sheet_type = props.get("sheetType")
        grid = props.get("gridProperties")
        if progress:
            progress.sheet(number)
        sheet = {
            "properties": props,
            "conditional_formats": mask_settings(info.get("conditionalFormats", []), include_help),
            "data_validations": [],
            "dependencies": [],
            "dynamic_references": [],
        }
        for api_key, out_key in (
            ("merges", "merges"),
            ("protectedRanges", "protected_ranges"),
            ("basicFilter", "basic_filter"),
            ("filterViews", "filter_views"),
            ("tables", "tables"),
            ("rowGroups", "row_groups"),
            ("columnGroups", "column_groups"),
            ("charts", "charts"),
            ("bandedRanges", "banded_ranges"),
        ):
            if info.get(api_key):
                sheet[out_key] = info[api_key]
        rows = []
        validations = {}
        formats = {}
        row_meta: dict[int, dict] = {}
        col_meta: dict[int, dict] = {}
        errors = defaultdict(list)
        setting_deps = []

        def record_setting_deps(rule, location):
            for formula in setting_formulas(rule):
                dep = derive(
                    bind(
                        formula,
                        sheet_id=props.get("sheetId"),
                        names=names,
                        catalog=catalog,
                        decimal_comma=decimal_comma,
                        _index=shared_index,
                    )
                )
                setting_deps.append({"location": location, "dependencies": dep})
                for item in dep.get("imports", []):
                    if isinstance(item, dict) and item.get("spreadsheet_id"):
                        imports.add(item["spreadsheet_id"])

        for i, rule in enumerate(info.get("conditionalFormats", [])):
            record_setting_deps(rule, {"conditional_format_index": i})
        title = props["title"]
        if sheet_type != "GRID":
            kind = {"OBJECT": "object", "DATA_SOURCE": "data_source"}.get(sheet_type)
            sheet["grid_extraction"] = f"metadata_only_{kind or ('unknown_type' if sheet_type else 'missing_type')}"
            payloads = ()
        elif not isinstance(grid, dict) or not all(
            isinstance(grid.get(key), int) and not isinstance(grid.get(key), bool) and grid[key] >= 0
            for key in ("rowCount", "columnCount")
        ):
            sheet["grid_extraction"] = "unavailable_grid_dimensions"
            payloads = ()
        else:
            sheet["grid_extraction"] = "complete"
            sheet["pivot_tables"] = []
            if grid["rowCount"] and grid["columnCount"]:
                spec = GridReadSpec(
                    spreadsheet_id,
                    props["sheetId"],
                    title,
                    (0, 0, grid["rowCount"], grid["columnCount"]),
                    projection,
                    read_epoch,
                )
                payloads = grid_payloads(client, spec, args.chunk_rows)
            else:
                payloads = ()
        for payload in payloads:
            sheet_payload = payload["sheets"][0]
            for block in sheet_payload.get("data", []):
                start_r = block.get("startRow", 0) + 1
                start_c = block.get("startColumn", 0) + 1
                for offset, item in enumerate(block.get("rowMetadata", [])):
                    if isinstance(item, dict) and item:
                        row_meta[start_r + offset] = item
                for offset, item in enumerate(block.get("columnMetadata", [])):
                    if isinstance(item, dict) and item:
                        col_meta[start_c + offset] = item
            for y, x, data in grid_cells(sheet_payload):
                if "pivotTable" in data:
                    sheet["pivot_tables"].append(pivot.located(cell(y, x), data["pivotTable"]))
                formula = data.get("userEnteredValue", {}).get("formulaValue")
                if formula is not None:
                    rows.append((y, x, formula))
                if "errorValue" in data.get("effectiveValue", {}):
                    error = data["effectiveValue"]["errorValue"]
                    errors[error.get("type", "ERROR_TYPE_UNSPECIFIED")].append((y, x))
                if include_grid_formats and (fmt := data.get("userEnteredFormat")):
                    key = json.dumps(fmt, sort_keys=True, ensure_ascii=False)
                    formats.setdefault(key, (fmt, []))[1].append((y, x))
                if "dataValidation" in data:
                    raw_dv = data["dataValidation"]
                    key = json.dumps(raw_dv, ensure_ascii=False, sort_keys=True)
                    entry = validations.get(key)
                    if entry is None:
                        entry = {"raw": raw_dv, "rule": mask_settings(raw_dv, include_help), "cells": []}
                        validations[key] = entry
                    entry["cells"].append((y, x))
        if not include_grid_formats:
            sheet["format_ranges"] = [
                f"{cell(r0, c0)}:{cell(r1, c1)}" for r0, c0, r1, c1 in format_targets.get(props["sheetId"], ())
            ]
        if scoped_formats and props["sheetId"] in format_targets:
            quoted_title = quote_sheet(title)
            seen_fmt_cells: set[tuple[int, int]] = set()
            for r0, c0, r1, c1 in format_targets[props["sheetId"]]:
                a1 = f"{quoted_title}!{cell(r0, c0)}:{cell(r1, c1)}"
                fmt_spec = GridReadSpec(
                    spreadsheet_id,
                    props["sheetId"],
                    title,
                    (r0 - 1, c0 - 1, r1, c1),
                    ("userEnteredFormat",),
                    read_epoch,
                )
                fmt_payload = validate_grid_response(fmt_spec, fetch(client, spreadsheet_id, FORMAT_FIELDS, a1))
                for y, x, data in grid_cells(fmt_payload["sheets"][0]):
                    if (y, x) in seen_fmt_cells:
                        continue
                    seen_fmt_cells.add((y, x))
                    if fmt := data.get("userEnteredFormat"):
                        key = json.dumps(fmt, sort_keys=True, ensure_ascii=False)
                        formats.setdefault(key, (fmt, []))[1].append((y, x))
        links, dynamic = formula_groups(
            sheet, rows, names, decimal_comma, catalog=catalog, sheet_id=props.get("sheetId"), _index=shared_index
        )
        sheet["errors"] = [
            {"type": typ, "count": len(cells), "ranges": ranges(cells)} for typ, cells in sorted(errors.items())
        ]
        sheet["data_validations"] = [{"rule": x["rule"], "ranges": ranges(x["cells"])} for x in validations.values()]
        if formats:
            sheet["cell_formats"] = [{"format": fmt, "ranges": ranges(coords)} for fmt, coords in formats.values()]
        if summarized_rows := _summarize_dim_metadata(row_meta, is_col=False):
            sheet["row_metadata"] = summarized_rows
        if summarized_cols := _summarize_dim_metadata(col_meta, is_col=True):
            sheet["column_metadata"] = summarized_cols
        for item in validations.values():
            record_setting_deps(item["raw"], {"validation_ranges": ranges(item["cells"])})
        sheet["setting_dependencies"] = setting_deps
        references = {}
        for ref, row, col in links:
            key = ("s", ref) if isinstance(ref, str) else ("j", json.dumps(ref, sort_keys=True, ensure_ascii=False))
            references.setdefault(key, {"reference": ref, "cells": []})["cells"].append((row, col))
        sheet["dependencies"] = [
            {"reference": item["reference"], "ranges": ranges(item["cells"])} for item in references.values()
        ]
        sheet["dynamic_references"] = dynamic
        for ref, _, _ in links:
            if isinstance(ref, dict) and ref.get("spreadsheet_id"):
                imports.add(ref["spreadsheet_id"])
        result["sheets"].append(sheet)
    if args.header:
        result["headers"] = []
        by_title = {info["properties"]["title"]: info["properties"] for info in sheets}
        by_gid = {info["properties"]["sheetId"]: info["properties"] for info in sheets}
        for a1 in args.header:
            area = parse_range(a1)
            props = by_gid.get(area.sheet_id) if area.sheet_id is not None else by_title.get(area.sheet)
            if not props or props.get("sheetType") != "GRID":
                raise ValueError("見出し取得の対象タブIDを確認できません")
            title = props["title"]
            spec = GridReadSpec(
                spreadsheet_id,
                props["sheetId"],
                title,
                (area.first_row - 1, area.first_col - 1, area.last_row, area.last_col),
                ("userEnteredValue", "effectiveValue"),
                read_epoch,
            )
            response = fetch(client, spreadsheet_id, HEADER_FIELDS, f"{quote_sheet(title)}!{area.cells_a1}")
            response = validate_grid_response(spec, response)
            for y, x, data in grid_cells(response["sheets"][0]):
                entered = data.get("userEnteredValue", {}).get("stringValue")
                value = data.get("effectiveValue", {}).get("stringValue", entered)
                if value is not None:
                    result["headers"].append({"sheet": title, "cell": cell(y, x), "value": value})
    return result, imports


def _book_ids(result):
    """The spreadsheet IDs a result names."""
    # Collect IDs from string leaves only: serializing the whole document
    # just to find URL-shaped IDs would materialize a second copy of a
    # result that can exceed ten megabytes.
    found = set()
    stack = [result]
    while stack:
        value = stack.pop()
        if isinstance(value, str):
            found.update(URL_ID.findall(value))
        elif isinstance(value, list):
            stack.extend(value)
        elif isinstance(value, dict):
            stack.extend(value.values())
    found.update(
        s.get("spreadsheet_id")
        for s in result.get("spreadsheets") or ()
        if isinstance(s, dict) and isinstance(s.get("spreadsheet_id"), str)
    )
    found.update(item for item in (result.get("unfollowed_import_ids") or ()) if isinstance(item, str))
    found.update(
        item.get("spreadsheet_id")
        for item in (result.get("failed_imports") or ())
        if isinstance(item, dict) and isinstance(item.get("spreadsheet_id"), str)
    )
    return found


def mask_ids(result, label=None):
    """Replace spreadsheet IDs. label(id) gives a stable label; by default they are numbered in this result."""
    replacements = {
        value: label(value) if label else redact.numbered_book_pseudonym(i)
        for i, value in enumerate(sorted(_book_ids(result)), 1)
    }
    pattern = (
        re.compile("|".join(re.escape(value) for value in sorted(replacements, key=len, reverse=True)))
        if replacements
        else None
    )

    def replace(value):
        if isinstance(value, str):
            return pattern.sub(lambda match: replacements[match.group(0)], value) if pattern else value
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        return value

    return replace(result)


def load_reviewed_cells_document(path, spreadsheet_id: str) -> dict:
    """Load human-reviewed cell document (records + provenance metadata) without API calls."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ValueError("reviewed-cells file is not valid UTF-8 JSON") from exc
    return parse_reviewed_cells_document(data, spreadsheet_id)


def parse_reviewed_cells_document(data, spreadsheet_id) -> dict:
    try:
        document = json.loads(data.decode("utf-8"), parse_constant=reject_json_constant)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("reviewed-cells file is not valid UTF-8 JSON") from exc
    if not isinstance(document, dict):
        raise ValueError("reviewed-cells document has an invalid shape or spreadsheet ID")
    keys = set(document)
    if document.get("format_version") == 2 and {"format_version", "spreadsheet_id", "cells"} <= keys <= {
        "format_version",
        "spreadsheet_id",
        "cells",
        "observed_period",
        "pseudonymized",
    }:
        observed_period = document.get("observed_period")
        if observed_period is not None:
            if (
                not isinstance(observed_period, dict)
                or set(observed_period) != {"start_utc", "end_utc"}
                or not all(isinstance(observed_period[k], str) and observed_period[k] for k in ("start_utc", "end_utc"))
            ):
                raise ValueError("reviewed-cells document has an invalid observed_period")
            try:
                datetime.fromisoformat(observed_period["start_utc"])
                datetime.fromisoformat(observed_period["end_utc"])
            except ValueError:
                raise ValueError("reviewed-cells document has an invalid observed_period") from None
        pseudonymized = document.get("pseudonymized")
        if pseudonymized is not None and type(pseudonymized) is not bool:
            raise ValueError("reviewed-cells document has an invalid pseudonymized flag")
    else:
        raise ValueError("reviewed-cells document has an invalid shape or spreadsheet ID")

    if (
        document["spreadsheet_id"] != spreadsheet_id
        or not isinstance(document["spreadsheet_id"], str)
        or not ID.fullmatch(document["spreadsheet_id"])
        or not isinstance(document["cells"], list)
    ):
        raise ValueError("reviewed-cells document has an invalid shape or spreadsheet ID")

    records = []
    seen = set()
    seen_ids = set()
    required = {"sheet", "cell", "source", "value_type", "value", "display_value"}
    v2_optional = {"sheet_id", "masked", "mask_group", "original_value_type"}
    for item in document["cells"]:
        if not isinstance(item, dict):
            raise ValueError("reviewed-cells record has an invalid shape")
        if not (required <= item.keys() <= (required | v2_optional)):
            raise ValueError("reviewed-cells record has an invalid shape")
        sheet, address = item["sheet"], item["cell"]
        if not isinstance(sheet, str) or not sheet.strip() or not isinstance(address, str):
            raise ValueError("reviewed-cells record has an invalid sheet or cell")
        coords = parse_cell(address, any_case=False, absolute=False)
        if coords is None or coords[1] > MAX_COLUMN or coords[0] > 10_000_000:
            raise ValueError("reviewed-cells record has an invalid A1 cell reference")
        key = (sheet, address)
        if key in seen:
            raise ValueError("reviewed-cells document contains duplicate cells")
        seen.add(key)
        if "sheet_id" in item:
            gid = item["sheet_id"]
            if type(gid) is not int or gid < 0:
                raise ValueError("reviewed-cells record has an invalid sheet_id")
            if (gid, address) in seen_ids:
                raise ValueError("reviewed-cells document contains duplicate cells")
            seen_ids.add((gid, address))

        source, value_type, value = item["source"], item["value_type"], item["value"]
        if (
            not isinstance(source, str)
            or source not in {"formula", "input", "calculated", "blank"}
            or not isinstance(value_type, str)
            or value_type not in {"string", "number", "boolean", "blank"}
            or not isinstance(item["display_value"], str)
        ):
            raise ValueError("reviewed-cells record has an invalid source or value type")
        if value_type == "blank":
            valid_value = source == "blank" and value is None and item["display_value"] == ""
        elif source == "blank":
            valid_value = False
        elif value_type == "string":
            valid_value = isinstance(value, str)
        elif value_type == "number":
            valid_value = (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and (not isinstance(value, float) or math.isfinite(value))
            )
        else:
            valid_value = isinstance(value, bool)
        if not valid_value:
            raise ValueError("reviewed-cells value does not match its declared type")
        if "masked" in item or "mask_group" in item or "original_value_type" in item:
            if (
                item.get("masked") is not True
                or not isinstance(item.get("mask_group"), str)
                or not 1 <= len(item["mask_group"].strip()) <= 40
                or item.get("original_value_type") not in {"string", "number"}
                or value_type != "string"
            ):
                raise ValueError("reviewed-cells record has an invalid masking provenance")
        records.append(item)
    return {
        "format_version": 2,
        "historical": True,
        "observed_period": observed_period,
        "pseudonymized": pseudonymized,
        "cells": records,
    }


def reject_json_constant(_value):
    raise ValueError("non-standard JSON constant")


def positive_rows(value):
    rows = int(value)
    if rows < 1:
        raise argparse.ArgumentTypeError("1以上の整数を指定してください")
    return rows


def build_parser(prog=None, *, delegated=False):
    parser = argparse.ArgumentParser(prog=prog, description="通常のセル値を取得せず，数式と構造を抽出します．")
    projects.add_project_option(parser, required=delegated)
    parser.add_argument("spreadsheet_id", help="スプレッドシートのID（URLは不可）")
    if delegated:
        parser.set_defaults(output=None, header=[], follow_id=[], include_setting_values=False)
    else:
        parser.add_argument(
            "-o",
            "--output",
            metavar="PATH",
            help="新しいファイルに保存します（上書き不可）．省略時は標準出力（--project 指定時は data/ に自動保存）",
        )
        parser.add_argument("--header", action="append", default=[], help="人が指定した見出し範囲（最初の文書のみ）")
        parser.add_argument("--follow-id", action="append", default=[], help="人が追加取得を許可する参照先ID（複数可）")
        parser.add_argument(
            "--include-setting-values",
            action="store_true",
            help="入力規則のヘルプテキストも出力します．条件値は指定がなくても出力します",
        )
    parser.add_argument(
        "--chunk-rows", type=positive_rows, help="一度に取得する行数．省略時はシート単位で取得し，必要に応じて分割"
    )
    parser.add_argument("--mask-ids", action="store_true", help="出力のスプレッドシートIDを置き換える")
    parser.add_argument("--reviewed-cells", help="人が承認したファイルの全セルを追加（値の再取得なし）")
    parser.add_argument(
        "--format-range",
        action="append",
        default=[],
        metavar="RANGE",
        help="直接書式を取得する範囲を絞る（複数可，例 'sheet_id:0!A1:D50' または 'Sheet1!A1:D50'）",
    )
    parser.add_argument("--no-formats", action="store_true", help="直接書式（cell_formats）を取得しない")
    return parser


def main(argv=None, prog=None):
    utf8_stdio(stderr=False)
    parser = build_parser(prog)
    args = parser.parse_args(argv)
    require_person()
    if any(not ID.fullmatch(i) for i in [args.spreadsheet_id, *args.follow_id]):
        parser.error("スプレッドシートのIDはURLの /d/ と /edit の間の文字列です")
    if args.project:
        try:
            args.output = projects.json_path(
                args.project, "data", args.output or f"structure-{projects.timestamp()}.json"
            )
            if args.reviewed_cells:
                args.reviewed_cells = projects.json_path(args.project, "reviewed", args.reviewed_cells)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    output_path = Path(args.output) if args.output else None
    if output_path is not None:
        if output_path.exists():
            parser.error(
                f"同名のファイルがあります．別のファイル名を指定してください．\noutput file already exists: {output_path}"
            )
        try:  # before any API call, so a bad path does not waste a whole extraction
            output_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            parser.error(
                f"保存先のフォルダを作成できません．パスと書き込み権限を確認してください．\ncannot create the output folder ({type(exc).__name__}): {output_path.parent}"
            )
    if args.no_formats and args.format_range:
        parser.error("--no-formats と --format-range は同時に指定できません")
    try:
        for raw in args.format_range:
            parse_format_range(raw)
    except ValueError as exc:
        parser.error(f"--format-range: {exc}")
    try:
        reviewed_doc = (
            load_reviewed_cells_document(Path(args.reviewed_cells), args.spreadsheet_id)
            if args.reviewed_cells
            else None
        )
    except ValueError as exc:  # the messages are fixed text: no file content or cell value
        parser.error(f"--reviewed-cells: {exc}")
    reviewed_cells = reviewed_doc["cells"] if reviewed_doc else None
    reviewed_meta = (
        {
            k: reviewed_doc[k]
            for k in ("format_version", "historical", "observed_period", "pseudonymized")
            if reviewed_doc.get(k) is not None
        }
        if reviewed_doc
        else None
    )
    text, failed = extract(google.reader(), args, reviewed_cells, reviewed_meta=reviewed_meta)
    if failed:  # the exit code stays 0: the root was read and is saved
        print(
            f"警告: 参照先 {failed} 件を取得できませんでした．出力は不完全です．failed_imports を確認してください．",
            file=sys.stderr,
        )
    if output_path is None:
        sys.stdout.write(text)
        return
    try:
        projects.write_new(output_path, text.encode("utf-8"))
    except FileExistsError:
        parser.error(
            f"同名のファイルがあります．別のファイル名を指定してください．\noutput file already exists: {output_path}"
        )
    except OSError as exc:
        parser.error(
            f"保存できませんでした．空き容量と書き込み権限を確認してください．\ncannot save the output ({type(exc).__name__}): {output_path}"
        )
    print(f"保存しました　{output_path}", file=sys.stderr)
    warn_if_not_git_ignored(output_path)


def extract(client, args, reviewed_cells=None, titles=None, *, reviewed_meta=None):
    """Return the compact JSON text and how many followed spreadsheets failed.

    titles, when given, receives each extracted spreadsheet's title by ID, for the executor only.
    """
    pending = deque([args.spreadsheet_id])
    allowed = set(args.follow_id)
    visited = set()
    result = {
        "extracted_at_utc": datetime.now(timezone.utc).isoformat(),
        "spreadsheets": [],
        "unfollowed_import_ids": [],
    }
    dialects = []
    headers = list(args.header)
    progress, finished = Progress(), False
    try:
        while pending:
            spreadsheet_id = pending.popleft()
            if spreadsheet_id in visited:
                continue
            visited.add(spreadsheet_id)
            try:
                inspect_args = argparse.Namespace(**{**vars(args), "header": headers})
                data, imports = inspect_one(client, spreadsheet_id, inspect_args, progress)
            except Exception:
                if spreadsheet_id == args.spreadsheet_id:
                    raise
                result.setdefault("failed_imports", []).append(
                    {"spreadsheet_id": spreadsheet_id, "error": "unavailable"}
                )
                continue
            dialects.append(data.pop("_decimal_comma", False))
            if titles is not None:
                titles[spreadsheet_id] = data.get("title")
            result["spreadsheets"].append(data)
            pending.extend(sorted((imports & allowed) - visited))
            result["unfollowed_import_ids"].extend(sorted(imports - allowed - visited))
            headers = []
        finished = True
    finally:
        progress.close(finished)
    result["unfollowed_import_ids"] = sorted(set(result["unfollowed_import_ids"]) - visited)
    if reviewed_cells is not None:
        result["reviewed_cells"] = reviewed_cells
        result["reviewed_cells_meta"] = reviewed_meta
    disclosure = getattr(args, "disclosure", "full")
    pseudonyms = getattr(args, "pseudonyms", None)
    if disclosure != "limited" and pseudonyms:
        # Use the metadata already validated by inspect_one. Do not compact
        # formulas and values solely to feed the private name index.
        for book in result["spreadsheets"]:
            pseudonyms.remember(
                book["spreadsheet_id"],
                {
                    "sheets": [
                        {"name": p["title"], "sheet_id": p["sheetId"]}
                        for sheet in book["sheets"]
                        if (p := sheet.get("properties"))
                    ],
                    "named_ranges": book["named_ranges"],
                },
            )
    document = compact.to_v2(mask_ids(result) if disclosure != "limited" and args.mask_ids else result)
    if disclosure == "limited":
        document = redact.limited(document, dialects, pseudonyms)
    else:
        from .secret_text import Cleaner, names_in

        names = pseudonyms or redact.Pseudonyms(token_bytes(32))
        clean = Cleaner(names, _book_ids(result), titles=names_in(document))
        # A person has approved the reviewed cells one by one.
        document = {key: item if key == "reviewed_cells" else clean(item) for key, item in document.items()}
    if hasattr(args, "disclosure"):
        document["disclosure"] = disclosure
    return compact.dumps(document), len(result.get("failed_imports", []))


def warn_if_not_git_ignored(path: Path) -> None:
    """The output holds sheet names and formulas: say so when `git add` would pick it up."""
    try:
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "--", path.name], cwd=path.parent, capture_output=True, timeout=5
        ).returncode
    except OSError, subprocess.SubprocessError:
        return
    if ignored == 1:  # 0: ignored, 128: not in a Git repository
        print(
            f"警告: {path} はGitの除外対象ではありません．シート名と数式を含むため，コミットしないでください．",
            file=sys.stderr,
        )


def describe_error(exc: Exception) -> str:
    """A short, actionable message that never echoes the response body or URL."""
    if isinstance(exc, FileNotFoundError):
        return "サービスアカウントの鍵ファイルが見つかりません．READMEの認証手順を確認してください"
    status = grid_error_status(exc)
    if status == 403:
        return "アクセスが拒否されました．シートの共有設定でサービスアカウントに閲覧権限があるか，Sheets APIが有効かを確認してください"
    if status == 404:
        return "スプレッドシートが見つかりません．IDまたはURLを確認してください"
    if status == 429:
        return "リクエストが多すぎます．少し待ってから，もう一度試してください"
    if is_grid_timeout(exc):
        return "通信がタイムアウトしました．もう一度試してください"
    if isinstance(status, int) and not isinstance(status, bool) and 500 <= status <= 599:
        return f"Google側でエラーが発生しました（HTTP {status}）．時間をおいて，もう一度試してください"
    if isinstance(exc, PermissionError):
        return "ファイルへのアクセスが拒否されました．保存先と読み書きの権限を確認してください"
    return "処理できませんでした．接続と設定を確認し，解決しない場合は管理者に相談してください"


def failure_summary(exc: Exception) -> str:
    status = grid_error_status(exc)
    http_status = (
        f" (HTTP {status})" if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599 else ""
    )
    return f"Extraction failed{http_status}"


def run(argv=None, prog=None) -> int:
    """Run main() and report a failure as a short message and exit code 1."""
    try:
        main(argv, prog)
    except Exception as exc:
        print(f"構造の取得・保存に失敗しました．{describe_error(exc)}\n{failure_summary(exc)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
