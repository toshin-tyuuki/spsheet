"""棚卸しの詳細GET．種別ごとに依存リンクだけを返す．

Forms・Sheets・Apps ScriptのGET応答から，次の資源への関係だけを取り出す．
数式そのもの，ソース本文，URL，セル値，秘密情報は結果にも例外にも残さない．
通常のセル値は要求せず，スプレッドシート側は数式と設定式だけを解析する．
フォルダ走査で ``save`` を渡した場合だけ，構造と見出し，設問，ソースの本文を
``save`` に渡す．関係は同じ本文から求め，取得は1回で済ませる．

``inventory`` がこのモジュールを呼ぶため，モジュール先頭では
``inventory`` を読み込まない．``InventoryError`` は呼び出し時に遅延して読む．
"""

import json
import threading
from urllib.parse import quote

__all__ = ["fetch_links"]

FORMS_BASE = "https://forms.googleapis.com/v1"
SHEETS_BASE = "https://sheets.googleapis.com/v4"
SCRIPT_BASE = "https://script.googleapis.com/v1"
# 通信は並列に行うが，構文解析器は共有しているため，解析は1件ずつ行う．
_ANALYSIS_LOCK = threading.Lock()
_KINDS = ("script", "form", "spreadsheet")
_EXTERNAL_IMPORT_FUNCTIONS = frozenset({"IMPORTXML", "IMPORTHTML", "IMPORTDATA", "IMPORTFEED"})
_DYNAMIC_REFERENCE_NAMES = frozenset({"INDIRECT", "OFFSET", "UNRESOLVED_INDIRECT_TARGET", "AMBIGUOUS_INDIRECT_TARGET"})

# 通常値（stringValue・effectiveValue・formattedValue）は要求しない．
# 数式・入力規則や書式条件の設定式・タブと名前付き範囲の対応だけを読む．
_SPREADSHEET_FIELDS = (
    "spreadsheetId,properties(locale),"
    "namedRanges(namedRangeId,name,range(sheetId,startRowIndex,endRowIndex,startColumnIndex,endColumnIndex)),"
    "sheets(properties(sheetId,title,sheetType),tables(name),"
    "data(startRow,startColumn,rowData(values(userEnteredValue(formulaValue),"
    "dataValidation(condition(type,values(userEnteredValue,relativeDate)))))),"
    "conditionalFormats(booleanRule(condition(type,values(userEnteredValue,relativeDate))),"
    "gradientRule(minpoint(value),midpoint(value),maxpoint(value))),"
    "basicFilter(filterSpecs(filterCriteria(condition(type,values(userEnteredValue,relativeDate))))),"
    "filterViews(filterViewId,filterSpecs(filterCriteria(condition(type,values(userEnteredValue,relativeDate))))))"
)


# 見出しの行を決める手がかり．
_HEADING_SIGNALS = (
    "spreadsheetId,sheets(properties(sheetId,title,sheetType,gridProperties(rowCount,columnCount,frozenRowCount)),"
    "tables(range),basicFilter(range),bandedRanges(range,rowProperties))"
)


class _BadResponse(Exception):
    pass


def _error(status=None, *, received=False):
    from .inventory import InventoryError

    exc = InventoryError("Google APIへの接続に失敗しました．", status)
    # 呼び出し側は，応答を受信した後の失敗と通信エラーを区別できる．
    exc.response_received = bool(received)
    return exc


def _bad_response():
    # 呼び出し側はすべて応答を受信した後の検証・解析で使う．
    from .inventory import InventoryError

    exc = InventoryError("Google APIの応答を確認できません．")
    exc.response_received = True
    return exc


def _validate_id(value):
    if (
        not isinstance(value, str)
        or not value
        or "/" in value
        or "\\" in value
        or any(char.isspace() for char in value)
    ):
        raise ValueError("対象IDを確認できません．")
    return value


def _validate_parent(value):
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or "/" in value
        or "\\" in value
        or any(char.isspace() for char in value)
    ):
        raise ValueError("親の指定を確認できません．")
    return value


def _get_json(transport, url, params):
    get_json = getattr(transport, "get_json", None)
    if not callable(get_json):
        raise ValueError("接続の指定を確認できません．")
    try:
        return get_json(url, params)
    except Exception as exc:  # 本文や理由は例外文に含めない
        status = getattr(exc, "status", None)
        received = getattr(exc, "response_received", False)
        raise _error(status if type(status) is int else None, received=received) from None


