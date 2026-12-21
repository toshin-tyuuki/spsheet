"""Compile a closed set of human-reviewable operations into one Sheets batch."""
from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
import re
import secrets
import weakref
from typing import Any, NamedTuple
from urllib.parse import quote_plus

from spsheet_core import ID, MAX_COLUMN, cell, column_number, json_bytes, parse_cell, projects, quote_sheet
from spsheet_core.google import is_splittable_grid_error, metadata_sheets
from . import formatting
from .plan import FUNCTIONS, LOCAL_TAB_CELLS, Pivot, ReviewError, check, integer, label


class SendRejected(Exception):
    """Sheets answered the batch with a client error, so none of it was applied."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status

    def __str__(self):
        return f"Googleが変更を受け付けませんでした（HTTP {self.status}）．変更は適用されていません．共有権限と対象を確認してください．"


def valid_range_name(name):
    return (label(name, 250) and not name[0].isnumeric() and re.fullmatch(r"\w+", name)
            and not name.casefold().startswith(("true", "false"))
            and parse_cell(name, absolute=False) is None
            and not re.fullmatch(r"[Rr][0-9]*[Cc][0-9]*", name))


def title(name):
    check(label(name) and not re.search(r"[:\\/?*\[\]]", name), "タブ名を確認してください．")


def show(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def canonical(value):
    return json_bytes(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def area(gid, text, size):
    parts = text.split(":")
    first = parse_cell(parts[0], any_case=False, absolute=False, row_digits=8) \
        if len(parts) in (1, 2) else None
    last = parse_cell(parts[-1], any_case=False, absolute=False, row_digits=8) if first else None
    check(first and last, "範囲は A1 または A1:C5 の形式で指定してください．")
    x, y = first[1] - 1, first[0] - 1
    right, bottom = last[1], last[0]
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
    observations: list = field(default_factory=list)
    rules: dict = field(default_factory=dict)
    names: dict = field(default_factory=dict)
    writes: list = field(default_factory=list)
    rich: list = field(default_factory=list)
    removals: list = field(default_factory=list)
    unchanged: set = field(default_factory=set)  # write indices that omit_unchanged dropped
    overwrites: int = 0
    formulas: bool = False
    gid: int | None = None
    payload: bytes | None = None
    compiled: dict = field(default_factory=dict)  # change index -> compiled API request for display reuse


ID_OPERATIONS = {"write", "format", "validation", "conditional", "sort", "visibility", "tabColor"}

OPERATIONS = {
    "add": ("タブを追加", "rows cols"),
    "duplicate": ("タブを複製", "source"),
    "rename": ("タブ名を変更", "title"),
    "visibility": ("タブの表示を変更", "hidden"),
    "tabColor": ("タブの色を変更", "color"),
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
    **formatting.EXTRA_LABELS,
}


_BORDER_EDGE_LABELS = {
    "scope": "対象",
    "outer": "外枠",
    "inner": "内枠",
    "top": "上",
    "bottom": "下",
    "left": "左",
    "right": "右",
    "innerHorizontal": "内横",
    "innerVertical": "内縦",
}
_BORDER_STYLE_LABELS = {
    "NONE": "なし",
    "DOTTED": "点線",
    "DASHED": "破線",
    "SOLID": "実線",
    "SOLID_MEDIUM": "中太線",
    "SOLID_THICK": "太線",
    "DOUBLE": "二重線",
}
_BORDER_SCOPE_LABELS = {"cells": "各セル", "range": "範囲"}


def _describe_metrics(metrics):
    if not (isinstance(metrics, list) and metrics and all(
        isinstance(m, list) and len(m) == 3 and isinstance(m[0], str)
        and m[0] in FUNCTIONS and isinstance(m[1], str) and isinstance(m[2], str)
        for m in metrics
    )):
        return show(metrics)
    return "，".join(f"{name}（{col}列の{FUNCTIONS[op]}）" for op, col, name in metrics)


def _describe_groups(groups):
    if not (isinstance(groups, list) and groups and all(
        isinstance(col, str) and re.fullmatch(r"[A-Z]{1,3}", col)
        for col in groups
    )):
        return show(groups)
    return "，".join(f"{col}列" for col in groups)


def _describe_choices(choices):
    if not (isinstance(choices, list) and choices and all(isinstance(item, str) for item in choices)):
        return show(choices)
    return "，".join(show(item) for item in choices)


def _describe_borders(borders):
    if borders is None:
        return "なし"
    if not (isinstance(borders, dict) and borders and set(borders) <= set(_BORDER_EDGE_LABELS)):
        return show(borders)
    parts = []
    for edge, spec in borders.items():
        edge_label = _BORDER_EDGE_LABELS[edge]
        if edge == "scope":
            if not (isinstance(spec, str) and spec in _BORDER_SCOPE_LABELS):
                return show(borders)
            parts.append(f"{edge_label} {_BORDER_SCOPE_LABELS[spec]}")
        elif spec is None:
            parts.append(f"{edge_label} なし")
        elif (isinstance(spec, dict) and set(spec) <= {"style", "color"}
              and isinstance(spec.get("style"), str) and spec["style"] in _BORDER_STYLE_LABELS
              and ("color" not in spec or isinstance(spec["color"], str))):
            style_name = _BORDER_STYLE_LABELS[spec["style"]]
            color = spec.get("color") if spec["style"] != "NONE" else None
            parts.append(f"{edge_label} {style_name}" + (f" {color}" if color else ""))
        else:
            return show(borders)
    return "，".join(parts)


_OPTION_FORMATTERS = {
    "metrics": _describe_metrics,
    "groups": _describe_groups,
    "choices": _describe_choices,
    "borders": _describe_borders,
}


def describe_options(options):
    style_options = options.pop("style", {})
    check(isinstance(style_options, dict) and set(style_options) <= formatting.STYLE_KEYS,
          "style の項目を確認してください．折り返しは wrap で指定します．")
    options.update(style_options)
    return "　".join(
        f"{LABELS[key]} {_OPTION_FORMATTERS[key](value) if key in _OPTION_FORMATTERS else show(value)}"
        for key, value in options.items()
        if key not in ("axis", "start", "count")
    )


def insertion_position(position, order, tabs, names):
    if position == "last":
        return len(order), "末尾"
    if position == "first":
        return 0, "先頭"
    check(isinstance(position, dict) and set(position) in ({"before"}, {"after"}),
          "position は first，last，before または after の指定が必要です．")
    side, anchor = next(iter(position.items()))
    check(type(anchor) is int and anchor in tabs.values() and anchor in order,
          "配置の基準には tabs にある削除前のタブIDを指定してください．")
    label = "直前" if side == "before" else "直後"
    return order.index(anchor) + int(side == "after"), f"{show(names.get(anchor, f'sheet_id:{anchor}'))} の{label}"


def _book_cell_total(live):
    total = 0
    for props in live.values():
        if props.get("sheetType", "GRID") != "GRID":
            continue
        grid = props.get("gridProperties")
        if not isinstance(grid, dict):
            continue
        rows, cols = grid.get("rowCount", 0), grid.get("columnCount", 0)
        if type(rows) is int and type(cols) is int and rows > 0 and cols > 0:
            total += rows * cols
    return total


def formula_expressions(item):
    """Every expression an operation can submit, in one place for grouping and conflict checks."""
    expressions = [item["formula"]] if "formula" in item else []
    if item.get("type") == "ONE_OF_RANGE":
        expressions.append(item["source"])
    expressions.extend(value["formula"] for row in item.get("values", [])
                       for value in row if isinstance(value, dict))
    return expressions


def analyzed_expressions(item, cache):
    from spsheet_get.formula import analyze

    for expression in formula_expressions(item):
        analysis = cache.get(expression)
        if analysis is None:
            analysis = analyze(expression, decimal_comma=None)
            cache[expression] = analysis
        yield expression, analysis


class _CompileState:
    """Ordered book state for one compile: tabs, sizes, allocations and visibility."""

    def __init__(self, plan, meta, allocations=None, titles=None):
        allocations = allocations or {}
        tabs, changes = plan.tabs, plan.changes
        check(isinstance(tabs, dict) and isinstance(changes, list) and 1 <= len(changes) <= 500)
        self.plan, self.meta = plan, meta
        self.tabs, self.changes, self.allocations = tabs, changes, allocations
        live = {s["properties"]["title"]: s["properties"] for s in meta["sheets"]} if meta else {}
        self.live = live
        names = {k.casefold() for k in live} | {k.casefold() for k in tabs}
        self.names = names
        sizes, ids = {}, dict(tabs)
        self.sizes, self.ids = sizes, ids
        for name, gid in tabs.items():
            if name != f"sheet_id:{gid}":
                title(name)
            check(integer(gid, 0, 2**31-1))
            sizes[name] = (LOCAL_TAB_CELLS, MAX_COLUMN)
            if meta:
                tab = (next((p for p in live.values() if p.get("sheetId", 0) == gid), None)
                       if name == f"sheet_id:{gid}" else live.get(name))
                check(tab and tab.get("sheetId", 0) == gid and tab.get("sheetType") == "GRID",
                      "対象タブの名前・ID・種類が一致しません．", "target_changed")
                grid = tab["gridProperties"]
                sizes[name] = grid["rowCount"], grid["columnCount"]
        check(len(set(ids.values())) == len(ids))
        batch = Batch()
        self.batch = batch
        if meta:
            batch.names = {p.get("sheetId", 0): p["title"] for p in live.values()}
        elif titles:
            batch.names = dict(titles)  # display only: titles seen by an earlier read
        check(isinstance(plan.checks, list) and len(plan.checks) <= 200)
        for guard in plan.checks:
            check(isinstance(guard, dict) and set(guard) in ({"sheet", "range"}, {"sheet", "range", "artifact"})
                  and isinstance(guard["sheet"], str) and guard["sheet"] in tabs and isinstance(guard["range"], str),
                  "checks には既存タブと照合範囲を指定してください．")
            name = guard["sheet"]
            grid = area(ids[name], guard["range"], sizes[name])
            if "artifact" in guard:
                from spsheet_core.outcome import validate_public_artifact_ref
                ref = guard["artifact"]
                validate_public_artifact_ref(ref)
                check(ref["scope"] in ("cells", "header"), "照合にはセル共有の参照を指定してください．")
            batch.observations.append((0, name, grid, guard))
        self.touched, self.structural, self.written = set(), set(), set()
        self.append_only, self.cond_state = {}, {}
        self.allocated = {s.get("sheetId", 0) for s in live.values()} | set(ids.values())
        self.visible = {s.get("sheetId", 0) for s in live.values() if not s.get("hidden", False)}
        tab_order = list(batch.names) if meta else list(ids.values())
        if meta and any(isinstance(i, dict) and isinstance(i.get("position"), dict) for i in changes):
            indices = [p.get("index", 0) for p in live.values()]
            check(all(type(i) is int for i in indices) and sorted(indices) == list(range(len(tab_order))),
                  "タブの並び順を確認できません．", "target_changed")
            tab_order = [gid for _, gid in sorted(zip(indices, tab_order))]
        self.tab_order = tab_order
        self.copies = set()
        self.book_cells = _book_cell_total(live) if meta else None

    def track_cells(self, delta):
        if self.book_cells is None:
            return
        self.book_cells += delta
        check(self.book_cells <= LOCAL_TAB_CELLS,
              "ブック全体のセル数が上限（1,000万セル）を超えます．")

    def add_new_tab(self, name, item):
        check(name.casefold() not in self.names, "同名のタブがあります．")
        self.names.add(name.casefold())
        gid = self.allocations[name] if name in self.allocations else secrets.randbelow(2**31 - 1) + 1
        check(gid not in self.allocated, "新規タブのIDが重複しました．")
        self.allocated.add(gid)
        self.ids[name] = gid
        at, placement = insertion_position(item.get("position", "last"), self.tab_order, self.tabs, self.batch.names)
        self.tab_order.insert(at, gid)
        return gid, at, placement

    def set_new_size(self, name, size):
        self.sizes[name] = size
        self.track_cells(size[0] * size[1])

    def resize(self, name, axis, new_size):
        height, width = self.sizes[name]
        old_cells = height * width
        if axis == "ROWS":
            height = new_size
        else:
            width = new_size
        new_cells = height * width
        if self.meta is not None:
            check(new_cells <= LOCAL_TAB_CELLS, "シートのセル数が上限（1,000万セル）を超えます．")
            self.track_cells(new_cells - old_cells)
        self.sizes[name] = (height, width)

    def check_dimension(self, name, axis, start, count, op):
        check(axis in ("ROWS", "COLUMNS") and integer(start) and integer(count))
        size = self.sizes[name][axis == "COLUMNS"]
        end = start + count - 1
        check(start <= size + 1 if op == "insert" else end <= size)
        return size, end

    def insert_dimension(self, name, axis, size, count):
        new_size = size + count
        if self.meta is not None and axis == "COLUMNS":
            check(new_size <= MAX_COLUMN, "列数がGoogle Sheetsの上限（18,278列）を超えます．")
        self.resize(name, axis, new_size)
        return new_size

    def delete_tab(self, name, gid):
        self.tab_order.remove(gid)
        self.visible.discard(gid)
        if self.meta is not None:
            height, width = self.sizes[name]
            self.track_cells(-height * width)

    def set_hidden(self, gid, hidden):
        if hidden:
            self.visible.discard(gid)
        else:
            self.visible.add(gid)

    def rename_tab(self, new_title):
        title(new_title)
        check(new_title.casefold() not in self.names)
        self.names.add(new_title.casefold())


def check_ordered_cell_budget(plan, meta, changes, *, allocations=None):
    """Replay only cell-affecting operations in send order against one book state."""
    state = _CompileState(plan, meta, allocations)
    for item in changes:
        op, name = item["op"], item["sheet"]
        if op in ("add", "duplicate"):
            state.add_new_tab(name, item)
            size = state.sizes[item["source"]] if op == "duplicate" else (item["rows"], item["cols"])
            state.set_new_size(name, size)
        elif op in ("insert", "remove"):
            axis, start, count = item["axis"], item["start"], item["count"]
            size, _ = state.check_dimension(name, axis, start, count, op)
            if op == "insert":
                state.insert_dimension(name, axis, size, count)
            else:
                check(count < size)
                state.resize(name, axis, size - count)
        elif op == "delete":
            state.delete_tab(name, state.ids[name])


def _compile_request(state, index, op, name, item, gid, grid, ctx):
    """Generate one API request and apply its state changes in proposal order."""
    batch = state.batch
    tabs, meta, sizes, ids = state.tabs, state.meta, state.sizes, state.ids
    if op == "add":
        rows, cols = item["rows"], item["cols"]
        state.visible.add(gid)
        request = {"addSheet": {"properties": dict(sheetId=gid, title=name,
                   gridProperties=dict(rowCount=rows, columnCount=cols))}}
        if item.get("position", "last") != "last":
            request["addSheet"]["properties"]["index"] = ctx["at"]
        return request
    if op == "duplicate":
        if not item.get("hidden"):
            state.visible.add(gid)
        return {"duplicateSheet": dict(sourceSheetId=ctx["source_id"], newSheetId=gid,
                                       newSheetName=name, insertSheetIndex=ctx["at"])}
    if op in ("visibility", "tabColor"):
        props = {"sheetId": gid}
        if op == "visibility":
            hidden = ctx["hidden"]
            props["hidden"] = hidden
            state.set_hidden(gid, hidden)
            field = "hidden"
        else:
            style = ctx["style"]
            field = "tabColorStyle"
            if style is not None:
                props[field] = style
        return {"updateSheetProperties": {"properties": props, "fields": field}}
    if op == "rename":
        state.rename_tab(item["title"])
        return {"updateSheetProperties": {"properties": dict(sheetId=gid, title=item["title"]), "fields": "title"}}
    if op == "delete":
        state.delete_tab(name, gid)
        return {"deleteSheet": {"sheetId": gid}}
    if op in ("insert", "remove", "move"):
        axis, start, count = item["axis"], item["start"], item["count"]
        size, end = state.check_dimension(name, axis, start, count, op)
        dim = dict(sheetId=gid, dimension=axis, startIndex=start-1, endIndex=end)
        unit = "行" if axis == "ROWS" else "列"
        span = f"{start}～{end} {unit}目（{count} {unit}分）"
        batch.lines[-1] += span
        if op == "remove":
            batch.deletions[-1] += span
        if op == "insert":
            state.insert_dimension(name, axis, size, count)
            if start == size + 1:
                return {"appendDimension": dict(sheetId=gid, dimension=axis, length=count)}
            return {"insertDimension": {"range": dim, "inheritFromBefore": False}}
        if op == "remove":
            check(count < size)
            state.resize(name, axis, size - count)
            return {"deleteDimension": {"range": dim}}
        before = item["before"]
        check(integer(before, 1, size+1) and not start <= before <= end + 1)
        return {"moveDimension": dict(source=dim, destinationIndex=before-1)}
    if op == "append":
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
        return {"appendCells": {"sheetId": gid, "rows": rows, "fields": "userEnteredValue"}}
    if op == "write":
        values = item["values"]
        y, x = grid["startRowIndex"], grid["startColumnIndex"]
        check(isinstance(values, list) and len(values) == grid["endRowIndex"] - y)
        data = []
        for r, row in enumerate(values, y):
            check(isinstance(row, list) and len(row) == grid["endColumnIndex"] - x)
            cells = []
            for c, value in enumerate(row, x):
                check((gid, r, c) not in state.written, "同じセルへの入力が重複しています．")
                state.written.add((gid, r, c))
                v = entered(value)
                batch.formulas |= "formulaValue" in v
                cells.append({"userEnteredValue": v} if v else {})
                if value is None and meta is None and name in tabs:
                    batch.deletions.append(f"{show(name)} {cell(r+1,c+1)} の値を消去")
            data.append({"values": cells})
        batch.writes.append((index, name, grid, data, item["range"]))
        return {"updateCells": {"range": grid, "rows": data, "fields": "userEnteredValue"}}
    if op == "sort":
        order = item["order"]
        check(order in ("ASCENDING", "DESCENDING") and re.fullmatch("[A-Z]{1,3}", item["column"]))
        col = column_number(item["column"]) - 1
        check(grid["startColumnIndex"] <= col < grid["endColumnIndex"])
        return {"sortRange": {"range": grid, "sortSpecs": [dict(dimensionIndex=col, sortOrder=order)]}}
    if op == "format":
        return formatting.compile_format(grid, item["style"])
    if op == "conditional":
        request, has_formula = formatting.compile_conditional(gid, grid, item, state.cond_state)
        batch.formulas |= has_formula
        return request
    if op == "validation":
        request, has_formula = formatting.compile_validation(grid, item)
        batch.formulas |= has_formula
        return request
    if op == "pivot":
        source = item["source"]
        check(name not in tabs and source in tabs and source not in state.structural,
              "ピボットの出力先には新規タブ，元データには既存のタブを指定してください．")
        state.touched.add(source)
        check(not state.append_only.setdefault(source, False), "追記は同じタブを参照する操作と分けてください．")
        check(isinstance(item["groups"], list) and isinstance(item["metrics"], list)
              and all(isinstance(m, list) for m in item["metrics"]))
        pivot = Pivot(ids[source], item["area"], item["groups"], item["metrics"])
        _, top, right, bottom = pivot.bounds
        check((bottom or top + 1) <= sizes[source][0] and right <= sizes[source][1])
        check((gid, 0, 0) not in state.written)
        state.written.add((gid, 0, 0))
        return pivot.request(gid)
    if op == "chart":
        check(":" not in item["anchor"])
        anchor = area(gid, item["anchor"], sizes[name])
        return {"addChart": chart(grid, item["kind"], item["title"], anchor)}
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
        return {"deleteNamedRange": {"namedRangeId": item["id"]}}
    if op == "name":
        return {"addNamedRange": {"namedRange": dict(name=item["name"], range=grid)}}
    return {"updateNamedRange": {"namedRange": dict(namedRangeId=item["id"], range=grid), "fields": "range"}}


def compile_changes(plan, meta=None, *, allocations=None, titles=None):
    state = _CompileState(plan, meta, allocations, titles)
    meta = state.meta
    tabs, changes = state.tabs, state.changes
    batch = state.batch
    sizes, ids = state.sizes, state.ids
    names = state.names
    touched, structural = state.touched, state.structural
    append_only = state.append_only
    visible = state.visible
    copies = state.copies
    op_ids = getattr(plan, "_op_ids", None)
    for index, item in enumerate(changes, 1):
        number = op_ids[index - 1] + 1 if op_ids else index
        try:
            check(isinstance(item, dict))
            op, name = item["op"], item["sheet"]
            desc, keys = OPERATIONS[op]
            if "group" in item:
                check(label(item["group"]), "承認グループ名を確認してください．")
            option_keys = formatting.check_item_keys(op, item, keys)
            if name in tabs and name.startswith("sheet_id:"):
                check(op in ID_OPERATIONS,
                      "この操作にはタブ名が必要です．")
            else:
                title(name)
            if op in ("add", "duplicate"):
                gid, at, placement = state.add_new_tab(name, item)
            ctx = {"at": at} if op in ("add", "duplicate") else {}
            if op == "duplicate":
                source = item["source"]
                check(source in tabs and source not in touched, "複製は既存タブの変更前に指定してください．")
                check(type(item.get("hidden", False)) is bool, "hidden は true または false で指定してください．")
                copies.add(name)
                state.set_new_size(name, sizes[source])
            elif op == "add":
                rows, cols = item["rows"], item["cols"]
                check(type(rows) is int and rows > 0 and integer(cols, 1, MAX_COLUMN))
                check(rows * cols <= LOCAL_TAB_CELLS, "新規タブがローカルの安全上限（1,000万セル）を超えます．")
                state.set_new_size(name, (rows, cols))
            check(name in ids, "既存タブのID指定または新規タブの追加が必要です．")
            check(name not in copies or op in ("duplicate", "visibility", "tabColor"),
                  "複製先の内容は複製後に確認し，別の変更案で編集してください．")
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
            options = {k: item[k] for k in option_keys}
            if op == "conditional":
                desc = {"add": "条件付き書式を先頭に追加", "update": "条件付き書式を更新",
                        "delete": "条件付き書式を削除"}[item.get("action", "add")]
            if op == "validation" and item.get("clear"):
                desc = "入力規則を解除"
            line = f"変更 {number}．{desc}　{show(name)}"
            if op in ("add", "duplicate"):
                line += f"　配置：{placement}"
            if op == "duplicate":
                source_id = tabs[options.pop("source")]
                ctx["source_id"] = source_id
                line += f"　複製元：{show(batch.names.get(source_id, source))}（ID {source_id}）"
                line += "　非表示" if item.get("hidden") else "　表示"
            if name.startswith("sheet_id:") and gid in batch.names:
                line += "　" + show(batch.names[gid])
            grid = None
            if "range" in item:
                grid = area(gid, item["range"], sizes[name])
                line += "  " + options.pop("range")
                if name in tabs and op in ("format", "validation", "sort"):
                    batch.observations.append((index, name, grid, item))
                if op == "conditional" and item.get("action", "add") != "add":
                    check(name in tabs, "既存タブのルールだけを更新・削除できます．")
                if name in tabs and op == "conditional" and meta:
                    sheet = next(s for s in meta["sheets"] if s["properties"]["sheetId"] == gid)
                    rules = sheet.get("conditionalFormats", [])
                    check(isinstance(rules, list) and len(canonical(rules)) <= 100_000,
                          "既存ルールを確認できません．", "manual_review_required")
                    if item.get("action", "add") != "add":
                        idx = item["index"]
                        check(integer(idx, 0, len(rules) - 1), "対象の条件付き書式がありません．", "target_changed")
                        expected = rules[idx].get("ranges")
                        check(isinstance(expected, list) and len(expected) == 1
                              and all(expected[0].get(k, 0) == v for k, v in grid.items()),
                              "対象の条件付き書式の範囲が一致しません．", "target_changed")
                    batch.rules[index] = rules
            if op in ("write", "append"):
                options.pop("values")
            if op == "visibility":
                hidden = options.pop("hidden")
                check(type(hidden) is bool, "hidden は true または false で指定してください．")
                ctx["hidden"] = hidden
                line += "　非表示にする" if hidden else "　再表示する"
            if op == "tabColor":
                color = options.pop("color")
                style = formatting.color_style(color) if color is not None else None
                ctx["style"] = style
                line += "　色を解除" if style is None else f"　{color}"
            if options:
                line += "　" + describe_options(options)
            batch.lines.append(line)
            if op != "write" and destructive(item):
                if op == "delete" and meta:
                    line += f"　{sizes[name][0]} 行 × {sizes[name][1]} 列"
                    batch.lines[-1] = line
                batch.deletions.append(line)
            if op in ("delete", "remove") and meta:
                batch.removals.append((index, name, sizes[name], item))
            request = _compile_request(state, index, op, name, item, gid, grid, ctx)
            if meta and op in ("visibility", "delete"):
                check(visible, "表示中のタブを1枚以上残してください．先に別のタブを表示できます．")
            batch.requests.append(request)
            batch.compiled[index] = request
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            text = str(exc) if isinstance(exc, ReviewError) else "変更の種類と指定値を確認してください．"
            raise ReviewError(f"変更 {number}：{text}", reason=getattr(exc, "reason", "request_invalid")) from None
    check(sum((g["endRowIndex"] - g["startRowIndex"]) * (g["endColumnIndex"] - g["startColumnIndex"])
              for _, _, g, _ in batch.observations) <= 5000,
          "照合・設定・並べ替えは合計5,000セル以内に分割してください．")
    named_changes = [item for item in changes if item["op"] in ("name", "redefine", "unname")]
    if named_changes:
        from spsheet_get.formula import normalized_name

        names = {normalized_name(item["name"]) for item in named_changes}
        ids = [item["id"] for item in named_changes if "id" in item]
        check(len(names) == len(named_changes) and len(set(ids)) == len(ids),
              "同じ名前付き範囲を複数回変更する案は分けてください．")
        named_changes = [item for item in named_changes if item["op"] != "name"]
    if named_changes and batch.formulas:
        from spsheet_get.formula import bind, roles

        changed_names = {normalized_name(item["name"]) for item in named_changes}
        referenced_names = set()
        uncertain = False
        analyses = {}
        for item in changes:
            for expression, analysis in analyzed_expressions(item, analyses):
                uncertain |= bool(analysis.warnings)
                if any(token.upper() == "INDIRECT" for token, _ in analysis.calls):
                    uncertain |= "INDIRECT" in bind(expression, _analysis=analysis).dynamic_references
                for token, role, _ in roles(analysis):
                    if role in ("name", "function", "unknown"):
                        referenced_names.add(normalized_name(token))
        check(not uncertain and not changed_names & referenced_names,
              "名前付き範囲の変更と数式入力が競合するため，別の変更案に分けてください．")
    # The initial catalog cannot bind references across coordinate changes.
    check(not batch.formulas or not any(i["op"] in ("delete", "rename", "insert", "remove", "move", "sort") for i in changes),
          "位置やタブ名の変更と数式の入力は別の変更案に分け，変更後の参照を確認してください．")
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
    checks: list = field(default_factory=list)

    def __post_init__(self):
        check(isinstance(self.spreadsheet_id, str) and ID.fullmatch(self.spreadsheet_id)
              and len(self.spreadsheet_id) <= 200 and label(self.purpose, 300))
        batch = compile_changes(self)
        _COMPILED_BATCHES[id(self)] = batch
        weakref.finalize(self, _COMPILED_BATCHES.pop, id(self), None)

    def save(self, path):
        data = show(asdict(self)).encode("utf-8")
        check(len(data) <= LIMIT, "変更案が大きすぎます．")
        path.parent.mkdir(parents=True, exist_ok=True)
        projects.write_new(path, data)

    def summary(self):
        batch = _COMPILED_BATCHES.get(id(self))
        return describe(self, batch if batch is not None else compile_changes(self))


LIMIT = 2_000_000
MAX_REQUESTS = 2_000
_COMPILED_BATCHES = {}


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
        return ChangePlan(**obj)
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


def display_observation(data):
    raw, effective = data.get("userEnteredValue"), data.get("effectiveValue")
    text = display(raw) if raw else "計算結果" if effective else "空白"
    if effective and effective != raw:
        text += "　" + show(effective)
    return text


class ReviewRow(NamedTuple):
    text: str
    tag: str = ""
    operation: str = ""
    op_id: int | None = None
    role: str = "note"


def describe(plan, batch, previous=None, removed=()):
    return "\n".join(row.text for row in review_rows(plan, batch, previous, removed))


def shared_observation(book, ref):
    from spsheet_core import projects
    from spsheet_get.cell_exports import verify_shared

    try:
        _, digest, doc = verify_shared(projects.project(ref["project"]), ref["locator"].split("/")[1],
                                       book, kind=ref["scope"])
        if digest == ref["sha256"]:
            return {(c["sheet_id"], c["cell"]): c for c in doc["cells"] if "sheet_id" in c}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise ReviewError("共有記録と照合できません．", reason="observation_changed")


FORMAT_LABELS = {
    "textFormat.bold": "太字", "textFormat.italic": "斜体", "textFormat.underline": "下線",
    "textFormat.strikethrough": "取り消し線", "textFormat.fontFamily": "フォント",
    "textFormat.fontSize": "文字サイズ", "textFormat.foregroundColorStyle": "文字色",
    "backgroundColorStyle": "背景色", "numberFormat": "表示形式", "borders": "罫線",
    "borders.top": "上罫線", "borders.bottom": "下罫線", "borders.left": "左罫線", "borders.right": "右罫線",
    "horizontalAlignment": "水平配置", "verticalAlignment": "垂直配置", "wrapStrategy": "折り返し",
}


def _format_value(value):
    if value is None:
        return "なし"
    if isinstance(value, dict) and set(value) == {"rgbColor"} and isinstance(value["rgbColor"], dict):
        # Sheets omits zero channels, so compare colors by their displayed hex value.
        return "#" + "".join(f"{round(float(value['rgbColor'].get(k, 0)) * 255):02x}" for k in ("red", "green", "blue"))
    return show(value)


def _border_value(border):
    """One edge as style and color. Width is deprecated and follows the style; colorStyle wins over color."""
    if not isinstance(border, dict) or border.get("style", "NONE") == "NONE":
        return "なし"
    color = border.get("colorStyle") or ({"rgbColor": border["color"]} if "color" in border else None)
    text = _format_value(color) if color else "#000000"
    # An edge without a color is drawn black, so the two spellings are the same line.
    return show(border["style"]) + ("" if text == "#000000" else " " + text)


def format_diff(before, after, fields):
    """Changed direct-format items of one cell: `label before → after`, only for the masked fields."""
    parts = []
    for path in fields.split(","):
        path = path.removeprefix("userEnteredFormat.")
        for path in ([f"borders.{edge}" for edge in formatting.CELL_BORDER_EDGES] if path == "borders" else [path]):
            old, new = before, after
            for key in path.split("."):
                old = old.get(key) if isinstance(old, dict) else None
                new = new.get(key) if isinstance(new, dict) else None
            value = _border_value if path.startswith("borders.") else _format_value
            old, new = value(old), value(new)
            if old != new:
                parts.append(f"{FORMAT_LABELS.get(path, path)} {old} → {new}")
    return "　".join(parts) or "変更なし"


def border_diff(previous, request, y, x):
    """Edges one updateBorders request gives this cell. Each inner line is shown once, on the cell above or left.

    An inner line may be read back on either neighbour, so both are compared. Cells outside the range
    are not read: the API defines the edges only as those of the range.
    """
    grid = request["range"]
    gid = grid["sheetId"]
    edges = []
    if y == grid["startRowIndex"]:
        edges.append(("top", "top", None))
    if x == grid["startColumnIndex"]:
        edges.append(("left", "left", None))
    last_row, last_col = y + 1 == grid["endRowIndex"], x + 1 == grid["endColumnIndex"]
    edges.append(("bottom", "bottom" if last_row else "innerHorizontal", None if last_row else ((y + 1, x), "top")))
    edges.append(("right", "right" if last_col else "innerVertical", None if last_col else ((y, x + 1), "left")))

    def borders(pos):
        return previous.get((gid, *pos), {}).get("userEnteredFormat", {}).get("borders", {})

    parts = []
    for edge, source, neighbour in edges:
        if source not in request:
            continue
        old = _border_value(borders((y, x)).get(edge))
        if old == "なし" and neighbour:
            old = _border_value(borders(neighbour[0]).get(neighbour[1]))
        new = _border_value(request[source])
        if old != new:
            parts.append(f"{FORMAT_LABELS['borders.' + edge]} {old} → {new}")
    return "　".join(parts) or "変更なし"


def _rule_text(rule, names):
    if not isinstance(rule, dict):
        return show(rule)
    from spsheet_get.compact import grid_range_a1

    ranges = [grid_range_a1(r, names) or show(r) for r in rule.get("ranges", [])]
    return "範囲 " + "，".join(ranges) + "　" + show({k: v for k, v in rule.items() if k != "ranges"})


def observed_rows(plan, batch, previous):
    artifacts = {}
    for number, name, grid, item in batch.observations:
        op = item.get("op")
        gid = grid["sheetId"]
        caption = {"format": "変更前の直接書式", "validation": "変更前の入力規則",
                   "sort": "並べ替え前", None: "照合のみ"}[op]
        if "artifact" in item:
            ref = item["artifact"]
            key = canonical(ref)
            if key not in artifacts:
                artifacts[key] = shared_observation(plan.spreadsheet_id, ref)
            shared = artifacts[key]
            caption += "　共有記録一致 " + ref["locator"]
        top, left = grid["startRowIndex"], grid["startColumnIndex"]
        after = repeat = borders = rule = None
        if op == "format":
            request = batch.compiled.get(number) or formatting.compile_format(grid, item["style"])
            repeat, borders = request.get("repeatCell"), request.get("updateBorders")
            after = ("指定の項目を反映 " + show(repeat["cell"]["userEnteredFormat"]) if repeat
                     else "範囲の罫線を設定 " + show({k: v for k, v in borders.items() if k != "range"}))
            caption = caption.replace("変更前の直接書式", "直接書式の変更（変更前 → 変更後）" if repeat else
                                      "罫線の変更（変更前 → 変更後．範囲外の隣接セルは取得していません）")
        elif op == "validation":
            request = batch.compiled.get(number) or formatting.compile_validation(grid, item)[0]
            rule = request["setDataValidation"].get("rule")
            after = show(rule) if rule else "設定なし"
        yield number, f"{caption}　{show(batch.names[gid])} (ID {gid}) {item['range']}"
        for y in range(top, grid["endRowIndex"]):
            for x in range(left, grid["endColumnIndex"]):
                data = previous.get((gid, y, x), {})
                if repeat:
                    text = format_diff(data.get("userEnteredFormat", {}), repeat["cell"]["userEnteredFormat"],
                                       repeat["fields"])
                elif borders:
                    text = border_diff(previous, borders, y, x)
                elif op == "validation":
                    before = show(data["dataValidation"]) if "dataValidation" in data else "設定なし"
                    text = "変更なし　" + before if data.get("dataValidation") == rule else f"{before} → {after}"
                else:
                    raw, effective = data.get("userEnteredValue"), data.get("effectiveValue")
                    if "artifact" in item:
                        target = shared.get((gid, cell(y+1, x+1)))
                        source = ("formula" if raw and "formulaValue" in raw else "input" if raw
                                  else "calculated" if effective else "blank")
                        check(target and target["source"] == source and not target.get("masked")
                              and (effective or raw or {}) == entered(target["value"]),
                              "共有した観測と照合できません．", "observation_changed")
                    text = display_observation(data)
                    if op == "sort":
                        text += "　" + show({k: v for k, v in data.items()
                                             if k not in ("userEnteredValue", "effectiveValue")})
                yield number, f"    {cell(y+1, x+1)}　{text}"
        if op == "format":
            yield number, f"変更を指定した書式　{after}"
    for number, rules in batch.rules.items():
        item = plan.changes[number - 1]
        action = item.get("action", "add")
        gid = plan.tabs[item["sheet"]]
        if action == "delete":
            yield number, f"削除するルール　[{item['index']}] {_rule_text(rules[item['index']], batch.names)}"
        else:
            request = batch.compiled.get(number)
            if request is None:
                # Tab size was checked when compiling; only the rule body is rebuilt here.
                grid = area(gid, item["range"], (LOCAL_TAB_CELLS, MAX_COLUMN))
                request, _ = formatting.compile_conditional(gid, grid, item, {})
            new = _rule_text(next(iter(request.values()))["rule"], batch.names)
            if action == "update":
                yield number, f"更新するルール　[{item['index']}]　変更前 {_rule_text(rules[item['index']], batch.names)}"
                yield number, f"    変更後 {new}"
            else:
                yield number, f"追加するルール　[0] {new}"
        yield number, "変更前の条件付き書式（優先順，先頭追加は既存ルールより優先）"
        if not rules:
            yield number, "    設定なし"
        for index, rule in enumerate(rules):
            yield number, f"    [{index}] {show(rule)}"


def removal_bounds(size, item):
    """One-based inclusive bounds for both the snapshot and its preview."""
    height, width = size
    if item["op"] == "delete":
        return 1, 1, height, width
    start = item["start"]
    end = start + item["count"] - 1
    return (start, 1, end, width) if item["axis"] == "ROWS" else (1, start, height, end)


def review_rows(plan, batch, previous=None, removed=()):
    yield ReviewRow(f"目的　{plan.purpose}", "heading")
    yield ReviewRow(f"対象ID　{plan.spreadsheet_id}", "heading")
    details = {}
    if previous is None:
        for guard in plan.checks:
            yield ReviewRow(f"照合のみ　{show(guard)}", "warn")
    else:
        size = 0
        for number, text in observed_rows(plan, batch, previous):
            size += len(text)
            check(size <= 500_000, "確認内容が大きすぎます．範囲を分けてください．", "manual_review_required")
            if number:
                details.setdefault(number, []).append((text, "warn"))
            else:
                yield ReviewRow(text, "warn")
    overwritten = 0
    for number, name, grid, rows, _ in batch.writes:
        notes = []
        for y, row in enumerate(rows, grid["startRowIndex"]):
            for x, entry in enumerate(row["values"], grid["startColumnIndex"]):
                new = entry.get("userEnteredValue", {})
                prefix = ""
                old = {}
                if name in plan.tabs and previous is not None:
                    data = previous.get((grid["sheetId"], y, x), {})
                    old = data.get("userEnteredValue", {})
                    if old == new:
                        continue
                    if old:
                        overwritten += 1
                    prefix = display_observation(data) + " → "
                if new:
                    risk = "warn" if old or "formulaValue" in new else ""
                    after = display(new)
                elif name in plan.tabs:
                    risk, after = "danger", "消去（空白）"
                else:
                    risk, after = "", "空白"
                notes.append((f"    {cell(y+1, x+1)}　{prefix}{after}", risk))
        details[number] = notes or [("    値の変更なし", "")]
    if batch.rich:
        yield ReviewRow("部分書式やリンク，スマートチップが失われる可能性があります．", "warn")
        for ref in batch.rich:
            yield ReviewRow("    " + ref, "warn")
    counts = {number: count for number, count, _ in removed}
    if batch.removals:
        yield ReviewRow("通常書式や他のセル・ファイルからの参照は未確認です．削除すると書式や参照先が失われる場合があります．", "danger")
    for number, name, size, item in batch.removals:
        gid = plan.tabs[name]
        top, left, bottom, right = removal_bounds(size, item)
        cells = [(y, x, data) for (sheet_id, y, x), data in previous.items()
                 if sheet_id == gid and top <= y+1 <= bottom and left <= x+1 <= right]
        cells.sort(key=lambda entry: (entry[0], entry[1]))
        notes = []
        for y, x, data in cells[:SHOWN_REMOVED]:
            value = display_observation(data)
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
        tag = "danger" if destructive(item, plan.tabs) else ""
        yield ReviewRow(operation, tag or "heading", operation, op_id, "operation")
        for text in extra:
            yield ReviewRow(text, tag, operation, op_id, "detail")
        for text, risk in details.get(number, ()):
            yield ReviewRow(text, risk or tag, operation, op_id, "detail")


class Reviewed(NamedTuple):
    """Snapshot of the spreadsheet at review time."""
    title: str
    meta: Any
    previous: dict | None = None
    batch: Any = None
    # (removal number, non-empty cells, SHA-256 of every non-empty cell) for each deleted range
    removed: tuple = ()
    ticket: Any = None
    impacts: tuple = ()
    # Fixed-length digest over the raw fetched cells (before retention
    # projection), the catalog and the removal summary. Approval compares
    # this instead of serializing the retained cells again.
    observed_digest: bytes = b""


def _kept_cell(value, kinds, removal=False):
    """Fields of one fetched cell worth retaining for the ranges that read it.

    ``kinds`` holds the range kinds covering the cell's block ("write", an
    observation op, None for a check-only range, or "remove"). Sort previews
    dump the remaining fields, so their bounded ranges keep the raw cell.
    Elsewhere only the entered/effective values, the format or rule a
    preview diffs against, and presence markers for rich runs and generated
    tables are retained; the raw digest in snapshot still binds the rest.
    """
    if "sort" in kinds:
        return value
    kept = {}
    if "userEnteredValue" in value:
        kept["userEnteredValue"] = value["userEnteredValue"]
    effective = value.get("effectiveValue")
    if effective is not None and effective != value.get("userEnteredValue"):
        kept["effectiveValue"] = effective
    if removal and "note" in value:
        kept["note"] = value["note"]
    if "format" in kinds and "userEnteredFormat" in value:
        kept["userEnteredFormat"] = value["userEnteredFormat"]
    if "validation" in kinds and "dataValidation" in value:
        kept["dataValidation"] = value["dataValidation"]
    if "write" in kinds:
        for name in ("textFormatRuns", "chipRuns"):
            if value.get(name):
                kept[name] = True
        for name in ("pivotTable", "dataSourceTable"):
            if name in value:
                kept[name] = True
    return kept


def _store_cell(previous, key, kept):
    """Merge one projection into the snapshot, never downgrading a kept field."""
    existing = previous.get(key)
    if existing is None:
        if kept:
            previous[key] = kept
        return
    merged = dict(existing)
    for name, item in kept.items():
        if item is True and merged.get(name) not in (None, True):
            continue
        merged[name] = item
    previous[key] = merged


RANGE_CELLS = 50_000
REQUEST_CELLS = 200_000
SHOWN_REMOVED = 200
# Local GET budget. Reserve space for the endpoint, spreadsheet ID, fields and other parameters.
RANGE_QUERY_BYTES = 12_000

_CATALOG = "spreadsheetId,properties(title),namedRanges(namedRangeId,name,range),"
_TAB = "properties(sheetId,title,index,sheetType,hidden,tabColorStyle,gridProperties(rowCount,columnCount))"
FIELDS = _CATALOG + f"sheets({_TAB})"
_PIVOT_DATA = ",data(startRow,startColumn,rowData(values(pivotTable(source,dataSourceId))))"
REMOVAL_FIELDS = (_CATALOG + "commentsViewMode,"
                  f"sheets({_TAB},merges,conditionalFormats,filterViews,protectedRanges,basicFilter,"
                  "charts,bandedRanges,tables,slicers,drawings,embeddedImages,commentAnchors,"
                  f"rowGroups,columnGroups,developerMetadata{_PIVOT_DATA})")
_CELL_FIELDS = "userEnteredValue,effectiveValue,textFormatRuns,chipRuns,note,dataValidation,pivotTable,dataSourceTable"
_DIMENSIONS = ("rowMetadata(developerMetadata(metadataId)),columnMetadata(developerMetadata(metadataId))")
INCLUDED = "COMMENTS_VIEW_MODE_INCLUDED"


def observe(http, spreadsheet_id, *, removing=False, ranges=None, rules=False, cell_fields=_CELL_FIELDS):
    """Bind the projection and comment permission check to one spreadsheets.get call."""
    if ranges is None:
        params = {"fields": REMOVAL_FIELDS if removing else FIELDS}
        if rules and not removing:
            params["fields"] = _CATALOG + f"sheets({_TAB},conditionalFormats)"
    else:
        grid = f"startRow,startColumn,rowData(values({cell_fields}))"
        tab = "properties(sheetId,title,sheetType)"
        fields = (f"spreadsheetId,commentsViewMode,sheets({tab},commentAnchors,data({grid},{_DIMENSIONS}))"
                  if removing else f"spreadsheetId,sheets({tab},data({grid}))")
        params = {"fields": fields, "ranges": ranges}
    if removing:
        params["commentsViewMode"] = INCLUDED
    try:
        result = http.fetch_sheet_metadata(spreadsheet_id, params=params)
    except Exception as exc:
        if not (removing and ranges is None and is_splittable_grid_error(exc)):
            raise
        result = _observe_by_tab(http, spreadsheet_id, params)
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


def _observe_by_tab(http, spreadsheet_id, params):
    """Read the whole-book pivot scan one tab at a time after the single read was too large."""
    # shortcut: a single tab too large to read in one request still stops; split it by rows if that occurs.
    result = http.fetch_sheet_metadata(spreadsheet_id, params=params | {
        "fields": params["fields"].replace(_PIVOT_DATA, "")})
    try:
        sheets = metadata_sheets(result, spreadsheet_id)
    except ValueError:
        raise ReviewError("対象ファイルとタブを確認できません．変更を適用しません．", reason="target_changed") from None
    for sheet in sheets:
        props = sheet["properties"]
        if props.get("sheetType", "GRID") != "GRID":  # object sheets have no cells to hold a pivot
            continue
        part = http.fetch_sheet_metadata(spreadsheet_id, params={
            "fields": "spreadsheetId,sheets(properties(sheetId,title)" + _PIVOT_DATA + ")",
            "ranges": quote_sheet(props["title"])})
        try:
            found = metadata_sheets(part, spreadsheet_id)
        except ValueError:
            found = []
        check(len(found) == 1 and found[0]["properties"]["sheetId"] == props["sheetId"]
              and found[0]["properties"]["title"] == props["title"],
              "確認中にタブが変わりました．", "target_changed")
        sheet["data"] = found[0].get("data", [])
    return result | {"sheets": sheets}


def snapshot(http, plan, *, allocations=None):
    removing = any(item["op"] in ("delete", "remove") for item in plan.changes)
    meta = observe(http, plan.spreadsheet_id, removing=removing,
                   rules=any(i["op"] == "conditional" and i["sheet"] in plan.tabs for i in plan.changes))
    batch = compile_changes(plan, meta, allocations=allocations)
    impacts = []
    validate_destructive_structure(meta, batch, impacts=impacts)
    previous = {}
    # (tab, A1, (first row, first column) as 0-based, cell count, removal number or None)
    ranges = []
    block_kinds = {}
    def bands(name, top, left, bottom, right, number, original=None, kind=None):
        width = right - left + 1
        step = max(1, RANGE_CELLS // width)
        for first in range(top, bottom + 1, step):
            last = min(bottom, first + step - 1)
            a1 = original if original and first == top and last == bottom else (
                cell(first, left) + ":" + cell(last, right))
            ranges.append((name, a1, (first - 1, left - 1), (last - first + 1) * width, number, width))
            block_kinds.setdefault((plan.tabs[name], first - 1, left - 1), set()).add(kind)

    for _, name, grid, _, a1 in batch.writes:
        if name in plan.tabs:
            bands(name, grid["startRowIndex"] + 1, grid["startColumnIndex"] + 1,
                  grid["endRowIndex"], grid["endColumnIndex"], None, a1, "write")
    for _, name, grid, item in batch.observations:
        bands(name, grid["startRowIndex"] + 1, grid["startColumnIndex"] + 1,
              grid["endRowIndex"], grid["endColumnIndex"], None, item["range"], item.get("op"))
    for number, name, size, item in batch.removals:
        bands(name, *removal_bounds(size, item), number, kind="remove")
    removed = {number: [0, {}] for number, *_ in batch.removals}
    dimensions = {number: (("rowMetadata", "columnMetadata") if item["op"] == "delete" else
                           ("rowMetadata",) if item["axis"] == "ROWS" else ("columnMetadata",))
                  for number, _, _, item in batch.removals}
    # One response block per origin. Combine equal reads, separate different extents.
    ranges = list(dict.fromkeys((batch.names[plan.tabs[name]], *rest) for name, *rest in ranges))
    by_title = {title: gid for gid, title in batch.names.items()}
    kinds = {item.get("op") for _, _, _, item in batch.observations}
    if batch.removals or batch.writes or "sort" in kinds:
        fields = _CELL_FIELDS.split(",")
    else:
        fields = ["userEnteredValue", "effectiveValue"] if None in kinds else []
        if "validation" in kinds:
            fields.append("dataValidation")
    if {"format", "sort"} & kinds:
        fields.append("userEnteredFormat")
    block_digests = []
    start = 0
    while start < len(ranges):
        end, cells, query_bytes = start, 0, 0
        requested = []
        while end < len(ranges) and end - start < 30 and (end == start or cells + ranges[end][3] <= REQUEST_CELLS):
            name, a1 = ranges[end][:2]
            if any(r[0] == name and r[2] == ranges[end][2] for r in ranges[start:end]):
                break
            address = quote_sheet(name) + "!" + a1
            query_bytes += len("&ranges=") + len(quote_plus(address))
            if requested and query_bytes > RANGE_QUERY_BYTES:
                break
            requested.append(address)
            cells += ranges[end][3]
            end += 1
        chunk = ranges[start:end]
        start = end
        removed_tabs = {r[0] for r in chunk if r[4] is not None}
        result = observe(http, plan.spreadsheet_id, removing=bool(removed_tabs), ranges=requested,
                         cell_fields=",".join(fields))
        expected = {name for name, *_ in chunk}
        check({sheet["properties"]["title"] for sheet in result["sheets"]} == expected,
              "入力対象をすべて確認できませんでした．", "target_changed")
        for sheet in result["sheets"]:
            props = sheet["properties"]
            gid = by_title[props["title"]]
            check(props["sheetId"] == gid, "確認中にタブが変わりました．", "target_changed")
            # A ranged GET may only repeat anchors from the reviewed catalog.
            if props["title"] in removed_tabs:
                anchors = sheet.get("commentAnchors", [])
                known = next(s for s in meta["sheets"] if s["properties"]["sheetId"] == gid)
                check(isinstance(anchors, list) and all(a in known.get("commentAnchors", [])
                                                       and a["range"].get("sheetId", gid) == gid for a in anchors),
                      "削除範囲のコメントが変わりました．変更を適用しません．", "manual_review_required")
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
                digest = hashlib.sha256()
                cell_kinds = block_kinds.get((gid, origin[0], origin[1]), set())
                for y, row in enumerate(block.get("rowData", []), origin[0]):
                    check(isinstance(row.get("values", []), list) and len(row.get("values", [])) <= width,
                          "対象範囲外の列が返されました．変更は適用しません．", "target_changed")
                    for x, value in enumerate(row.get("values", []), origin[1]):
                        check(isinstance(value, dict), "対象セルの内容を確認できません．変更は適用しません．", "target_changed")
                        if not value:
                            continue
                        digest.update(canonical([y, x, value]) + b"\n")
                        if number is not None and "dataSourceTable" in value:
                            raise ReviewError("データソース表の影響を確認できません．", reason="manual_review_required")
                        if number is not None and "pivotTable" in value:
                            source = _pivot_source(value["pivotTable"])
                            check(source is not None, "外部ピボットの影響を確認できません．", "manual_review_required")
                            _impact(impacts, number, f"ピボット本体 {cell(y+1, x+1)} を削除")
                        if number is not None and "dataValidation" in value:
                            rule = value["dataValidation"]
                            condition = rule.get("condition") if isinstance(rule, dict) else None
                            check(isinstance(condition, dict) and label(condition.get("type")),
                                  "入力規則の種類を確認できません．", "manual_review_required")
                            _impact(impacts, number, f"入力規則 {cell(y+1, x+1)}（{show(condition['type'])}）を削除")
                        if number is None:
                            _store_cell(previous, (gid, y, x), _kept_cell(value, cell_kinds))
                            continue
                        removed[number][0] += 1
                        if removed[number][0] <= SHOWN_REMOVED:
                            # Only these cells are kept for display; the digest covers the rest.
                            _store_cell(previous, (gid, y, x), _kept_cell(value, cell_kinds, removal=True))
                block_digests.append((gid, origin, height, width, digest.hexdigest()))
                if number is not None:
                    removed[number][1][origin] = digest.hexdigest()
    omit_unchanged(plan, batch, previous)
    summary = tuple((number, count, hashlib.sha256("\n".join(
        f"{row},{col}:{value}" for (row, col), value in sorted(parts.items())).encode()).hexdigest())
        for number, (count, parts) in sorted(removed.items()))
    observed = hashlib.sha256()
    observed.update(canonical([meta["properties"]["title"], meta, summary]) + b"\n")
    for gid, origin, height, width, value in sorted(block_digests):
        observed.update(canonical([gid, origin, height, width, value]) + b"\n")
    return Reviewed(meta["properties"]["title"], meta, previous, batch, summary,
                    impacts=tuple(impacts), observed_digest=observed.digest())


def _bounds(a, size):
    if not isinstance(a, dict) or a.keys() - {"sheetId", "startRowIndex", "endRowIndex", "startColumnIndex", "endColumnIndex"}:
        raise ReviewError("構成物の影響範囲を判定できません．手動で確認してください．", reason="manual_review_required")
    top = a.get("startRowIndex", 0)
    left = a.get("startColumnIndex", 0)
    bottom = a.get("endRowIndex", size[0])
    right = a.get("endColumnIndex", size[1])
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0
           for value in (top, left, bottom, right)) or not (top < bottom <= size[0] and left < right <= size[1]):
        raise ReviewError("構成物の影響範囲を判定できません．手動で確認してください．", reason="manual_review_required")
    return top, left, bottom, right


def _impact(impacts, number, text):
    # Without a review collector the caller cannot obtain additional consent.
    if impacts is None:
        raise ReviewError(f"変更 {number}　{text}には追加承認が必要です．", reason="manual_review_required")
    check(len(impacts) < 2000, "影響先が多すぎます．削除範囲を分けてください．", "manual_review_required")
    impacts.append((number, text))


def _pivot_source(pivot):
    error = "ピボットの参照元を確認できません．"
    check(isinstance(pivot, dict), error, "manual_review_required")
    if "dataSourceId" in pivot:
        check("source" not in pivot and isinstance(pivot["dataSourceId"], str) and pivot["dataSourceId"],
              error, "manual_review_required")
        return None
    source = pivot.get("source")
    check(isinstance(source, dict) and integer(source.get("sheetId", 0), 0, 2**31-1),
          error, "manual_review_required")
    return source


def _pivot_references(sheet):
    error = "ピボットの配置を確認できません．"
    props = sheet["properties"]
    blocks = sheet.get("data", [])
    check(isinstance(blocks, list), error, "manual_review_required")
    for block in blocks:
        check(isinstance(block, dict) and isinstance(block.get("rowData", []), list), error, "manual_review_required")
        top, left = block.get("startRow", 0), block.get("startColumn", 0)
        check(integer(top, 0) and integer(left, 0), error, "manual_review_required")
        for y, row in enumerate(block.get("rowData", []), top):
            check(isinstance(row, dict) and isinstance(row.get("values", []), list), error, "manual_review_required")
            for x, entry in enumerate(row.get("values", []), left):
                check(isinstance(entry, dict), error, "manual_review_required")
                if "pivotTable" in entry:
                    source = _pivot_source(entry["pivotTable"])
                    if source is not None:
                        grid = props.get("gridProperties", {})
                        check(integer(grid.get("rowCount"), y + 1) and integer(grid.get("columnCount"), x + 1),
                              error, "manual_review_required")
                        yield f"ピボット {show(props['title'])}!{cell(y+1, x+1)} の参照範囲", source


def _anchor_range(item, gid):
    anchor = item.get("position", {}).get("overlayPosition", {}).get("anchorCell")
    if not isinstance(anchor, dict):
        return None
    check(integer(anchor.get("rowIndex", 0), 0) and integer(anchor.get("columnIndex", 0), 0),
          "構成物の位置を判定できません．", "manual_review_required")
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
        yield f"名前付き範囲 {show(named.get('name', ''))}", named.get("range")
    for sheet in meta["sheets"]:
        yield from _pivot_references(sheet)
        owner = show(sheet["properties"]["title"])
        for i, slicer in enumerate(sheet.get("slicers", []), 1):
            yield f"スライサー {owner} #{i} の参照範囲", slicer.get("spec", {}).get("dataRange")
        for i, chart in enumerate(sheet.get("charts", []), 1):
            spec = chart.get("spec", {})
            sources = list(_chart_sources(spec))
            check(sources or "dataSourceChartProperties" in spec, "グラフの参照範囲を判定できません．", "manual_review_required")
            for source in sources:
                yield f"グラフ {owner} #{i} の参照範囲", source


def validate_destructive_structure(meta, batch, *, impacts=None):
    """Only fully located impacts can be submitted for additional human approval."""
    if not batch.removals:
        return
    arrays = ("merges", "conditionalFormats", "filterViews", "protectedRanges", "charts",
              "bandedRanges", "tables", "slicers", "drawings", "embeddedImages",
              "commentAnchors", "rowGroups", "columnGroups", "developerMetadata")
    references = {}
    for kind, area in _referenced_ranges(meta):
        check(isinstance(area, dict) and integer(area.get("sheetId", 0), 0, 2**31 - 1)
              and area.get("sheetId", 0) in batch.names,
              "参照先のタブを判定できません．手動で確認してください．", "manual_review_required")
        references.setdefault(area.get("sheetId", 0), []).append((kind, area))
    for number, name, (height, width), item in batch.removals:
        sheet = next((s for s in meta["sheets"] if s["properties"]["title"] == name), None)
        check(sheet is not None and all(isinstance(sheet.get(key, []), list) for key in arrays),
              "削除対象の構成を取得できませんでした．", "manual_review_required")
        sheet_id = sheet["properties"].get("sheetId", 0)
        check(not sheet.get("developerMetadata"), "削除対象タブに開発者メタデータがあります．", "manual_review_required")
        axis = item.get("axis")
        start = item.get("start", 1) - 1
        end = start + item.get("count", 0)
        structures = [("結合範囲", r) for r in sheet.get("merges", [])]
        for rule in sheet.get("conditionalFormats", []):
            check(rule.get("ranges"), "条件付き書式の影響範囲を判定できません．", "manual_review_required")
            structures.extend(("条件付き書式", r) for r in rule["ranges"])
        for key, kind in (("filterViews", "フィルタ"), ("protectedRanges", "保護範囲"),
                          ("bandedRanges", "バンディング"), ("tables", "表"), ("commentAnchors", "コメント")):
            structures.extend((kind, obj.get("range")) for obj in sheet.get(key, []))
        if "basicFilter" in sheet:
            structures.append(("フィルタ", sheet["basicFilter"].get("range")))
        for key, kind in (("charts", "グラフ"), ("slicers", "スライサー"),
                          ("drawings", "図形"), ("embeddedImages", "画像")):
            structures.extend((kind, _anchor_range(obj, sheet_id)) for obj in sheet.get(key, []))
        for dim, key, extent, unit in (("ROWS", "rowGroups", height, "行"), ("COLUMNS", "columnGroups", width, "列")):
            if axis and axis != dim:
                continue
            for group in sheet.get(key, []):
                span = group.get("range", {})
                first, last = span.get("startIndex", 0), span.get("endIndex", extent)
                check(span.get("dimension") == dim and span.get("sheetId", sheet_id) == sheet_id
                      and integer(first, 0, extent) and integer(last, first + 1, extent),
                      "行・列グループの影響範囲を判定できません．", "manual_review_required")
                if not axis or (first < end and start < last):
                    _impact(impacts, number, f"{unit}グループ {first+1}～{last} {unit}目")
        structures.extend(references.get(sheet_id, ()))
        for kind, area in structures:
            check(isinstance(area, dict) and integer(area.get("sheetId", sheet_id), 0, 2**31 - 1),
                  "構成物の影響範囲を判定できません．", "manual_review_required")
            if area.get("sheetId", sheet_id) != sheet_id:
                continue
            top, left, bottom, right = _bounds(area, (height, width))
            if axis == "ROWS" and (bottom <= start or end <= top):
                continue
            if axis == "COLUMNS" and (right <= start or end <= left):
                continue
            _impact(impacts, number, f"{kind}　{show(name)}!{cell(top+1, left+1)}:{cell(bottom, right)}")


def changed_runs(update, previous, name, batch):
    """Emit exact rectangles. A range with holes would clear the skipped cells."""
    grid = update["range"]
    gid = grid["sheetId"]
    for y, row in enumerate(update["rows"], grid["startRowIndex"]):
        run = []
        for x, entry in enumerate(row["values"], grid["startColumnIndex"]):
            old = previous.get((gid, y, x), {})
            value = entry.get("userEnteredValue", {})
            check(not ("pivotTable" in old or "dataSourceTable" in old
                       or ("effectiveValue" in old and not old.get("userEnteredValue"))),
                  "計算結果・ピボット・データソース表のセルです．生成元を確認してください．", "manual_review_required")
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
    batch.unchanged = set()
    for index, (item, request) in enumerate(zip(plan.changes, batch.requests, strict=True)):
        if item["op"] == "write":
            update = request["updateCells"]
            if item["sheet"] in plan.tabs:
                active = {}
                current_row = None
                batch.unchanged.add(index)
                for part in changed_runs(update, previous, item["sheet"], batch):
                    batch.unchanged.discard(index)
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
        elif "formula" in item or item.get("type") == "ONE_OF_RANGE":
            batch.formulas = True
        requests.append(request)
        if item["op"] == "duplicate":
            # Keep one entry per proposal until the final batch expansion.
            requests.append({"updateSheetProperties": {"fields": "hidden", "properties": {
                "sheetId": request["duplicateSheet"]["newSheetId"], "hidden": item.get("hidden", False)}}})
    batch.requests = requests
    batch.payload = check_batch_budget(batch)


def destructive(item, existing_tabs=None):
    return (item["op"] in ("delete", "remove", "unname")
            or item.get("action") == "delete" or item.get("clear") is True
            or (item["op"] == "write" and (existing_tabs is None or item["sheet"] in existing_tabs)
                and any(v is None or v == "" for row in item["values"] for v in row)))


def approval_groups(plan, *, _analysis_cache=None):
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
                   if item["op"] in ("add", "duplicate", "rename", "name", "redefine")]
    if definitions:
        from spsheet_get.formula import normalized_name, roles

        refs = {}
        analyses = {} if _analysis_cache is None else _analysis_cache
        for index, item in definitions:
            kind = "sheet" if item["op"] in ("add", "duplicate", "rename") else "name"
            name = item.get("title", item["sheet"]) if kind == "sheet" else item["name"]
            refs.setdefault((kind, normalized_name(name)), []).append(index)
        for i, item in enumerate(changes):
            for expression, analysis in analyzed_expressions(item, analyses):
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
    return [not any(destructive(plan.changes[i], plan.tabs) for i in group) for group in groups]


def selected_plan(plan, groups, selected, *, _analysis_cache=None):
    check(groups == approval_groups(plan, _analysis_cache=_analysis_cache)
          and all(type(on) is bool for on in selected),
          "選択肢が元の提案と一致しません．")
    indices = {i for group, on in zip(groups, selected, strict=True) if on for i in group}
    changes = [item for i, item in enumerate(plan.changes) if i in indices]
    check(changes, "適用する変更を選んでください．")
    selected_plan = ChangePlan(plan.spreadsheet_id, plan.purpose, dict(plan.tabs), changes, plan.checks)
    ids = getattr(plan, "_op_ids", range(len(plan.changes)))
    object.__setattr__(selected_plan, "_op_ids", tuple(ids[i] for i in sorted(indices)))
    object.__setattr__(selected_plan, "_source_proposal", getattr(plan, "_source_proposal", plan))
    return selected_plan
