"""Read-only extraction of structure and error types, without ordinary cell values."""

from __future__ import annotations

import argparse
import json
import math
import re
import socket
import subprocess
import sys
from uuid import uuid4
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from spsheet_core import google, projects, ID, cell, column_number

from . import compact
from . import redact
from .formula import analyze, bind, derive, uses_decimal_comma, workbook_catalog, workbook_names
from .cell_selection import parse_range
from .grid_read import GridReadSpec, validate_grid_response
from .progress import Progress

READONLY = google.READONLY
META_FIELDS = "properties(title,locale),namedRanges(namedRangeId,name,range),sheets(tables(name),properties(sheetId,title,index,hidden,sheetType,gridProperties(rowCount,columnCount,frozenRowCount,frozenColumnCount)),conditionalFormats)"
GRID_FIELDS = "spreadsheetId,sheets(properties(sheetId,title,sheetType),data(startRow,startColumn,rowData(values(userEnteredValue(formulaValue),effectiveValue(errorValue(type)),dataValidation(condition(type,values(userEnteredValue,relativeDate)),strict,showCustomUi)))))"
HEADER_FIELDS = "spreadsheetId,sheets(properties(sheetId,title,sheetType),data(startRow,startColumn,rowData(values(userEnteredValue(stringValue),effectiveValue(stringValue)))))"
URL_ID = re.compile(r"(?<=/spreadsheets/d/)[a-zA-Z0-9_-]{20,}")
DEFAULT_CHUNK_ROWS = 500


def ranges(cells: list[tuple[int, int]]) -> list[str]:
    """Compress contiguous cells vertically, without implying other cells are populated."""
    by_col = defaultdict(list)
    for row, col in cells:
        by_col[col].append(row)
    result = []
    for col, rows in sorted(by_col.items()):
        rows = sorted(set(rows))
        start = end = rows[0]
        for row in rows[1:]:
            if row == end + 1:
                end = row
            else:
                result.append(cell(start, col) if start == end else f"{cell(start, col)}:{cell(end, col)}")
                start = end = row
        result.append(cell(start, col) if start == end else f"{cell(start, col)}:{cell(end, col)}")
    return result


def mask_settings(value, unmask: bool):
    """Mask validation help text while retaining rule values and formulas."""
    if isinstance(value, list):
        return [mask_settings(item, unmask) for item in value]
    if isinstance(value, dict):
        return {
            key: ("<masked>" if not unmask and key == "inputMessage" and isinstance(item, str)
                  else mask_settings(item, unmask))
            for key, item in value.items()
        }
    return value


def setting_formulas(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "userEnteredValue" and isinstance(item, str) and item.startswith("="):
                yield item
            else:
                yield from setting_formulas(item)
    elif isinstance(value, list):
        for item in value:
            yield from setting_formulas(item)


def fetch(client, spreadsheet_id: str, fields: str, a1_range: str | None = None):
    params = {"fields": fields}
    if a1_range is not None:
        params["ranges"] = a1_range
    return client.http_client.fetch_sheet_metadata(spreadsheet_id, params=params)


def grid_error_status(exc):
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "resp", None), "status", None)
    if status is None:
        status = getattr(exc, "code", None)
    return status


def is_grid_timeout(exc):
    pending = [exc]
    seen = set()
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (TimeoutError, socket.timeout)) or any(
            cls.__name__ in {"Timeout", "ReadTimeout", "ConnectTimeout"}
            for cls in type(item).__mro__
        ):
            return True
        pending.extend(cause for cause in (item.__cause__, item.__context__) if cause is not None)
    return False


def is_splittable_grid_error(exc):
    return grid_error_status(exc) in (503, 504) or is_grid_timeout(exc)


def grid_payloads(client, spec: GridReadSpec, chunk_rows: int | None):
    """Read a whole sheet once, splitting only after eligible large-range failures."""
    row_count = spec.box[2] - spec.box[0]
    if row_count < 1:
        return
    escaped_title = spec.expected_title.replace("'", "''")

    def read(first: int, last: int):
        request = GridReadSpec(spec.book_id, spec.sheet_id, spec.expected_title,
                               (first - 1, spec.box[1], last, spec.box[3]), spec.projection, spec.epoch)
        fields = GRID_FIELDS
        if "inputMessage" in spec.projection:
            fields = fields.replace("dataValidation(", "dataValidation(inputMessage,")
        payload = fetch(client, spec.book_id, fields, f"'{escaped_title}'!{first}:{last}")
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


