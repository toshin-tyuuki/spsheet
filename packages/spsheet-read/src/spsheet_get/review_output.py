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
KNOWN_TOP = {
    "format_version",
    "extracted_at_utc",
    "spreadsheets",
    "unfollowed_import_ids",
    "failed_imports",
    "reviewed_cells",
    "reviewed_cells_meta",
}
KNOWN_SPREADSHEET = {
    "spreadsheet_id",
    "title",
    "overview",
    "named_ranges",
    "sheets",
    "headers",
    "locale",
    "time_zone",
    "auto_recalc",
    "default_format",
    "theme",
}
KNOWN_SHEET = {
    "charts",
    "banded_ranges",
    "name",
    "sheet_id",
    "type",
    "hidden",
    "rows",
    "cols",
    "frozen_rows",
    "frozen_cols",
    "extra_properties",
    "right_to_left",
    "tab_color",
    "hide_gridlines",
    "pivot_tables",
    "cell_formats",
    "conditional_formats",
    "data_validations",
    "dependencies",
    "dynamic_references",
    "formulas",
    "formula_analysis_issues",
    "errors",
    "setting_dependencies",
    "grid_extraction",
    "format_ranges",
    "merges",
    "protected_ranges",
    "basic_filter",
    "filter_views",
    "tables",
    "row_groups",
    "column_groups",
    "row_metadata",
    "column_metadata",
}
RULE_NON_TEXT = {"ranges", "type", "strict", "dropdown"}
# Keys an item of each list may have. Validations and conditional formats are free-form, but their text is always listed.
KNOWN_ITEM_KEYS = {
    "charts": {
        "chart_id",
        "title",
        "subtitle",
        "kind",
        "legend_position",
        "domain_axis_titles",
        "series_axis_titles",
        "sources",
        "anchor",
    },
    "banded_ranges": {"banded_range_id", "range", "row_properties", "column_properties"},
    "formulas": {"formula", "count", "ranges"},
    "errors": {"type", "count", "ranges", "ranges_omitted", "by_column"},
    "dependencies": {"reference", "ranges"},
    "formula_analysis_issues": {"cell", "unparsed", "warnings", "resolution", "classification"},
    "setting_dependencies": {"location", "dependencies"},
}
KNOWN_BANDING_KEYS = {
    part + suffix
    for part in ("headerColor", "firstBandColor", "secondBandColor", "footerColor")
    for suffix in ("", "Style")
}
KNOWN_NAMED_RANGE_KEYS = {"namedRangeId", "name", "range"}
# Sections of a sheet that must be lists (the first group is checked item by item through KNOWN_ITEM_KEYS).
LIST_SECTIONS = (
    "cell_formats",
    "data_validations",
    "conditional_formats",
    "dynamic_references",
    "merges",
    "protected_ranges",
    "filter_views",
    "tables",
    "row_groups",
    "column_groups",
)
KNOWN_OVERVIEW_KEYS = {
    "sheet",
    "sheet_id",
    "rows",
    "cols",
    "formula_groups",
    "formula_cells",
    "error_cells",
    "refers_to",
    "imports",
    "dynamic_cells",
    "unparsed_cells",
    "unresolved_cells",
    "ambiguous_cells",
}
ENUM_LIKE = re.compile(r"^[A-Z][A-Z0-9_]*$")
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


def _list(report: Report, container: dict, key: str) -> list:
    """container[key] as a list; a value of any other type is reported, not skipped."""
    value = container.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        report.note_unknown(f"{key} がリストではない")
        return []
    return value


def _add_text(report: Report, category: str, container: dict, key: str, where: str = "") -> None:
    """container[key] as a listed text; a value that is neither absent nor a string is reported, not skipped."""
    value = container.get(key)
    if value is not None and not isinstance(value, str):
        report.note_unknown(f"{key} が文字列ではない")
    report.add(category, value, where)