def _link(from_kind, from_id, relation, to_kind, to_id, resolved, **extra):
    row = {
        "fromKind": from_kind,
        "fromId": from_id,
        "relation": relation,
        "toKind": to_kind,
        "toId": to_id,
        "resolved": bool(resolved),
    }
    row.update(extra)
    return row


def _text_id(value):
    return value if isinstance(value, str) and value else None


def _form_links(transport, ident, save=None):
    fields = "formId,linkedSheetId" + (",info,settings,items" if save else "")
    raw = _get_json(transport, f"{FORMS_BASE}/forms/{quote(ident, safe='')}", {"fields": fields})
    if not isinstance(raw, dict) or raw.get("formId") != ident:
        raise _bad_response()
    linked = raw.get("linkedSheetId")
    if linked is not None and not isinstance(linked, str):
        raise _bad_response()
    if save:
        save(_dump(raw))
    linked = _text_id(linked)
    if linked is None:
        # linkedSheetIdがないフォームは回答先を持たない．未解決として残さない．
        return []
    return [_link("form", ident, "responsesTo", "spreadsheet", linked, True)]


def _dump(document):
    return json.dumps(document, ensure_ascii=False, indent=1)


class _SheetsClient:
    """spsheet_get.structure が使うメタデータ取得を，棚卸しの接続で行う．

    呼び出し側は _ANALYSIS_LOCK を持ったまま構造を解析し，通信の間だけ他の対象に譲る．
    """

    def __init__(self, transport):
        self._transport = transport
        self.http_client = self

    def fetch_sheet_metadata(self, ident, params):
        _ANALYSIS_LOCK.release()
        try:
            return self._transport.get_json(f"{SHEETS_BASE}/spreadsheets/{quote(ident, safe='')}", params)
        finally:
            _ANALYSIS_LOCK.acquire()


def _headers(client, ident, sheets):
    """(見出しの一覧, 見出しを特定できなかったタブのID) を返す．"""
    from spsheet_core import cell as a1_cell
    from spsheet_core import quote_sheet
    from spsheet_get.grid_read import grid_cells

    from . import inventory_headings as headings

    marked, ranges = {}, []
    for sheet in sheets:
        props = sheet["properties"]
        grid = props.get("gridProperties") or {}
        if props.get("sheetType") != "GRID" or not grid.get("rowCount") or not grid.get("columnCount"):
            continue
        rows = marked[props["sheetId"]] = headings.marked_rows(sheet)
        # 手がかりがなければ先頭の数行を読んで比べる．値は保存しない．
        areas = [f"{a1_cell(row, left)}:{a1_cell(row, right)}" for row, left, right in rows]
        areas = areas or [f"1:{min(headings.COMPARED_ROWS, grid['rowCount'])}"]
        ranges += [f"{quote_sheet(props['title'])}!{area}" for area in areas]
    titles, cells = {}, {ident: {} for ident in marked}
    for start in range(0, len(ranges), 10):  # URLが長くなりすぎないよう，10範囲ずつ読む．
        raw = client.fetch_sheet_metadata(ident, {"fields": headings.FIELDS, "ranges": ranges[start : start + 10]})
        if raw["spreadsheetId"] != ident:
            raise _BadResponse
        for sheet in raw.get("sheets", []):
            sheet_id = sheet["properties"]["sheetId"]
            titles[sheet_id] = sheet["properties"]["title"]
            cells[sheet_id].update({(row, col): data for row, col, data in grid_cells(sheet)})
    headers, unknown = [], []
    for sheet_id, rows in marked.items():
        found = cells[sheet_id]
        if not rows and headings.looks_like_heading(found):
            rows = [(1, 1, max(col for _, col in found))]
        texts = [
            {"sheet": titles[sheet_id], "cell": a1_cell(row, col), "value": text}
            for (row, col), data in sorted(found.items())
            if any(row == at and left <= col <= right for at, left, right in rows)
            and (text := headings.heading_text(data))
        ]
        headers += texts
        if not texts:
            unknown.append(sheet_id)
    return headers, unknown