def formula_groups(sheet, rows, names=None, decimal_comma=False, *, catalog=None, sheet_id=None):
    grouped = {}
    links = []
    dynamic = []
    issues = []
    for row, col, formula in rows:
        analysis = analyze(formula, decimal_comma)
        bound = bind(formula, row, col, sheet_id=sheet_id, names=names,
                     catalog=catalog, decimal_comma=decimal_comma, _analysis=analysis)
        key = bound.normal_form
        dep = derive(bound)
        shape = tuple(t.type for t in analysis.tokens)
        refs = tuple((ref.kind, ref.identity, ref.relative_anchor, ref.resolution)
                     for ref in bound.references)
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
            issues.append({"cell": cell(row, col), "unparsed": bool(dep.get("unparsed")),
                           "warnings": warnings, "resolution": dep["resolution"],
                           "classification": dep["parse_status"]})
    sheet["formulas"] = [
        {"formula": item["formula"], "normalized": item["normalized"],
         "count": len(item["cells"]), "ranges": ranges(item["cells"])}
        for item in grouped.values()
    ]
    sheet["formula_analysis_issues"] = issues
    return links, dynamic


def inspect_one(client, spreadsheet_id, args, progress=None):
    meta = fetch(client, spreadsheet_id, META_FIELDS)
    include_help = args.include_setting_values and getattr(args, "disclosure", "full") == "full"
    projection = ("formula", "error", "data_validation") + (("inputMessage",) if include_help else ())
    names = workbook_names(meta)
    catalog = workbook_catalog(meta)
    decimal_comma = uses_decimal_comma(meta.get("properties", {}).get("locale", ""))
    if progress:
        progress.begin([info["properties"].get("gridProperties", {}).get("rowCount", 1) for info in meta.get("sheets", [])])
    result = {"spreadsheet_id": spreadsheet_id, "title": meta.get("properties", {}).get("title"),
              "named_ranges": meta.get("namedRanges", []), "sheets": []}
    if decimal_comma is not False:
        result["_decimal_comma"] = decimal_comma  # True, or None for an unknown locale; extract removes it
    imports = set()
    read_epoch = uuid4().hex
    for number, info in enumerate(meta.get("sheets", [])):
        props = info["properties"]
        sheet_type = props.get("sheetType")
        grid = props.get("gridProperties")
        if progress:
            progress.sheet(number)
        sheet = {"properties": props, "conditional_formats": mask_settings(info.get("conditionalFormats", []), include_help),
                 "data_validations": [], "dependencies": [], "dynamic_references": []}
        rows = []
        validations = {}
        errors = defaultdict(list)
        setting_deps = []

        def record_setting_deps(rule, location):
            for formula in setting_formulas(rule):
                dep = derive(bind(formula, sheet_id=props.get("sheetId"), names=names,
                                  catalog=catalog, decimal_comma=decimal_comma))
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
        elif (isinstance(props.get("sheetId"), bool) or not isinstance(props.get("sheetId"), int)
              or not isinstance(title, str) or not title):
            sheet["grid_extraction"] = "unavailable_grid_identity"
            payloads = ()
        else:
            sheet["grid_extraction"] = "complete"
            if grid["rowCount"] and grid["columnCount"]:
                spec = GridReadSpec(spreadsheet_id, props["sheetId"], title,
                                    (0, 0, grid["rowCount"], grid["columnCount"]),
                                    projection, read_epoch)
                payloads = grid_payloads(client, spec, args.chunk_rows)
            else:
                payloads = ()
        for payload in payloads:
            for block_sheet in payload.get("sheets", []):
                for block in block_sheet.get("data", []):
                    row0 = block.get("startRow", 0)
                    col0 = block.get("startColumn", 0)
                    for y, row_data in enumerate(block.get("rowData", []), row0 + 1):
                        for x, data in enumerate(row_data.get("values", []), col0 + 1):
                            formula = data.get("userEnteredValue", {}).get("formulaValue")
                            if formula is not None:
                                rows.append((y, x, formula))
                            if "errorValue" in data.get("effectiveValue", {}):
                                error = data["effectiveValue"]["errorValue"]
                                errors[error.get("type", "ERROR_TYPE_UNSPECIFIED")].append((y, x))
                            if "dataValidation" in data:
                                raw_dv = data["dataValidation"]
                                key = json.dumps(raw_dv, ensure_ascii=False, sort_keys=True)
                                entry = validations.get(key)
                                if entry is None:
                                    entry = {"raw": raw_dv, "rule": mask_settings(raw_dv, include_help), "cells": []}
                                    validations[key] = entry
                                entry["cells"].append((y, x))
        links, dynamic = formula_groups(sheet, rows, names, decimal_comma,
                                        catalog=catalog, sheet_id=props.get("sheetId"))
        sheet["errors"] = [{"type": typ, "count": len(cells), "ranges": ranges(cells)} for typ, cells in sorted(errors.items())]
        sheet["data_validations"] = [{"rule": x["rule"], "ranges": ranges(x["cells"])} for x in validations.values()]
        for item in validations.values():
            record_setting_deps(item["raw"], {"validation_ranges": ranges(item["cells"])})
        sheet["setting_dependencies"] = setting_deps
        references = {}
        for ref, row, col in links:
            key = ("s", ref) if isinstance(ref, str) else ("j", json.dumps(ref, sort_keys=True, ensure_ascii=False))
            references.setdefault(key, {"reference": ref, "cells": []})["cells"].append((row, col))
        sheet["dependencies"] = [{"reference": item["reference"], "ranges": ranges(item["cells"])} for item in references.values()]
        sheet["dynamic_references"] = dynamic
        for ref, _, _ in links:
            if isinstance(ref, dict) and ref.get("spreadsheet_id"):
                imports.add(ref["spreadsheet_id"])
        result["sheets"].append(sheet)
    if args.header:
        result["headers"] = []
        for a1 in args.header:
            area = parse_range(a1)
            matches = [info["properties"] for info in meta.get("sheets", [])
                       if info.get("properties", {}).get("title") == area.sheet]
            if len(matches) != 1:
                raise ValueError("見出し取得の対象タブを一意に確認できません")
            props = matches[0]
            gid = props.get("sheetId")
            if (props.get("sheetType") != "GRID" or isinstance(gid, bool)
                    or not isinstance(gid, int) or gid < 0):
                raise ValueError("見出し取得の対象タブIDを確認できません")
            spec = GridReadSpec(spreadsheet_id, gid, area.sheet,
                                (area.first_row - 1, area.first_col - 1,
                                 area.last_row, area.last_col),
                                ("userEnteredValue", "effectiveValue"), read_epoch)
            response = fetch(client, spreadsheet_id, HEADER_FIELDS, a1)
            response = validate_grid_response(spec, response)
            for sh in response.get("sheets", []):
                for block in sh.get("data", []):
                    for y, row_data in enumerate(block.get("rowData", []), block.get("startRow", 0) + 1):
                        for x, data in enumerate(row_data.get("values", []), block.get("startColumn", 0) + 1):
                            v = data.get("effectiveValue", {}).get("stringValue", data.get("userEnteredValue", {}).get("stringValue"))
                            if v is not None:
                                result["headers"].append({"sheet": sh.get("properties", {}).get("title"), "cell": cell(y, x), "value": v})
    return result, imports