def flags_for(text: str) -> list[str]:
    return [name for name, pattern in FLAGS if pattern.search(text)]


def _text_values(node, key=None):
    """Strings in a rule that can carry content: user-entered values, and anything not enum-like."""
    if isinstance(node, dict):
        for child_key, child in node.items():
            yield from _text_values(child, child_key)
    elif isinstance(node, list):
        for child in node:
            yield from _text_values(child, key)
    elif isinstance(node, str):
        if key == "userEnteredValue":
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


def _add_rule_text(report: Report, category: str, rule, where: str) -> None:
    if report.unknown_only:
        return
    for text, entered in _text_values(rule):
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
            _add_rule_text(report, category, value, where)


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
    for key in document:
        if key == "disclosure" and document[key] in ("limited", "full"):
            continue
        if key not in KNOWN_TOP:
            report.note_unknown(f"最上位の項目 {key}")

    for spreadsheet in document["spreadsheets"]:
        if not isinstance(spreadsheet, dict):
            report.note_unknown("スプレッドシートの要素が辞書ではない")
            continue
        report.spreadsheets += 1
        for key in spreadsheet:
            if key not in KNOWN_SPREADSHEET:
                report.note_unknown(f"スプレッドシート内の項目 {key}")
        _add_text(report, "id", spreadsheet, "spreadsheet_id", "対象")
        _add_text(report, "title", spreadsheet, "title")
        if "default_format" in spreadsheet:
            _add_setting_text(report, "format", {"format": spreadsheet["default_format"]}, "既定書式")
        if "theme" in spreadsheet:
            _add_setting_text(report, "format", {"format": spreadsheet["theme"]}, "テーマ")
        for named in _list(report, spreadsheet, "named_ranges"):
            if isinstance(named, dict):
                for key in named.keys() - KNOWN_NAMED_RANGE_KEYS:
                    report.note_unknown(f"名前付き範囲の項目 {key}")
                report.add("named_range", named.get("name"))
            else:
                report.note_unknown("named_ranges の要素が辞書ではない")
        for item in _list(report, spreadsheet, "overview"):
            if isinstance(item, dict):
                for key in item.keys() - KNOWN_OVERVIEW_KEYS:
                    report.note_unknown(f"overview の項目 {key}")
                report.add("sheet", item.get("sheet"), "概要")
                for name in _list(report, item, "refers_to"):
                    report.add("sheet", name, "概要")
            else:
                report.note_unknown("overview の要素が辞書ではない")
        for header in _list(report, spreadsheet, "headers"):
            if isinstance(header, dict):
                report.add("header", header.get("value"), f"{header.get('sheet')}!{header.get('cell')}")

        for sheet in _list(report, spreadsheet, "sheets"):
            if not isinstance(sheet, dict):
                report.note_unknown("sheets の要素が辞書ではない")
                continue
            report.sheets += 1
            for key in sheet:
                if key not in KNOWN_SHEET:
                    report.note_unknown(f"シート内の項目 {key}")
            for item in _list(report, sheet, "pivot_tables"):
                try:
                    if pivot.record(item) != item:
                        report.note_unknown("ピボットテーブルの未知の項目")
                except ValueError:
                    report.note_unknown("ピボットテーブルの不正な設定")
            for section in LIST_SECTIONS:
                _list(report, sheet, section)
            for section, allowed in KNOWN_ITEM_KEYS.items():
                for item in _list(report, sheet, section):
                    if not isinstance(item, dict):
                        report.note_unknown(f"シートの {section} の要素が辞書ではない")
                    for key in item.keys() - allowed if isinstance(item, dict) else ():
                        report.note_unknown(f"シートの {section} の項目 {key}")
            _add_text(report, "sheet", sheet, "name")
            title = sheet.get("name") if isinstance(sheet.get("name"), str) else ""
            for chart in _list(report, sheet, "charts"):
                if isinstance(chart, dict):
                    for key in ("title", "subtitle"):
                        _add_text(report, "chart", chart, key, title)
                    for key in ("domain_axis_titles", "series_axis_titles"):
                        for axis in _list(report, chart, key):
                            _add_text(report, "chart", {key: axis}, key, title)
            for item in _list(report, sheet, "banded_ranges"):
                for key in ("row_properties", "column_properties"):
                    colors = item.get(key) if isinstance(item, dict) else None
                    if colors is not None and not (isinstance(colors, dict) and colors.keys() <= KNOWN_BANDING_KEYS):
                        report.note_unknown(f"シートの banded_ranges の {key} の中の項目")
            _add_rule_text(report, "other", sheet.get("extra_properties"), f"{title} のシート設定")

            for item in _list(report, sheet, "formulas"):
                if not isinstance(item, dict) or not isinstance(item.get("formula"), str):
                    continue
                report.formulas += 1
                if unknown_only:
                    continue
                where = _where(title, item.get("ranges"))
                count = item.get("count") if isinstance(item.get("count"), int) else 1
                _add_formula(report, item["formula"], where, count, "literal", "unparsed")

            for item in _list(report, sheet, "dependencies"):
                reference = item.get("reference") if isinstance(item, dict) else None
                if isinstance(reference, str):
                    report.add("sheet", reference, f"{title} の参照")
                elif isinstance(reference, dict):
                    report.add("id", reference.get("spreadsheet_id"), f"{title} の参照")
            for item in _list(report, sheet, "setting_dependencies"):
                dependencies = item.get("dependencies") if isinstance(item, dict) else None
                if isinstance(dependencies, dict):
                    for name in _list(report, dependencies, "sheets"):
                        report.add("sheet", name, f"{title} の入力規則・書式")
                    for imported in _list(report, dependencies, "imports"):
                        if isinstance(imported, dict):
                            report.add("id", imported.get("spreadsheet_id"), f"{title} の入力規則・書式")

            for item in _list(report, sheet, "data_validations"):
                if isinstance(item, dict):
                    _add_setting_text(report, "validation", item, _where(title, item.get("ranges")))
            for index, rule in enumerate(_list(report, sheet, "cell_formats"), 1):
                _add_setting_text(report, "format", rule, f"{title} の直接書式 #{index}")
            for index, rule in enumerate(_list(report, sheet, "conditional_formats"), 1):
                _add_setting_text(report, "format", rule, f"{title} の条件付き書式 #{index}")
            for index, prot in enumerate(_list(report, sheet, "protected_ranges"), 1):
                if isinstance(prot, dict) and isinstance(prot.get("description"), str) and prot["description"]:
                    report.add("other", prot["description"], f"{title} の保護範囲 #{index}")
            for index, fv in enumerate(_list(report, sheet, "filter_views"), 1):
                if isinstance(fv, dict) and isinstance(fv.get("title"), str) and fv["title"]:
                    report.add("other", fv["title"], f"{title} のフィルタ表示 #{index}")
            for index, tbl in enumerate(_list(report, sheet, "tables"), 1):
                if isinstance(tbl, dict):
                    if isinstance(tbl.get("name"), str) and tbl["name"]:
                        report.add("formula_name", tbl["name"], f"{title} の表 #{index}")
                    for col in (
                        tbl.get("column_properties", []) if isinstance(tbl.get("column_properties"), list) else []
                    ):
                        if isinstance(col, dict) and isinstance(col.get("column_name"), str) and col["column_name"]:
                            report.add("formula_label", col["column_name"], f"{title} の表 #{index}")

    for value in _list(report, document, "unfollowed_import_ids"):
        report.add("id", value, "たどっていない参照先")
    for item in _list(report, document, "failed_imports"):
        if isinstance(item, dict):
            report.add("id", item.get("spreadsheet_id"), "取得に失敗した参照先")
    for item in _list(report, document, "reviewed_cells"):
        if isinstance(item, dict) and not unknown_only:
            report.reviewed.append(item)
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