def _refresh_headers(transport, ident, content, save):
    """保存済みの構造はそのまま使い，見出しだけを読み直して保存する．"""
    from spsheet_get import compact

    document = json.loads(content)
    with _ANALYSIS_LOCK:
        client = _SheetsClient(transport)
        raw = client.fetch_sheet_metadata(ident, {"fields": _HEADING_SIGNALS})
        if raw["spreadsheetId"] != ident:
            raise _BadResponse
        sheets = [
            sheet | {"basic_filter": sheet.get("basicFilter"), "banded_ranges": sheet.get("bandedRanges", ())}
            for sheet in raw["sheets"]
        ]
        (book,) = document["spreadsheets"]
        book["headers"], book["sheets_without_headers"] = _headers(client, ident, sheets)
        save(compact.dumps(document))


def _saved_spreadsheet_links(transport, ident, save):
    """構造の本文を保存し，関係を同じ本文から求める．"""
    from argparse import Namespace
    from datetime import datetime, timezone

    from spsheet_get import compact
    from spsheet_get.structure import inspect_one

    from .inventory_links import structure_links

    args = Namespace(include_setting_values=False, disclosure="full", no_formats=True, chunk_rows=None, header=[])
    with _ANALYSIS_LOCK:
        client = _SheetsClient(transport)
        data, imports = inspect_one(client, ident, args)
        data.pop("_decimal_comma", None)
        data["headers"], data["sheets_without_headers"] = _headers(client, ident, data["sheets"])
        document = {
            "extracted_at_utc": datetime.now(timezone.utc).isoformat(),
            "spreadsheets": [data],
            "unfollowed_import_ids": sorted(imports - {ident}),
        }
        document = compact.to_v2(document)
        document["disclosure"] = "full"
        rows = structure_links(save(compact.dumps(document)))
    # 参照元のタブが分からない参照も，1ブックずつ調べているため，ブックは決まる．
    return [{**row, "fromId": ident} for row in rows]


def _links_from_formula(formula, location, *, from_id, names, catalog, index, decimal_comma, sheet_id):
    """既存の数式解析からIMPORTRANGE・別タブ参照・動的参照・外部取得だけを出す．

    数式自体は返さない．タブ名や名前付き範囲の名前・IDは数値IDへの変換にだけ使い，
    出力には含めない．同一位置では参照先タブごとに1件にまとめ，
    同一タブへの通常参照だけでは辺を作らない．
    """
    from spsheet_get.formula import BUILTINS, Resolution, bind, derive

    try:
        bound = bind(
            formula, 1, 1, sheet_id=sheet_id, names=names, catalog=catalog, decimal_comma=decimal_comma, _index=index
        )
    except Exception:
        if "IMPORTRANGE" in formula.upper():
            return [
                _link(
                    "spreadsheet",
                    from_id,
                    "IMPORTRANGE",
                    "spreadsheet",
                    None,
                    False,
                    dynamic=True,
                    location=dict(location),
                )
            ]
        return []
    dep = derive(bound)
    rows = []
    for item in dep.get("imports") or []:
        if not isinstance(item, dict):
            continue
        to_id = _text_id(item.get("spreadsheet_id"))
        rows.append(
            _link(
                "spreadsheet",
                from_id,
                "IMPORTRANGE",
                "spreadsheet",
                to_id,
                bool(item.get("resolved")) and to_id is not None,
                dynamic=bool(dep.get("dynamic")),
                location=dict(location),
            )
        )
    if not rows and "IMPORTRANGE" in (dep.get("dynamic_references") or []):
        # 解析できなかったIMPORTRANGEも，未解決として位置だけ残す．
        rows.append(
            _link(
                "spreadsheet", from_id, "IMPORTRANGE", "spreadsheet", None, False, dynamic=True, location=dict(location)
            )
        )

    named_sheet_ids = {}
    for entry in getattr(catalog, "named_ranges", ()) or ():
        try:
            _name, range_id, sid = entry
        except Exception:
            continue
        if isinstance(range_id, str) and type(sid) is int:
            named_sheet_ids.setdefault(range_id, set()).add(sid)

    seen_targets = set()
    dynamic_needed = False

    def add_reference(target):
        if type(target) is not int or target < 0 or target in seen_targets:
            return
        if sheet_id is not None and target == sheet_id:
            return
        seen_targets.add(target)
        ref_location = dict(location)
        ref_location["targetSheetId"] = target
        rows.append(
            _link(
                "spreadsheet", from_id, "reference", "spreadsheet", from_id, True, dynamic=False, location=ref_location
            )
        )

    for ref in bound.references:
        if ref.resolution is not Resolution.RESOLVED:
            if (
                ref.kind in ("sheet", "cell", "column", "row", "name", "table", "named_range", "named_range_or_column")
                and ref.identity is None
            ):
                # 参照なのに特定できないものだけを動的として残す（関数名の未解決は含めない）．
                dynamic_needed = True
            continue
        if not isinstance(ref.identity, tuple) or len(ref.identity) != 2:
            continue
        id_kind, value = ref.identity
        if id_kind == "sheet":
            if type(value) is int:
                add_reference(value)
            elif isinstance(value, str):
                ids = index.sheet_ids(value) if index is not None else ()
                if len(ids) == 1:
                    add_reference(ids[0])
                else:
                    dynamic_needed = True
        elif id_kind == "table" and isinstance(value, str):
            head = value.split(":", 1)[0]
            if head.isdigit():
                add_reference(int(head))
        elif id_kind == "named_range" and isinstance(value, str):
            ids = named_sheet_ids.get(value) or ()
            if len(ids) == 1:
                add_reference(next(iter(ids)))

    # INDIRECTのリテラル参照など，参照トークンを持たずderiveのみが持つ依存を補う．
    # タイトルはここでの照合にだけ使い，出力には含めない．
    for title in dep.get("sheets") or []:
        if isinstance(title, str) and index is not None:
            ids = index.sheet_ids(title)
            if len(ids) == 1:
                add_reference(ids[0])

    if dynamic_needed or _DYNAMIC_REFERENCE_NAMES.intersection(dep.get("dynamic_references") or []):
        rows.append(
            _link("spreadsheet", from_id, "dynamic", "spreadsheet", None, False, dynamic=True, location=dict(location))
        )

    # 外部取得関数は，解析できた呼び出しから関数名だけを残し，URLは残さない．
    if bound.analysis.status == "parsed":
        bound_positions = {pos for pos, _binder in bound.analysis.bindings}
        seen_imports = set()
        for token, _args in bound.analysis.calls:
            name = str(token).upper()
            if (
                name in _EXTERNAL_IMPORT_FUNCTIONS
                and name in BUILTINS
                and token.start_pos not in bound_positions
                and name not in seen_imports
            ):
                seen_imports.add(name)
                rows.append(
                    _link("spreadsheet", from_id, name, "unknown", None, False, dynamic=True, location=dict(location))
                )
    return rows


