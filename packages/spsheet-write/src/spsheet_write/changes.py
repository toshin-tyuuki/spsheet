"""Compile a closed set of human-reviewable operations into one Sheets batch."""
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
import secrets
from typing import Any, NamedTuple

from spsheet_core import ID, cell, column_number
from .plan import Plan, label


class ReviewError(ValueError):
    """Only locally defined messages may be shown to the user."""


class SendRejected(Exception):
    """Sheets answered the batch with a client error, so none of it was applied."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status

    def __str__(self):
        return f"Googleが変更を受け付けませんでした（HTTP {self.status}）．変更は適用されていません．共有権限と対象を確認してください．"


def check(ok, message="変更案の項目または値が不正です．"):
    if not ok:
        raise ReviewError(message)


def integer(n, low=1, high=10_000_000):
    return type(n) is int and low <= n <= high


def title(name):
    check(label(name) and not re.search(r"[:\\/?*\[\]]", name), "タブ名を確認してください．")


def show(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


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


def style(options, conditional=False):
    check(isinstance(options, dict) and options and set(options) <= {"bold", "background", "number"})
    result, fields = {}, []
    if "bold" in options:
        check(type(options["bold"]) is bool)
        result["textFormat"] = {"bold": options["bold"]}
        fields.append("userEnteredFormat.textFormat.bold")
    if "background" in options:
        result["backgroundColorStyle"] = {"rgbColor": color(options["background"])}
        fields.append("userEnteredFormat.backgroundColorStyle")
    if "number" in options:
        check(not conditional and options["number"] in ("NUMBER", "PERCENT", "DATE", "TIME", "CURRENCY", "TEXT"))
        result["numberFormat"] = {"type": options["number"]}
        fields.append("userEnteredFormat.numberFormat")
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
    overwrites: bool = False
    formulas: bool = False
    gid: int | None = None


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


def compile_changes(plan, meta=None):
    tabs, changes = plan.tabs, plan.changes
    check(isinstance(tabs, dict) and isinstance(changes, list) and 1 <= len(changes) <= 500)
    sizes, ids = {}, dict(tabs)
    live = {s["properties"]["title"]: s["properties"] for s in meta["sheets"]} if meta else {}
    names = {k.casefold() for k in live} | {k.casefold() for k in tabs}
    for name, gid in tabs.items():
        title(name)
        check(integer(gid, 0, 2**31-1))
        sizes[name] = (10_000_000, 18278)
        if meta:
            tab = live.get(name)
            check(tab and tab.get("sheetId", 0) == gid and tab.get("sheetType") == "GRID",
                  "対象タブの名前・ID・種類が一致しません．")
            grid = tab["gridProperties"]
            sizes[name] = grid["rowCount"], grid["columnCount"]
    check(len(set(ids.values())) == len(ids))
    batch = Batch()
    touched, structural, written = set(), set(), set()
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
                gid = secrets.randbelow(2**31 - 1) + 1
                check(gid not in allocated, "新規タブのIDが重複しました．")
                allocated.add(gid)
                ids[name] = gid
                rows, cols = item["rows"], item["cols"]
                check(integer(rows) and integer(cols, 1, 18278) and rows * cols <= 10_000_000)
                sizes[name] = rows, cols
            check(name in ids, "既存タブのID指定または新規タブの追加が必要です．")
            gid = ids[name]
            if batch.gid is None and op != "delete":
                batch.gid = gid
            # Coordinates of an existing sheet must still refer to its reviewed state.
            check(name not in structural, "位置や名前が変わる操作はタブごとに分けてください．")
            if op in ("insert", "remove", "move", "sort", "delete", "rename"):
                check(name not in touched and name in tabs, "構造変更は対象タブの単独操作にしてください．")
                structural.add(name)
            touched.add(name)
            options = {k: item[k] for k in keys.split()}
            line = f"{index}．{desc}　{show(name)}"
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
                batch.removals.append((len(batch.lines), name, sizes[name], item))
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
                batch.lines[-1] += f"　A列から {len(rows)} 行\n" + "\n".join("    " + show(row) for row in values)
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
                batch.writes.append((len(batch.lines), name, grid, data, item["range"]))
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
                check(label(item["name"]))
                if op != "name":
                    check(label(item["id"], 256))
                    if meta:
                        old = next((n for n in meta.get("namedRanges", []) if n["namedRangeId"] == item["id"]), None)
                        check(old and old["name"] == item["name"] and old["range"].get("sheetId", 0) == gid,
                              "名前付き範囲のID・名前・タブが一致しません．")
                        batch.lines.append("    変更前　" + show(old["range"]))
                if op == "unname":
                    request = {"deleteNamedRange": {"namedRangeId": item["id"]}}
                elif op == "name":
                    request = {"addNamedRange": {"namedRange": dict(name=item["name"], range=grid)}}
                else:
                    request = {"updateNamedRange": {"namedRange": dict(namedRangeId=item["id"], range=grid), "fields": "range"}}
            batch.requests.append(request)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            reason = str(exc) if isinstance(exc, ReviewError) else "変更の種類と指定値を確認してください．"
            raise ReviewError(f"{index} 件目　{reason}") from None
    check(not meta or len(live) + sum(i["op"] == "add" for i in changes)
          > sum(i["op"] == "delete" for i in changes), "すべてのタブは削除できません．")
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
        data = show(vars(self)).encode("utf-8")
        check(len(data) <= LIMIT, "変更案が大きすぎます．")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as f:
            f.write(data)

    def summary(self):
        return describe(self, compile_changes(self))


LIMIT = 2_000_000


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
        raise ReviewError("提案ファイルの形式を確認してください．") from None


def parse_plan(raw):
    check(len(raw) <= LIMIT, "提案ファイルが大きすぎます．")
    try:
        obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
        return plan_from_obj(obj)
    except (TypeError, UnicodeError, RecursionError, json.JSONDecodeError):
        raise ReviewError("提案ファイルの形式を確認してください．") from None


def display(v):
    if not v:
        return "空白"
    if "formulaValue" in v:
        return "数式 " + show(v["formulaValue"])
    return show(next(iter(v.values())))


def describe(plan, batch, previous=None, removed=()):
    lines = [f"目的　{plan.purpose}", f"対象ID　{plan.spreadsheet_id}", ""]
    details = {}
    overwritten = 0
    for number, name, grid, rows, _ in batch.writes:
        notes = []
        for y, row in enumerate(rows, grid["startRowIndex"]):
            for x, entry in enumerate(row["values"], grid["startColumnIndex"]):
                new = entry.get("userEnteredValue", {})
                prefix = ""
                if name in plan.tabs and previous is not None:
                    old = previous.get((grid["sheetId"], y, x), {}).get("userEnteredValue", {})
                    if old == new:
                        continue
                    if old:
                        overwritten += 1
                    prefix = display(old) + " → "
                notes.append(f"    {cell(y+1, x+1)}　{prefix}{display(new)}")
        details[number] = notes or ["    値の変更なし"]
    if batch.rich:
        lines.append("部分書式やリンク，スマートチップが失われる可能性があります．")
        lines.extend("    " + ref for ref in batch.rich)
    counts = {number: count for number, count, _ in removed}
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
        details[number] = notes or ["    入力値・数式・メモなし"]
    if overwritten:
        lines.append(f"既存の値・数式を変更　{overwritten} セル")
    if batch.deletions:
        lines.append(f"削除・消去　{len(batch.deletions)} 件")
    if batch.formulas:
        lines.append("数式を含みます．外部通信や他のタブへの参照を確認してください．")
    for i, line in enumerate(batch.lines, 1):
        lines.append(line)
        lines.extend(details.get(i, []))
    return "\n".join(lines)


class Reviewed(NamedTuple):
    """Snapshot of the spreadsheet at review time, for both ChangePlan and Plan."""
    title: str
    meta: Any
    previous: dict | None = None
    batch: Any = None
    # (removal number, non-empty cells, SHA-256 of every non-empty cell) for each deleted range
    removed: tuple = ()

    @classmethod
    def from_value(cls, value):
        return value if isinstance(value, cls) else cls(*value)

    def state(self):
        """What must not change between review and send."""
        return self.title, self.meta, self.previous, self.removed


RANGE_CELLS = 50_000
REQUEST_CELLS = 200_000
SHOWN_REMOVED = 200


def snapshot(http, plan, fields):
    meta = http.fetch_sheet_metadata(plan.spreadsheet_id, params={
        "fields": fields + ",namedRanges(namedRangeId,name,range)"})
    batch = compile_changes(plan, meta)
    previous = {}
    # (tab, A1, (first row, first column) as 0-based, cell count, removal number or None)
    ranges = []
    for _, name, grid, _, a1 in batch.writes:
        if name in plan.tabs:
            cells = (grid["endRowIndex"] - grid["startRowIndex"]) * (grid["endColumnIndex"] - grid["startColumnIndex"])
            ranges.append((name, a1, (grid["startRowIndex"], grid["startColumnIndex"]), cells, None))
    for number, name, (height, width), item in batch.removals:
        top, left, bottom, right = 1, 1, height, width
        if item["op"] == "remove":
            start = item["start"]
            end = start + item["count"] - 1
            if item["axis"] == "ROWS":
                top, bottom = start, end
            else:
                left, right = start, end
        # Row bands keep each response small; every cell of the range is still read and compared.
        span = right - left + 1
        step = max(1, RANGE_CELLS // span)
        for first in range(top, bottom + 1, step):
            last = min(bottom, first + step - 1)
            ranges.append((name, cell(first, left) + ":" + cell(last, right), (first-1, left-1),
                           (last - first + 1) * span, number))
    removed = {number: [0, {}] for number, *_ in batch.removals}
    shown = {number: 0 for number in removed}
    start = 0
    while start < len(ranges):
        end, cells = start, 0
        while end < len(ranges) and end - start < 30 and (end == start or cells + ranges[end][3] <= REQUEST_CELLS):
            cells += ranges[end][3]
            end += 1
        chunk = ranges[start:end]
        start = end
        result = http.fetch_sheet_metadata(plan.spreadsheet_id, params={
            "ranges": ["'" + name.replace("'", "''") + "'!" + a1 for name, a1, *_ in chunk],
            "fields": "sheets(properties(sheetId,title),data(startRow,startColumn,rowData(values(userEnteredValue,textFormatRuns,chipRuns,note))))",
        })
        expected = {name for name, *_ in chunk}
        check({sheet["properties"]["title"] for sheet in result["sheets"]} == expected,
              "入力対象をすべて確認できませんでした．")
        for sheet in result["sheets"]:
            props = sheet["properties"]
            gid = plan.tabs[props["title"]]
            check(props.get("sheetId", 0) == gid, "確認中にタブが変わりました．")
            owners = {pos: number for name, _, pos, _, number in chunk if name == props["title"]}
            starts = [(b.get("startRow", 0), b.get("startColumn", 0)) for b in sheet.get("data", [])]
            check(sorted(starts) == sorted(owners), "対象範囲の取得が不完全です．変更は適用しません．")
            for block in sorted(sheet["data"], key=lambda b: (b.get("startRow", 0), b.get("startColumn", 0))):
                origin = (block.get("startRow", 0), block.get("startColumn", 0))
                number = owners[origin]
                digest = hashlib.sha256() if number is not None else None
                for y, row in enumerate(block.get("rowData", []), origin[0]):
                    for x, value in enumerate(row.get("values", []), origin[1]):
                        if not value:
                            continue
                        if number is None:
                            previous[gid, y, x] = value
                            continue
                        digest.update(json.dumps([y, x, value], sort_keys=True, ensure_ascii=False,
                                                 separators=(",", ":")).encode() + b"\n")
                        removed[number][0] += 1
                        if shown[number] < SHOWN_REMOVED:
                            # Only these cells are kept for display; the digest covers the rest.
                            shown[number] += 1
                            previous[gid, y, x] = value
                if digest is not None:
                    removed[number][1][origin] = digest.hexdigest()
    omit_unchanged(plan, batch, previous)
    summary = tuple((number, count, hashlib.sha256("\n".join(
        f"{row},{col}:{value}" for (row, col), value in sorted(parts.items())).encode()).hexdigest())
        for number, (count, parts) in sorted(removed.items()))
    return Reviewed(meta["properties"]["title"], meta, previous, batch, summary)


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
                batch.overwrites |= bool(old.get("userEnteredValue"))
                ref = f"{show(name)}!{cell(y+1, x+1)}"
                if old.get("textFormatRuns") or old.get("chipRuns"):
                    batch.rich.append(ref)
                if not value:
                    batch.deletions.append(ref + " の値を消去")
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
                last = None
                for part in changed_runs(update, previous, item["sheet"], batch):
                    current = part["updateCells"]
                    bounds = current["range"]
                    if (last and last["range"]["endRowIndex"] == bounds["startRowIndex"]
                            and all(last["range"][k] == bounds[k] for k in ("startColumnIndex", "endColumnIndex"))):
                        last["range"]["endRowIndex"] = bounds["endRowIndex"]
                        last["rows"].extend(current["rows"])
                    else:
                        requests.append(part)
                        last = current
                continue
            batch.formulas |= any("formulaValue" in v.get("userEnteredValue", {})
                                  for row in update["rows"] for v in row["values"])
        elif item["op"] == "conditional":
            batch.formulas = True
        requests.append(request)
    batch.requests = requests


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

    # Join references to names that only exist after another operation.
    refs = {}
    for i, item in enumerate(changes):
        if item["op"] in ("add", "rename"):
            name = item.get("title", item["sheet"]).casefold()
            refs[name + "!"] = i
            refs["'" + name.replace("'", "''") + "'!"] = i
        elif item["op"] in ("name", "redefine"):
            refs[item["name"].casefold()] = i
    if refs:
        for i, item in enumerate(changes):
            expressions = [item.get("formula", "")]
            expressions.extend(v["formula"] for row in item.get("values", []) for v in row if isinstance(v, dict))
            text = "\n".join(expressions).casefold()
            for name, index in refs.items():
                if name in text:
                    roots[root(i)] = root(index)

    groups = {}
    for i in range(len(changes)):
        groups.setdefault(root(i), []).append(i)
    return list(groups.values())


def selected_plan(plan, groups, selected):
    indices = {i for group, on in zip(groups, selected, strict=True) if on for i in group}
    changes = [item for i, item in enumerate(plan.changes) if i in indices]
    check(changes, "適用する操作を選んでください．")
    names = {item["sheet"] for item in changes}
    names.update(item["source"] for item in changes if item["op"] == "pivot")
    tabs = {name: gid for name, gid in plan.tabs.items() if name in names}
    return ChangePlan(plan.spreadsheet_id, plan.purpose, tabs, changes)
