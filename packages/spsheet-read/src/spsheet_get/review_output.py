"""A readable summary of what a structure JSON would disclose.

For a person to read before handing the JSON to an AI by hand. It reads one
local file: no network access, no credentials. Everything that came from the
sheet as text (strings inside formulas, sheet names, rule values, headers,
chosen cell values, IDs) is listed by where it came from, with anything that
looks like personal data flagged. A formula contributes every name its author
chose (tables, columns, chip attributes, variables, functions, named ranges)
as well as its strings, classified as limited disclosure classifies them.
Numbers, cell references and built-in function names are structure, not
content, and are not listed.

The summary is a reading aid, not a guarantee: a field this tool does not know
is reported as such, and the JSON itself remains the source of truth.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from spsheet_core import utf8_stdio

from . import compact, pivot
from . import formula as formula_tools

MAX_FILE_BYTES = 200_000_000
VALUE_TYPES = {"string": "文字列", "number": "数値", "boolean": "真偽値"}

CATEGORIES = (
    ("title", "文書名"),
    ("chart", "グラフの題名・副題・軸名"),
    ("sheet", "シート名"),
    ("named_range", "名前付き範囲の名前"),
    ("literal", "数式内の文字列"),
    ("formula_name", "数式内の名前（表・名前付き範囲・変数・関数）"),
    ("formula_label", "数式内の列名・属性名"),
    ("unparsed", "解析できなかった数式（全文）"),
    ("validation", "入力規則の値"),
    ("format", "条件付き書式の値"),
    ("header", "見出し（人が指定した範囲の値）"),
    ("id", "スプレッドシートID"),
    ("other", "未分類の文字列（入力規則・書式の中）"),
)
ENUM_LIKE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# --- The shape of a structure output ---------------------------------------
# Everything compact.py / structure.py / redact.py can emit from a default
# read, in either disclosure level. Anything else is reported as unknown.
# A spec is: a type (``float`` also takes int), None, a compiled pattern (a
# string that matches it), a tuple of alternatives, ``[spec]`` (a list), a dict
# (an object whose keys are all optional; a pattern as a key allows any
# matching key), or a function yielding what is wrong.


def _pivot(value):
    try:
        if pivot.record(value) != value:
            yield "ピボットテーブルの未知の項目"
    except ValueError:
        yield "ピボットテーブルの不正な設定"


_TEXTS = [str]
_A1_COLUMN = re.compile(r"[A-Z]{1,3}")
_RESOLUTION = re.compile("Resolved|Ambiguous|Unresolved|Dynamic")
_COLOR = dict.fromkeys(("red", "green", "blue", "alpha"), float)
_COLOR_STYLE = {"rgbColor": _COLOR, "themeColor": ENUM_LIKE}
_BORDER = {"style": ENUM_LIKE, "width": int, "color": _COLOR, "colorStyle": _COLOR_STYLE}
CELL_FORMAT = {
    "backgroundColor": _COLOR,
    "backgroundColorStyle": _COLOR_STYLE,
    "borders": dict.fromkeys(("top", "bottom", "left", "right"), _BORDER),
    "horizontalAlignment": ENUM_LIKE,
    "verticalAlignment": ENUM_LIKE,
    "wrapStrategy": ENUM_LIKE,
    "textDirection": ENUM_LIKE,
    "textRotation": {"angle": int, "vertical": bool},
    "padding": dict.fromkeys(("top", "bottom", "left", "right"), int),
    "numberFormat": {"type": ENUM_LIKE, "pattern": str},
    "textFormat": {
        "fontFamily": str,
        "fontSize": int,
        "bold": bool,
        "italic": bool,
        "underline": bool,
        "strikethrough": bool,
        "foregroundColor": _COLOR,
        "foregroundColorStyle": _COLOR_STYLE,
    },
}
_GRID_RANGE = dict.fromkeys(("sheetId", "startRowIndex", "endRowIndex", "startColumnIndex", "endColumnIndex"), int)
_RANGE = (str, _GRID_RANGE)  # A1 text, or the API's GridRange where A1 cannot express it
_IMPORT = {"spreadsheet_id": (str, None), "resolved": bool}
_GRADIENT_POINT = {"type": ENUM_LIKE, "value": str, "color": _COLOR, "colorStyle": _COLOR_STYLE}
_CONDITION_VALUE = (str, {"relative_date": ENUM_LIKE})
_BANDING = {
    part + suffix: spec
    for part in ("headerColor", "firstBandColor", "secondBandColor", "footerColor")
    for suffix, spec in (("", _COLOR), ("Style", _COLOR_STYLE))
}
_FILTER = {
    "range": _RANGE,
    "sort_specs": [{"dimension_index": int, "sort_order": ENUM_LIKE}],
    "filter_specs": [{"column_index": int, "condition_type": ENUM_LIKE}],
}
_DIMENSIONS = {
    "hidden_by_user": _TEXTS,
    "hidden_by_filter": _TEXTS,
    "pixel_sizes": [{"size": int, "ranges": _TEXTS}],
}
_GROUP = {"start_index": int, "end_index": int, "depth": int, "collapsed": bool}
SHEET = {
    "name": str,
    "sheet_id": int,
    "type": ENUM_LIKE,
    "hidden": bool,
    "right_to_left": bool,
    "tab_color": _COLOR_STYLE,
    "rows": int,
    "cols": int,
    "frozen_rows": int,
    "frozen_cols": int,
    "hide_gridlines": bool,
    "grid_extraction": str,
    "format_ranges": _TEXTS,
    "formulas": [{"formula": str, "count": int, "ranges": _TEXTS}],
    "errors": [
        {"type": ENUM_LIKE, "count": int, "ranges": _TEXTS, "ranges_omitted": int, "by_column": {_A1_COLUMN: int}}
    ],
    "dependencies": [{"reference": (str, _IMPORT), "ranges": _TEXTS}],
    "dynamic_references": _TEXTS,
    "formula_analysis_issues": [
        {"cell": str, "unparsed": bool, "warnings": _TEXTS, "resolution": _RESOLUTION, "classification": str}
    ],
    "setting_dependencies": [
        {
            "location": {"conditional_format_index": int, "validation_ranges": _TEXTS},
            "dependencies": {
                "sheets": _TEXTS,
                "imports": [_IMPORT],
                "dynamic": bool,
                "dynamic_references": _TEXTS,
                "unresolved_importrange_count": int,
                "unparsed": bool,
                "parse_warnings": _TEXTS,
                "resolution": _RESOLUTION,
                "parse_status": str,
            },
        }
    ],
    "data_validations": [
        {
            "type": ENUM_LIKE,
            "values": [_CONDITION_VALUE],
            "strict": bool,
            "dropdown": bool,
            "input_message": str,
            "ranges": _TEXTS,
        }
    ],
    "conditional_formats": [
        {
            "ranges": [_RANGE],
            "type": ENUM_LIKE,
            "values": [_CONDITION_VALUE],
            "format": CELL_FORMAT,
            "gradient": dict.fromkeys(compact.GRADIENT_POINTS, _GRADIENT_POINT),
        }
    ],
    "cell_formats": [{"format": CELL_FORMAT, "ranges": _TEXTS}],
    "merges": [_RANGE],
    "protected_ranges": [
        {
            "protectedRangeId": int,
            "range": _RANGE,
            "namedRangeId": str,
            "warning_only": bool,
            "requesting_user_can_edit": bool,
            "unprotected_ranges": [_RANGE],
            "description": str,
        }
    ],
    "basic_filter": _FILTER,
    "filter_views": [{"filter_view_id": int, "title": str, "namedRangeId": str, **_FILTER}],
    "tables": [
        {
            "table_id": str,
            "name": str,
            "range": _RANGE,
            "rows_properties": dict.fromkeys(
                ("headerColorStyle", "firstBandColorStyle", "secondBandColorStyle", "footerColorStyle"), _COLOR_STYLE
            ),
            "column_properties": [{"column_index": int, "column_name": str, "column_type": ENUM_LIKE}],
        }
    ],
    "pivot_tables": [_pivot],
    "charts": [
        {
            "chart_id": int,
            "title": str,
            "subtitle": str,
            "kind": ENUM_LIKE,
            "legend_position": ENUM_LIKE,
            "domain_axis_titles": _TEXTS,
            "series_axis_titles": _TEXTS,
            "sources": [_RANGE],
            "anchor": str,
        }
    ],
    "banded_ranges": [
        {"banded_range_id": int, "range": _RANGE, "row_properties": _BANDING, "column_properties": _BANDING}
    ],
    "row_groups": [_GROUP],
    "column_groups": [_GROUP],
    "row_metadata": _DIMENSIONS,
    "column_metadata": _DIMENSIONS,
}
SPREADSHEET = {
    "spreadsheet_id": str,
    "title": (str, None),
    "locale": str,
    "time_zone": str,
    "auto_recalc": ENUM_LIKE,
    "default_format": CELL_FORMAT,
    "theme": {"primaryFontFamily": str, "themeColors": [{"colorType": ENUM_LIKE, "color": _COLOR_STYLE}]},
    "overview": [
        {
            "sheet": (str, None),
            **dict.fromkeys(
                (
                    "sheet_id",
                    "rows",
                    "cols",
                    "formula_groups",
                    "formula_cells",
                    "error_cells",
                    "imports",
                    "dynamic_cells",
                    "unparsed_cells",
                    "unresolved_cells",
                    "ambiguous_cells",
                ),
                int,
            ),
            "refers_to": _TEXTS,
        }
    ],
    "named_ranges": [{"namedRangeId": str, "name": str, "range": _RANGE}],
    "sheets": [SHEET],
    "headers": [{"sheet": str, "cell": str, "value": str}],
}
DOCUMENT = {
    "format_version": int,
    "disclosure": re.compile("limited|full"),
    "extracted_at_utc": str,
    "spreadsheets": [SPREADSHEET],
    "unfollowed_import_ids": _TEXTS,
    "failed_imports": [{"spreadsheet_id": str, "error": str}],
    "reviewed_cells": [
        {
            "sheet": str,
            "cell": str,
            "source": str,
            "value_type": str,
            "value": (str, float, bool, None),
            "display_value": str,
            "sheet_id": int,
            "masked": bool,
            "mask_group": str,
            "original_value_type": str,
        }
    ],
    "reviewed_cells_meta": (
        {
            "format_version": int,
            "historical": bool,
            "observed_period": {"start_utc": str, "end_utc": str},
            "pseudonymized": bool,
        },
        None,
    ),
}
LIST_SECTIONS = tuple(key for key, spec in SHEET.items() if isinstance(spec, list))
# Keys of a validation or conditional format that hold no text to list.
RULE_NON_TEXT = {"ranges", "type", "strict", "dropdown"}
_UNKNOWN = object()


def _findings(value, spec, label):
    """Labels for whatever in *value* the shape *spec* does not allow, however deep."""
    if isinstance(spec, tuple):
        tried = [list(_findings(value, option, label)) for option in spec]
        if all(tried):
            # The alternative of the same container kind says what is wrong inside it.
            yield from next(
                (found for option, found in zip(spec, tried) if isinstance(option, dict) and isinstance(value, dict)),
                tried[0],
            )
    elif isinstance(spec, dict):
        if not isinstance(value, dict):
            yield f"{label} が辞書ではない"
            return
        for key, item in value.items():
            child = spec.get(key, _UNKNOWN)
            if child is _UNKNOWN:
                child = next(
                    (s for p, s in spec.items() if isinstance(p, re.Pattern) and p.fullmatch(key)),
                    _UNKNOWN,
                )
            if child is _UNKNOWN:
                yield f"{label}の項目 {key}"
            else:
                yield from _findings(item, child, f"{label}の {key}")
    elif isinstance(spec, list):
        if not isinstance(value, list):
            yield f"{label} がリストではない"
            return
        each = "シート内" if spec[0] is SHEET else "スプレッドシート内" if spec[0] is SPREADSHEET else f"{label} の要素"
        for item in value:
            yield from _findings(item, spec[0], each)
    elif spec is None:
        if value is not None:
            yield f"{label} の形式が違う"
    elif isinstance(spec, re.Pattern):
        if not (isinstance(value, str) and spec.fullmatch(value)):
            yield f"{label} の形式が違う"
    elif isinstance(spec, type):
        if type(value) not in ((int, float) if spec is float else (spec,)):
            yield f"{label} の形式が違う"
    else:
        yield from spec(value)


FLAGS = (
    ("メール", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    ("電話番号らしい", re.compile(r"(?<!\d)0\d{1,4}-\d{1,4}-\d{3,4}(?!\d)|(?<!\d)0\d{9,10}(?!\d)")),
    ("長い数字列", re.compile(r"\d{8,}")),
    ("長い英数字", re.compile(r"[A-Za-z0-9_-]{30,}")),
    ("URL", re.compile(r"https?://", re.IGNORECASE)),
)


@dataclass
class Entry:
    count: int = 0
    # Insertion-ordered set of locations: membership stays O(1) however many
    # locations one text collects, and iteration keeps first-seen order.
    locations: dict[str, None] = field(default_factory=dict)

    def __post_init__(self):
        if not isinstance(self.locations, dict):
            self.locations = dict.fromkeys(self.locations)


@dataclass
class Report:
    entries: dict[str, dict[str, Entry]] = field(default_factory=lambda: {key: {} for key, _ in CATEGORIES})
    reviewed: list[dict] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    spreadsheets: int = 0
    sheets: int = 0
    formulas: int = 0
    extracted_at: str | None = None
    # Set by collect(unknown_only=True): only unknown/format checks run and
    # no display text is listed, so such a report never serves as disclosure.
    unknown_only: bool = field(default=False, repr=False, compare=False)

    def add(self, category: str, text, where: str = "", count: int = 1) -> None:
        if self.unknown_only:
            return
        if not isinstance(text, str) or not text:
            return
        entry = self.entries[category].setdefault(text, Entry())
        entry.count += max(1, count)
        if where:
            entry.locations[where] = None

    def note_unknown(self, label: str) -> None:
        if label not in self.unknown:
            self.unknown.append(label)


def _list(container: dict, key: str) -> list:
    """container[key] if it is a list. A wrong type was already reported against the shape table."""
    value = container.get(key)
    return value if isinstance(value, list) else []


def _dicts(container: dict, key: str) -> list[dict]:
    return [item for item in _list(container, key) if isinstance(item, dict)]


def flags_for(text: str) -> list[str]:
    return [name for name, pattern in FLAGS if pattern.search(text)]


def _text_values(node, key=None, parent=None):
    """Strings in a rule that can carry content: user-entered values, and anything not enum-like."""
    if isinstance(node, dict):
        for child_key, child in node.items():
            yield from _text_values(child, child_key, key)
    elif isinstance(node, list):
        for child in node:
            yield from _text_values(child, key, parent)
    elif isinstance(node, str):
        if compact.holds_input(parent, key):
            yield node, True
        elif not ENUM_LIKE.match(node):
            yield node, False


# Where each kind of author's text in a formula is listed; literals go to the caller's category.
FORMULA_ROLES = {
    "sheet": "sheet",
    "table": "formula_name",
    "variable": "formula_name",
    "function": "formula_name",
    "name": "formula_name",
    "column": "formula_label",
    "attribute": "formula_label",
}


def _add_formula(report: Report, text: str, where: str, count: int, literal: str, unparsed: str) -> None:
    """List the text a formula discloses as written: the whole formula when it cannot be parsed."""
    if report.unknown_only:
        return
    parts = formula_tools.authored_text(text)
    if parts is None:
        report.add(unparsed, text, where, count)
        return
    for role, value in parts:
        report.add(FORMULA_ROLES.get(role, literal), value, where, count)


def _add_entered(report: Report, category: str, text: str, where: str) -> None:
    """A value a person typed into a rule: a formula contributes the text it is written with, anything else is listed as is."""
    if text.startswith("="):
        _add_formula(report, text, where, 1, category, category)
    else:
        report.add(category, text, where)


def _add_rule_text(report: Report, category: str, rule, where: str, key=None) -> None:
    if report.unknown_only:
        return
    for text, entered in _text_values(rule, key):
        if entered:
            _add_entered(report, category, text, where)
        else:
            report.add("other", text, where)


def _add_setting_text(report: Report, category: str, item, where: str) -> None:
    """Text in a validation or conditional format (format v2, or the raw API shape)."""
    if report.unknown_only:
        return
    if not isinstance(item, dict):
        _add_rule_text(report, category, item, where)
        return
    for key, value in item.items():
        if key in RULE_NON_TEXT:
            continue
        if key == "values" and isinstance(value, list):
            for entry in value:
                if isinstance(entry, str):
                    _add_entered(report, category, entry, where)
                else:
                    _add_rule_text(report, category, entry, where)
        else:
            _add_rule_text(report, category, value, where, key)


def _where(sheet_title: str, ranges) -> str:
    ranges = [r for r in ranges if isinstance(r, str)] if isinstance(ranges, list) else []
    if not ranges:
        return sheet_title or ""
    more = f" ほか{len(ranges) - 1}" if len(ranges) > 1 else ""
    return f"{sheet_title}!{ranges[0]}{more}"


def collect(document, *, unknown_only: bool = False) -> Report:
    """Collect the disclosure listing (default), or only unknown/format findings.

    ``unknown_only=True`` runs every unknown-item and format check exactly as
    the default does, but lists no sheet text and parses no formula
    (``authored_text``). Callers that read only ``report.unknown`` use it;
    the disclosure confirmation before sharing always uses the default.
    """
    if not isinstance(document, dict) or not isinstance(document.get("spreadsheets"), list):
        raise ValueError("構造出力のJSONではない")
    if document.get("format_version") != compact.FORMAT_VERSION:
        raise ValueError("構造出力の形式に対応していません．format_version が 2 のファイルを指定してください．")
    report = Report(
        extracted_at=document.get("extracted_at_utc") if isinstance(document.get("extracted_at_utc"), str) else None,
        unknown_only=unknown_only,
    )
    # Unknown items and wrong types are found here only; the listing below is best effort.
    for label in _findings(document, DOCUMENT, "最上位"):
        report.note_unknown(label)

    for spreadsheet in _dicts(document, "spreadsheets"):
        report.spreadsheets += 1
        report.add("id", spreadsheet.get("spreadsheet_id"), "対象")
        report.add("title", spreadsheet.get("title"))
        if "default_format" in spreadsheet:
            _add_setting_text(report, "format", {"format": spreadsheet["default_format"]}, "既定書式")
        if "theme" in spreadsheet:
            _add_setting_text(report, "format", {"format": spreadsheet["theme"]}, "テーマ")
        for named in _dicts(spreadsheet, "named_ranges"):
            report.add("named_range", named.get("name"))
        for item in _dicts(spreadsheet, "overview"):
            report.add("sheet", item.get("sheet"), "概要")
            for name in _list(item, "refers_to"):
                report.add("sheet", name, "概要")
        for header in _dicts(spreadsheet, "headers"):
            report.add("header", header.get("value"), f"{header.get('sheet')}!{header.get('cell')}")

        for sheet in _dicts(spreadsheet, "sheets"):
            report.sheets += 1
            report.add("sheet", sheet.get("name"))
            title = sheet.get("name") if isinstance(sheet.get("name"), str) else ""
            for chart in _dicts(sheet, "charts"):
                for key in ("title", "subtitle"):
                    report.add("chart", chart.get(key), title)
                for key in ("domain_axis_titles", "series_axis_titles"):
                    for axis in _list(chart, key):
                        report.add("chart", axis, title)
            _add_rule_text(report, "other", sheet.get("extra_properties"), f"{title} のシート設定")

            for item in _dicts(sheet, "formulas"):
                if not isinstance(item.get("formula"), str):
                    continue
                report.formulas += 1
                if unknown_only:
                    continue
                where = _where(title, item.get("ranges"))
                count = item.get("count") if isinstance(item.get("count"), int) else 1
                _add_formula(report, item["formula"], where, count, "literal", "unparsed")

            for item in _dicts(sheet, "dependencies"):
                reference = item.get("reference")
                if isinstance(reference, str):
                    report.add("sheet", reference, f"{title} の参照")
                elif isinstance(reference, dict):
                    report.add("id", reference.get("spreadsheet_id"), f"{title} の参照")
            for item in _dicts(sheet, "setting_dependencies"):
                dependencies = item.get("dependencies")
                if isinstance(dependencies, dict):
                    for name in _list(dependencies, "sheets"):
                        report.add("sheet", name, f"{title} の入力規則・書式")
                    for imported in _dicts(dependencies, "imports"):
                        report.add("id", imported.get("spreadsheet_id"), f"{title} の入力規則・書式")

            for item in _dicts(sheet, "data_validations"):
                _add_setting_text(report, "validation", item, _where(title, item.get("ranges")))
            for index, rule in enumerate(_list(sheet, "cell_formats"), 1):
                _add_setting_text(report, "format", rule, f"{title} の直接書式 #{index}")
            for index, rule in enumerate(_list(sheet, "conditional_formats"), 1):
                _add_setting_text(report, "format", rule, f"{title} の条件付き書式 #{index}")
            for index, prot in enumerate(_list(sheet, "protected_ranges"), 1):
                if isinstance(prot, dict):
                    report.add("other", prot.get("description"), f"{title} の保護範囲 #{index}")
            for index, fv in enumerate(_list(sheet, "filter_views"), 1):
                if isinstance(fv, dict):
                    report.add("other", fv.get("title"), f"{title} のフィルタ表示 #{index}")
            for index, tbl in enumerate(_list(sheet, "tables"), 1):
                if isinstance(tbl, dict):
                    report.add("formula_name", tbl.get("name"), f"{title} の表 #{index}")
                    for col in _dicts(tbl, "column_properties"):
                        report.add("formula_label", col.get("column_name"), f"{title} の表 #{index}")

    for value in _list(document, "unfollowed_import_ids"):
        report.add("id", value, "たどっていない参照先")
    for item in _dicts(document, "failed_imports"):
        report.add("id", item.get("spreadsheet_id"), "取得に失敗した参照先")
    if not unknown_only:
        report.reviewed.extend(_dicts(document, "reviewed_cells"))
    return report


def _quote(text: str, limit: int | None = 70) -> str:
    shown = json.dumps(text, ensure_ascii=False)
    return shown if limit is None or len(shown) <= limit else shown[: limit - 1] + "…"


def _locations(entry: Entry) -> str:
    shown = "、".join(list(entry.locations)[:2])
    more = len(entry.locations) - 2
    return shown + (f" ほか{more}" if more > 0 else "")


def render(
    report: Report, limit: int = 40, show_all: bool = False, source: str | None = None, size: int | None = None
) -> str:
    lines = ["=== AIへ渡す前の確認用サマリ ==="]
    if source:
        lines.append(f"ファイル: {source}" + (f"（{size / 1024:.0f} KB）" if size is not None else ""))
    lines.append(
        f"スプレッドシート {report.spreadsheets} 件，シート {report.sheets} 枚，数式パターン {report.formulas} 件"
        + (f"，取得 {report.extracted_at}" if report.extracted_at else "")
    )
    lines.append("このJSONに含まれる，シート由来の文字列を，出どころ別に並べる．数値・セル参照は構造なので載せない．")
    lines.append("")

    flagged = []
    for key, label in CATEGORIES:
        if key == "id":  # spreadsheet IDs are long by nature and are covered by sharing permissions
            continue
        for text, entry in report.entries[key].items():
            found = flags_for(text)
            if found:
                flagged.append((label, text, found, entry))
    for item in report.reviewed:
        # The saved value and its display text can differ (number formats), so both are checked.
        for shown in dict.fromkeys(str(item.get(key, "")) for key in ("display_value", "value")):
            found = flags_for(shown)
            if found:
                flagged.append(("承認済みセル値", shown, found, Entry(1, [f"{item.get('sheet')}!{item.get('cell')}"])))

    lines.append("--- 区分ごとの件数 ---")
    for key, label in CATEGORIES:
        entries = report.entries[key]
        if entries:
            lines.append(f"  {label}: {len(entries)} 種類（延べ {sum(e.count for e in entries.values())} 回）")
    if report.reviewed:
        masked = sum(1 for item in report.reviewed if item.get("masked") is True)
        lines.append(f"  承認済みセル値: {len(report.reviewed)} 件" + (f"（うち仮名 {masked} 件）" if masked else ""))
    if len(lines) == lines.index("--- 区分ごとの件数 ---") + 1:
        lines.append("  （シート由来の文字列は見つからなかった）")
    lines.append("")

    if flagged:
        lines.append(f"--- ⚠ 個人情報の可能性がある値（{len(flagged)} 件）---")
        for label, text, found, entry in flagged[: None if show_all else limit]:
            lines.append(
                f"  ⚠ [{label}] {_quote(text, None if show_all else 70)}  （{'・'.join(found)}）  {_locations(entry)}"
            )
        if not show_all and len(flagged) > limit:
            lines.append(f"  …ほか {len(flagged) - limit} 件（--all で全件）")
        lines.append("")

    for key, label in CATEGORIES:
        entries = report.entries[key]
        if not entries:
            continue
        ordered = sorted(entries.items(), key=lambda pair: (-pair[1].count, pair[0]))
        lines.append(f"--- {label}（{len(entries)} 種類）---")
        for text, entry in ordered[: None if show_all else limit]:
            times = f" ×{entry.count}" if entry.count > 1 else ""
            where = _locations(entry)
            lines.append(f"  {_quote(text, None if show_all else 70)}{times}" + (f"   {where}" if where else ""))
        if not show_all and len(ordered) > limit:
            lines.append(f"  …ほか {len(ordered) - limit} 種類（--all で全件）")
        lines.append("")

    if report.reviewed:
        lines.append(f"--- 承認済みセル値（{len(report.reviewed)} 件．人が選んで保存したもの）---")
        for item in report.reviewed[: None if show_all else limit]:
            value = (
                _quote(str(item.get("value")), None if show_all else 60)
                if item.get("value_type") == "string"
                else str(item.get("value"))
            )
            kind = VALUE_TYPES.get(item.get("value_type"), item.get("value_type"))
            lines.append(f"  {item.get('sheet')}!{item.get('cell')}  {kind}  {value}")
        if not show_all and len(report.reviewed) > limit:
            lines.append(f"  …ほか {len(report.reviewed) - limit} 件（--all で全件）")
        lines.append("")

    if report.unknown:
        lines.append("--- ⚠ このツールが知らない項目（一覧に載っていない内容がある可能性）---")
        lines.extend(f"  {label}" for label in report.unknown)
        lines.append("  この項目はJSONを直接開いて確認する．")
        lines.append("")

    lines.append("この一覧はJSONの読み取りを助けるもので，漏れがないことの保証ではない．")
    lines.append("気になる値があれば，AIへ渡さず，元のシートや確認画面の仮名化を使い直す．")
    return "\n".join(lines)


def load(path: Path) -> dict:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("ファイルが大きすぎる")
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"ファイルを開けない（{type(exc).__name__}）") from exc
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise ValueError(
            "UTF-16のファイルである．Windows PowerShell 5.1のリダイレクトで作ると起きる．`structure -o` で作り直す"
        )
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("UTF-8のJSONとして読めない") from exc


def main(argv=None, prog=None) -> int:
    utf8_stdio(stderr=False)
    parser = argparse.ArgumentParser(
        prog=prog, description="構造JSONをAIに渡す前に，含まれるシート由来の文字列と承認済みセル値を一覧にします．"
    )
    parser.add_argument("path", help="構造JSON（承認済みセルを含んでもよい）")
    parser.add_argument("--limit", type=int, default=40, help="区分ごとの表示件数（既定 40）")
    parser.add_argument("--all", action="store_true", help="全件を表示")
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit は1以上にしてください")
    path = Path(args.path)
    try:
        report = collect(load(path))
    except ValueError as exc:
        print(f"確認できません: {exc}", file=sys.stderr)
        return 2
    print(render(report, args.limit, args.all, source=path.name, size=path.stat().st_size))
    return 0


if __name__ == "__main__":
    sys.exit(main())