def _sheet_id(props):
    value = props.get("sheetId") if isinstance(props, dict) else None
    if value is None:
        return None
    if type(value) is not int:  # boolを含む
        raise _BadResponse
    return value


def _spreadsheet_links(transport, ident):
    raw = _get_json(
        transport,
        f"{SHEETS_BASE}/spreadsheets/{quote(ident, safe='')}",
        {"fields": _SPREADSHEET_FIELDS, "includeGridData": "true"},
    )
    with _ANALYSIS_LOCK:
        return _spreadsheet_rows(raw, ident)


def _spreadsheet_rows(raw, ident):
    from spsheet_core import cell as a1_cell
    from spsheet_get.formula import catalog_index, uses_decimal_comma, workbook_catalog, workbook_names
    from spsheet_get.structure import setting_formulas

    if not isinstance(raw, dict) or raw.get("spreadsheetId") != ident:
        raise _bad_response()
    sheets = raw.get("sheets", [])
    if not isinstance(sheets, list) or not all(isinstance(s, dict) for s in sheets):
        raise _bad_response()
    for sheet in sheets:
        props = sheet.get("properties")
        if props is not None and not isinstance(props, dict):
            raise _bad_response()
        if props and props.get("title") is not None and not isinstance(props.get("title"), str):
            raise _bad_response()
        _sheet_id(props or {})

    props = raw.get("properties") if isinstance(raw.get("properties"), dict) else {}
    decimal = uses_decimal_comma(props.get("locale"))
    decimal_comma = decimal if isinstance(decimal, bool) else False
    try:
        catalog = workbook_catalog(raw)
        names = workbook_names(raw)
    except Exception:
        raise _bad_response() from None
    index = catalog_index(catalog)

    rows = []

    def add_formulas(formulas, location, sheet_id):
        for formula in formulas:
            if isinstance(formula, str):
                rows.extend(
                    _links_from_formula(
                        formula,
                        location,
                        from_id=ident,
                        names=names,
                        catalog=catalog,
                        index=index,
                        decimal_comma=decimal_comma,
                        sheet_id=sheet_id,
                    )
                )

    try:
        for sheet in sheets:
            sheet_props = sheet.get("properties") or {}
            sheet_id = _sheet_id(sheet_props)
            data_blocks = sheet.get("data", [])
            if not isinstance(data_blocks, list):
                raise _BadResponse
            for block in data_blocks:
                if not isinstance(block, dict):
                    raise _BadResponse
                start_row, start_col = block.get("startRow", 0), block.get("startColumn", 0)
                if type(start_row) is not int or type(start_col) is not int or start_row < 0 or start_col < 0:
                    raise _BadResponse
                row_data = block.get("rowData", [])
                if not isinstance(row_data, list):
                    raise _BadResponse
                for row_offset, row in enumerate(row_data):
                    if not isinstance(row, dict):
                        raise _BadResponse
                    values = row.get("values", [])
                    if not isinstance(values, list):
                        raise _BadResponse
                    for col_offset, data in enumerate(values):
                        if not isinstance(data, dict):
                            raise _BadResponse
                        location = {
                            "sheetId": sheet_id,
                            "cell": a1_cell(start_row + row_offset + 1, start_col + col_offset + 1),
                        }
                        entered = data.get("userEnteredValue")
                        if isinstance(entered, dict) and "formulaValue" in entered:
                            formula = entered.get("formulaValue")
                            if not isinstance(formula, str):
                                raise _BadResponse
                            add_formulas([formula], location, sheet_id)
                        if "dataValidation" in data:
                            validation_location = {**location, "setting": "dataValidation"}
                            add_formulas(setting_formulas(data["dataValidation"]), validation_location, sheet_id)
            # 設定式: 書式条件・フィルター・入力規則など，data以外の場所を辿る．
            for key, value in sheet.items():
                if key in ("properties", "data"):
                    continue
                if isinstance(value, list):
                    for position, item in enumerate(value):
                        location = {"sheetId": sheet_id, "setting": key, "settingIndex": position}
                        add_formulas(setting_formulas(item), location, sheet_id)
                else:
                    location = {"sheetId": sheet_id, "setting": key}
                    add_formulas(setting_formulas(value), location, sheet_id)
    except _BadResponse:
        raise _bad_response() from None

    return rows


