"""Read a saved structure output in parts: an overview, or one sheet at a time.

For an AI (or a person) that would rather not read a large JSON from top to
bottom. Only a default structure output is shown (what ``check`` accepts);
a file that holds headers or reviewed cells is for a person to hand over.
Everything printed comes from the file; nothing is fetched.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
from pathlib import Path

from . import check, compact, review_output
from .grid_read import GRID_EXTRACTION_STATES

MAX_RANGES_SHOWN = 8
MAX_PAGE_SIZE = 100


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
    return compact.flat(ref)


def render_overview(spreadsheet: dict, extracted_at=None, unfollowed=()) -> str:
    sheets = spreadsheet.get("overview") or []
    lines = [f"# {spreadsheet.get('title', '')}（シート {len(sheets)} 枚" + (f"，取得 {extracted_at}" if extracted_at else "") + "）"]
    for item in sheets:
        size = f"{item['rows']}行×{item['cols']}列" if "rows" in item and "cols" in item else "-"
        parts = [f"{item.get('sheet')}", size,
                 f"数式 {item.get('formula_groups', 0)}種類/{item.get('formula_cells', 0)}セル",
                 f"エラー {item.get('error_cells', 0)}セル"]
        for key, label in (("dynamic_cells", "動的参照"), ("unresolved_cells", "参照未解決"),
                           ("ambiguous_cells", "参照が曖昧"), ("unparsed_cells", "解析不能")):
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


def render_sheet(sheet: dict, page: dict | None = None) -> str:
    size = f"{sheet['rows']}行×{sheet['cols']}列" if "rows" in sheet and "cols" in sheet else "大きさ不明"
    notes = [text for key, text in (("type", f"種類 {sheet.get('type')}"), ("hidden", "非表示")) if sheet.get(key)]
    lines = [f"# {sheet.get('name')}（{size}" + ("，" + "，".join(notes) if notes else "") + "）"]
    status = sheet.get("grid_extraction")
    if status in GRID_EXTRACTION_STATES and status != "complete":
        lines.append(f"注: グリッド取得状態 {status}")
    elif status and status != "complete":
        lines.append("注: グリッド取得状態 unavailable_grid_state")

    formulas = [item for item in sheet.get("formulas", []) if isinstance(item, dict)]
    if formulas:
        group_count = page["total"] if page else len(formulas)
        cell_count = page["formula_cells"] if page else sum(item.get('count', 0) for item in formulas if isinstance(item.get('count', 0), int))
        title = f"## 数式（{group_count} 種類，{cell_count} セル）"
        if page:
            first = page["offset"] + 1 if page["shown"] else 0
            last = page["offset"] + page["shown"]
            title = title[:-1] + f"，表示 {first}–{last}/{page['total']}）"
        lines += ["", title]
        for item in formulas:
            times = f" ×{item['count']}" if item.get("count", 1) > 1 else ""
            lines.append(f"{_ranges(item.get('ranges'))}{times}  {_one_line(item.get('formula'))}")
    if sheet.get("dependencies"):
        lines += ["", "## 参照先"]
        lines += [f"{_reference(dep.get('reference'))}  ← {_ranges(dep.get('ranges'))}" for dep in sheet["dependencies"] if isinstance(dep, dict)]
    if sheet.get("dynamic_references"):
        lines += ["", "## 動的参照の候補（INDIRECT・OFFSET・参照元ID未解決のIMPORTRANGE）", _ranges(sheet["dynamic_references"])]
    if sheet.get("formula_analysis_issues"):
        lines += ["", "## 解析・参照の確認が必要な式"]
        lines += [f"{item.get('cell')}  {item.get('resolution', 'Unresolved')}  "
                  f"{', '.join(item.get('warnings', []))}" for item in sheet["formula_analysis_issues"] if isinstance(item, dict)]
    if sheet.get("errors"):
        lines += ["", "## エラー"]
        for item in sheet["errors"]:
            if not isinstance(item, dict):
                continue
            line = f"{item.get('type')} {item.get('count')} セル: {_ranges(item.get('ranges'))}"
            if item.get("ranges_omitted"):
                line += f"（範囲 {item['ranges_omitted']} 個を省略．列ごとの件数 {compact.flat(item.get('by_column', {}))}）"
            lines.append(line)
    if sheet.get("data_validations"):
        lines += ["", "## 入力規則"]
        lines += [f"{_ranges(item.get('ranges'))}  " + _rule(item) for item in sheet["data_validations"] if isinstance(item, dict)]
    if sheet.get("conditional_formats"):
        lines += ["", "## 条件付き書式"]
        lines += [f"{_ranges(item.get('ranges'))}  " + _rule(item) for item in sheet["conditional_formats"] if isinstance(item, dict)]
    if sheet.get("setting_dependencies"):
        lines += ["", "## 規則内の式の依存", *[compact.flat(item) for item in sheet["setting_dependencies"]]]
    if page:
        label = "数式検索一致" if page["section"] == "formulas" else page["section"]
        lines += ["", f"{label} {page['total']} 件中 {page['shown']} 件を表示（offset={page['offset']}，limit={page['limit']}）"]
        if page.get("next_cursor"):
            lines.append(f"次のページ: --cursor {page['next_cursor']}")
    known = review_output.KNOWN_SHEET
    for key, value in sheet.items():
        if key not in known:
            lines += ["", f"## その他: {key}", compact.flat(value)]
    return "\n".join(lines)


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _document_digest(document: dict) -> str:
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    for part in encoder.iterencode(document):
        digest.update(part.encode("utf-8"))
    return digest.hexdigest()


def _option_digest(value: str | None) -> str:
    return _digest((value or "").encode("utf-8"))


def _encode_cursor(document_digest: str, sheet_name: str, search: str | None,
                   offset: int, limit: int) -> str:
    payload = {"v": 1, "document": document_digest,
               "sheet": _option_digest(sheet_name), "search": _option_digest(search),
               "offset": offset, "limit": limit}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> dict:
    try:
        if len(cursor) > 512:
            raise ValueError
        if not re.fullmatch(r"[A-Za-z0-9_-]+", cursor):
            raise ValueError
        encoded = cursor.encode("ascii")
        payload = json.loads(base64.urlsafe_b64decode(encoded + b"=" * (-len(encoded) % 4)))
    except (ValueError, UnicodeError, json.JSONDecodeError):
        raise ValueError("カーソルを読み取れない") from None
    if (not isinstance(payload, dict) or set(payload) != {"v", "document", "sheet", "search", "offset", "limit"}
            or payload.get("v") != 1 or isinstance(payload.get("offset"), bool)
            or not isinstance(payload.get("offset"), int) or payload["offset"] < 0
            or isinstance(payload.get("limit"), bool) or not isinstance(payload.get("limit"), int)
            or not 1 <= payload["limit"] <= MAX_PAGE_SIZE
            or any(not isinstance(payload.get(key), str) for key in ("document", "sheet", "search"))):
        raise ValueError("カーソルが無効")
    return payload


def _page_sheet(document: dict, sheet: dict, sheet_name: str, offset: int,
                limit: int, search: str | None, cursor: str | None,
                section: str = "formulas") -> tuple[dict, dict]:
    scope = json.dumps([sheet_name, section], ensure_ascii=False)
    if cursor:
        token = _decode_cursor(cursor)
        if (token["document"] != _document_digest(document) or
                token["sheet"] != _option_digest(scope) or token["search"] != _option_digest(search)):
            raise ValueError("カーソル対象の文書・シート・検索条件が変わったか，表示する節が異なります")
        offset, limit = token["offset"], token["limit"]
    source = sheet.get(section) if isinstance(sheet.get(section), list) else []
    if search:
        needle = search.casefold()

        def matches(item):
            if section != "formulas":
                return needle in compact.flat(item).casefold()
            if not isinstance(item, dict):
                return False
            if needle in str(item.get("formula", "")).casefold():
                return True
            ranges = item.get("ranges")
            return isinstance(ranges, list) and any(needle in str(value).casefold() for value in ranges)

        total, formula_cells = 0, 0
        items = []
        for item in source:
            if not matches(item):
                continue
            if offset <= total < offset + limit:
                items.append(item)
            if isinstance(item, dict) and isinstance(item.get("count", 0), int) and not isinstance(item.get("count", 0), bool):
                formula_cells += item.get("count", 0)
            total += 1
    else:
        total = len(source)
        items = source[offset:offset + limit]
        formula_cells = sum(item.get("count", 0) for item in source
                            if isinstance(item, dict) and isinstance(item.get("count", 0), int)
                            and not isinstance(item.get("count", 0), bool))
    next_offset = offset + len(items)
    next_cursor = (_encode_cursor(_document_digest(document), scope, search, next_offset, limit)
                   if next_offset < total else None)
    selected = {key: sheet[key] for key in ("name", "rows", "cols", "type", "hidden", "grid_extraction")
                if key in sheet}
    selected[section] = items
    page = {"offset": offset, "limit": limit, "total": total, "shown": len(items),
            "section": section,
            "next_cursor": next_cursor}
    if section == "formulas":
        page["formula_cells"] = formula_cells
    return selected, page


def _rule(item: dict) -> str:
    parts = [str(item.get("type", "-"))]
    if "values" in item:
        parts.append(" | ".join(compact.flat(value) for value in item["values"]))
    for key in ("strict", "dropdown", "format", "gradient", "extra", "input_message"):
        if key in item:
            parts.append(f"{key}={compact.flat(item[key])}")
    return "  ".join(parts)


def _safe_sheet(sheet: dict) -> dict:
    result = dict(sheet)
    status = result.get("grid_extraction")
    if status == "not available for this sheet type":
        result["grid_extraction"] = "metadata_only_unknown_type"
    elif status and status not in GRID_EXTRACTION_STATES:
        result["grid_extraction"] = "unavailable_grid_state"
    return result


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
    parser.add_argument("--section", choices=("formulas", "errors", "formula_analysis_issues",
                        "data_validations", "conditional_formats", "setting_dependencies"),
                        help="page only this section of one sheet (default for pages: formulas)")
    parser.add_argument("--offset", type=int, help="first item to show, zero-based")
    parser.add_argument("--limit", type=int, help=f"items per page (1–{MAX_PAGE_SIZE})")
    parser.add_argument("--search", help="case-insensitive substring in formula or ranges, or selected section")
    parser.add_argument("--cursor", help="continue with the same document, --sheet, --section and --search")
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
    paged = any(value is not None for value in (args.offset, args.limit, args.search, args.cursor, args.section))
    if paged and len(args.sheet) != 1:
        parser.error("ページ・検索指定には --sheet を一つ指定してください")
    if args.offset is not None and args.offset < 0:
        parser.error("--offset は0以上にしてください")
    if args.limit is not None and not 1 <= args.limit <= MAX_PAGE_SIZE:
        parser.error(f"--limit は1から{MAX_PAGE_SIZE}までにしてください")
    if args.cursor and (args.offset is not None or args.limit is not None):
        parser.error("--cursor と --offset／--limit は同時に指定できません")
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
    pages = []
    if paged:
        limit = args.limit or MAX_PAGE_SIZE
        try:
            selected, page = _page_sheet(document, chosen[0], args.sheet[0], args.offset or 0,
                                         limit, args.search, args.cursor, args.section or "formulas")
        except ValueError as exc:
            print(f"ページを表示できなかった: {exc}", file=sys.stderr)
            return 2
        chosen = [selected]
        pages = [page]
    chosen = [_safe_sheet(sheet) for sheet in chosen]
    if args.json:
        body_items = [({"sheet": sheet, "page": page} if page else sheet)
                      for sheet, page in zip(chosen, pages or [None] * len(chosen))]
        body = ",\n".join(compact.dumps(sheet, depth=4).rstrip("\n") for sheet in body_items)
        print(body if len(body_items) == 1 else f"[\n{body}\n]")  # one sheet: an object; several: an array
    else:
        print("\n\n".join(render_sheet(sheet, page) for sheet, page in zip(chosen, pages or [None] * len(chosen))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
