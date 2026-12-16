"""Compile a closed set of human-reviewable operations into one Sheets batch."""
from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
import re
import secrets
from typing import Any, NamedTuple
from urllib.parse import quote_plus

from spsheet_core import ID, cell, column_number
from spsheet_core.google import metadata_sheets
from .plan import Plan, label


class ReviewError(ValueError):
    """Only locally defined messages may be shown to the user."""

    def __init__(self, message, *, reason):
        super().__init__(message)
        self.reason = reason


class SendRejected(Exception):
    """Sheets answered the batch with a client error, so none of it was applied."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status

    def __str__(self):
        return f"Googleが変更を受け付けませんでした（HTTP {self.status}）．変更は適用されていません．共有権限と対象を確認してください．"


def check(ok, message="変更案の項目または値が不正です．", reason="request_invalid"):
    if not ok:
        raise ReviewError(message, reason=reason)


LOCAL_TAB_CELLS = 10_000_000


def valid_range_name(name):
    return (label(name, 250) and not name[0].isnumeric() and re.fullmatch(r"\w+", name)
            and not name.casefold().startswith(("true", "false"))
            and not re.fullmatch(r"(?:[A-Za-z]{1,3}[1-9][0-9]*|[Rr][0-9]*[Cc][0-9]*)", name))


def integer(n, low=1, high=LOCAL_TAB_CELLS):
    return type(n) is int and low <= n <= high


def title(name):
    check(label(name) and not re.search(r"[:\\/?*\[\]]", name), "タブ名を確認してください．")


def show(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def area(gid, text, size):
    match = re.fullmatch(r"([A-Z]{1,3})([1-9]\d{0,7})(?::([A-Z]{1,3})([1-9]\d{0,7}))?", text)
    check(match, "範囲は A1 または A1:C5 の形式で指定してください．")
    a, b, c, d = match.groups()
    x, y = column_number(a) - 1, int(b) - 1
    right, bottom = column_number(c or a), int(d or b)
    check(x < right <= size[1] and y < bottom <= size[0], "範囲がタブの外にあります．")
    return dict(sheetId=gid, startRowIndex=y, endRowIndex=bottom,
                startColumnIndex=x, endColumnIndex=right)


def entered(value):
    if value is None:
        return {}
    if type(value) is bool:
        return {"boolValue": value}
    if type(value) in (int, float):
        check(abs(value) <= 2**53 - 1 and math.isfinite(value))
        return {"numberValue": value}
    if isinstance(value, str):
        check(len(value) <= 50000)
        return {"stringValue": value}
    check(isinstance(value, dict) and set(value) == {"formula"})
    text = value["formula"]
    check(label(text, 50000) and text.startswith("=") and len(text) > 1)
    return {"formulaValue": text}


def color(value):
    check(re.fullmatch("#[0-9a-fA-F]{6}", value))
    return dict(zip(("red", "green", "blue"), [int(value[i:i+2], 16) / 255 for i in (1, 3, 5)]))


def color_style(value):
    if value in ("TEXT", "BACKGROUND", "ACCENT1", "ACCENT2", "ACCENT3", "ACCENT4", "ACCENT5", "ACCENT6", "LINK"):
        return {"themeColor": value}
    return {"rgbColor": color(value)}


def style(options, conditional=False):
    check(isinstance(options, dict) and options and set(options) <= {
        "bold", "italic", "underline", "strikethrough", "fontFamily", "fontSize", "textColor",
        "background", "horizontalAlignment", "verticalAlignment", "wrap", "number", "pattern", "borders",
    })
    result, fields = {}, []
    if conditional:
        check(set(options) <= {"bold", "italic", "strikethrough", "background", "textColor"})
    text_format = {}
    for key in ("bold", "italic", "underline", "strikethrough"):
        if key in options:
            check(type(options[key]) is bool)
            text_format[key] = options[key]
            fields.append(f"userEnteredFormat.textFormat.{key}")
    if "fontFamily" in options:
        check(label(options["fontFamily"], 100)
              and not any(ord(c) < 32 for c in options["fontFamily"]))
        text_format["fontFamily"] = options["fontFamily"]
        fields.append("userEnteredFormat.textFormat.fontFamily")
    if "fontSize" in options:
        check(integer(options["fontSize"], 1, 400))
        text_format["fontSize"] = options["fontSize"]
        fields.append("userEnteredFormat.textFormat.fontSize")
    if "textColor" in options:
        text_format["foregroundColorStyle"] = color_style(options["textColor"])
        fields.append("userEnteredFormat.textFormat.foregroundColorStyle")
    if text_format:
        result["textFormat"] = text_format
    if "background" in options:
        result["backgroundColorStyle"] = color_style(options["background"])
        fields.append("userEnteredFormat.backgroundColorStyle")
    if "number" in options or "pattern" in options:
        kind = options.get("number", "NUMBER")
        check(kind in ("NUMBER", "PERCENT", "DATE", "TIME", "DATE_TIME", "CURRENCY", "TEXT", "SCIENTIFIC"))
        result["numberFormat"] = {"type": kind}
        if "pattern" in options:
            check(label(options["pattern"], 250))
            result["numberFormat"]["pattern"] = options["pattern"]
        fields.append("userEnteredFormat.numberFormat")
    if "borders" in options:
        borders = options["borders"]
        check(isinstance(borders, dict) and borders and set(borders) <= {"top", "bottom", "left", "right"})
        result["borders"] = {}
        for edge, spec in borders.items():
            check(isinstance(spec, dict) and set(spec) <= {"style", "color"})
            check(spec.get("style") in ("NONE", "DOTTED", "DASHED", "SOLID", "SOLID_MEDIUM", "SOLID_THICK", "DOUBLE"))
            border = {"style": spec["style"]}
            if "color" in spec:
                border["colorStyle"] = color_style(spec["color"])
            result["borders"][edge] = border
            fields.append(f"userEnteredFormat.borders.{edge}")
    for key, allowed in (("horizontalAlignment", ("LEFT", "CENTER", "RIGHT")),
                         ("verticalAlignment", ("TOP", "MIDDLE", "BOTTOM"))):
        if key in options:
            check(not conditional and options[key] in allowed)
            result[key] = options[key]
            fields.append(f"userEnteredFormat.{key}")
    if "wrap" in options:
        check(not conditional and options["wrap"] in ("OVERFLOW_CELL", "CLIP", "WRAP"))
        result["wrapStrategy"] = options["wrap"]
        fields.append("userEnteredFormat.wrapStrategy")
    return result, ",".join(fields)


def chart(grid, kind, name, anchor):
    check(kind in ("LINE", "COLUMN", "BAR", "AREA") and label(name))
    start, end = grid["startColumnIndex"], grid["endColumnIndex"]
    check(end > start + 1 and grid["endRowIndex"] > grid["startRowIndex"] + 1)

    def data(col):
        source = dict(grid, startColumnIndex=col, endColumnIndex=col + 1)
        return {"sourceRange": {"sources": [source]}}

    basic = dict(chartType=kind, headerCount=1, domains=[{"domain": data(start)}],
                 series=[{"series": data(i)} for i in range(start + 1, end)])
    pos = dict(sheetId=anchor["sheetId"], rowIndex=anchor["startRowIndex"],
               columnIndex=anchor["startColumnIndex"])
    return {"chart": {"spec": {"title": name, "basicChart": basic},
                      "position": {"overlayPosition": {"anchorCell": pos}}}}


@dataclass
class Batch:
    requests: list = field(default_factory=list)
    lines: list = field(default_factory=list)
    deletions: list = field(default_factory=list)
    writes: list = field(default_factory=list)
    rich: list = field(default_factory=list)
    removals: list = field(default_factory=list)
    overwrites: int = 0
    formulas: bool = False
    gid: int | None = None
    payload: bytes | None = None


OPERATIONS = {
    "add": ("タブを追加", "rows cols"),
    "rename": ("タブ名を変更", "title"),
    "delete": ("タブ全体を削除", ""),
    "append": ("最終データ行の下に追記", "values"),
    "write": ("値・数式を入力", "range values"),
    "insert": ("挿入", "axis start count"),
    "remove": ("削除", "axis start count"),
    "move": ("移動", "axis start count before"),
    "sort": ("並べ替え", "range column order"),
    "format": ("書式を設定", "range style"),
    "conditional": ("条件付き書式を追加", "range formula style"),
    "validation": ("入力規則を設定", "range choices"),
    "pivot": ("ピボットテーブルを作成", "source area groups metrics"),
    "chart": ("グラフを追加", "range kind title anchor"),
    "name": ("名前付き範囲を追加", "range name"),
    "redefine": ("名前付き範囲を変更", "range name id"),
    "unname": ("名前付き範囲を削除", "name id"),
}


LABELS = {
    "italic": "斜体", "underline": "下線", "strikethrough": "取り消し線", "fontFamily": "フォント",
    "fontSize": "文字サイズ", "textColor": "文字色", "horizontalAlignment": "水平配置",
    "verticalAlignment": "垂直配置", "wrap": "折り返し", "pattern": "表示パターン", "borders": "罫線",
    "rows": "行数", "cols": "列数", "title": "名前", "before": "移動先（この位置の前）",
    "column": "基準列", "order": "順序", "bold": "太字", "background": "背景色",
    "number": "表示形式", "formula": "条件式", "choices": "選択肢", "kind": "種類",
    "anchor": "配置先", "name": "名前", "id": "ID", "source": "元タブ",
    "area": "集計範囲", "groups": "分類列", "metrics": "集計項目",
}


def describe_options(options):
    style_options = options.pop("style", {})
    check(isinstance(style_options, dict))
    options.update(style_options)
    return "　".join(f"{LABELS[key]} {show(value)}" for key, value in options.items()
                    if key not in ("axis", "start", "count"))


def compile_changes(plan, meta=None, *, allocations=None):
    allocations = allocations or {}
    tabs, changes = plan.tabs, plan.changes
    check(isinstance(tabs, dict) and isinstance(changes, list) and 1 <= len(changes) <= 500)
    sizes, ids = {}, dict(tabs)
    live = {s["properties"]["title"]: s["properties"] for s in meta["sheets"]} if meta else {}
    names = {k.casefold() for k in live} | {k.casefold() for k in tabs}
    for name, gid in tabs.items():
        title(name)
        check(integer(gid, 0, 2**31-1))
        sizes[name] = (LOCAL_TAB_CELLS, 18278)
        if meta:
            tab = live.get(name)
            check(tab and tab.get("sheetId", 0) == gid and tab.get("sheetType") == "GRID",
                  "対象タブの名前・ID・種類が一致しません．", "target_changed")
            grid = tab["gridProperties"]
            sizes[name] = grid["rowCount"], grid["columnCount"]
    check(len(set(ids.values())) == len(ids))
    batch = Batch()
    touched, structural, written = set(), set(), set()
    append_only = {}
    allocated = {s.get("sheetId", 0) for s in live.values()} | set(ids.values())
    for index, item in enumerate(changes, 1):
        try:
            check(isinstance(item, dict))
            op, name = item["op"], item["sheet"]
            desc, keys = OPERATIONS[op]
            if "group" in item:
                check(label(item["group"]), "承認グループ名を確認してください．")
            check(set(item) - {"group"} == {"op", "sheet", *keys.split()}, "必須項目の欠落または未知の項目があります．")
            title(name)
            if op == "add":
                check(name.casefold() not in names, "同名のタブがあります．")
                names.add(name.casefold())
                gid = allocations[name] if name in allocations else secrets.randbelow(2**31 - 1) + 1
                check(gid not in allocated, "新規タブのIDが重複しました．")
                allocated.add(gid)
                ids[name] = gid
                rows, cols = item["rows"], item["cols"]
                check(type(rows) is int and rows > 0 and integer(cols, 1, 18278))
                check(rows * cols <= LOCAL_TAB_CELLS, "新規タブがローカルの安全上限（1,000万セル）を超えます．")
                sizes[name] = rows, cols
            check(name in ids, "既存タブのID指定または新規タブの追加が必要です．")
            gid = ids[name]
            check(append_only.setdefault(name, op == "append") == (op == "append"),
                  "追記は同じタブの他の操作と分けてください．")
            if batch.gid is None and op != "delete":
                batch.gid = gid
            # Coordinates of an existing sheet must still refer to its reviewed state.
            check(name not in structural, "位置や名前が変わる操作はタブごとに分けてください．")
            if op in ("insert", "remove", "move", "sort", "delete", "rename"):
                check(name not in touched and name in tabs, "構造変更は対象タブの単独操作にしてください．")
                structural.add(name)
            touched.add(name)
            options = {k: item[k] for k in keys.split()}
            op_ids = getattr(plan, "_op_ids", None)
            number = op_ids[index - 1] + 1 if op_ids else index
            line = f"{number}．{desc}　{show(name)}"
            if "range" in item:
                grid = area(gid, item["range"], sizes[name])
                line += "  " + options.pop("range")
            if op in ("write", "append"):
                options.pop("values")
            if options:
                line += "　" + describe_options(options)
            batch.lines.append(line)
            if op in ("delete", "remove", "unname"):
                if op == "delete" and meta:
                    line += f"　{sizes[name][0]} 行 × {sizes[name][1]} 列"
                    batch.lines[-1] = line
                batch.deletions.append(line)
            if op in ("delete", "remove") and meta:
                batch.removals.append((index, name, sizes[name], item))
            if op == "add":
                request = {"addSheet": {"properties": dict(sheetId=gid, title=name,
                           gridProperties=dict(rowCount=rows, columnCount=cols))}}
            elif op == "rename":
                title(item["title"])
                check(item["title"].casefold() not in names)
                names.add(item["title"].casefold())
                request = {"updateSheetProperties": {"properties": dict(sheetId=gid, title=item["title"]), "fields": "title"}}
            elif op == "delete":
                request = {"deleteSheet": {"sheetId": gid}}
            elif op in ("insert", "remove", "move"):
                axis, start, count = item["axis"], item["start"], item["count"]
                check(axis in ("ROWS", "COLUMNS") and integer(start) and integer(count))
                size = sizes[name][axis == "COLUMNS"]
                end = start + count - 1
                check(start <= size + 1 if op == "insert" else end <= size)
                dim = dict(sheetId=gid, dimension=axis, startIndex=start-1, endIndex=end)
                unit = "行" if axis == "ROWS" else "列"
                span = f"{start}～{end} {unit}目（{count} {unit}分）"
                batch.lines[-1] += span
                if op == "remove":
                    batch.deletions[-1] += span
                if op == "insert" and start == size + 1:
                    request = {"appendDimension": dict(sheetId=gid, dimension=axis, length=count)}
                elif op == "insert":
                    request = {"insertDimension": {"range": dim, "inheritFromBefore": False}}
                elif op == "remove":
                    check(count < size)
                    request = {"deleteDimension": {"range": dim}}
                else:
                    before = item["before"]
                    check(integer(before, 1, size+1) and not start <= before <= end + 1)
                    request = {"moveDimension": dict(source=dim, destinationIndex=before-1)}
            elif op == "append":
                values = item["values"]
                check(isinstance(values, list) and values and isinstance(values[0], list) and values[0])
                check(len(values[0]) <= sizes[name][1], "追記する列数がタブの幅を超えています．")
                rows = []
                for row in values:
                    check(isinstance(row, list) and len(row) == len(values[0]))
                    check(all(v is not None and not isinstance(v, dict) for v in row),
                          "追記には文字列・数値・真偽値だけを指定してください．")
                    rows.append({"values": [{"userEnteredValue": entered(v)} for v in row]})
                batch.lines[-1] += f"　A列から {len(rows)} 行（行位置は適用時に決定）\n" + "\n".join("    " + show(row) for row in values)
                request = {"appendCells": {"sheetId": gid, "rows": rows, "fields": "userEnteredValue"}}
            elif op == "write":
                values = item["values"]
                y, x = grid["startRowIndex"], grid["startColumnIndex"]
                check(isinstance(values, list) and len(values) == grid["endRowIndex"] - y)
                data = []
                for r, row in enumerate(values, y):
                    check(isinstance(row, list) and len(row) == grid["endColumnIndex"] - x)
                    cells = []
                    for c, value in enumerate(row, x):
                        check((gid, r, c) not in written, "同じセルへの入力が重複しています．")
                        written.add((gid, r, c))
                        v = entered(value)
                        batch.formulas |= "formulaValue" in v
                        cells.append({"userEnteredValue": v} if v else {})
                        if value is None and meta is None:
                            batch.deletions.append(f"{show(name)} {cell(r+1,c+1)} の値を消去")
                    data.append({"values": cells})
                request = {"updateCells": {"range": grid, "rows": data, "fields": "userEnteredValue"}}
                batch.writes.append((index, name, grid, data, item["range"]))
            elif op == "sort":
                order = item["order"]
                check(order in ("ASCENDING", "DESCENDING") and re.fullmatch("[A-Z]{1,3}", item["column"]))
                col = column_number(item["column"]) - 1
                check(grid["startColumnIndex"] <= col < grid["endColumnIndex"])
                request = {"sortRange": {"range": grid, "sortSpecs": [dict(dimensionIndex=col, sortOrder=order)]}}
            elif op == "format":
                fmt, fields = style(item["style"])
                request = {"repeatCell": {"range": grid, "cell": {"userEnteredFormat": fmt}, "fields": fields}}
            elif op == "conditional":
                fmt, _ = style(item["style"], True)
                formula = entered({"formula": item["formula"]})["formulaValue"]
                batch.formulas = True
                rule = {"ranges": [grid], "booleanRule": {"condition": {
                    "type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": formula}]}, "format": fmt}}
                request = {"addConditionalFormatRule": {"rule": rule, "index": 0}}
            elif op == "validation":
                choices = item["choices"]
                check(isinstance(choices, list) and choices and all(label(v) and not v.startswith("=") for v in choices))
                condition = dict(type="ONE_OF_LIST", values=[dict(userEnteredValue=v) for v in choices])
                request = {"setDataValidation": {"range": grid, "rule": dict(condition=condition, strict=True, showCustomUi=True)}}
            elif op == "pivot":
                source = item["source"]
                check(name not in tabs and source in tabs and source not in structural,
                      "ピボットの出力先には新規タブ，元データには既存のタブを指定してください．")
                touched.add(source)
                check(not append_only.setdefault(source, False), "追記は同じタブを参照する操作と分けてください．")
                check(isinstance(item["groups"], list) and isinstance(item["metrics"], list)
                      and all(isinstance(m, list) for m in item["metrics"]))
                pivot = Plan(plan.spreadsheet_id, ids[source], source, item["area"], name,
                             plan.purpose, tuple(item["groups"]), tuple(map(tuple, item["metrics"])))
                _, top, right, bottom = pivot.bounds
                check((bottom or top + 1) <= sizes[source][0] and right <= sizes[source][1])
                check((gid, 0, 0) not in written)
                written.add((gid, 0, 0))
                request = pivot.batch(gid)["requests"][1]
            elif op == "chart":
                check(":" not in item["anchor"])
                anchor = area(gid, item["anchor"], sizes[name])
                request = {"addChart": chart(grid, item["kind"], item["title"], anchor)}
            else:
                check(label(item["name"], 250))
                if op == "name":
                    check(valid_range_name(item["name"]), "名前付き範囲の名前を確認してください．")
                if op != "name":
                    check(label(item["id"], 256))
                    if meta:
                        old = next((n for n in meta.get("namedRanges", []) if n["namedRangeId"] == item["id"]), None)
                        check(old and old["name"] == item["name"] and old["range"].get("sheetId", 0) == gid,
                              "名前付き範囲のID・名前・タブが一致しません．", "target_changed")
                        batch.lines[-1] += "\n    変更前　" + show(old["range"])
                if op == "unname":
                    request = {"deleteNamedRange": {"namedRangeId": item["id"]}}
                elif op == "name":
                    request = {"addNamedRange": {"namedRange": dict(name=item["name"], range=grid)}}
                else:
                    request = {"updateNamedRange": {"namedRange": dict(namedRangeId=item["id"], range=grid), "fields": "range"}}
            batch.requests.append(request)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            text = str(exc) if isinstance(exc, ReviewError) else "変更の種類と指定値を確認してください．"
            raise ReviewError(f"{index} 件目　{text}", reason=getattr(exc, "reason", "request_invalid")) from None
    named_changes = [item for item in changes if item["op"] in ("name", "redefine", "unname")]
    if named_changes:
        from spsheet_get.formula import normalized_name

        names = {normalized_name(item["name"]) for item in named_changes}
        ids = [item["id"] for item in named_changes if "id" in item]
        check(len(names) == len(named_changes) and len(set(ids)) == len(ids),
              "同じ名前付き範囲を複数回変更する案は分けてください．")
        named_changes = [item for item in named_changes if item["op"] != "name"]
    if named_changes and batch.formulas:
        from spsheet_get.formula import analyze, bind, roles

        changed_names = {normalized_name(item["name"]) for item in named_changes}
        referenced_names = set()
        uncertain = False
        for item in changes:
            expressions = ([item["formula"]] if "formula" in item else
                           [value["formula"] for row in item.get("values", [])
                            for value in row if isinstance(value, dict)])
            for expression in expressions:
                analysis = analyze(expression, decimal_comma=None)
                uncertain |= bool(analysis.warnings)
                if any(token.upper() == "INDIRECT" for token, _ in analysis.calls):
                    uncertain |= "INDIRECT" in bind(expression, _analysis=analysis).dynamic_references
                for token, role, _ in roles(analysis):
                    if role in ("name", "function", "unknown"):
                        referenced_names.add(normalized_name(token))
        check(not uncertain and not changed_names & referenced_names,
              "名前付き範囲の変更と数式入力が競合するため，別の変更案に分けてください．")
    # The initial catalog cannot bind references across a tab removal or rename.
    check(not batch.formulas or not any(i["op"] in ("delete", "rename") for i in changes),
          "タブの削除・改名と数式の入力は別の変更案に分け，変更後の参照を確認してください．")
    check(not meta or len(live) + sum(i["op"] == "add" for i in changes)
          > sum(i["op"] == "delete" for i in changes), "すべてのタブは削除できません．")
    if meta is None:
        # Existing cells can be unchanged. Limit input separately from the final sparse payload.
        check(len(show({"changes": changes}).encode()) <= LIMIT, "変更案が 2,000,000 B を超えています．")
        if not any(name in tabs for _, name, *_ in batch.writes):
            check_batch_budget(batch)
    return batch


@dataclass(frozen=True)
class ChangePlan:
    spreadsheet_id: str
    purpose: str
    tabs: dict
    changes: list

    def __post_init__(self):
        check(isinstance(self.spreadsheet_id, str) and ID.fullmatch(self.spreadsheet_id)
              and len(self.spreadsheet_id) <= 200 and label(self.purpose, 300))
        compile_changes(self)

    def save(self, path):
        data = show(asdict(self)).encode("utf-8")
        check(len(data) <= LIMIT, "変更案が大きすぎます．")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as f:
            f.write(data)

    def summary(self):
        return describe(self, compile_changes(self))


LIMIT = 2_000_000
MAX_REQUESTS = 2_000


def check_batch_budget(batch):
    check(len(batch.requests) <= MAX_REQUESTS, "一括変更の操作数が安全な上限を超えています．分割して提案してください．")
    body = bytearray(b'{"requests":[')
    too_large = "一括変更が 2,000,000 B を超えています．分割して提案してください．"

    def add(chunk):
        check(len(body) + len(chunk) + 2 <= LIMIT, too_large)
        body.extend(chunk)

    for index, request in enumerate(batch.requests):
        if index:
            add(b",")
        update = request.get("updateCells") or request.get("appendCells")
        rows = update["rows"] if update else ()
        cells = sum(len(row["values"]) for row in rows)
        check(len(body) + 3 * cells <= LIMIT, too_large)
        if cells <= 2000 or len(request) != 1:
            add(canonical(request))
            continue
        # Large writes are rectangular. Stream only the rows in bounded chunks;
        # all other fields keep canonical key order, including ranges or starts.
        kind, = request
        add(b"{" + canonical(kind) + b":{")
        for i, (key, value) in enumerate(sorted(update.items())):
            add((b"," if i else b"") + canonical(key) + b":")
            if key != "rows":
                add(canonical(value))
                continue
            add(b"[")
            step = max(1, 2000 // max(1, len(rows[0]["values"])))
            for start in range(0, len(rows), step):
                if start:
                    add(b",")
                add(canonical(rows[start:start + step])[1:-1])
            add(b"]")
        add(b"}}")
    body.extend(b"]}")
    return bytes(body)


def unique(pairs):
    obj = dict(pairs)
    check(len(obj) == len(pairs), "同じ項目が複数回指定されています．")
    return obj


def load_plan(path):
    with path.open("rb") as f:
        raw = f.read(LIMIT+1)
    return parse_plan(raw)


def plan_from_obj(obj):
    check(isinstance(obj, dict))
    try:
        if "edits" in obj:
            from .gas import GasPlan
            return GasPlan(**obj)
        return ChangePlan(**obj) if "changes" in obj else Plan.from_dict(obj)
    except (TypeError, RecursionError):
        raise ReviewError("提案ファイルの形式を確認してください．", reason="request_invalid") from None


def parse_plan(raw):
    check(len(raw) <= LIMIT, "提案ファイルが大きすぎます．")
    try:
        obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
        return plan_from_obj(obj)
    except (TypeError, UnicodeError, RecursionError, json.JSONDecodeError):
        raise ReviewError("提案ファイルの形式を確認してください．", reason="request_invalid") from None


def display(v):
    if not v:
        return "空白"
    if "formulaValue" in v:
        return "数式 " + show(v["formulaValue"])
    return show(next(iter(v.values())))


class ReviewRow(NamedTuple):
    text: str
    tag: str = ""
    operation: str = ""
    op_id: int | None = None
    role: str = "note"


def describe(plan, batch, previous=None, removed=()):
    return "\n".join(row.text for row in review_rows(plan, batch, previous, removed))


def review_rows(plan, batch, previous=None, removed=()):
    yield ReviewRow(f"目的　{plan.purpose}", "heading")
    yield ReviewRow(f"対象ID　{plan.spreadsheet_id}", "heading")
    details = {}
    overwritten = 0
    for number, name, grid, rows, _ in batch.writes:
        notes = []
        for y, row in enumerate(rows, grid["startRowIndex"]):
            for x, entry in enumerate(row["values"], grid["startColumnIndex"]):
                new = entry.get("userEnteredValue", {})
                prefix = ""
                old = {}
                if name in plan.tabs and previous is not None:
                    old = previous.get((grid["sheetId"], y, x), {}).get("userEnteredValue", {})
                    if old == new:
                        continue
                    if old:
                        overwritten += 1
                    prefix = display(old) + " → "
                risk = "danger" if not new else "warn" if old or "formulaValue" in new else ""
                after = display(new) if new else "消去（空白）"
                notes.append((f"    {cell(y+1, x+1)}　{prefix}{after}", risk))
        details[number] = notes or [("    値の変更なし", "")]
    if batch.rich:
        yield ReviewRow("部分書式やリンク，スマートチップが失われる可能性があります．", "warn")
        for ref in batch.rich:
            yield ReviewRow("    " + ref, "warn")
    counts = {number: count for number, count, _ in removed}
    if batch.removals:
        yield ReviewRow("通常書式や他のセル・ファイルからの参照は未確認です．削除すると書式や参照先が失われる場合があります．", "danger")
    for number, name, _, _ in batch.removals:
        gid = plan.tabs[name]
        notes = []
        for (sheet_id, y, x), data in sorted(previous.items()):
            if sheet_id == gid and len(notes) < SHOWN_REMOVED:
                value = display(data.get("userEnteredValue"))
                note = "　メモ " + show(data["note"]) if "note" in data else ""
                notes.append(f"    {cell(y+1, x+1)}　{value}{note}")
        omitted = counts.get(number, len(notes)) - len(notes)
        if omitted:
            notes.append(f"    ほか {omitted} セル")
        details[number] = [(line, "danger") for line in notes or ["    入力値・数式・メモなし"]]
    if overwritten:
        yield ReviewRow(f"既存の値・数式を変更　{overwritten} セル", "warn")
    if batch.deletions:
        yield ReviewRow(f"削除・消去　{len(batch.deletions)} 件", "danger")
    if batch.formulas:
        yield ReviewRow("数式を含みます．外部通信や他のタブへの参照を確認してください．", "warn")
    op_ids = getattr(plan, "_op_ids", range(len(plan.changes)))
    # One line block per operation: details can never shift the next operation's ID.
    for number, (line, item, op_id) in enumerate(zip(batch.lines, plan.changes, op_ids, strict=True), 1):
        operation, *extra = line.split("\n")
        tag = "danger" if destructive(item) else ""
        yield ReviewRow(operation, tag or "heading", operation, op_id, "operation")
        for text in extra:
            yield ReviewRow(text, tag, operation, op_id, "detail")
        for text, risk in details.get(number, ()):
            yield ReviewRow(text, risk or tag, operation, op_id, "detail")


class Reviewed(NamedTuple):
    """Snapshot of the spreadsheet at review time, for both ChangePlan and Plan."""
    title: str
    meta: Any
    previous: dict | None = None
    batch: Any = None
    # (removal number, non-empty cells, SHA-256 of every non-empty cell) for each deleted range
    removed: tuple = ()
    ticket: Any = None


RANGE_CELLS = 50_000
REQUEST_CELLS = 200_000
SHOWN_REMOVED = 200
# Local GET budget. Reserve space for the endpoint, spreadsheet ID, fields and other parameters.
RANGE_QUERY_BYTES = 12_000

_CATALOG = "spreadsheetId,properties(title),namedRanges(namedRangeId,name,range),"
_TAB = "properties(sheetId,title,sheetType,gridProperties(rowCount,columnCount))"
FIELDS = _CATALOG + f"sheets({_TAB})"
REMOVAL_FIELDS = (_CATALOG + "commentsViewMode,"
                  f"sheets({_TAB},merges,conditionalFormats,filterViews,protectedRanges,basicFilter,"
                  "charts,bandedRanges,tables,slicers,drawings,embeddedImages,commentAnchors,"
                  "rowGroups,columnGroups,developerMetadata)")
_GRID = ("startRow,startColumn,rowData(values(userEnteredValue,textFormatRuns,chipRuns,"
         "note,dataValidation,pivotTable,dataSourceTable))")
GRID_FIELDS = f"spreadsheetId,sheets(properties(sheetId,title,sheetType),data({_GRID}))"
REMOVAL_GRID_FIELDS = (f"spreadsheetId,commentsViewMode,sheets(properties(sheetId,title,sheetType),commentAnchors,data({_GRID},"
                       "rowMetadata(developerMetadata(metadataId)),columnMetadata(developerMetadata(metadataId))))")
INCLUDED = "COMMENTS_VIEW_MODE_INCLUDED"


def observe(http, spreadsheet_id, *, removing=False, ranges=None):
    """Bind the projection and comment permission check to one spreadsheets.get call."""
    if ranges is None:
        params = {"fields": REMOVAL_FIELDS if removing else FIELDS}
    else:
        params = {"fields": REMOVAL_GRID_FIELDS if removing else GRID_FIELDS, "ranges": ranges}
    if removing:
        params["commentsViewMode"] = INCLUDED
    result = http.fetch_sheet_metadata(spreadsheet_id, params=params)
    try:
        sheets = metadata_sheets(result, spreadsheet_id)
    except ValueError:
        raise ReviewError("対象ファイルとタブを確認できません．変更を適用しません．", reason="target_changed") from None
    check(sheets, "対象タブを確認できません．変更を適用しません．", "target_changed")
    if removing:
        check(result.get("commentsViewMode") == INCLUDED,
              "コメントを含む削除対象を確認できません．変更を適用しません．", "manual_review_required")
    for sheet in result["sheets"]:
        props = sheet["properties"]
        # A missing zero-valued ID can be normalized only after checking the book,
        # unique IDs/titles and positive grid evidence. Callers still bind ID + title.
        if ranges is not None or "sheetId" not in props:
            check(props.get("sheetType") == "GRID", "対象タブの種類を確認できません．", "target_changed")
    return result | {"sheets": sheets}


def snapshot(http, plan, *, allocations=None):
    removing = any(item["op"] in ("delete", "remove") for item in plan.changes)
    meta = observe(http, plan.spreadsheet_id, removing=removing)
    batch = compile_changes(plan, meta, allocations=allocations)
    validate_destructive_structure(meta, batch)
    previous = {}
    # (tab, A1, (first row, first column) as 0-based, cell count, removal number or None)
    ranges = []
    def bands(name, top, left, bottom, right, number, original=None):
        width = right - left + 1
        step = max(1, RANGE_CELLS // width)
        for first in range(top, bottom + 1, step):
            last = min(bottom, first + step - 1)
            a1 = original if original and first == top and last == bottom else (
                cell(first, left) + ":" + cell(last, right))
            ranges.append((name, a1, (first - 1, left - 1), (last - first + 1) * width, number, width))

    for _, name, grid, _, a1 in batch.writes:
        if name in plan.tabs:
            bands(name, grid["startRowIndex"] + 1, grid["startColumnIndex"] + 1,
                  grid["endRowIndex"], grid["endColumnIndex"], None, a1)
    for number, name, (height, width), item in batch.removals:
        top, left, bottom, right = 1, 1, height, width
        if item["op"] == "remove":
            start = item["start"]
            end = start + item["count"] - 1
            if item["axis"] == "ROWS":
                top, bottom = start, end
            else:
                left, right = start, end
        bands(name, top, left, bottom, right, number)
    removed = {number: [0, {}] for number, *_ in batch.removals}
    dimensions = {number: (("rowMetadata", "columnMetadata") if item["op"] == "delete" else
                           ("rowMetadata",) if item["axis"] == "ROWS" else ("columnMetadata",))
                  for number, _, _, item in batch.removals}
    start = 0
    while start < len(ranges):
        end, cells, query_bytes = start, 0, 0
        requested = []
        while end < len(ranges) and end - start < 30 and (end == start or cells + ranges[end][3] <= REQUEST_CELLS):
            name, a1 = ranges[end][:2]
            address = "'" + name.replace("'", "''") + "'!" + a1
            query_bytes += len("&ranges=") + len(quote_plus(address))
            if requested and query_bytes > RANGE_QUERY_BYTES:
                break
            requested.append(address)
            cells += ranges[end][3]
            end += 1
        chunk = ranges[start:end]
        start = end
        removed_tabs = {r[0] for r in chunk if r[4] is not None}
        result = observe(http, plan.spreadsheet_id, removing=bool(removed_tabs), ranges=requested)
        expected = {name for name, *_ in chunk}
        check({sheet["properties"]["title"] for sheet in result["sheets"]} == expected,
              "入力対象をすべて確認できませんでした．", "target_changed")
        for sheet in result["sheets"]:
            props = sheet["properties"]
            gid = plan.tabs[props["title"]]
            check(props["sheetId"] == gid, "確認中にタブが変わりました．", "target_changed")
            # A ranged GET returns only anchors in the requested ranges. A removal is
            # exclusive on its tab, so even newly added anchors here must stop dispatch.
            if props["title"] in removed_tabs:
                check(sheet.get("commentAnchors", []) == [],
                      "削除範囲のコメントを確認してください．変更を適用しません．", "manual_review_required")
            owners = {pos: (number, size // width, width)
                      for name, _, pos, size, number, width in chunk if name == props["title"]}
            starts = [(b.get("startRow", 0), b.get("startColumn", 0)) for b in sheet.get("data", [])]
            check(sorted(starts) == sorted(owners), "対象範囲の取得が不完全です．変更は適用しません．", "target_changed")
            for block in sorted(sheet["data"], key=lambda b: (b.get("startRow", 0), b.get("startColumn", 0))):
                origin = (block.get("startRow", 0), block.get("startColumn", 0))
                number, height, width = owners[origin]
                if number is not None:
                    for key in dimensions[number]:
                        check(all(d.get("developerMetadata", []) == [] for d in block.get(key, [])),
                              "削除対象の行・列に開発者メタデータがあります．手動で確認してください．", "manual_review_required")
                check(all(type(v) is int for v in origin) and isinstance(block.get("rowData", []), list)
                      and len(block.get("rowData", [])) <= height,
                      "対象範囲外の行が返されました．変更は適用しません．", "target_changed")
                digest = hashlib.sha256() if number is not None else None
                for y, row in enumerate(block.get("rowData", []), origin[0]):
                    check(isinstance(row.get("values", []), list) and len(row.get("values", [])) <= width,
                          "対象範囲外の列が返されました．変更は適用しません．", "target_changed")
                    for x, value in enumerate(row.get("values", []), origin[1]):
                        check(isinstance(value, dict), "対象セルの内容を確認できません．変更は適用しません．", "target_changed")
                        if not value:
                            continue
                        if number is not None and any(key in value for key in ("pivotTable", "dataSourceTable")):
                            raise ReviewError("削除範囲にピボットまたはデータソース表があります．構成を確認できる手動経路を使ってください．", reason="manual_review_required")
                        if number is not None and "dataValidation" in value:
                            raise ReviewError("削除範囲に入力規則があります．構成を確認できる手動経路を使ってください．", reason="manual_review_required")
                        if number is None:
                            previous[gid, y, x] = value
                            continue
                        digest.update(canonical([y, x, value]) + b"\n")
                        removed[number][0] += 1
                        if removed[number][0] <= SHOWN_REMOVED:
                            # Only these cells are kept for display; the digest covers the rest.
                            previous[gid, y, x] = value
                if digest is not None:
                    removed[number][1][origin] = digest.hexdigest()
    omit_unchanged(plan, batch, previous)
    summary = tuple((number, count, hashlib.sha256("\n".join(
        f"{row},{col}:{value}" for (row, col), value in sorted(parts.items())).encode()).hexdigest())
        for number, (count, parts) in sorted(removed.items()))
    return Reviewed(meta["properties"]["title"], meta, previous, batch, summary)


def _intersects(a, b, gid, size):
    if not isinstance(a, dict):
        raise ReviewError("構成物の影響範囲を判定できません．手動で確認してください．", reason="manual_review_required")
    observed_gid = a.get("sheetId", gid)
    if isinstance(observed_gid, bool) or not isinstance(observed_gid, int):
        raise ReviewError("構成物の対象タブを判定できません．手動で確認してください．", reason="manual_review_required")
    if observed_gid != gid:
        return False
    top = a.get("startRowIndex", 0)
    left = a.get("startColumnIndex", 0)
    bottom = a.get("endRowIndex", size[0])
    right = a.get("endColumnIndex", size[1])
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0
           for value in (top, left, bottom, right)) or bottom < top or right < left:
        raise ReviewError("構成物の影響範囲を判定できません．手動で確認してください．", reason="manual_review_required")
    return (top < b["endRowIndex"] and b["startRowIndex"] < bottom
            and left < b["endColumnIndex"] and b["startColumnIndex"] < right)


def _anchor_range(item, gid):
    anchor = item.get("position", {}).get("overlayPosition", {}).get("anchorCell")
    if not isinstance(anchor, dict):
        return None
    return {"sheetId": anchor.get("sheetId", gid),
            "startRowIndex": anchor.get("rowIndex", 0), "endRowIndex": anchor.get("rowIndex", 0) + 1,
            "startColumnIndex": anchor.get("columnIndex", 0), "endColumnIndex": anchor.get("columnIndex", 0) + 1}


def _chart_sources(value):
    """All chart types represent grid inputs as ChartData.sourceRange.sources."""
    if isinstance(value, list):
        for member in value:
            yield from _chart_sources(member)
    elif isinstance(value, dict):
        for key, child in value.items():
            if key == "sourceRange":
                sources = child.get("sources") if isinstance(child, dict) else None
                check(isinstance(sources, list) and sources, "グラフの参照範囲を判定できません．", "manual_review_required")
                yield from sources
            else:
                yield from _chart_sources(child)


def _referenced_ranges(meta):
    """Object location and data source are independent, including across tabs."""
    for named in meta.get("namedRanges", []):
        yield "名前付き範囲", named.get("range")
    for sheet in meta["sheets"]:
        for slicer in sheet.get("slicers", []):
            yield "スライサーの参照範囲", slicer.get("spec", {}).get("dataRange")
        for chart in sheet.get("charts", []):
            spec = chart.get("spec", {})
            sources = list(_chart_sources(spec))
            check(sources or "dataSourceChartProperties" in spec, "グラフの参照範囲を判定できません．", "manual_review_required")
            for source in sources:
                yield "グラフの参照範囲", source


def validate_destructive_structure(meta, batch):
    """Block cell removals that could discard or change unreviewed sheet structures."""
    if not batch.removals:
        return
    arrays = ("merges", "conditionalFormats", "filterViews", "protectedRanges", "charts",
              "bandedRanges", "tables", "slicers", "drawings", "embeddedImages",
              "commentAnchors", "rowGroups", "columnGroups", "developerMetadata")
    references = {}
    for label, area in _referenced_ranges(meta):
        check(isinstance(area, dict) and integer(area.get("sheetId", 0), 0, 2**31 - 1),
              f"{label}の影響範囲を判定できません．手動で確認してください．", "manual_review_required")
        references.setdefault(area.get("sheetId", 0), []).append((label, area))
    for number, name, (height, width), item in batch.removals:
        sheet = next((s for s in meta["sheets"] if s["properties"]["title"] == name), None)
        check(sheet is not None and all(isinstance(sheet.get(key, []), list) for key in arrays),
              "削除対象の構成を取得できませんでした．", "manual_review_required")
        sheet_id = sheet["properties"].get("sheetId", 0)
        whole_sheet = item["op"] == "delete"
        if whole_sheet:
            if any(sheet.get(key) for key in arrays) or "basicFilter" in sheet:
                raise ReviewError(f"{number} 件目　タブに書式・保護・グラフ等の構成物があります．内容を確認できる手動経路を使ってください．", reason="manual_review_required")
        if item["op"] == "remove":
            if sheet.get("developerMetadata"):
                raise ReviewError(f"{number} 件目　削除対象タブの開発者メタデータがあります．影響を確認できる手動経路を使ってください．", reason="manual_review_required")
            start, end = item["start"] - 1, item["start"] - 1 + item["count"]
            affected = ({"sheetId": sheet_id, "startRowIndex": start, "endRowIndex": end,
                         "startColumnIndex": 0, "endColumnIndex": width} if item["axis"] == "ROWS" else
                        {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": height,
                         "startColumnIndex": start, "endColumnIndex": end})
            structures = []
            structures.extend(("結合範囲", r) for r in sheet.get("merges", []))
            for rule in sheet.get("conditionalFormats", []):
                check(rule.get("ranges"), "条件付き書式の影響範囲を判定できません．", "manual_review_required")
                structures.extend(("条件付き書式", r) for r in rule["ranges"])
            structures.extend(("フィルタ", obj.get("range")) for obj in sheet.get("filterViews", []))
            if "basicFilter" in sheet:
                structures.append(("フィルタ", sheet["basicFilter"].get("range")))
            structures.extend(("保護範囲", obj.get("range")) for obj in sheet.get("protectedRanges", []))
            structures.extend(("バンディング", obj.get("range")) for obj in sheet.get("bandedRanges", []))
            structures.extend(("表", obj.get("range")) for obj in sheet.get("tables", []))
            # DimensionGroup.range is a DimensionRange, not a GridRange.
            group_key, extent = ("rowGroups", height) if item["axis"] == "ROWS" else ("columnGroups", width)
            for group in sheet.get(group_key, []):
                span = group.get("range", {})
                first, last = span.get("startIndex", 0), span.get("endIndex", extent)
                check(span.get("dimension") == item["axis"] and span.get("sheetId", sheet_id) == sheet_id
                      and integer(first, 0, extent) and integer(last, first + 1, extent),
                      "行・列グループの影響範囲を判定できません．", "manual_review_required")
                check(last <= start or end <= first, f"{number} 件目　削除範囲に行・列グループがあります．", "manual_review_required")
            structures.extend(("グラフ", _anchor_range(obj, sheet_id)) for obj in sheet.get("charts", []))
            structures.extend(("スライサー", _anchor_range(obj, sheet_id)) for obj in sheet.get("slicers", []))
            structures.extend(("図形・画像", _anchor_range(obj, sheet_id))
                              for key in ("drawings", "embeddedImages")
                              for obj in sheet.get(key, []))
            structures.extend(("コメント", obj.get("range")) for obj in sheet.get("commentAnchors", []))
            for label, area in structures:
                if area is None:
                    raise ReviewError(f"{number} 件目　{label}の影響範囲を判定できません．手動で確認してください．", reason="manual_review_required")
                if _intersects(area, affected, sheet_id, (height, width)):
                    raise ReviewError(f"{number} 件目　削除範囲に{label}があります．構成を確認できる手動経路を使ってください．", reason="manual_review_required")
        for label, area in references.get(sheet_id, []):
            if whole_sheet or _intersects(area, affected, sheet_id, (height, width)):
                raise ReviewError(f"{number} 件目　削除範囲に{label}があります．先に構成を確認してください．", reason="manual_review_required")


def changed_runs(update, previous, name, batch):
    """Emit exact rectangles. A range with holes would clear the skipped cells."""
    grid = update["range"]
    gid = grid["sheetId"]
    for y, row in enumerate(update["rows"], grid["startRowIndex"]):
        run = []
        for x, entry in enumerate(row["values"], grid["startColumnIndex"]):
            old = previous.get((gid, y, x), {})
            value = entry.get("userEnteredValue", {})
            changed = old.get("userEnteredValue", {}) != value
            if changed:
                if not run:
                    start = x
                run.append(entry)
                batch.overwrites += bool(old.get("userEnteredValue"))
                if old.get("textFormatRuns") or old.get("chipRuns"):
                    batch.rich.append(f"{show(name)}!{cell(y+1, x+1)}")
                if not value:
                    batch.deletions.append(f"{show(name)}!{cell(y+1, x+1)} の値を消去")
                if "formulaValue" in value:
                    batch.formulas = True
            if run and (x+1 == grid["endColumnIndex"] or not changed):
                yield {"updateCells": {
                    "range": dict(sheetId=gid, startRowIndex=y, endRowIndex=y+1,
                                  startColumnIndex=start, endColumnIndex=start+len(run)),
                    "rows": [{"values": run}], "fields": "userEnteredValue",
                }}
                run = []


def omit_unchanged(plan, batch, previous):
    requests = []
    batch.formulas = False
    for item, request in zip(plan.changes, batch.requests, strict=True):
        if item["op"] == "write":
            update = request["updateCells"]
            if item["sheet"] in plan.tabs:
                active = {}
                current_row = None
                for part in changed_runs(update, previous, item["sheet"], batch):
                    current = part["updateCells"]
                    bounds = current["range"]
                    row = bounds["startRowIndex"]
                    if row != current_row:
                        previous_row = active if current_row == row - 1 else {}
                        current_row, active = row, {}
                    key = bounds["startColumnIndex"], bounds["endColumnIndex"]
                    if key in previous_row:
                        rectangle = previous_row[key]
                        rectangle["range"]["endRowIndex"] = row + 1
                        rectangle["rows"].extend(current["rows"])
                    else:
                        check(len(requests) < MAX_REQUESTS, "一括変更の操作数が安全な上限を超えています．分割して提案してください．")
                        requests.append(part)
                        rectangle = current
                    active[key] = rectangle
                continue
            batch.formulas |= any("formulaValue" in v.get("userEnteredValue", {})
                                  for row in update["rows"] for v in row["values"])
        elif item["op"] == "conditional":
            batch.formulas = True
        requests.append(request)
    batch.requests = requests
    batch.payload = check_batch_budget(batch)


def destructive(item):
    return item["op"] in ("delete", "remove", "unname") or (
        item["op"] == "write" and any(None in row for row in item["values"])
    )


def approval_groups(plan):
    """Keep a tab, explicit groups and direct dependencies together, in proposal order."""
    changes = plan.changes
    roots = list(range(len(changes)))

    def root(i):
        while i != roots[i]:
            i = roots[i]
        return i

    owners = {}
    pivot_sources = {item["source"] for item in changes if item["op"] == "pivot"}
    for i, item in enumerate(changes):
        keys = []
        if "group" not in item or item["sheet"] not in plan.tabs or item["sheet"] in pivot_sources:
            keys.append(("sheet", item["sheet"]))
        if item["op"] in ("redefine", "unname"):
            keys.append(("range", item["id"]))
        if "group" in item:
            keys.append(("group", item["group"]))
        if item["op"] == "pivot":
            keys.append(("sheet", item["source"]))
        for key in keys:
            roots[root(i)] = root(owners.setdefault(key, i))

    # A string literal is not a dependency. Unknown calls can construct a reference.
    definitions = [(i, item) for i, item in enumerate(changes)
                   if item["op"] in ("add", "rename", "name", "redefine")]
    if definitions:
        from spsheet_get.formula import analyze, normalized_name, roles

        refs = {}
        for index, item in definitions:
            kind = "sheet" if item["op"] in ("add", "rename") else "name"
            name = item.get("title", item["sheet"]) if kind == "sheet" else item["name"]
            refs.setdefault((kind, normalized_name(name)), []).append(index)
        for i, item in enumerate(changes):
            expressions = [item["formula"]] if "formula" in item else []
            expressions.extend(v["formula"] for row in item.get("values", []) for v in row if isinstance(v, dict))
            for expression in expressions:
                analysis = analyze(expression, decimal_comma=None)
                uncertain = bool(analysis.warnings)
                for token, role, key in roles(analysis):
                    if role in ("function", "unknown") or token.upper() in ("INDIRECT", "OFFSET"):
                        uncertain = True
                    if token.type in ("COL", "COL_START") and role != "variable":
                        role, key = "name", str(token)
                    if role in ("name", "sheet"):
                        for index in refs.get((role, normalized_name(key)), ()):
                            roots[root(i)] = root(index)
                if uncertain:
                    for index, _ in definitions:
                        roots[root(i)] = root(index)
                    break

    groups = {}
    for i in range(len(changes)):
        groups.setdefault(root(i), []).append(i)
    return list(groups.values())


def default_choices(plan, groups):
    """A group with a deletion or clear starts unselected: the person opts in, and it is not read before."""
    return [not any(destructive(plan.changes[i]) for i in group) for group in groups]


def selected_plan(plan, groups, selected):
    check(groups == approval_groups(plan) and all(type(on) is bool for on in selected),
          "選択肢が元の提案と一致しません．")
    indices = {i for group, on in zip(groups, selected, strict=True) if on for i in group}
    changes = [item for i, item in enumerate(plan.changes) if i in indices]
    check(changes, "適用する操作を選んでください．")
    selected_plan = ChangePlan(plan.spreadsheet_id, plan.purpose, dict(plan.tabs), changes)
    ids = getattr(plan, "_op_ids", range(len(plan.changes)))
    object.__setattr__(selected_plan, "_op_ids", tuple(ids[i] for i in sorted(indices)))
    object.__setattr__(selected_plan, "_source_proposal", getattr(plan, "_source_proposal", plan))
    return selected_plan
