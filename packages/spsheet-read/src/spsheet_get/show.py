"""Read a saved structure output in parts: an overview, or one sheet at a time.

For an AI (or a person) that would rather not read a large JSON from top to
bottom. Only a default structure output is shown (what ``check`` accepts);
a file that holds headers or reviewed cells is for a person to hand over.
Everything printed comes from the file; nothing is fetched.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import check, compact, review_output

MAX_RANGES_SHOWN = 8


def _flat(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))


def _ranges(ranges) -> str:
    ranges = [str(r) for r in ranges] if isinstance(ranges, list) else []
    more = f" ほか{len(ranges) - MAX_RANGES_SHOWN}" if len(ranges) > MAX_RANGES_SHOWN else ""
    return ", ".join(ranges[:MAX_RANGES_SHOWN]) + more


def _one_line(text) -> str:
    return str(text).replace("\r", "").replace("\n", "\\n")


def _reference(ref) -> str:
    if isinstance(ref, str):
        return f"'{ref}'"
    if isinstance(ref, dict):
        resolved = "" if ref.get("resolved", True) else "（参照先を特定できない）"
        return f"別ファイル {ref.get('spreadsheet_id', '?')}{resolved}"
    return _flat(ref)


def render_overview(spreadsheet: dict, extracted_at=None, unfollowed=()) -> str:
    sheets = spreadsheet.get("overview") or []
    lines = [f"# {spreadsheet.get('title', '')}（シート {len(sheets)} 枚" + (f"，取得 {extracted_at}" if extracted_at else "") + "）"]
    for item in sheets:
        size = f"{item['rows']}行×{item['cols']}列" if "rows" in item and "cols" in item else "-"
        parts = [f"{item.get('sheet')}", size,
                 f"数式 {item.get('formula_groups', 0)}種類/{item.get('formula_cells', 0)}セル",
                 f"エラー {item.get('error_cells', 0)}セル"]
        for key, label in (("dynamic_cells", "動的参照"), ("unparsed_cells", "解析不能")):
            if item.get(key):
                parts.append(f"{label} {item[key]}セル")
        targets = [f"'{name}'" for name in item.get("refers_to", [])]
        if item.get("imports"):
            targets.append(f"別ファイル {item['imports']}件")
        lines.append("  " + "  |  ".join(parts) + (f"  →  {', '.join(targets)}" if targets else ""))
    if unfollowed:
        lines.append(f"たどっていない参照先ID: {len(unfollowed)} 件")
    lines.append("")
    lines.append("1シートを詳しく見るには: spsheet-read show FILE --sheet シート名")
    return "\n".join(lines)


def render_sheet(sheet: dict) -> str:
    size = f"{sheet['rows']}行×{sheet['cols']}列" if "rows" in sheet and "cols" in sheet else "大きさ不明"
    notes = [text for key, text in (("type", f"種類 {sheet.get('type')}"), ("hidden", "非表示")) if sheet.get(key)]
    lines = [f"# {sheet.get('name')}（{size}" + ("，" + "，".join(notes) if notes else "") + "）"]
    if sheet.get("grid_extraction"):
        lines.append(f"注: {sheet['grid_extraction']}")

    formulas = [item for item in sheet.get("formulas", []) if isinstance(item, dict)]
    if formulas:
        lines += ["", f"## 数式（{len(formulas)} 種類，{sum(item.get('count', 0) for item in formulas if isinstance(item.get('count', 0), int))} セル）"]
        for item in formulas:
            times = f" ×{item['count']}" if item.get("count", 1) > 1 else ""
            lines.append(f"{_ranges(item.get('ranges'))}{times}  {_one_line(item.get('formula'))}")
    if sheet.get("dependencies"):
        lines += ["", "## 参照先"]
        lines += [f"{_reference(dep.get('reference'))}  ← {_ranges(dep.get('ranges'))}" for dep in sheet["dependencies"] if isinstance(dep, dict)]
    if sheet.get("dynamic_references"):
        lines += ["", "## 動的参照の候補（INDIRECT・OFFSET・参照元ID未解決のIMPORTRANGE）", _ranges(sheet["dynamic_references"])]
    if sheet.get("formula_analysis_issues"):
        lines += ["", "## 解析できなかった式"]
        lines += [f"{item.get('cell')}  {', '.join(item.get('warnings', []))}" for item in sheet["formula_analysis_issues"] if isinstance(item, dict)]
    if sheet.get("errors"):
        lines += ["", "## エラー"]
        for item in sheet["errors"]:
            if not isinstance(item, dict):
                continue
            line = f"{item.get('type')} {item.get('count')} セル: {_ranges(item.get('ranges'))}"
            if item.get("ranges_omitted"):
                line += f"（範囲 {item['ranges_omitted']} 個を省略．列ごとの件数 {_flat(item.get('by_column', {}))}）"
            lines.append(line)
    if sheet.get("data_validations"):
        lines += ["", "## 入力規則"]
        lines += [f"{_ranges(item.get('ranges'))}  " + _rule(item) for item in sheet["data_validations"] if isinstance(item, dict)]
    if sheet.get("conditional_formats"):
        lines += ["", "## 条件付き書式"]
        lines += [f"{_ranges(item.get('ranges'))}  " + _rule(item) for item in sheet["conditional_formats"] if isinstance(item, dict)]
    if sheet.get("setting_dependencies"):
        lines += ["", "## 規則内の式の依存", *[_flat(item) for item in sheet["setting_dependencies"]]]
    known = review_output.KNOWN_SHEET
    for key, value in sheet.items():
        if key not in known:
            lines += ["", f"## その他: {key}", _flat(value)]
    return "\n".join(lines)


def _rule(item: dict) -> str:
    parts = [str(item.get("type", "-"))]
    if "values" in item:
        parts.append(" | ".join(_flat(value) for value in item["values"]))
    for key in ("strict", "dropdown", "format", "gradient", "extra", "input_message"):
        if key in item:
            parts.append(f"{key}={_flat(item[key])}")
    return "  ".join(parts)


def main(argv=None, prog=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Show a default structure output in parts: an overview, or one sheet. Reads the file only.",
    )
    parser.add_argument("path", help="structure JSON (a default output)")
    parser.add_argument("--sheet", action="append", default=[], metavar="NAME", help="show this sheet (repeatable); without it, show the overview")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = parser.parse_args(argv)
    try:
        document = review_output.load(Path(args.path))
        reasons = check.reasons_not_default(document)
    except ValueError as exc:
        print(f"表示できなかった: {exc}", file=sys.stderr)
        return 2
    if reasons:
        print("表示しない: 既定出力ではない（" + "，".join(reasons) + "）．人が示したファイルを直接読む", file=sys.stderr)
        return 1
    document = compact.to_v2(document)
    spreadsheet = document["spreadsheets"][0]
    sheets = spreadsheet.get("sheets") if isinstance(spreadsheet.get("sheets"), list) else []
    if not args.sheet:
        if args.json:
            print(compact.dumps({key: spreadsheet.get(key) for key in ("title", "overview")}, depth=4), end="")
        else:
            print(render_overview(spreadsheet, document.get("extracted_at_utc"), document.get("unfollowed_import_ids", [])))
        return 0
    by_name = {sheet.get("name"): sheet for sheet in sheets if isinstance(sheet, dict)}
    missing = [name for name in args.sheet if name not in by_name]
    if missing:
        print(f"シートが見つからない: {len(missing)} 件．名前は `show FILE` の一覧で確かめる", file=sys.stderr)
        return 2
    chosen = [by_name[name] for name in dict.fromkeys(args.sheet)]
    if args.json:
        body = ",\n".join(compact.dumps(sheet, depth=4).rstrip("\n") for sheet in chosen)
        print(body if len(chosen) == 1 else f"[\n{body}\n]")  # one sheet: an object; several: an array
    else:
        print("\n\n".join(render_sheet(sheet) for sheet in chosen))
    return 0


if __name__ == "__main__":
    sys.exit(main())
