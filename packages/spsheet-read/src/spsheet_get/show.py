"""Read a saved structure output in parts: an overview, or one sheet at a time.

For an AI (or a person) that would rather not read a large JSON from top to
bottom. Ignore historical reviewed cells before validating the remaining structure.
Headers and other non-default content are still refused.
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

from spsheet_core import utf8_stdio

from . import check, compact, review_output
from .grid_read import GRID_EXTRACTION_STATES

MAX_RANGES_SHOWN = 8
MAX_PAGE_SIZE = 100
SECTIONS = {
    "formulas": "数式",
    "errors": "エラー",
    "formula_analysis_issues": "解析・参照の確認が必要な式",
    "cell_formats": "直接書式",
    "data_validations": "入力規則",
    "conditional_formats": "条件付き書式",
    "setting_dependencies": "規則内の式の依存",
    "merges": "結合セル",
    "protected_ranges": "保護範囲",
    "filter_views": "フィルタ表示",
    "tables": "表",
    "pivot_tables": "ピボットテーブル",
    "charts": "グラフ",
    "banded_ranges": "交互の背景色",
    "row_groups": "行グループ",
    "column_groups": "列グループ",
}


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
    lines = [
        f"# {spreadsheet.get('title', '')}（シート {len(sheets)} 枚"
        + (f"，取得 {extracted_at}" if extracted_at else "")
        + "）"
    ]
    book_meta = []
    if spreadsheet.get("locale"):
        book_meta.append(f"ロケール {spreadsheet['locale']}")
    if spreadsheet.get("time_zone"):
        book_meta.append(f"タイムゾーン {spreadsheet['time_zone']}")
    if isinstance(spreadsheet.get("theme"), dict) and spreadsheet["theme"].get("primaryFontFamily"):
        book_meta.append(f"既定フォント {spreadsheet['theme']['primaryFontFamily']}")
    if book_meta:
        lines.append("  " + "  |  ".join(book_meta))
    for item in sheets:
        size = f"{item['rows']}行×{item['cols']}列" if "rows" in item and "cols" in item else "-"
        sheet_label = f"{item.get('sheet')}" + (f" [sheet_id={item['sheet_id']}]" if "sheet_id" in item else "")
        parts = [
            sheet_label,
            size,
            f"数式 {item.get('formula_groups', 0)}種類/{item.get('formula_cells', 0)}セル",
            f"エラー {item.get('error_cells', 0)}セル",
        ]
        for key, label in (
            ("dynamic_cells", "動的参照"),
            ("unresolved_cells", "参照未解決"),
            ("ambiguous_cells", "参照が曖昧"),
            ("unparsed_cells", "解析不能"),
        ):
            if item.get(key):
                parts.append(f"{label} {item[key]}セル")
        targets = [f"'{name}'" for name in item.get("refers_to", [])]
        if item.get("imports"):
            targets.append(f"別ファイル {item['imports']}件")
        lines.append("  " + "  |  ".join(parts) + (f"  →  {', '.join(targets)}" if targets else ""))
    named_ranges = [item for item in spreadsheet.get("named_ranges", []) if isinstance(item, dict)]
    if named_ranges:
        lines.append("")
        lines.append(f"## 名前付き範囲（{len(named_ranges)} 件）")
        for nr in named_ranges:
            nid = f" [namedRangeId={nr['namedRangeId']}]" if "namedRangeId" in nr else ""
            lines.append(f"  {nr.get('name', '-')}{nid}  =  {nr.get('range', '-')}")
    if unfollowed:
        lines.append(f"たどっていない参照先ID: {len(unfollowed)} 件")
    lines.append("")
    lines.append("1シートを詳しく見るには: spsheet-read show FILE --sheet シート名")
    return "\n".join(lines)


def render_sheet(sheet: dict, page: dict | None = None, searched: bool = False) -> str:
    size = f"{sheet['rows']}行×{sheet['cols']}列" if "rows" in sheet and "cols" in sheet else "大きさ不明"
    notes = [text for key, text in (("type", f"種類 {sheet.get('type')}"), ("hidden", "非表示")) if sheet.get(key)]
    lines = [f"# {sheet.get('name')}（{size}" + ("，" + "，".join(notes) if notes else "") + "）"]
    meta_parts = []
    if "sheet_id" in sheet:
        meta_parts.append(f"sheet_id={sheet['sheet_id']}")
    if sheet.get("frozen_rows"):
        meta_parts.append(f"固定行 {sheet['frozen_rows']}")
    if sheet.get("frozen_cols"):
        meta_parts.append(f"固定列 {sheet['frozen_cols']}")
    if sheet.get("hide_gridlines"):
        meta_parts.append("枠線非表示")
    if sheet.get("right_to_left"):
        meta_parts.append("右から左")
    if sheet.get("tab_color"):
        meta_parts.append("タブ色 " + json.dumps(sheet["tab_color"], ensure_ascii=False, separators=(",", ":")))
    if meta_parts:
        lines.append("  " + "  |  ".join(meta_parts))
    if "format_ranges" in sheet:
        lines.append("直接書式の取得範囲　" + ("，".join(sheet["format_ranges"]) or "未取得"))
    status = sheet.get("grid_extraction")
    if status and status != "complete":
        code = status if status in GRID_EXTRACTION_STATES else "unavailable_grid_state"
        lines.append(
            f"注: このシートのセルは取得していません（状態 {code}）．数式やエラーの一覧は空でも0件とは限りません"
        )

    formulas = [item for item in sheet.get("formulas", []) if isinstance(item, dict)]
    if formulas:
        group_count = page["total"] if page else len(formulas)
        cell_count = (
            page["formula_cells"]
            if page
            else sum(
                item.get("count", 0)
                for item in formulas
                if isinstance(item.get("count", 0), int) and not isinstance(item.get("count", 0), bool)
            )
        )
        title = f"## 数式（{group_count} 種類，{cell_count} セル）"
        if page:
            first = page["offset"] + 1 if page["shown"] else 0
            last = page["offset"] + page["shown"]
            title = title[:-1] + f"，表示 {first}–{last}/{page['total']}）"
        lines += ["", title]
        for item in formulas:
            count = item.get("count")
            times = f" ×{count}" if isinstance(count, int) and count > 1 else ""
            lines.append(f"{_ranges(item.get('ranges'))}{times}  {_one_line(item.get('formula'))}")
    if sheet.get("dependencies"):
        lines += ["", "## 参照先"]
        lines += [
            f"{_reference(dep.get('reference'))}  ← {_ranges(dep.get('ranges'))}"
            for dep in sheet["dependencies"]
            if isinstance(dep, dict)
        ]
    if sheet.get("dynamic_references"):
        lines += [
            "",
            "## 動的参照の候補（INDIRECT・OFFSET・参照元ID未解決のIMPORTRANGE）",
            _ranges(sheet["dynamic_references"]),
        ]
    if sheet.get("formula_analysis_issues"):
        lines += ["", "## 解析・参照の確認が必要な式"]
        lines += [
            f"{item.get('cell')}  {item.get('resolution', 'Unresolved')}  {', '.join(map(str, _items(item.get('warnings'))))}"
            for item in sheet["formula_analysis_issues"]
            if isinstance(item, dict)
        ]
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
        lines += [
            f"{_ranges(item.get('ranges'))}  " + _rule(item)
            for item in sheet["data_validations"]
            if isinstance(item, dict)
        ]
    if sheet.get("cell_formats"):
        lines += ["", "## 直接書式"]
        lines += [
            f"{_ranges(item.get('ranges'))}  " + compact.flat(item.get("format"))
            for item in sheet["cell_formats"]
            if isinstance(item, dict)
        ]
    if sheet.get("conditional_formats"):
        lines += ["", "## 条件付き書式"]
        lines += [
            f"{_ranges(item.get('ranges'))}  " + _rule(item)
            for item in sheet["conditional_formats"]
            if isinstance(item, dict)
        ]
    if sheet.get("setting_dependencies"):
        lines += ["", "## 規則内の式の依存", *[compact.flat(item) for item in sheet["setting_dependencies"]]]
    if sheet.get("merges"):
        lines += ["", "## 結合セル", _ranges(sheet["merges"])]
    if sheet.get("protected_ranges"):
        lines += [
            "",
            "## 保護範囲",
            *[compact.flat(item) for item in sheet["protected_ranges"] if isinstance(item, dict)],
        ]
    if sheet.get("basic_filter"):
        lines += ["", "## 基本フィルタ", compact.flat(sheet["basic_filter"])]
    if sheet.get("filter_views"):
        lines += [
            "",
            "## フィルタ表示",
            *[compact.flat(item) for item in sheet["filter_views"] if isinstance(item, dict)],
        ]
    if sheet.get("pivot_tables"):
        lines += ["", "## ピボットテーブル", *map(compact.flat, sheet["pivot_tables"])]
    elif not page and not isinstance(sheet.get("pivot_tables"), list):
        lines.append("ピボットテーブル　未取得")
    elif not page:
        lines.append("ピボットテーブル　0件")
    for section in ("charts", "banded_ranges"):
        if sheet.get(section):
            lines += ["", "## " + SECTIONS[section], *map(compact.flat, sheet[section])]
    if sheet.get("tables"):
        lines += ["", "## 表", *[compact.flat(item) for item in sheet["tables"] if isinstance(item, dict)]]
    if sheet.get("row_groups"):
        lines += ["", "## 行グループ", *[compact.flat(item) for item in sheet["row_groups"] if isinstance(item, dict)]]
    if sheet.get("column_groups"):
        lines += [
            "",
            "## 列グループ",
            *[compact.flat(item) for item in sheet["column_groups"] if isinstance(item, dict)],
        ]
    if sheet.get("row_metadata"):
        lines += ["", "## 行情報", compact.flat(sheet["row_metadata"])]
    if sheet.get("column_metadata"):
        lines += ["", "## 列情報", compact.flat(sheet["column_metadata"])]
    if page:
        label = SECTIONS.get(page["section"], page["section"]) + ("（検索に一致）" if searched else "")
        lines += [
            "",
            f"{label} {page['total']} 件中 {page['shown']} 件を表示（offset={page['offset']}，limit={page['limit']}）",
        ]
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


def _encode_cursor(document_digest: str, sheet_name: str, search: str | None, offset: int, limit: int) -> str:
    payload = {
        "v": 1,
        "document": document_digest,
        "sheet": _option_digest(sheet_name),
        "search": _option_digest(search),
        "offset": offset,
        "limit": limit,
    }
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
    except ValueError, UnicodeError, json.JSONDecodeError:
        raise ValueError("カーソルを読み取れない") from None
    if (
        not isinstance(payload, dict)
        or set(payload) != {"v", "document", "sheet", "search", "offset", "limit"}
        or payload.get("v") != 1
        or isinstance(payload.get("offset"), bool)
        or not isinstance(payload.get("offset"), int)
        or payload["offset"] < 0
        or isinstance(payload.get("limit"), bool)
        or not isinstance(payload.get("limit"), int)
        or not 1 <= payload["limit"] <= MAX_PAGE_SIZE
        or any(not isinstance(payload.get(key), str) for key in ("document", "sheet", "search"))
    ):
        raise ValueError("カーソルが無効")
    return payload


def _page_sheet(
    document: dict,
    sheet: dict,
    sheet_name: str,
    offset: int,
    limit: int,
    search: str | None,
    cursor: str | None,
    section: str = "formulas",
) -> tuple[dict, dict]:
    scope = json.dumps([sheet_name, section], ensure_ascii=False)
    document_hash = None
    if cursor:
        token = _decode_cursor(cursor)
        document_hash = _document_digest(document)
        if (
            token["document"] != document_hash
            or token["sheet"] != _option_digest(scope)
            or token["search"] != _option_digest(search)
        ):
            raise ValueError("カーソル対象の文書・シート・検索条件が変わったか，表示する節が異なります")
        offset, limit = token["offset"], token["limit"]
    if section == "pivot_tables" and not isinstance(sheet.get(section), list):
        raise ValueError("ピボットテーブルは未取得です．取得状況を確認してください")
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
            if (
                isinstance(item, dict)
                and isinstance(item.get("count", 0), int)
                and not isinstance(item.get("count", 0), bool)
            ):
                formula_cells += item.get("count", 0)
            total += 1
    else:
        total = len(source)
        items = source[offset : offset + limit]
        formula_cells = sum(
            item.get("count", 0)
            for item in source
            if isinstance(item, dict)
            and isinstance(item.get("count", 0), int)
            and not isinstance(item.get("count", 0), bool)
        )
    next_offset = offset + len(items)
    if next_offset < total:
        document_hash = document_hash or _document_digest(document)
        next_cursor = _encode_cursor(document_hash, scope, search, next_offset, limit)
    else:
        next_cursor = None
    selected = {
        key: sheet[key]
        for key in ("name", "sheet_id", "rows", "cols", "type", "hidden", "grid_extraction", "format_ranges")
        if key in sheet
    }
    selected[section] = items
    page = {
        "offset": offset,
        "limit": limit,
        "total": total,
        "shown": len(items),
        "section": section,
        "next_cursor": next_cursor,
    }
    if section == "formulas":
        page["formula_cells"] = formula_cells
    return selected, page


def _items(value) -> list:
    """A list as is; a malformed single value is still shown, as one item."""
    return value if isinstance(value, list) else [] if value is None else [value]


def _rule(item: dict) -> str:
    parts = [str(item.get("type", "-"))]
    if "values" in item:
        parts.append(" | ".join(compact.flat(value) for value in _items(item["values"])))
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
    utf8_stdio(stderr=False)
    parser = argparse.ArgumentParser(
        prog=prog,
        description="共有セルの履歴を除く既定形式の構造を，概要またはシートごとに表示します．ファイルを読むだけで，Googleには接続しません．",
    )
    parser.epilog = "--section，--offset，--limit，--search，--cursor には --sheet が1件必要です．--cursor と --offset／--limit は併用できません．"
    parser.add_argument("path", help="構造JSON（共有履歴は表示しません）")
    parser.add_argument(
        "--sheet", action="append", default=[], metavar="NAME", help="表示するシート名（複数可）．省略時は概要を表示"
    )
    parser.add_argument("--json", action="store_true", help="テキストではなくJSONで表示")
    parser.add_argument(
        "--section", choices=tuple(SECTIONS), help="1シートのこの節だけをページ単位で表示（既定は formulas）"
    )
    parser.add_argument("--offset", type=int, help="表示を始める位置（0から数える）")
    parser.add_argument("--limit", type=int, help=f"1ページの件数（1〜{MAX_PAGE_SIZE}）")
    parser.add_argument("--search", help="数式・範囲，または選んだ節の内容を大文字小文字を区別せずに検索")
    parser.add_argument("--cursor", help="前回と同じ文書・--sheet・--section・--search で次のページを表示")
    args = parser.parse_args(argv)
    try:
        document = review_output.load(Path(args.path))
        document.pop("reviewed_cells", None)
        document.pop("reviewed_cells_meta", None)
        reasons = check.reasons_not_default(document)
    except ValueError as exc:
        print(f"表示できません: {exc}", file=sys.stderr)
        return 2
    if reasons:
        print(
            "既定出力ではないため表示しません（" + "，".join(reasons) + "）．"
            "このファイルは，依頼が返した保存先か人が示したものである場合だけ直接読んでください．",
            file=sys.stderr,
        )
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
    spreadsheet = document["spreadsheets"][0]
    sheets = spreadsheet.get("sheets") if isinstance(spreadsheet.get("sheets"), list) else []
    if not args.sheet:
        if args.json:
            summary = {key: spreadsheet.get(key) for key in ("title", "overview")}
            if "disclosure" in document:
                summary["disclosure"] = document["disclosure"]
            for key in (
                "spreadsheet_id",
                "named_ranges",
                "locale",
                "time_zone",
                "auto_recalc",
                "theme",
                "default_format",
            ):
                if key in spreadsheet:
                    summary[key] = spreadsheet[key]
            print(compact.dumps(summary, depth=4), end="")
        else:
            if "disclosure" in document:
                print(
                    "取得時のAIに渡す範囲　"
                    + ("シート名や文字も共有する" if document["disclosure"] == "full" else "シート名や文字を伏せる")
                )
            print(
                render_overview(
                    spreadsheet, document.get("extracted_at_utc"), document.get("unfollowed_import_ids", [])
                )
            )
        return 0
    by_name = {sheet.get("name"): sheet for sheet in sheets if isinstance(sheet, dict)}
    missing = [name for name in args.sheet if name not in by_name]
    if missing:
        print(
            f"シートが見つかりません（{len(missing)} 件）．`show FILE` の概要でシート名を確認してください．",
            file=sys.stderr,
        )
        return 2
    chosen = [by_name[name] for name in dict.fromkeys(args.sheet)]
    pages = []
    if paged:
        limit = args.limit or MAX_PAGE_SIZE
        try:
            selected, page = _page_sheet(
                document,
                chosen[0],
                args.sheet[0],
                args.offset or 0,
                limit,
                args.search,
                args.cursor,
                args.section or "formulas",
            )
        except ValueError as exc:
            print(f"ページを表示できません: {exc}", file=sys.stderr)
            return 2
        chosen = [selected]
        pages = [page]
    chosen = [_safe_sheet(sheet) for sheet in chosen]
    if args.json:
        body_items = [
            ({"sheet": sheet, "page": page} if page else sheet)
            for sheet, page in zip(chosen, pages or [None] * len(chosen))
        ]
        body = ",\n".join(compact.dumps(sheet, depth=4).rstrip("\n") for sheet in body_items)
        print(body if len(body_items) == 1 else f"[\n{body}\n]")  # one sheet: an object; several: an array
    else:
        print(
            "\n\n".join(
                render_sheet(sheet, page, bool(args.search))
                for sheet, page in zip(chosen, pages or [None] * len(chosen))
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