def _is_unresolved_parent(parent_id, parent_kind):
    """親IDはあるが種別が確定しない（未指定または ``unknown``）場合だけ真．"""
    if parent_id is None:
        return False
    if parent_kind is None:
        return True
    return isinstance(parent_kind, str) and parent_kind.strip().lower() == "unknown"


def _normalize_script_row(row, ident, *, parent_id=None, parent_kind=None):
    if not isinstance(row, dict):
        raise _bad_response()
    to_kind = row.get("toKind")
    relation = row.get("relation")
    to_id = row.get("toId")
    resolved = row.get("resolved")
    if to_kind == "unknown":
        # 未解決の親そのものへの未確定辺だけを残す．それ以外は不正な応答として拒否する．
        if not _is_unresolved_parent(parent_id, parent_kind) or resolved is not False or to_id != parent_id:
            raise _bad_response()
    elif to_kind not in _KINDS:
        raise _bad_response()
    if not isinstance(relation, str) or not relation:
        raise _bad_response()
    if to_id is not None and not isinstance(to_id, str):
        raise _bad_response()
    to_id = _text_id(to_id)
    if to_kind == "unknown":
        resolved = False
    elif not isinstance(resolved, bool):
        resolved = to_id is not None
    elif to_id is None:
        resolved = False
    # 本文欄は落とし，非機密な行番号だけは可能な範囲で残す．
    line = row.get("line")
    extra = {"line": line} if type(line) is int and line >= 1 else {}
    return _link("script", ident, relation, to_kind, to_id, resolved, **extra)