def mask_ids(result, label=None):
    """Replace spreadsheet IDs. label(id) gives a stable label; by default they are numbered in this result."""
    text = json.dumps(result, ensure_ascii=False)
    found = set(URL_ID.findall(text))
    found.update(s["spreadsheet_id"] for s in result["spreadsheets"])
    found.update(result["unfollowed_import_ids"])
    found.update(item["spreadsheet_id"] for item in result.get("failed_imports", []))
    replacements = {value: label(value) if label else f"<spreadsheet-{i}>"
                    for i, value in enumerate(sorted(found), 1)}

    def replace(value):
        if isinstance(value, str):
            for old, new in replacements.items():
                value = value.replace(old, new)
            return value
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        return value

    return replace(result)


def load_reviewed_cells(path, spreadsheet_id: str):
    """Load human-reviewed cell records without making any Sheets API calls."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ValueError("reviewed-cells file is not valid UTF-8 JSON") from exc
    return parse_reviewed_cells(data, spreadsheet_id)


def parse_reviewed_cells(data, spreadsheet_id):
    try:
        document = json.loads(data.decode("utf-8"), parse_constant=reject_json_constant)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("reviewed-cells file is not valid UTF-8 JSON") from exc
    if (not isinstance(document, dict) or set(document) != {"spreadsheet_id", "cells"}
            or document["spreadsheet_id"] != spreadsheet_id
            or not isinstance(document["spreadsheet_id"], str)
            or not ID.fullmatch(document["spreadsheet_id"])
            or not isinstance(document["cells"], list)):
        raise ValueError("reviewed-cells document has an invalid shape or spreadsheet ID")

    records = []
    seen = set()
    required = {"sheet", "cell", "source", "value_type", "value", "display_value"}
    for item in document["cells"]:
        if not isinstance(item, dict) or item.keys() != required:
            raise ValueError("reviewed-cells record has an invalid shape")
        sheet, address = item["sheet"], item["cell"]
        if not isinstance(sheet, str) or not sheet.strip() or not isinstance(address, str):
            raise ValueError("reviewed-cells record has an invalid sheet or cell")
        match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]*)", address)
        if not match or column_number(match.group(1)) > 18278 or int(match.group(2)) > 10_000_000:
            raise ValueError("reviewed-cells record has an invalid A1 cell reference")
        key = (sheet, address)
        if key in seen:
            raise ValueError("reviewed-cells document contains duplicate cells")
        seen.add(key)

        source, value_type, value = item["source"], item["value_type"], item["value"]
        if (not isinstance(source, str) or source not in {"formula", "input", "calculated"}
                or not isinstance(value_type, str)
                or value_type not in {"string", "number", "boolean"}
                or not isinstance(item["display_value"], str)):
            raise ValueError("reviewed-cells record has an invalid source or value type")
        if value_type == "string":
            valid_value = isinstance(value, str)
        elif value_type == "number":
            valid_value = (
                isinstance(value, (int, float)) and not isinstance(value, bool)
                and (not isinstance(value, float) or math.isfinite(value))
            )
        else:
            valid_value = isinstance(value, bool)
        if not valid_value:
            raise ValueError("reviewed-cells value does not match its declared type")
        records.append(item)
    return records


def reject_json_constant(_value):
    raise ValueError("non-standard JSON constant")


def positive_rows(value):
    rows = int(value)
    if rows < 1:
        raise argparse.ArgumentTypeError("1以上の整数を指定してください")
    return rows


def build_parser(prog=None, *, delegated=False):
    parser = argparse.ArgumentParser(prog=prog, description="通常のセル値を取得せず，数式と構造を抽出します．")
    projects.add_project_option(parser)
    parser.add_argument("spreadsheet_id")
    if delegated:
        parser.set_defaults(output=None, header=[], follow_id=[], include_setting_values=False)
    else:
        parser.add_argument("-o", "--output", metavar="PATH", help="新しいファイルに保存します（上書き不可）．省略時は標準出力（--project 指定時は data/ に自動保存）")
        parser.add_argument("--header", action="append", default=[], help="人が指定した見出し範囲（最初の文書のみ）")
        parser.add_argument("--follow-id", action="append", default=[], help="人が追加取得を許可する参照先ID（複数可）")
        parser.add_argument("--include-setting-values", action="store_true", help="入力規則のヘルプテキストも出力します．条件値は指定がなくても出力します")
    parser.add_argument("--chunk-rows", type=positive_rows, help="一度に取得する行数．省略時はシート単位で取得し，必要に応じて分割")
    parser.add_argument("--mask-ids", action="store_true", help="出力のスプレッドシートIDを置き換える")
    parser.add_argument("--reviewed-cells", help="人が承認したファイルの全セルを追加（値の再取得なし）")
    return parser


def main(argv=None, prog=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = build_parser(prog)
    args = parser.parse_args(argv)
    if any(not ID.fullmatch(i) for i in [args.spreadsheet_id, *args.follow_id]):
        parser.error("スプレッドシートのIDはURLの /d/ と /edit の間の文字列です")
    if args.project:
        try:
            args.output = projects.json_path(args.project, "data", args.output or f"structure-{projects.timestamp()}.json")
            if args.reviewed_cells:
                args.reviewed_cells = projects.json_path(args.project, "reviewed", args.reviewed_cells)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    output_path = Path(args.output) if args.output else None
    if output_path is not None:
        if output_path.exists():
            parser.error(f"同名のファイルがあります．別のファイル名を指定してください．\noutput file already exists: {output_path}")
        try:  # before any API call, so a bad path does not waste a whole extraction
            output_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            parser.error(f"保存先のフォルダを作成できません．パスと書き込み権限を確認してください．\ncannot create the output folder ({type(exc).__name__}): {output_path.parent}")
    try:
        reviewed_cells = load_reviewed_cells(Path(args.reviewed_cells), args.spreadsheet_id) if args.reviewed_cells else None
    except ValueError as exc:  # the messages are fixed text: no file content or cell value
        parser.error(f"--reviewed-cells: {exc}")
    text, failed = extract(google.reader(), args, reviewed_cells)
    if failed:  # the exit code stays 0: the root was read and is saved
        print(f"Warning: {failed} followed spreadsheet(s) could not be read; see failed_imports. The output is incomplete.", file=sys.stderr)
    if output_path is None:
        sys.stdout.write(text)
        return
    try:
        save(output_path, text)
    except FileExistsError:
        parser.error(f"同名のファイルがあります．別のファイル名を指定してください．\noutput file already exists: {output_path}")
    print(f"保存しました　{output_path}", file=sys.stderr)
    warn_if_not_git_ignored(output_path)


def save(path, text):
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def extract(client, args, reviewed_cells=None, titles=None):
    """Return the compact JSON text and how many followed spreadsheets failed.

    titles, when given, receives each extracted spreadsheet's title by ID, for the executor only.
    """
    pending = deque([args.spreadsheet_id])
    allowed = set(args.follow_id)
    visited = set()
    result = {"extracted_at_utc": datetime.now(timezone.utc).isoformat(), "spreadsheets": [], "unfollowed_import_ids": []}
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
            except Exception as exc:
                if spreadsheet_id == args.spreadsheet_id:
                    raise
                result.setdefault("failed_imports", []).append({"spreadsheet_id": spreadsheet_id, "error": "unavailable"})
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
    disclosure = getattr(args, "disclosure", "full")
    pseudonyms = getattr(args, "pseudonyms", None)
    if disclosure != "limited" and args.mask_ids:
        if pseudonyms:
            for book in compact.to_v2(result)["spreadsheets"]:
                pseudonyms.remember(book["spreadsheet_id"], book)
        result = mask_ids(result)
        document = compact.to_v2(result)
    else:
        document = compact.to_v2(result)
        if disclosure != "limited" and pseudonyms:
            for book in document["spreadsheets"]:
                pseudonyms.remember(book["spreadsheet_id"], book)
    if disclosure == "limited":
        document = redact.limited(document, dialects, pseudonyms)
    return compact.dumps(document), len(result.get("failed_imports", []))


def warn_if_not_git_ignored(path: Path) -> None:
    """The output holds sheet names and formulas: say so when `git add` would pick it up."""
    try:
        ignored = subprocess.run(["git", "check-ignore", "-q", "--", path.name], cwd=path.parent,
                                 capture_output=True, timeout=5).returncode
    except (OSError, subprocess.SubprocessError):
        return
    if ignored == 1:  # 0: ignored, 128: not in a Git repository
        print(f"Warning: Git does not ignore {path}. It holds sheet names and formulas; do not commit it.", file=sys.stderr)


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
    http_status = f" (HTTP {status})" if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599 else ""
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