def _manifest_library_rows(source, ident):
    """appsscript.jsonのdependencies.librariesからライブラリ参照を出す．"""
    from spsheet_core import ID

    try:
        document = json.loads(source)
    except ValueError, RecursionError:
        return []
    if not isinstance(document, dict):
        return []
    dependencies = document.get("dependencies")
    if not isinstance(dependencies, dict):
        return []
    libraries = dependencies.get("libraries")
    if not isinstance(libraries, list):
        return []
    rows = []
    for entry in libraries:
        value = entry.get("libraryId") if isinstance(entry, dict) else None
        valid = isinstance(value, str) and bool(ID.fullmatch(value))
        rows.append(_link("script", ident, "library", "script", value if valid else None, valid))
    return rows


def _script_links(transport, ident, parent_id, parent_kind, save=None):
    from .inventory_links import gas_links_project

    fields = "scriptId,files(name,type,source)" if save else "scriptId,files(source)"
    raw = _get_json(transport, f"{SCRIPT_BASE}/projects/{quote(ident, safe='')}/content", {"fields": fields})
    if not isinstance(raw, dict) or raw.get("scriptId") != ident:
        raise _bad_response()
    files = raw.get("files")
    if not isinstance(files, list):
        raise _bad_response()
    sources = []
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("source"), str):
            raise _bad_response()
        sources.append(entry["source"])
    if save:
        save(_dump(raw))
    # GASの全ファイルは同じグローバルスコープを共有するため，ファイルごとに
    # 孤立させずプロジェクトとして一度に解決する（行番号は各ファイルのもの）．
    try:
        with _ANALYSIS_LOCK:
            found = gas_links_project(ident, sources, parent_id=parent_id, parent_kind=parent_kind)
    except Exception as exc:
        status = getattr(exc, "status", None)
        raise _error(status if type(status) is int else None, received=True) from None
    if not isinstance(found, list):
        raise _bad_response()
    items = list(found)
    for source in sources:
        items.extend(_manifest_library_rows(source, ident))
    rows, seen = [], set()
    for item in items:
        row = _normalize_script_row(item, ident, parent_id=parent_id, parent_kind=parent_kind)
        key = tuple(row.get(key) for key in ("fromKind", "fromId", "relation", "toKind", "toId", "resolved", "line"))
        if key not in seen:
            seen.add(key)
            rows.append(row)
    return rows


def fetch_links(transport, kind, ident, *, parent_id=None, parent_kind=None, save=None, refresh=None):
    """対象の詳細GETから資源間のリンク一覧を返す．

    saveは本文の文字列を保存し，そのパスを返す関数である．省略時は本文を残さない．
    refreshに前回のスプレッドシートの本文（バイト列）を渡すと，見出しだけを取り直して保存する．関係は返さない．

    kindは "form"・"spreadsheet"・"script"．各行は共通キー
    fromKind/fromId/relation/toKind/toId/resolvedを持ち，
    スプレッドシート行は dynamic と location（sheetId／cell／設定の位置／targetSheetId）を足す．
    スクリプトの親種別が確定しない場合（``parent_kind`` が ``unknown`` または
    未指定で ``parent_id`` がある場合）は，親への辺だけ ``toKind="unknown"`` の
    未解決行として残す．取得対象の種別として ``unknown`` は受け付けない．
    """
    if kind not in _KINDS:
        raise ValueError("対象の種別を確認できません．")
    _validate_id(ident)
    _validate_parent(parent_id)
    _validate_parent(parent_kind)
    if not callable(getattr(transport, "get_json", None)):
        raise ValueError("接続の指定を確認できません．")
    # 受信の記録は inventory 側の定義を共有し，受信後の失敗も区別できるよう残す．
    from .inventory import _RecordingTransport

    recording = _RecordingTransport(transport)
    try:
        if kind == "form":
            return _form_links(recording, ident, save)
        if refresh is not None:
            _refresh_headers(recording, ident, refresh, save)
            return []
        if kind == "spreadsheet":
            return _saved_spreadsheet_links(recording, ident, save) if save else _spreadsheet_links(recording, ident)
        return _script_links(recording, ident, parent_id, parent_kind, save)
    except OSError:
        raise  # 本文を保存できない．応答の問題ではない．
    except Exception as exc:
        from .inventory import InventoryError

        if isinstance(exc, InventoryError):
            # 受信後の解析失敗と通信エラーを，本文を含めずに区別できるよう目印をそろえる．
            exc.response_received = bool(getattr(exc, "response_received", False) or recording.received)
            raise
        if recording.received:
            # 受信後の解析例外は本文・理由を残さず応答確認の失敗として扱う．
            raise _bad_response() from None
        raise
