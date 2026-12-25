"""Compile a closed set of human-reviewable operations into one Sheets batch."""

import copy
import hashlib
import json
import math
import re
import secrets
import weakref
from dataclasses import asdict, dataclass, field
from typing import Any, NamedTuple
from urllib.parse import quote_plus

from spsheet_core import ID, MAX_COLUMN, cell, column, column_number, json_bytes, parse_cell, projects, quote_sheet
from spsheet_core.google import is_splittable_grid_error, metadata_sheets

from . import formatting
from .plan import (
    FUNCTIONS,
    LOCAL_TAB_CELLS,
    MAX_SAFE_INTEGER,
    Pivot,
    ReviewError,
    check,
    formula_text,
    integer,
    label,
)


class SendRejected(Exception):
    """Sheets answered the batch with a client error, so none of it was applied."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status

    def __str__(self):
        return f"Googleが変更を受け付けませんでした（HTTP {self.status}）．変更は適用されていません．共有権限と対象を確認してください．"


def valid_range_name(name):
    return (
        label(name, 250)
        and not name[0].isnumeric()
        and re.fullmatch(r"\w+", name)
        and not name.casefold().startswith(("true", "false"))
        and parse_cell(name, absolute=False) is None
        and not re.fullmatch(r"[Rr][0-9]*[Cc][0-9]*", name)
    )


def title(name):
    check(label(name) and not re.search(r"[:\\/?*\[\]]", name), "タブ名を確認してください．")


def show(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def canonical(value):
    return json_bytes(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def area(gid, text, size):
    check(isinstance(text, str), "範囲は A1 または A1:C5 の形式で指定してください．")
    parts = text.split(":")
    first = parse_cell(parts[0], any_case=False, absolute=False, row_digits=8) if len(parts) in (1, 2) else None
    last = parse_cell(parts[-1], any_case=False, absolute=False, row_digits=8) if first else None
    check(first and last, "範囲は A1 または A1:C5 の形式で指定してください．")
    x, y = first[1] - 1, first[0] - 1
    right, bottom = last[1], last[0]
    check(x < right <= size[1] and y < bottom <= size[0], "範囲がタブの外にあります．")
    return dict(sheetId=gid, startRowIndex=y, endRowIndex=bottom, startColumnIndex=x, endColumnIndex=right)


def blank(value):
    """Whether a value leaves a cell empty: null or "" in a proposal, or the userEnteredValue of either."""
    return value in (None, "", {}, {"stringValue": ""})


def entered(value):
    if value is None:
        return {}
    if type(value) is bool:
        return {"boolValue": value}
    if type(value) in (int, float):
        check(abs(value) <= MAX_SAFE_INTEGER and math.isfinite(value))
        return {"numberValue": value}
    if isinstance(value, str):
        check(len(value) <= 50000)
        return {"stringValue": value}
    check(isinstance(value, dict) and set(value) == {"formula"})
    text = value["formula"]
    check(formula_text(text))
    return {"formulaValue": text}


def chart(grid, kind, name, anchor):
    check(kind in ("LINE", "COLUMN", "BAR", "AREA", "SCATTER", "COMBO", "PIE", "HISTOGRAM") and label(name))
    start, end = grid["startColumnIndex"], grid["endColumnIndex"]
    check(grid["endRowIndex"] > grid["startRowIndex"] + 1)
    if kind == "HISTOGRAM":
        check(end > start, "ヒストグラムには数値列を1列以上指定してください．")
    elif kind == "PIE":
        check(end == start + 2, "円グラフには分類列と数値列を1列ずつ指定してください．")
    else:
        check(end > start + 1)

    def data(col):
        source = dict(grid, startColumnIndex=col, endColumnIndex=col + 1)
        return {"sourceRange": {"sources": [source]}}

    if kind == "PIE":
        spec = {"pieChart": dict(domain=data(start), series=data(start + 1))}
    elif kind == "HISTOGRAM":
        spec = {"histogramChart": dict(series=[{"data": data(i)} for i in range(start, end)])}
    elif kind == "COMBO":
        basic = dict(
            chartType="COMBO",
            headerCount=1,
            domains=[{"domain": data(start)}],
            series=[dict(series=data(i), type="COLUMN" if i == start + 1 else "LINE") for i in range(start + 1, end)],
        )
        spec = {"basicChart": basic}
    else:
        basic = dict(
            chartType=kind,
            headerCount=1,
            domains=[{"domain": data(start)}],
            series=[{"series": data(i)} for i in range(start + 1, end)],
        )
        spec = {"basicChart": basic}
    pos = dict(sheetId=anchor["sheetId"], rowIndex=anchor["startRowIndex"], columnIndex=anchor["startColumnIndex"])
    return {"chart": {"spec": {"title": name, **spec}, "position": {"overlayPosition": {"anchorCell": pos}}}}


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
    dimensions: dict = field(
        default_factory=dict
    )  # change index -> {(axis, 1-based): {pixelSize, hiddenByUser}} from snapshot
    merge_losses: dict = field(default_factory=dict)  # change index -> deletion lines for values a merge discards
    before_lines: dict = field(default_factory=dict)  # change index -> one before/after line from snapshot


# Visible ASCII only: other characters can make the reviewed address look like another one.
_EMAIL = re.compile(r"(?:(?![@,])[!-~])+@(?:(?![@,])[!-~])+\.(?:(?![@,])[!-~])+")

ID_OPERATIONS = {
    "write",
    "format",
    "validation",
    "conditional",
    "sort",
    "visibility",
    "tabColor",
    "freeze",
    "chartUpdate",
    "chartDelete",
    "chartPosition",
    "pivotUpdate",
    "pivotDelete",
    "bandingAdd",
    "bandingUpdate",
    "bandingDelete",
    "groupAdd",
    "groupDelete",
    "groupUpdate",
    "textFormatRuns",
    "spreadsheetProperties",
    "protect",
    "unprotect",
}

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
    "freeze": ("行・列を固定", "frozenRows frozenCols"),
    "merge": ("セルを結合", "range mode"),
    "unmerge": ("結合を解除", "range"),
    "dimension": ("行・列の幅・高さを変更", "axis start count"),
    "note": ("メモを設定", "range text"),
    "chartUpdate": ("グラフを更新", "id range kind title"),
    "chartDelete": ("グラフを削除", "id"),
    "chartPosition": ("グラフの位置を変更", "id anchor width height"),
    "textFormatRuns": ("文字の一部に書式を設定", "range runs"),
    "spreadsheetProperties": ("地域と時刻の設定を変更", "locale timeZone"),
    "pivotUpdate": ("ピボットテーブルを更新", "range source area groups metrics"),
    "pivotDelete": ("ピボットテーブルを削除", "range"),
    "bandingAdd": ("交互の背景色を追加", "range firstBandColor secondBandColor"),
    "bandingUpdate": ("交互の背景色を更新", "id range firstBandColor secondBandColor"),
    "bandingDelete": ("交互の背景色を削除", "id"),
    "groupAdd": ("行・列をグループ化", "axis start count"),
    "groupDelete": ("行・列のグループ化を解除", "axis start count"),
    "groupUpdate": ("行・列グループの折りたたみを変更", "axis start count collapsed"),
    "protect": ("保護を追加", "range warningOnly editors"),
    "unprotect": ("保護を解除", "id"),
}

# Operations whose current objects must be read into the snapshot metadata so
# that compile can verify them and the observed digest can bind them.
OBJECT_OPERATIONS = frozenset(
    (
        "chartUpdate",
        "chartDelete",
        "chartPosition",
        "bandingAdd",
        "bandingUpdate",
        "bandingDelete",
        "groupAdd",
        "groupDelete",
        "groupUpdate",
        "unprotect",
    )
)


LABELS = {
    "italic": "斜体",
    "underline": "下線",
    "strikethrough": "取り消し線",
    "fontFamily": "フォント",
    "fontSize": "文字サイズ",
    "textColor": "文字色",
    "horizontalAlignment": "水平配置",
    "verticalAlignment": "垂直配置",
    "wrap": "折り返し",
    "pattern": "表示パターン",
    "borders": "罫線",
    "rows": "行数",
    "cols": "列数",
    "title": "名前",
    "before": "移動先（この位置の前）",
    "column": "基準列",
    "order": "順序",
    "bold": "太字",
    "background": "背景色",
    "number": "表示形式",
    "formula": "条件式",
    "choices": "選択肢",
    "kind": "種類",
    "anchor": "配置先",
    "name": "名前",
    "id": "ID",
    "source": "元タブ",
    "area": "集計範囲",
    "groups": "分類列",
    "metrics": "集計項目",
    "frozenRows": "固定する行数",
    "frozenCols": "固定する列数",
    "mode": "結合方法",
    "size": "サイズ",
    "hidden": "非表示",
    "text": "メモ",
    "firstBandColor": "最初の帯の色",
    "secondBandColor": "次の帯の色",
    "collapsed": "折りたたむ",
    "width": "幅",
    "height": "高さ",
    "locale": "地域",
    "timeZone": "時刻",
    "runs": "部分書式",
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
    if not (
        isinstance(metrics, list)
        and metrics
        and all(
            isinstance(m, list)
            and len(m) == 3
            and isinstance(m[0], str)
            and m[0] in FUNCTIONS
            and isinstance(m[1], str)
            and isinstance(m[2], str)
            for m in metrics
        )
    ):
        return show(metrics)
    return "，".join(f"{name}（{col}列の{FUNCTIONS[op]}）" for op, col, name in metrics)


def _describe_groups(groups):
    if not (
        isinstance(groups, list)
        and groups
        and all(isinstance(col, str) and re.fullmatch(r"[A-Z]{1,3}", col) for col in groups)
    ):
        return show(groups)
    return "，".join(f"{col}列" for col in groups)


def _describe_choices(choices):
    if not (isinstance(choices, list) and choices and all(isinstance(item, str) for item in choices)):
        return show(choices)
    return "，".join(show(item) for item in choices)


_RELATIVE_DATE_LABELS = {"TODAY": "今日", "YESTERDAY": "昨日", "TOMORROW": "明日"}


def _describe_condition_values(values):
    if not (
        isinstance(values, list)
        and values
        and all(
            isinstance(item, str)
            or type(item) in (int, float)
            or (
                isinstance(item, dict)
                and set(item) == {"relativeDate"}
                and item["relativeDate"] in _RELATIVE_DATE_LABELS
            )
            for item in values
        )
    ):
        return show(values)
    return "，".join(
        _RELATIVE_DATE_LABELS[item["relativeDate"]] if isinstance(item, dict) else show(item) for item in values
    )


_GRADIENT_POINT_LABELS = {
    "MIN": "最小値",
    "MAX": "最大値",
    "NUMBER": "数値",
    "PERCENT": "パーセント",
    "PERCENTILE": "パーセンタイル",
}


def _describe_gradient(spec):
    if not (
        isinstance(spec, dict)
        and {"minpoint", "maxpoint"} <= set(spec)
        and set(spec) <= {"minpoint", "midpoint", "maxpoint"}
        and all(
            isinstance(point, dict)
            and set(point) <= {"type", "value", "color"}
            and point.get("type") in _GRADIENT_POINT_LABELS
            and isinstance(point.get("color"), str)
            and (point["type"] in ("MIN", "MAX") or "value" in point)
            for point in spec.values()
        )
    ):
        return show(spec)
    parts = []
    for label, key in (("最小", "minpoint"), ("中間", "midpoint"), ("最大", "maxpoint")):
        if key not in spec:
            continue
        point = spec[key]
        text = f"{label} {_GRADIENT_POINT_LABELS[point['type']]}"
        if "value" in point:
            text += f" {point['value']}"
        parts.append(f"{text} {point['color']}")
    return "，".join(parts)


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
        elif (
            isinstance(spec, dict)
            and set(spec) <= {"style", "color"}
            and isinstance(spec.get("style"), str)
            and spec["style"] in _BORDER_STYLE_LABELS
            and ("color" not in spec or isinstance(spec["color"], str))
        ):
            style_name = _BORDER_STYLE_LABELS[spec["style"]]
            color = spec.get("color") if spec["style"] != "NONE" else None
            parts.append(f"{edge_label} {style_name}" + (f" {color}" if color else ""))
        else:
            return show(borders)
    return "，".join(parts)


MERGE_MODES = ("MERGE_ALL", "MERGE_COLUMNS", "MERGE_ROWS")
_MERGE_MODE_LABELS = {"MERGE_ALL": "全体を結合", "MERGE_COLUMNS": "列方向に結合", "MERGE_ROWS": "行方向に結合"}


def _describe_mode(mode):
    return _MERGE_MODE_LABELS.get(mode, show(mode))


def _note_display(value):
    if not isinstance(value, str) or not value:
        return "メモなし"
    if len(value) <= 100:
        return show(value)
    return show(value[:100]) + f" …（{len(value)}文字）"


def _span_label(axis, start, count):
    if axis == "ROWS":
        return str(start) if count == 1 else f"{start}〜{start + count - 1}"
    return column(start) if count == 1 else f"{column(start)}〜{column(start + count - 1)}"


def _dimension_before(item, before):
    axis, start, count = item["axis"], item["start"], item["count"]
    unit = "行" if axis == "ROWS" else "列"
    span = _span_label(axis, start, count)
    what = "高さ" if axis == "ROWS" else "幅"
    if "size" in item:
        px = [before.get((axis, i), {}).get("pixelSize") for i in range(start, start + count)]
        shown = "混在" if len(set(px)) > 1 else "既定" if px[0] is None else px[0]
        return f"{unit} {span} の{what} {shown} → {item['size']} px"
    if "hidden" in item:
        states = [before.get((axis, i), {}).get("hiddenByUser") for i in range(start, start + count)]
        shown = "非表示" if all(states) else "表示" if not any(states) else "混在"
        return f"{unit} {span} 非表示：{shown} → {'非表示' if item['hidden'] else '表示'}"
    return f"{unit} {span} を自動調整（変更後の値は適用時に決まります）"


def _merge_rect(area_range):
    gid = area_range.get("sheetId", 0)
    top = area_range.get("startRowIndex", 0)
    left = area_range.get("startColumnIndex", 0)
    return (gid, top, area_range.get("endRowIndex", top + 1), left, area_range.get("endColumnIndex", left + 1))


def _merge_discards(grid, mode, row, col):
    """Each row or column of a directional merge has its own anchor."""
    top, left = grid["startRowIndex"], grid["startColumnIndex"]
    return (
        top <= row < grid["endRowIndex"]
        and left <= col < grid["endColumnIndex"]
        and ((mode != "MERGE_ROWS" and row != top) or (mode != "MERGE_COLUMNS" and col != left))
    )


def _sheet_merges(meta, gid):
    if not meta:
        return []
    sheet = next((s for s in meta.get("sheets", []) if s.get("properties", {}).get("sheetId", 0) == gid), None)
    merges = sheet.get("merges", []) if sheet else []
    return merges if isinstance(merges, list) else []


def _lost_by_merge(data):
    """Whether a non-anchor cell holds content that merging discards."""
    effective = data.get("effectiveValue")
    return bool(
        data.get("userEnteredValue")
        or "note" in data
        or "dataValidation" in data
        or "pivotTable" in data
        or "dataSourceTable" in data
        or (isinstance(effective, dict) and effective and effective != {"stringValue": ""})
    )


def _existing_merge_non_anchor(meta, gid, row, col):
    """Cells inside an existing merge other than its top-left anchor."""
    for other in _sheet_merges(meta, gid):
        _, top, bottom, left, right = _merge_rect(other)
        if top <= row < bottom and left <= col < right and (row, col) != (top, left):
            return True
    return False


def _existing_merge_overlaps(meta, gid, grid):
    _, top, bottom, left, right = _merge_rect(grid)
    for other in _sheet_merges(meta, gid):
        _, other_top, other_bottom, other_left, other_right = _merge_rect(other)
        if top < other_bottom and other_top < bottom and left < other_right and other_left < right:
            return True
    return False


_OPTION_FORMATTERS = {
    "metrics": _describe_metrics,
    "groups": _describe_groups,
    "choices": _describe_choices,
    "borders": _describe_borders,
    "mode": _describe_mode,
    "values": _describe_condition_values,
    "gradient": _describe_gradient,
}


def describe_options(options):
    style_options = options.pop("style", {})
    check(
        isinstance(style_options, dict) and set(style_options) <= formatting.STYLE_KEYS,
        "style の項目を確認してください．折り返しは wrap で指定します．",
    )
    options.update(style_options)
    return "　".join(
        f"{LABELS[key]} {_OPTION_FORMATTERS[key](value) if key in _OPTION_FORMATTERS else show(value)}"
        for key, value in options.items()
        if key not in ("axis", "start", "count", "collapsed")
    )


def insertion_position(position, order, tabs, names):
    if position == "last":
        return len(order), "末尾"
    if position == "first":
        return 0, "先頭"
    check(
        isinstance(position, dict) and set(position) in ({"before"}, {"after"}),
        "position は first，last，before または after の指定が必要です．",
    )
    side, anchor = next(iter(position.items()))
    check(
        type(anchor) is int and anchor in tabs.values() and anchor in order,
        "配置の基準には tabs にある削除前のタブIDを指定してください．",
    )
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
    if item.get("type") == "ONE_OF_RANGE" and "source" in item:
        expressions.append(item["source"])
    # Generic condition values can also carry formulas (CUSTOM_FORMULA and
    # date conditions such as "=TODAY()"); write values are lists of rows.
    if isinstance(item.get("values"), list):
        expressions.extend(value for value in item["values"] if isinstance(value, str) and value.startswith("="))
    if isinstance(item.get("values"), list):
        expressions.extend(
            value["formula"]
            for row in item["values"]
            if isinstance(row, list)
            for value in row
            if isinstance(value, dict)
        )
    return expressions


def analyzed_expressions(item, cache):
    from spsheet_get.formula import analyze

    for expression in formula_expressions(item):
        analysis = cache.get(expression)
        if analysis is None:
            analysis = analyze(expression, decimal_comma=None)
            cache[expression] = analysis
        yield expression, analysis


def tab_key(name):
    """Tab names that Sheets may treat as the same share a key."""
    from spsheet_get.formula import normalized_name

    return normalized_name(name)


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
        names = {tab_key(k) for k in live} | {tab_key(k) for k in tabs}
        self.names = names
        sizes, ids = {}, dict(tabs)
        self.sizes, self.ids = sizes, ids
        for name, gid in tabs.items():
            if name != f"sheet_id:{gid}":
                title(name)
            check(integer(gid, 0, 2**31 - 1))
            sizes[name] = (LOCAL_TAB_CELLS, MAX_COLUMN)
            if meta:
                tab = (
                    next((p for p in live.values() if p.get("sheetId", 0) == gid), None)
                    if name == f"sheet_id:{gid}"
                    else live.get(name)
                )
                check(
                    tab and tab.get("sheetId", 0) == gid and tab.get("sheetType") == "GRID",
                    "対象タブの名前・ID・種類が一致しません．",
                    "target_changed",
                )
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
            check(
                isinstance(guard, dict)
                and set(guard) in ({"sheet", "range"}, {"sheet", "range", "artifact"})
                and isinstance(guard["sheet"], str)
                and guard["sheet"] in tabs
                and isinstance(guard["range"], str),
                "checks には既存タブと照合範囲を指定してください．",
            )
            name = guard["sheet"]
            grid = area(ids[name], guard["range"], sizes[name])
            if "artifact" in guard:
                from spsheet_core.outcome import validate_public_artifact_ref

                ref = guard["artifact"]
                validate_public_artifact_ref(ref)
                check(ref["scope"] in ("cells", "header"), "照合にはセル共有の参照を指定してください．")
            batch.observations.append((0, name, grid, guard))
        self.touched, self.structural, self.written = set(), set(), set()
        self.chart_positions, self.text_runs, self.text_formatted = {}, set(), set()
        self.claims = {}  # (kind, id) -> parts changed by this plan; None once deleted
        self.book_properties = set()
        self.plan_merges, self.noted = {}, set()  # gid -> [(grid, mode)]; noted cells
        self.pivot_outputs, self.pivot_cells = {}, set()  # gid -> anchors written; every pivot anchor touched
        self.plan_groups = set()  # (gid, axis, start, count)
        self.append_only, self.cond_state = {}, {}
        self.allocated = {s.get("sheetId", 0) for s in live.values()} | set(ids.values())
        self.visible = {s.get("sheetId", 0) for s in live.values() if not s.get("hidden", False)}
        tab_order = list(batch.names) if meta else list(ids.values())
        if meta and any(isinstance(i, dict) and isinstance(i.get("position"), dict) for i in changes):
            indices = [p.get("index", 0) for p in live.values()]
            check(
                all(type(i) is int for i in indices) and sorted(indices) == list(range(len(tab_order))),
                "タブの並び順を確認できません．",
                "target_changed",
            )
            tab_order = [gid for _, gid in sorted(zip(indices, tab_order))]
        self.tab_order = tab_order
        self.copies = set()
        self.book_cells = _book_cell_total(live) if meta else None

    def claim(self, kind, object_id, parts, message):
        """Refuse a second change to the same part of an existing object; parts=None deletes the whole object."""
        held = self.claims.get((kind, object_id), set())
        check(held is not None and not (held if parts is None else held & parts), message)
        self.claims[kind, object_id] = None if parts is None else held | parts

    def track_cells(self, delta):
        if self.book_cells is None:
            return
        self.book_cells += delta
        check(self.book_cells <= LOCAL_TAB_CELLS, "ブック全体のセル数が上限（1,000万セル）を超えます．")

    def add_new_tab(self, name, item):
        check(tab_key(name) not in self.names, "同名のタブがあります．")
        self.names.add(tab_key(name))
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
        check(tab_key(new_title) not in self.names)
        self.names.add(tab_key(new_title))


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


def _meta_sheet(meta, gid):
    return next(
        (s for s in meta["sheets"] if isinstance(s, dict) and s.get("properties", {}).get("sheetId", 0) == gid), None
    )


def _range_a1(grid):
    """A1 coordinates (no sheet name) for one GridRange, for review lines."""
    if not isinstance(grid, dict):
        return show(grid)
    top, left = grid.get("startRowIndex", 0), grid.get("startColumnIndex", 0)
    bottom, right = grid.get("endRowIndex"), grid.get("endColumnIndex")
    if (
        any(type(v) is not int or v < 0 for v in (top, left))
        or (bottom is not None and (type(bottom) is not int or bottom <= top))
        or (right is not None and (type(right) is not int or right <= left))
    ):
        return show(grid)
    first = cell(top + 1, left + 1)
    if bottom is None and right is None:
        return first + ":"
    last = f"{column(right) if right else ''}{bottom or ''}"
    return first if first == last else f"{first}:{last}"


def _bounding_range(sources):
    boxes = [
        s
        for s in sources
        if isinstance(s, dict)
        and all(type(s.get(k, 0)) is int and s.get(k, 0) >= 0 for k in ("startRowIndex", "startColumnIndex"))
    ]
    if not boxes:
        return None
    return _range_a1(
        dict(
            startRowIndex=min(s.get("startRowIndex", 0) for s in boxes),
            startColumnIndex=min(s.get("startColumnIndex", 0) for s in boxes),
            endRowIndex=max(s["endRowIndex"] for s in boxes if type(s.get("endRowIndex")) is int)
            if any(type(s.get("endRowIndex")) is int for s in boxes)
            else None,
            endColumnIndex=max(s["endColumnIndex"] for s in boxes if type(s.get("endColumnIndex")) is int)
            if any(type(s.get("endColumnIndex")) is int for s in boxes)
            else None,
        )
    )


_CHART_KIND_LABELS = {
    "LINE": "折れ線",
    "COLUMN": "縦棒",
    "BAR": "横棒",
    "AREA": "面",
    "SCATTER": "散布図",
    "pieChart": "円グラフ",
    "histogramChart": "ヒストグラム",
    "bubbleChart": "バブル図",
    "orgChart": "組織図",
    "waterfallChart": "滝グラフ",
    "candlestickChart": "ローソク足グラフ",
    "treemapChart": "ツリーマップ",
    "scorecardChart": "スコアカード",
}


def _chart_kind_label(spec):
    basic = spec.get("basicChart") if isinstance(spec, dict) else None
    if isinstance(basic, dict) and isinstance(basic.get("chartType"), str):
        return _CHART_KIND_LABELS.get(basic["chartType"], basic["chartType"])
    for key, label in _CHART_KIND_LABELS.items():
        if isinstance(spec, dict) and key in spec:
            return label
    return "種類不明"


_CHART_KIND_KEYS = (
    "basicChart",
    "pieChart",
    "bubbleChart",
    "candlestickChart",
    "orgChart",
    "histogramChart",
    "waterfallChart",
    "treemapChart",
    "scorecardChart",
)

# ChartSpec fields outside the kind bodies, and the body/entry fields each
# kind actually carries. Anything else in a fetched spec is not sent back.
_CHART_SPEC_KEYS = (
    "altText",
    "backgroundColor",
    "backgroundColorStyle",
    "dataSourceChartProperties",
    "filterSpecs",
    "fontName",
    "hiddenDimensionStrategy",
    "maximized",
    "sortSpecs",
    "subtitle",
    "subtitleTextFormat",
    "subtitleTextPosition",
    "titleTextFormat",
    "titleTextPosition",
)
_CHART_BODY_KEYS = {
    "basicChart": {
        "axis",
        "chartType",
        "compareMode",
        "domains",
        "headerCount",
        "interpolateNulls",
        "legendPosition",
        "lineSmoothing",
        "series",
        "stackedType",
        "threeDimensional",
        "totalDataLabel",
    },
    "pieChart": {"domain", "legendPosition", "pieHole", "series", "threeDimensional"},
    "histogramChart": {"bucketSize", "legendPosition", "outlierPercentile", "series", "showItemDividers"},
}
_CHART_ENTRY_KEYS = {
    "basicChart": {
        "domains": {"domain", "reversed"},
        "series": {
            "color",
            "colorStyle",
            "dataLabel",
            "lineStyle",
            "pointStyle",
            "series",
            "styleOverrides",
            "targetAxis",
            "type",
        },
    },
    "histogramChart": {"series": {"barColor", "barColorStyle", "data"}},
}


def _chart_kind_key(requested):
    if requested == "PIE":
        return "pieChart"
    if requested == "HISTOGRAM":
        return "histogramChart"
    return "basicChart"


def _existing_chart_kind(spec):
    """Canonical kind of an existing spec, or None when it carries no kind key."""
    if not isinstance(spec, dict):
        return None
    if isinstance(spec.get("pieChart"), dict):
        return "PIE"
    if isinstance(spec.get("histogramChart"), dict):
        return "HISTOGRAM"
    basic = spec.get("basicChart")
    if (
        isinstance(basic, dict)
        and isinstance(basic.get("chartType"), str)
        and basic["chartType"] not in ("BASIC_CHART_TYPE_UNSPECIFIED", "")
    ):
        return basic["chartType"]
    for key in _CHART_KIND_KEYS:
        if key in spec and key not in ("basicChart", "pieChart", "histogramChart"):
            return key
    return None


def _merged_chart_spec(found_spec, built_spec, kind):
    """Full-replacement spec preserving settings the rebuild does not decide.

    updateChartSpec without a field mask replaces the whole spec, so every
    unrelated ChartSpec setting (subtitle, background, font, sortSpecs and
    the like) and every basic/pie/histogram setting the fresh body does not
    set (legend, stacking, series extras) is carried over from the existing
    spec. Stray keys that are not part of a ChartSpec -- a leftover ``fields``
    or another kind's body -- are dropped instead of being sent back.
    """
    kind_key = _chart_kind_key(kind)
    old = found_spec if isinstance(found_spec, dict) else {}
    result = {}
    for key, value in old.items():
        if key not in _CHART_SPEC_KEYS or key == "dataSourceChartProperties":
            continue
        result[key] = copy.deepcopy(value)
    body = copy.deepcopy(built_spec[kind_key])
    old_body = old.get(kind_key) if isinstance(old.get(kind_key), dict) else {}

    def carry_chart_data(fresh_data, stale_data):
        # ChartData settings the rebuild does not decide (aggregateType and
        # the like) stay with their series; sourceRange is rebuilt.
        if isinstance(fresh_data, dict) and isinstance(stale_data, dict):
            for extra, value in stale_data.items():
                if extra in ("aggregateType", "columnReference", "groupRule") and extra not in fresh_data:
                    fresh_data[extra] = copy.deepcopy(value)

    for key, value in old_body.items():
        if key in _CHART_BODY_KEYS.get(kind_key, set()) and key not in body:
            body[key] = copy.deepcopy(value)
    # headerCount exists only on BasicChartSpec and is not decided by the
    # proposal (chart() always builds 1), so an existing count survives the
    # rebuild, and an unspecified one stays unspecified instead of gaining
    # the built default.
    if kind_key == "basicChart":
        if "headerCount" in old_body:
            body["headerCount"] = copy.deepcopy(old_body["headerCount"])
        else:
            body.pop("headerCount", None)
    for key in ("domains", "series"):
        fresh, stale = body.get(key), old_body.get(key)
        if isinstance(fresh, list) and isinstance(stale, list):
            # Carry extras positionally even when the count changed: the
            # surviving series keep their settings, and the caller reports
            # the series that disappear instead of dropping them silently.
            entry_keys = _CHART_ENTRY_KEYS.get(kind_key, {}).get(key, set())
            for new_entry, old_entry in zip(fresh, stale):
                if isinstance(new_entry, dict) and isinstance(old_entry, dict):
                    for extra, value in old_entry.items():
                        if extra in entry_keys and extra not in new_entry:
                            new_entry[extra] = copy.deepcopy(value)
                    # A COMBO series type is not decided by the proposal
                    # (chart() defaults to COLUMN then LINE), so keep the
                    # existing type of the series at the same position; an
                    # unspecified type stays unspecified instead of gaining
                    # the built default.
                    if key == "series" and kind == "COMBO":
                        if "type" in old_entry:
                            new_entry["type"] = copy.deepcopy(old_entry["type"])
                        else:
                            new_entry.pop("type", None)
                    for nested in ("domain", "series", "data"):
                        carry_chart_data(new_entry.get(nested), old_entry.get(nested))
    if kind_key == "pieChart":
        for nested in ("domain", "series"):
            carry_chart_data(body.get(nested), old_body.get(nested))
    result[kind_key] = body
    result["title"] = built_spec["title"]
    return result


def _chart_series_count(spec, kind_key):
    body = spec.get(kind_key) if isinstance(spec, dict) else None
    if not isinstance(body, dict):
        return None
    if kind_key == "pieChart":
        return 1 if isinstance(body.get("series"), dict) else None
    series = body.get("series")
    return len(series) if isinstance(series, list) else None


def _chart_data_nodes(spec, kind_key):
    """ChartData nodes of a spec body in built order, or None if unreadable."""
    body = spec.get(kind_key) if isinstance(spec, dict) else None
    if not isinstance(body, dict):
        return None
    if kind_key == "pieChart":
        return [body.get("domain"), body.get("series")]
    if kind_key == "histogramChart":
        series = body.get("series")
        if series is None:
            return []
        if not isinstance(series, list):
            return None
        return [entry.get("data") if isinstance(entry, dict) else None for entry in series]
    domains, series = body.get("domains"), body.get("series")
    if (domains is not None and not isinstance(domains, list)) or (series is not None and not isinstance(series, list)):
        return None
    return [entry.get("domain") if isinstance(entry, dict) else None for entry in domains or []] + [
        entry.get("series") if isinstance(entry, dict) else None for entry in series or []
    ]


def _normalized_chart_source(node, gid):
    """The single source of one ChartData node on gid, normalized, or None."""
    if not isinstance(node, dict):
        return None
    source_range = node.get("sourceRange")
    if not isinstance(source_range, dict):
        return None
    sources = source_range.get("sources")
    if not isinstance(sources, list) or len(sources) != 1:
        return None
    source = sources[0]
    if not isinstance(source, dict) or set(source) - {
        "sheetId",
        "startRowIndex",
        "endRowIndex",
        "startColumnIndex",
        "endColumnIndex",
    }:
        return None
    values = {}
    # An omitted sheetId means sheet 0 (as elsewhere in this module), never
    # the chart's own sheet: on a non-zero sheet that would misread a
    # reference to sheet 0 as a same-sheet reference.
    for key, default in (("sheetId", 0), ("startRowIndex", 0), ("startColumnIndex", 0)):
        value = source.get(key, default)
        if type(value) is not int or value < 0:
            return None
        values[key] = value
    for key in ("endRowIndex", "endColumnIndex"):
        value = source.get(key)
        if type(value) is not int or value < 0:
            return None
        values[key] = value
    if (
        values["sheetId"] != gid
        or not values["startRowIndex"] < values["endRowIndex"]
        or not values["startColumnIndex"] < values["endColumnIndex"]
    ):
        return None
    return values


def _check_chart_sources_expressible(old_spec, kind, gid):
    """Reject existing references the single proposed range cannot represent.

    Cross-tab, multi-range, gapped or role-swapped references would otherwise
    be silently replaced by slices of the proposed rectangle while the
    bounding box is displayed as the current range. A spec whose references
    cannot be read at all -- a basicChart without exactly one domain or at
    least one series, a pie/histogram without its data, any node without a
    well-formed single sourceRange, or no sourceRange anywhere -- is
    rejected for manual review instead of being silently replaced.
    """
    kind_key = _chart_kind_key(kind)
    body = old_spec.get(kind_key) if isinstance(old_spec, dict) else None
    check(
        isinstance(body, dict),
        "既存グラフの参照範囲を確認できません．手動で確認してください．",
        "manual_review_required",
    )
    if kind_key == "basicChart":
        domains, series = body.get("domains"), body.get("series")
        check(
            isinstance(domains, list) and len(domains) == 1 and isinstance(series, list) and len(series) >= 1,
            "既存グラフはドメイン1つと系列1つ以上が必要です．手動で確認してください．",
            "manual_review_required",
        )
    elif kind_key == "histogramChart":
        series = body.get("series")
        check(
            isinstance(series, list) and len(series) >= 1,
            "既存グラフには系列が1つ以上必要です．手動で確認してください．",
            "manual_review_required",
        )
    nodes = _chart_data_nodes(old_spec, kind_key)
    check(nodes, "既存グラフの参照範囲を確認できません．手動で確認してください．", "manual_review_required")
    check(
        any(isinstance(node, dict) and "sourceRange" in node for node in nodes),
        "既存グラフの現在の参照範囲を確認できません．手動で確認してください．",
        "manual_review_required",
    )
    sources = [_normalized_chart_source(node, gid) for node in nodes]
    check(
        all(source is not None for source in sources),
        "既存グラフの参照は別タブまたは複数の範囲に分かれており，指定範囲で表せません．手動で確認してください．",
        "manual_review_required",
    )
    top = min(source["startRowIndex"] for source in sources)
    bottom = max(source["endRowIndex"] for source in sources)
    left = min(source["startColumnIndex"] for source in sources)
    right = max(source["endColumnIndex"] for source in sources)
    check(
        len(sources) == right - left
        and all(
            source
            == dict(
                sheetId=gid,
                startRowIndex=top,
                endRowIndex=bottom,
                startColumnIndex=left + index,
                endColumnIndex=left + index + 1,
            )
            for index, source in enumerate(sources)
        ),
        "既存グラフの参照は連続した範囲として表せません．手動で確認してください．",
        "manual_review_required",
    )


def _chart_before(entry):
    spec = entry.get("spec", {}) if isinstance(entry, dict) else {}
    title_text = spec.get("title") if isinstance(spec, dict) else None
    return (
        _chart_kind_label(spec),
        title_text if isinstance(title_text, str) else "",
        _bounding_range(list(_chart_sources(spec))) if isinstance(spec, dict) else None,
    )


def _find_chart(meta, gid, chart_id):
    sheet = _meta_sheet(meta, gid)
    charts = sheet.get("charts", []) if sheet else []
    if not isinstance(charts, list):
        return None, None
    for number, entry in enumerate(charts, 1):
        if isinstance(entry, dict) and entry.get("chartId") == chart_id:
            return number, entry
    return None, None


def _color_style_text(style):
    if isinstance(style, dict) and set(style) == {"themeColor"} and isinstance(style["themeColor"], str):
        return style["themeColor"]
    return _format_value(style)


def _find_banding(meta, gid, banding_id):
    sheet = _meta_sheet(meta, gid)
    entries = sheet.get("bandedRanges", []) if sheet else []
    if not isinstance(entries, list):
        return None
    # bandedRangeId is an integer (bandedRangeReference is a different type).
    return next(
        (
            e
            for e in entries
            if isinstance(e, dict) and type(e.get("bandedRangeId")) is int and e.get("bandedRangeId") == banding_id
        ),
        None,
    )


def _protection_text(entry, named_ranges):
    """One existing protection, for the review line of its removal."""
    grid = entry.get("range") or {}
    named = entry.get("namedRangeId")
    if named and not set(grid) - {"sheetId"}:
        found = next((n for n in named_ranges if n.get("namedRangeId") == named), None)
        check(found is not None, "保護されている範囲を確認できません．", "manual_review_required")
        area = found.get("range") or {}
        text = f"名前付き範囲 {show(found['name'])}" + (f"（{_range_a1(area)}）" if set(area) - {"sheetId"} else "")
    else:
        text = _range_a1(grid) if set(grid) - {"sheetId"} else "タブ全体"
    text += "（警告のみ）" if entry.get("warningOnly") else "（編集できる人を制限）"
    if entry.get("unprotectedRanges"):
        text += "　保護しない範囲 " + "，".join(map(_range_a1, entry["unprotectedRanges"]))
    return text + (f"　説明 {show(entry['description'])}" if entry.get("description") else "")


def _find_groups(meta, gid, axis, start, count):
    sheet = _meta_sheet(meta, gid)
    key = "rowGroups" if axis == "ROWS" else "columnGroups"
    entries = sheet.get(key, []) if sheet else []
    if not isinstance(entries, list):
        return []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entry.get("range"), dict)
        and entry["range"].get("dimension") == axis
        and entry["range"].get("sheetId", gid) == gid
        and entry["range"].get("startIndex", 0) == start - 1
        and entry["range"].get("endIndex") == start - 1 + count
        and type(entry["range"].get("startIndex", 0)) is int
        and type(entry["range"].get("endIndex")) is int
    ]


def _find_group(meta, gid, axis, start, count):
    groups = _find_groups(meta, gid, axis, start, count)
    # Several groups can share one range at different depths. Naming just the
    # range would pick one arbitrarily, so callers must stop instead.
    check(len(groups) <= 1, "対象の行・列グループを特定できません．手動で確認してください．", "manual_review_required")
    return groups[0] if groups else None


def _source_pivot(state, item):
    """The pivot of *item*, after claiming and bounds-checking its source tab."""
    source = item["source"]
    state.touched.add(source)
    check(not state.append_only.setdefault(source, False), "追記は同じタブを参照する操作と分けてください．")
    check(
        isinstance(item["groups"], list)
        and isinstance(item["metrics"], list)
        and all(isinstance(m, list) for m in item["metrics"])
    )
    pivot = Pivot(state.ids[source], item["area"], item["groups"], item["metrics"])
    _, top, right, bottom = pivot.bounds
    check((bottom or top + 1) <= state.sizes[source][0] and right <= state.sizes[source][1])
    return pivot


def _keep_pivot_settings(request, old):
    """Merge the unexpressed settings of the existing pivot into *request*; returns the notes to show."""
    new = request["updateCells"]["rows"][0]["values"][0]["pivotTable"]
    merged, notes = _merged_pivot_table(old, new)
    new.clear()
    new.update(merged)
    return notes


def _compile_request(state, index, op, name, item, gid, grid, ctx):
    """Generate one API request and apply its state changes in proposal order."""
    batch = state.batch
    tabs, meta, sizes = state.tabs, state.meta, state.sizes
    if op == "add":
        rows, cols = item["rows"], item["cols"]
        state.visible.add(gid)
        request = {
            "addSheet": {
                "properties": dict(sheetId=gid, title=name, gridProperties=dict(rowCount=rows, columnCount=cols))
            }
        }
        if item.get("position", "last") != "last":
            request["addSheet"]["properties"]["index"] = ctx["at"]
        return request
    if op == "duplicate":
        if not item.get("hidden"):
            state.visible.add(gid)
        return {
            "duplicateSheet": dict(
                sourceSheetId=ctx["source_id"], newSheetId=gid, newSheetName=name, insertSheetIndex=ctx["at"]
            )
        }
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
        dim = dict(sheetId=gid, dimension=axis, startIndex=start - 1, endIndex=end)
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
        check(integer(before, 1, size + 1) and not start <= before <= end + 1)
        return {"moveDimension": dict(source=dim, destinationIndex=before - 1)}
    if op == "append":
        values = item["values"]
        check(isinstance(values, list) and values and isinstance(values[0], list) and values[0])
        check(len(values[0]) <= sizes[name][1], "追記する列数がタブの幅を超えています．")
        rows = []
        for row in values:
            check(isinstance(row, list) and len(row) == len(values[0]))
            check(
                all(v is not None and not isinstance(v, dict) for v in row),
                "追記には文字列・数値・真偽値だけを指定してください．",
            )
            rows.append({"values": [{"userEnteredValue": entered(v)} for v in row]})
        batch.lines[-1] += f"　A列から {len(rows)} 行（行位置は適用時に決定）\n" + "\n".join(
            "    " + show(row) for row in values
        )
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
                check((gid, r, c) not in state.text_runs, "部分書式を指定したセルへは同じ変更案で値を入力できません．")
                for merged, mode in state.plan_merges.get(gid, []):
                    check(not _merge_discards(merged, mode, r, c), "結合範囲の左上以外のセルへは入力できません．")
                if meta:
                    check(
                        not _existing_merge_non_anchor(meta, gid, r, c),
                        "既存の結合範囲の左上以外のセルへは入力できません．",
                        "target_changed",
                    )
                for anchor in state.pivot_outputs.get(gid, ()):
                    check(
                        not (r >= anchor[0] and c >= anchor[1]),
                        "ピボットテーブルの出力範囲に重なるセルへは入力できません．"
                        "ピボットテーブルを作成する変更案を分けてください．",
                    )
                state.written.add((gid, r, c))
                v = entered(value)
                batch.formulas |= "formulaValue" in v
                cells.append({"userEnteredValue": v} if v else {})
                if blank(value) and meta is None and name in tabs:
                    batch.deletions.append(f"{show(name)} {cell(r + 1, c + 1)} の値を消去")
            data.append({"values": cells})
        batch.writes.append((index, name, grid, data, item["range"]))
        return {"updateCells": {"range": grid, "rows": data, "fields": "userEnteredValue"}}
    if op == "sort":
        order = item["order"]
        check(order in ("ASCENDING", "DESCENDING") and re.fullmatch("[A-Z]{1,3}", item["column"]))
        col = column_number(item["column"]) - 1
        check(grid["startColumnIndex"] <= col < grid["endColumnIndex"])
        if meta:
            check(
                not _existing_merge_overlaps(meta, gid, grid),
                "既存の結合範囲と重なる範囲は並べ替えできません．結合範囲を含まない範囲で指定してください．",
                "target_changed",
            )
        return {"sortRange": {"range": grid, "sortSpecs": [dict(dimensionIndex=col, sortOrder=order)]}}
    if op == "format":
        if set(item["style"]) & formatting.TEXT_FORMAT_KEYS:
            cells = {
                (gid, y, x)
                for y in range(grid["startRowIndex"], grid["endRowIndex"])
                for x in range(grid["startColumnIndex"], grid["endColumnIndex"])
            }
            check(not cells & state.text_runs, "部分書式を指定したセルへは同じ変更案で文字書式を設定できません．")
            state.text_formatted |= cells
        return formatting.compile_format(grid, item["style"])
    if op == "conditional":
        request, has_formula = formatting.compile_conditional(gid, grid, item, state.cond_state)
        if item.get("action") == "update" and index in batch.rules:
            # The same cells, but a range open to the end of the tab stays open.
            ranges = batch.rules[index][item["index"]]["ranges"]
            request["updateConditionalFormatRule"]["rule"]["ranges"] = ranges
        batch.formulas |= has_formula
        return request
    if op == "validation":
        request, has_formula = formatting.compile_validation(grid, item)
        batch.formulas |= has_formula
        return request
    if op == "pivot":
        source = item["source"]
        check(
            name not in tabs and source in tabs and source not in state.structural,
            "ピボットの出力先には新規タブ，元データには既存のタブを指定してください．",
        )
        pivot = _source_pivot(state, item)
        check((gid, 0, 0) not in state.written)
        check(
            not any(
                sheet == gid and row >= 0 and col >= 0
                for sheet, row, col in state.written
                if (sheet, row, col) != (gid, 0, 0)
            ),
            "ピボットテーブルの出力範囲に重なるセルへは入力できません．"
            "ピボットテーブルを作成する変更案を分けてください．",
        )
        state.written.add((gid, 0, 0))
        state.pivot_outputs.setdefault(gid, []).append((0, 0))
        return pivot.request(gid)
    if op == "chart":
        check(":" not in item["anchor"])
        anchor = area(gid, item["anchor"], sizes[name])
        return {"addChart": chart(grid, item["kind"], item["title"], anchor)}
    if op == "freeze":
        check(
            integer(item["frozenRows"], 0, sizes[name][0]) and integer(item["frozenCols"], 0, sizes[name][1]),
            "固定する行数・列数がタブの範囲を超えています．",
        )
        return {
            "updateSheetProperties": {
                "properties": dict(
                    sheetId=gid,
                    gridProperties=dict(frozenRowCount=item["frozenRows"], frozenColumnCount=item["frozenCols"]),
                ),
                "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount",
            }
        }
    if op == "dimension":
        axis, start, count = item["axis"], item["start"], item["count"]
        _, end = state.check_dimension(name, axis, start, count, op)
        dim = dict(sheetId=gid, dimension=axis, startIndex=start - 1, endIndex=end)
        if "size" in item:
            check(integer(item["size"], 1, 100000), "size は 1〜100000 の整数（px）で指定してください．")
            return {
                "updateDimensionProperties": {
                    "range": dim,
                    "properties": {"pixelSize": item["size"]},
                    "fields": "pixelSize",
                }
            }
        if "hidden" in item:
            check(type(item["hidden"]) is bool, "hidden は true または false で指定してください．")
            return {
                "updateDimensionProperties": {
                    "range": dim,
                    "properties": {"hiddenByUser": item["hidden"]},
                    "fields": "hiddenByUser",
                }
            }
        return {"autoResizeDimensions": {"dimensions": dim}}
    if op in ("merge", "unmerge"):
        rect = _merge_rect(grid)

        def overlaps(other):
            _, top, bottom, left, right = _merge_rect(other)
            return rect[1] < bottom and top < rect[2] and rect[3] < right and left < rect[4]

        if op == "merge":
            mode = item["mode"]
            check(mode in MERGE_MODES, "mode は MERGE_ALL，MERGE_COLUMNS，MERGE_ROWS のいずれかです．")
            span_rows = grid["endRowIndex"] - grid["startRowIndex"]
            span_cols = grid["endColumnIndex"] - grid["startColumnIndex"]
            check(
                (mode == "MERGE_ALL" and span_rows * span_cols >= 2)
                or (mode == "MERGE_COLUMNS" and span_rows >= 2)
                or (mode == "MERGE_ROWS" and span_cols >= 2),
                "結合する範囲が mode に対して小さすぎます．",
            )
            check(all(not overlaps(other) for other, _ in state.plan_merges.get(gid, [])), "結合範囲が重複しています．")
            if meta:
                check(
                    all(not overlaps(other) for other in _sheet_merges(meta, gid)),
                    "既に結合されている範囲と重なります．",
                    "target_changed",
                )
            check(
                not any(
                    sheet == gid and _merge_discards(grid, mode, row, col)
                    for cells in (state.written, state.noted)
                    for sheet, row, col in cells
                ),
                "結合で同じ変更案の値またはメモが失われます．",
            )
            state.plan_merges.setdefault(gid, []).append((grid, mode))
            return {"mergeCells": {"range": grid, "mergeType": mode}}
        planned = state.plan_merges.get(gid, [])
        match = next((m for m in planned if _merge_rect(m[0]) == rect), None)
        if match is not None:
            planned.remove(match)
            return {"unmergeCells": {"range": grid}}
        check(not planned, "解除する結合がこの変更案の結合と一致しません．")
        if meta:
            check(
                any(_merge_rect(other) == rect for other in _sheet_merges(meta, gid)),
                "解除する結合範囲が現在の結合と一致しません．",
                "target_changed",
            )
        return {"unmergeCells": {"range": grid}}
    if op == "note":
        text = item["text"]
        if text is not None:
            check(
                isinstance(text, str) and len(text) <= 50000 and all(c.isprintable() or c in "\n\t" for c in text),
                "メモの内容を確認してください．",
            )
        for y in range(grid["startRowIndex"], grid["endRowIndex"]):
            for x in range(grid["startColumnIndex"], grid["endColumnIndex"]):
                check((gid, y, x) not in state.noted, "同じセルへのメモ指定が重複しています．")
                for merged, mode in state.plan_merges.get(gid, []):
                    check(not _merge_discards(merged, mode, y, x), "結合範囲の左上以外のセルへはメモを設定できません．")
                if meta:
                    check(
                        not _existing_merge_non_anchor(meta, gid, y, x),
                        "既存の結合範囲の左上以外のセルへはメモを設定できません．",
                        "target_changed",
                    )
                state.noted.add((gid, y, x))
        return {"repeatCell": {"range": grid, "cell": {"note": text} if text else {}, "fields": "note"}}
    if op in ("chartUpdate", "chartDelete"):
        chart_id = item["id"]
        check(integer(chart_id, 0, 2**31 - 1), "グラフのIDを確認してください．")
        state.claim(
            "chart",
            chart_id,
            None if op == "chartDelete" else {"spec"},
            "同じグラフの更新の重複や，削除と他の変更の併用はできません．変更案を分けてください．",
        )
        number, found = (None, None)
        if meta:
            number, found = _find_chart(meta, gid, chart_id)
            check(found is not None, "対象のグラフがありません．", "target_changed")
        if op == "chartDelete":
            if found is not None:
                _, old_title, _ = _chart_before(found)
                batch.lines[-1] += f"\n    グラフ {number}「{old_title or '題名なし'}」を削除します"
            return {"deleteEmbeddedObject": {"objectId": chart_id}}
        # Same kinds as creation. The kind of an existing chart cannot be
        # changed here; updateChartSpec without a field mask replaces the
        # whole spec, so unrelated settings are carried over by the merge.
        check(
            item["kind"] in ("LINE", "COLUMN", "BAR", "AREA", "SCATTER", "COMBO", "PIE", "HISTOGRAM"),
            "グラフの更新では種類に LINE，COLUMN，BAR，AREA，SCATTER，COMBO，PIE，HISTOGRAM だけを指定できます．",
        )
        built = chart(grid, item["kind"], item["title"], dict(sheetId=gid, startRowIndex=0, startColumnIndex=0))[
            "chart"
        ]["spec"]
        if found is not None:
            old_spec = found.get("spec", {}) if isinstance(found.get("spec"), dict) else {}
            check(
                "dataSourceChartProperties" not in old_spec,
                "データソースグラフは更新できません．",
                "manual_review_required",
            )
            existing_kind = _existing_chart_kind(old_spec)
            check(
                existing_kind is not None,
                "既存グラフの種類を確認できません．手動で確認してください．",
                "manual_review_required",
            )
            check(
                existing_kind == item["kind"],
                "グラフの種類をまたぐ変更はできません．種類を変える場合は作り直してください．",
                "manual_review_required",
            )
            _check_chart_sources_expressible(old_spec, item["kind"], gid)
            spec = _merged_chart_spec(old_spec, built, item["kind"])
            old_kind, old_title, old_range = _chart_before(found)
            parts = []
            if old_range is not None and old_range != item["range"]:
                parts.append(f"範囲 {old_range} → {item['range']}")
            if old_title != item["title"]:
                parts.append(f"題名 {old_title or '（なし）'} → {item['title']}")
            kind_key = _chart_kind_key(item["kind"])
            old_count = _chart_series_count(old_spec, kind_key)
            new_count = _chart_series_count(built, kind_key)
            if old_count is not None and new_count is not None and old_count != new_count:
                if new_count < old_count:
                    gone = f"系列 {old_count}" if new_count + 1 == old_count else f"系列 {new_count + 1}〜{old_count}"
                    parts.append(f"系列数 {old_count} → {new_count}（消える{gone}の設定は保持されません）")
                else:
                    parts.append(f"系列数 {old_count} → {new_count}（追加される系列は既定の設定です）")
            batch.lines[-1] += f"\n    グラフ {number}　" + ("　".join(parts) if parts else "変更なし")
        else:
            spec = built
        return {"updateChartSpec": {"chartId": chart_id, "spec": spec}}
    if op == "chartPosition":
        chart_id = item["id"]
        check(integer(chart_id, 0, 2**31 - 1), "グラフのIDを確認してください．")
        specified_fields = [
            api_name
            for item_key, api_name in (("anchor", "anchorCell"), ("width", "widthPixels"), ("height", "heightPixels"))
            if item_key in item
        ]
        state.claim(
            "chart",
            chart_id,
            set(specified_fields),
            "同じグラフの削除と位置の変更の併用や，同じ位置項目の重複指定はできません．変更案を分けてください．",
        )
        specified_overlay = {}
        number, found = (None, None)
        if meta:
            number, found = _find_chart(meta, gid, chart_id)
            check(found is not None, "対象のグラフがありません．", "target_changed")
        overlay = copy.deepcopy(state.chart_positions.get(chart_id, {}))
        old_anchor = old_width = old_height = None
        if found is not None:
            position = found.get("position", {}) if isinstance(found.get("position"), dict) else {}
            check(
                not position.get("newSheet"),
                "新しいタブに置かれたグラフはこの操作で変更できません．",
                "manual_review_required",
            )
            check(position.get("sheetId", gid) == gid, "グラフの置かれているタブを確認できません．", "target_changed")
            found_overlay = position.get("overlayPosition") if isinstance(position.get("overlayPosition"), dict) else {}
            if not overlay:
                overlay = copy.deepcopy(found_overlay)
            anchor_cell = found_overlay.get("anchorCell") if isinstance(found_overlay.get("anchorCell"), dict) else {}
            check(
                anchor_cell.get("sheetId", gid) == gid,
                "別のタブに置かれたグラフの位置は変更できません．",
                "target_changed",
            )
            if type(anchor_cell.get("rowIndex", 0)) is int and type(anchor_cell.get("columnIndex", 0)) is int:
                old_anchor = cell(anchor_cell.get("rowIndex", 0) + 1, anchor_cell.get("columnIndex", 0) + 1)
            old_width, old_height = found_overlay.get("widthPixels"), found_overlay.get("heightPixels")
        parts = []
        if "anchor" in item:
            check(":" not in item["anchor"], "グラフの配置先は1セルで指定してください．")
            anchor = area(gid, item["anchor"], sizes[name])
            row, col = anchor["startRowIndex"], anchor["startColumnIndex"]
            overlay["anchorCell"] = dict(sheetId=gid, rowIndex=row, columnIndex=col)
            specified_overlay["anchorCell"] = dict(overlay["anchorCell"])
            if found is not None:
                new_text = cell(row + 1, col + 1)
                parts.append(
                    f"位置 {old_anchor or '（不明）'} → {new_text}" if old_anchor != new_text else "位置 変更なし"
                )
        for key, label_text in (("width", "幅"), ("height", "高さ")):
            if key in item:
                check(integer(item[key], 1, 100000), f"{key} は 1〜100000 の整数（px）で指定してください．")
                overlay[f"{key}Pixels"] = item[key]
                specified_overlay[f"{key}Pixels"] = item[key]
                if found is not None:
                    old_value = old_width if key == "width" else old_height
                    shown = old_value if type(old_value) is int else "既定"
                    parts.append(
                        f"{label_text} {shown} → {item[key]} px" if old_value != item[key] else f"{label_text} 変更なし"
                    )
        state.chart_positions[chart_id] = copy.deepcopy(overlay)
        if found is not None:
            batch.lines[-1] += f"\n    グラフ {number}　" + ("　".join(parts) if parts else "変更なし")
        # Same-tab move: newPosition is an EmbeddedObjectPosition holding
        # only the specified overlayPosition parts, and its field mask is
        # rooted at OverlayPosition. A root sheetId on the position would
        # create a new sheet, so the tab is named only by
        # anchorCell.sheetId when the anchor is among the specified parts.
        # Unspecified parts (offsets included) stay as they are on the
        # server, even when this compile did not read the whole position.
        return {
            "updateEmbeddedObjectPosition": {
                "objectId": chart_id,
                "newPosition": {"overlayPosition": specified_overlay},
                "fields": ",".join(specified_fields),
            }
        }
    if op == "spreadsheetProperties":
        check(name in tabs, "スプレッドシートの設定には既存のタブを指定してください．")
        props, fields = {}, []
        for key in ("locale", "timeZone"):
            if key not in item:
                continue
            value = item[key]
            if key == "locale":
                check(
                    isinstance(value, str) and re.fullmatch(r"[A-Za-z]{2,3}(_[A-Za-z]{2})?", value),
                    "locale は ja_JP のような形式で指定してください．",
                )
            else:
                check(
                    isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_+\-/:]{1,100}", value),
                    "timeZone は Asia/Tokyo のような形式で指定してください．",
                )
            check(
                key not in state.book_properties,
                "ブックの設定を同じ変更案で複数回指定できません．変更案を分けてください．",
            )
            state.book_properties.add(key)
            props[key] = value
            fields.append(key)
        if meta:
            current = meta.get("properties", {}) if isinstance(meta.get("properties"), dict) else {}
            labels = {"locale": "地域", "timeZone": "時刻"}
            parts = [f"{labels[key]} {current.get(key) or '（未設定）'} → {props[key]}" for key in fields]
            batch.lines[-1] += "\n    ブック全体の日付・数値の解釈が変わります．　" + "　".join(parts)
        return {"updateSpreadsheetProperties": {"properties": props, "fields": ",".join(fields)}}
    if op == "textFormatRuns":
        check(name in tabs, "部分書式は既存タブの文字列にだけ設定できます．")
        api_runs = formatting.compile_text_runs(item["runs"])
        cells = [
            (gid, y, x)
            for y in range(grid["startRowIndex"], grid["endRowIndex"])
            for x in range(grid["startColumnIndex"], grid["endColumnIndex"])
        ]
        check(
            not any(pos in state.written for pos in cells), "値を入力するセルへは同じ変更案で部分書式を設定できません．"
        )
        check(not any(pos in state.text_runs for pos in cells), "同じセルへの部分書式の指定が重複しています．")
        check(
            not any(pos in state.text_formatted for pos in cells),
            "文字書式を設定したセルへは同じ変更案で部分書式を設定できません．",
        )
        for y, x in ((pos[1], pos[2]) for pos in cells):
            for merged, mode in state.plan_merges.get(gid, []):
                check(not _merge_discards(merged, mode, y, x), "結合範囲の左上以外のセルへは部分書式を設定できません．")
            if meta:
                check(
                    not _existing_merge_non_anchor(meta, gid, y, x),
                    "既存の結合範囲の左上以外のセルへは部分書式を設定できません．",
                    "target_changed",
                )
        state.text_runs.update(cells)
        rows = [
            {
                "values": [
                    {"textFormatRuns": copy.deepcopy(api_runs)}
                    for _ in range(grid["endColumnIndex"] - grid["startColumnIndex"])
                ]
            }
            for _ in range(grid["endRowIndex"] - grid["startRowIndex"])
        ]
        return {"updateCells": {"range": grid, "rows": rows, "fields": "textFormatRuns"}}
    if op in ("pivotUpdate", "pivotDelete"):
        check(name in tabs, "既存のピボットテーブルだけを更新・削除できます．")
        check(
            grid["endRowIndex"] - grid["startRowIndex"] == 1 and grid["endColumnIndex"] - grid["startColumnIndex"] == 1,
            "ピボットテーブルの位置は1セルで指定してください．",
        )
        y, x = grid["startRowIndex"], grid["startColumnIndex"]
        check((gid, y, x) not in state.written, "同じセルへの入力が重複しています．")
        if op == "pivotUpdate":
            check(
                not any(
                    sheet == gid and row >= y and col >= x for sheet, row, col in state.written - state.pivot_cells
                ),
                "ピボットテーブルの出力範囲に重なるセルへは入力できません．"
                "ピボットテーブルを作成する変更案を分けてください．",
            )
            state.pivot_outputs.setdefault(gid, []).append((y, x))
        state.pivot_cells.add((gid, y, x))
        state.written.add((gid, y, x))
        start = dict(sheetId=gid, rowIndex=y, columnIndex=x)
        if op == "pivotDelete":
            return {"updateCells": {"start": start, "rows": [{"values": [{}]}], "fields": "pivotTable"}}
        source = item["source"]
        check(
            source in tabs and source not in state.structural,
            "ピボットの元データには既存のタブを指定してください．",
        )
        pivot = _source_pivot(state, item)
        left, top, right, bottom = pivot.bounds
        check(
            source != name or not (top <= y + 1 <= (bottom or y + 1) and left <= x < right),
            "ピボットテーブルの位置は，元データの範囲の外にしてください．",
        )
        request = pivot.request(gid)
        request["updateCells"]["start"] = start
        if meta:
            old_pivot = _existing_pivot(meta, gid, y, x)
            if old_pivot is not None:
                notes = _keep_pivot_settings(request, old_pivot)
                if notes:
                    batch.lines[-1] += "\n    " + "　".join(notes)
        return request
    if op in ("bandingAdd", "bandingUpdate", "bandingDelete"):
        if op == "bandingAdd":
            props = {
                "firstBandColorStyle": formatting.color_style(item["firstBandColor"]),
                "secondBandColorStyle": formatting.color_style(item["secondBandColor"]),
            }
            return {"addBanding": {"bandedRange": {"range": grid, "rowProperties": props}}}
        check(name in tabs, "既存の交互の背景色だけを更新・削除できます．")
        banding_id = item["id"]
        check(integer(banding_id, 0, 2**31 - 1), "交互の背景色のIDを確認してください．")
        state.claim(
            "banding",
            banding_id,
            None if op == "bandingDelete" else {"spec"},
            "同じ交互の背景色の更新や削除を重ねて指定できません．変更案を分けてください．",
        )
        found = _find_banding(meta, gid, banding_id) if meta else None
        check(not meta or found is not None, "対象の交互の背景色がありません．", "target_changed")
        if op == "bandingDelete":
            if found is not None:
                batch.lines[-1] += f"\n    交互の背景色 {_range_a1(found.get('range'))} を削除します"
            return {"deleteBanding": {"bandedRangeId": banding_id}}
        props = {
            "firstBandColorStyle": formatting.color_style(item["firstBandColor"]),
            "secondBandColorStyle": formatting.color_style(item["secondBandColor"]),
        }
        if found is not None:
            old = found.get("rowProperties", {}) if isinstance(found.get("rowProperties"), dict) else {}
            parts = []
            old_range = _range_a1(found.get("range"))
            if old_range != item["range"]:
                parts.append(f"範囲 {old_range} → {item['range']}")
            for key, option in (("firstBandColorStyle", "firstBandColor"), ("secondBandColorStyle", "secondBandColor")):
                old_color = _color_style_text(old.get(key)) if key in old else "なし"
                if old_color != item[option]:
                    parts.append(f"{LABELS[option]} {old_color} → {item[option]}")
            batch.lines[-1] += "\n    " + ("　".join(parts) if parts else "変更なし")
        return {
            "updateBanding": {
                "bandedRange": {"bandedRangeId": banding_id, "range": grid, "rowProperties": props},
                "fields": "range,rowProperties.firstBandColorStyle,rowProperties.secondBandColorStyle",
            }
        }
    if op == "protect":
        warning = item["warningOnly"]
        check(type(warning) is bool, "warningOnly は true または false で指定してください．")
        editors = item.get("editors", [])
        check(
            isinstance(editors, list)
            and len(editors) <= 100
            and all(isinstance(e, str) and len(e) <= 254 and _EMAIL.fullmatch(e) for e in editors)
            and len({e.casefold() for e in editors}) == len(editors),
            "editors は重複のないメールアドレスの一覧（100件以内）で指定してください．",
        )
        check(not (warning and editors), "警告だけの保護では editors を指定できません．")
        protected = {"range": grid or {"sheetId": gid}, "warningOnly": warning}
        batch.lines[-1] += "" if grid else "　タブ全体"
        if warning:
            batch.lines[-1] += "　編集時に警告を表示（編集は可能）"
        else:
            # The API does not document who may edit when editors is omitted, so it is always sent.
            protected["editors"] = {"users": editors, "domainUsersCanEdit": False}
            batch.lines[-1] += "\n    編集できる人　ファイルのオーナーとspsheetの接続アカウント" + "".join(
                f"，{e}" for e in editors
            )
        return {"addProtectedRange": {"protectedRange": protected}}
    if op == "unprotect":
        check(name in tabs, "既存の保護だけを解除できます．")
        protected_id = item["id"]
        check(integer(protected_id, 0, 2**31 - 1), "保護のIDを確認してください．")
        state.claim("protection", protected_id, None, "同じ保護の解除を重ねて指定できません．")
        if meta:
            entries = (_meta_sheet(meta, gid) or {}).get("protectedRanges", [])
            found = next((e for e in entries if e.get("protectedRangeId") == protected_id), None)
            check(found is not None, "対象の保護がありません．", "target_changed")
            batch.lines[-1] += "\n    解除する保護　" + _protection_text(found, meta.get("namedRanges", []))
        return {"deleteProtectedRange": {"protectedRangeId": protected_id}}
    if op in ("groupAdd", "groupDelete", "groupUpdate"):
        axis, start, count = item["axis"], item["start"], item["count"]
        _, end = state.check_dimension(name, axis, start, count, op)
        dim = dict(sheetId=gid, dimension=axis, startIndex=start - 1, endIndex=end)
        unit = "行" if axis == "ROWS" else "列"
        span = f"{unit} {start}～{end}"
        if op == "groupAdd":
            batch.lines[-1] += f"　{span}をグループ化"
            state.plan_groups.add((gid, axis, start, count))
            return {"addDimensionGroup": {"range": dim}}
        check(
            (gid, axis, start, count) not in state.plan_groups,
            "同じ変更案でグループ化した範囲は解除・更新できません．グループ化を解除する変更案を分けてください．",
        )
        check(name in tabs, "既存のタブのグループだけを更新・削除できます．")
        found = _find_group(meta, gid, axis, start, count) if meta else None
        check(not meta or found is not None, "対象の行・列グループがありません．", "target_changed")
        if op == "groupDelete":
            batch.lines[-1] += f"　{span}のグループ化を解除"
            return {"deleteDimensionGroup": {"range": dim}}
        collapsed = item["collapsed"]
        check(type(collapsed) is bool, "collapsed は true または false で指定してください．")
        before = "折りたたみ中" if found is not None and found.get("collapsed") else "展開中"
        batch.lines[-1] += f"\n    {span}のグループ　{before} → {'折りたたむ' if collapsed else '展開する'}"
        group = {"range": dim, "collapsed": collapsed}
        if meta:
            # The group is identified by range plus its existing depth. Never
            # guess the depth: snapshot() recompiles with a fresh read both at
            # review time and immediately before sending, so a depth that
            # changed in between also stops the send (payload mismatch).
            depth = found.get("depth") if found is not None else None
            check(
                type(depth) is int and depth >= 0,
                "対象の行・列グループの深さを確認できません．手動で確認してください．",
                "manual_review_required",
            )
            group = {"range": dim, "depth": depth, "collapsed": collapsed}
        return {"updateDimensionGroup": {"dimensionGroup": group, "fields": "collapsed"}}
    check(label(item["name"], 250))
    if op == "name":
        check(valid_range_name(item["name"]), "名前付き範囲の名前を確認してください．")
    if op != "name":
        check(label(item["id"], 256))
        if meta:
            old = next((n for n in meta.get("namedRanges", []) if n["namedRangeId"] == item["id"]), None)
            check(
                old and old["name"] == item["name"] and old["range"].get("sheetId", 0) == gid,
                "名前付き範囲のID・名前・タブが一致しません．",
                "target_changed",
            )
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
                check(op in ID_OPERATIONS, "この操作にはタブ名が必要です．")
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
            check(
                name not in copies or op in ("duplicate", "visibility", "tabColor"),
                "複製先の内容は複製後に確認し，別の変更案で編集してください．",
            )
            gid = ids[name]
            check(
                append_only.setdefault(name, op == "append") == (op == "append"),
                "追記は同じタブの他の操作と分けてください．",
            )
            if batch.gid is None and op != "delete":
                batch.gid = gid
            # Coordinates of an existing sheet must still refer to its reviewed state.
            check(name not in structural, "位置や名前が変わる操作はタブごとに分けてください．")
            if op in ("insert", "remove", "move", "sort", "delete", "rename", "merge", "unmerge"):
                if op in ("merge", "unmerge") and name not in tabs:
                    pass  # merging a tab created by this plan: ranges are tracked in _compile_request
                else:
                    check(name not in touched and name in tabs, "構造変更は対象タブの単独操作にしてください．")
                    structural.add(name)
            touched.add(name)
            options = {k: item[k] for k in option_keys}
            if op == "conditional":
                desc = {
                    "add": "条件付き書式を先頭に追加",
                    "update": "条件付き書式を更新",
                    "delete": "条件付き書式を削除",
                }[item.get("action", "add")]
            if op == "validation" and item.get("clear"):
                desc = "入力規則を解除"
            place = "" if op in ("add", "duplicate") else "【既存タブ】" if name in tabs else "【新規タブ】"
            line = f"変更 {number}．{desc}　{place}{show(name)}"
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
                if name in tabs and op in (
                    "format",
                    "validation",
                    "sort",
                    "note",
                    "merge",
                    "pivotUpdate",
                    "pivotDelete",
                    "textFormatRuns",
                ):
                    batch.observations.append((index, name, grid, item))
                if op == "conditional" and item.get("action", "add") != "add":
                    check(name in tabs, "既存タブのルールだけを更新・削除できます．")
                if name in tabs and op == "conditional" and meta:
                    sheet = next(s for s in meta["sheets"] if s["properties"]["sheetId"] == gid)
                    rules = sheet.get("conditionalFormats", [])
                    check(
                        isinstance(rules, list) and len(canonical(rules)) <= 100_000,
                        "既存ルールを確認できません．",
                        "manual_review_required",
                    )
                    if item.get("action", "add") != "add":
                        idx = item["index"]
                        check(integer(idx, 0, len(rules) - 1), "対象の条件付き書式がありません．", "target_changed")
                        expected = rules[idx].get("ranges")
                        check(
                            isinstance(expected, list)
                            and len(expected) == 1
                            and expected[0].get("sheetId", 0) == gid
                            and _bounds(expected[0], sizes[name]) == _bounds(grid, sizes[name]),
                            "対象の条件付き書式の範囲が一致しません．",
                            "target_changed",
                        )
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
            if op == "dimension":
                for key in ("axis", "start", "count"):
                    options.pop(key, None)
                unit = "行" if item["axis"] == "ROWS" else "列"
                span = _span_label(item["axis"], item["start"], item["count"])
                size = options.pop("size", None)
                hidden = options.pop("hidden", None)
                if size is not None:
                    line += f"　{unit} {span} の{'高さ' if item['axis'] == 'ROWS' else '幅'} {size} px"
                elif hidden is not None:
                    line += f"　{unit} {span} を{'非表示にする' if hidden else '再表示する'}"
                else:
                    line += f"　{unit} {span} を自動調整"
            if op == "protect":
                options.clear()
            if op == "note":
                text = options.pop("text")
                line += "　メモを消去" if not text else f"　メモ {_note_display(text)}"
            if op == "textFormatRuns":
                runs = options.pop("runs")
                line += (
                    "　部分書式をすべて解除"
                    if not runs or _text_runs_all_empty(item)
                    else f"　部分書式 {len(runs)} 件（UTF-16位置）"
                )
            if options:
                line += "　" + describe_options(options)
            batch.lines.append(line)
            if op != "write" and destructive(item, tabs):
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
    check(
        sum(
            (g["endRowIndex"] - g["startRowIndex"]) * (g["endColumnIndex"] - g["startColumnIndex"])
            for _, _, g, _ in batch.observations
        )
        <= 5000,
        "照合・設定・並べ替えは合計5,000セル以内に分割してください．",
    )
    # A formula evaluated before the tab it names is created cannot resolve
    # during the send. Only sheets named directly, without dynamic calls or
    # parse warnings, certainly resolve to a tab this plan creates.
    from spsheet_get.formula import normalized_name, roles

    existing_names = {normalized_name(name) for name in tabs}
    created = {}
    for position, item in enumerate(changes):
        if item["op"] in ("add", "duplicate"):
            key = normalized_name(item["sheet"])
            if key not in existing_names:
                created.setdefault(key, position)
    if created:
        analyses = {}
        for position, item in enumerate(changes):
            if item["op"] not in ("write", "conditional", "validation"):
                continue
            if not any(target > position for target in created.values()):
                continue
            for expression, analysis in analyzed_expressions(item, analyses):
                if analysis.warnings or any(
                    token.upper() in ("INDIRECT", "OFFSET", "IMPORTRANGE") for token, _ in analysis.calls
                ):
                    continue
                for _token, role, key in roles(analysis):
                    if role != "sheet" or not isinstance(key, str):
                        continue
                    target = created.get(normalized_name(key))
                    if target is not None and position < target:
                        raise ReviewError(
                            f"変更 {position + 1}：数式が参照するタブ {show(key)} は変更 {target + 1} で作成されます．"
                            "タブを作成する変更を先に置いてください．",
                            reason="request_invalid",
                        )
    named_changes = [item for item in changes if item["op"] in ("name", "redefine", "unname")]
    if named_changes:
        from spsheet_get.formula import normalized_name

        names = {normalized_name(item["name"]) for item in named_changes}
        ids = [item["id"] for item in named_changes if "id" in item]
        check(
            len(names) == len(named_changes) and len(set(ids)) == len(ids),
            "同じ名前付き範囲を複数回変更する案は分けてください．",
        )
        # Each name appears once in a plan, so an addition can only collide with the book as it is now.
        existing = {normalized_name(n["name"]) for n in (meta or {}).get("namedRanges", [])}
        for item in named_changes:
            check(
                item["op"] != "name" or normalized_name(item["name"]) not in existing,
                f"同じ名前の名前付き範囲 {show(item['name'])} があります．範囲を変える場合は redefine を指定してください．",
                "target_changed",
            )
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
        check(
            not uncertain and not changed_names & referenced_names,
            "名前付き範囲の変更と数式入力が競合するため，別の変更案に分けてください．",
        )
    # The initial catalog cannot bind references across coordinate changes.
    check(
        not batch.formulas
        or not any(i["op"] in ("delete", "rename", "insert", "remove", "move", "sort") for i in changes),
        "位置やタブ名の変更と数式の入力は別の変更案に分け，変更後の参照を確認してください．",
    )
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
        check(
            isinstance(self.spreadsheet_id, str)
            and ID.fullmatch(self.spreadsheet_id)
            and len(self.spreadsheet_id) <= 200
            and label(self.purpose, 300)
        )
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
        (kind,) = request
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
                add(canonical(rows[start : start + step])[1:-1])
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
        raw = f.read(LIMIT + 1)
    return parse_plan(raw)


def _written_texts(changes):
    """The texts a proposal would put in the book, without the names it only uses to point at what exists."""
    for item in changes if isinstance(changes, list) else ():
        if not isinstance(item, dict):
            continue
        op, skipped = item.get("op"), {"op", "group"}
        if op not in ("add", "duplicate"):
            skipped.add("sheet")
        if op != "validation":
            skipped.add("source")
        if op in ("redefine", "unname"):
            skipped.add("name")
        pending = [value for key, value in item.items() if key not in skipped]
        while pending:
            value = pending.pop()
            if isinstance(value, str):
                yield value
            elif isinstance(value, (list, dict)):
                pending.extend(value.values() if isinstance(value, dict) else value)


def plan_from_obj(obj):
    check(isinstance(obj, dict))
    try:
        if "edits" in obj:
            from .gas import GasPlan

            return GasPlan(**obj)
        from spsheet_get.redact import HIDDEN_MARK

        check(
            not any(HIDDEN_MARK.search(text) for text in _written_texts(obj.get("changes"))),
            "伏せた値の目印や仮名（〈秘密〉，〈仮名1〉など）は元の値に戻せません．その箇所を変更案から除き，人が直接編集してください．",
        )
        return ChangePlan(**obj)
    except TypeError, RecursionError:
        raise ReviewError("提案ファイルの形式を確認してください．", reason="request_invalid") from None


def parse_plan(raw):
    check(len(raw) <= LIMIT, "提案ファイルが大きすぎます．")
    try:
        obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
        return plan_from_obj(obj)
    except TypeError, UnicodeError, RecursionError, json.JSONDecodeError:
        raise ReviewError("提案ファイルの形式を確認してください．", reason="request_invalid") from None


def display(v):
    if not v:
        return "空白"
    if "formulaValue" in v:
        return "数式 " + show(v["formulaValue"])
    return show(next(iter(v.values())))


def _utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def _utf16_boundary_ok(text, index):
    """True when a UTF-16 code-unit index is a code-point boundary of text."""
    if type(index) is not int or index < 0:
        return False
    units = text.encode("utf-16-le")
    total = len(units) // 2
    if index > total:
        return False
    if index == 0 or index == total:
        return True
    # Splitting a surrogate pair would land right after a high surrogate.
    high = units[(index - 1) * 2] | (units[(index - 1) * 2 + 1] << 8)
    return not 0xD800 <= high <= 0xDBFF


def _utf16_slice(text, start, end=None):
    units = text.encode("utf-16-le")
    stop = None if end is None else end * 2
    return units[start * 2 : stop].decode("utf-16-le")


def _run_format_text(fmt):
    if not isinstance(fmt, dict) or not fmt:
        return "書式なし"
    parts = []
    for key, value in fmt.items():
        label_text = FORMAT_LABELS.get(f"textFormat.{key}", key)
        parts.append(f"{label_text} {_format_value(value)}")
    return "，".join(parts)


def _existing_runs_text(runs, text):
    if not isinstance(runs, list) or not runs:
        return "なし"
    parts = []
    for pos, run in enumerate(runs):
        if not isinstance(run, dict):
            parts.append(show(run))
            continue
        segment = run.get("text")
        if not isinstance(segment, str) and isinstance(text, str):
            start = run.get("startIndex", 0)
            nxt = runs[pos + 1].get("startIndex") if pos + 1 < len(runs) and isinstance(runs[pos + 1], dict) else None
            if _utf16_boundary_ok(text, start) and (nxt is None or _utf16_boundary_ok(text, nxt)):
                segment = _utf16_slice(text, start, nxt)
        shown = show(segment) if isinstance(segment, str) else "?"
        parts.append(f"{shown}（{_run_format_text(run.get('format'))}）")
    return "／".join(parts)


def _proposed_runs_text(api_runs, text):
    if not api_runs:
        return "すべて解除"
    if not isinstance(text, str):
        return show(api_runs)
    parts = []
    for pos, run in enumerate(api_runs):
        start = run["startIndex"]
        nxt = api_runs[pos + 1]["startIndex"] if pos + 1 < len(api_runs) else None
        if not _utf16_boundary_ok(text, start) or (nxt is not None and not _utf16_boundary_ok(text, nxt)):
            return show(api_runs)
        parts.append(f"{show(_utf16_slice(text, start, nxt))}（{_run_format_text(run.get('format'))}）")
    return "／".join(parts)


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
        _, digest, doc = verify_shared(
            projects.project(ref["project"]), ref["locator"].split("/")[1], book, kind=ref["scope"]
        )
        if digest == ref["sha256"]:
            return {(c["sheet_id"], c["cell"]): c for c in doc["cells"] if "sheet_id" in c}
    except OSError, ValueError, KeyError, TypeError:
        pass
    raise ReviewError("共有記録と照合できません．", reason="observation_changed")


FORMAT_LABELS = {
    "textFormat.bold": "太字",
    "textFormat.italic": "斜体",
    "textFormat.underline": "下線",
    "textFormat.strikethrough": "取り消し線",
    "textFormat.fontFamily": "フォント",
    "textFormat.fontSize": "文字サイズ",
    "textFormat.foregroundColorStyle": "文字色",
    "backgroundColorStyle": "背景色",
    "numberFormat": "表示形式",
    "borders": "罫線",
    "borders.top": "上罫線",
    "borders.bottom": "下罫線",
    "borders.left": "左罫線",
    "borders.right": "右罫線",
    "horizontalAlignment": "水平配置",
    "verticalAlignment": "垂直配置",
    "wrapStrategy": "折り返し",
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
        for path in [f"borders.{edge}" for edge in formatting.CELL_BORDER_EDGES] if path == "borders" else [path]:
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


_CONDITION_LABELS = {
    "CUSTOM_FORMULA": "数式",
    "NUMBER_GREATER": "数値が次の値より大きい",
    "NUMBER_GREATER_THAN_EQ": "数値が次の値以上",
    "NUMBER_LESS": "数値が次の値より小さい",
    "NUMBER_LESS_THAN_EQ": "数値が次の値以下",
    "NUMBER_EQ": "数値が次の値と等しい",
    "NUMBER_NOT_EQ": "数値が次の値と等しくない",
    "NUMBER_BETWEEN": "数値が次の範囲内",
    "NUMBER_NOT_BETWEEN": "数値が次の範囲外",
    "TEXT_CONTAINS": "テキストを含む",
    "TEXT_NOT_CONTAINS": "テキストを含まない",
    "TEXT_STARTS_WITH": "テキストで始まる",
    "TEXT_ENDS_WITH": "テキストで終わる",
    "TEXT_EQ": "テキストが次と等しい",
    "TEXT_NOT_EQ": "テキストが次と等しくない",
    "TEXT_IS_EMAIL": "メールアドレス",
    "TEXT_IS_URL": "URL",
    "DATE_EQ": "日付が次と等しい",
    "DATE_NOT_EQ": "日付が次と等しくない",
    "DATE_BEFORE": "日付が次より前",
    "DATE_AFTER": "日付が次より後",
    "DATE_ON_OR_BEFORE": "日付が次以前",
    "DATE_ON_OR_AFTER": "日付が次以降",
    "DATE_BETWEEN": "日付が次の範囲内",
    "DATE_NOT_BETWEEN": "日付が次の範囲外",
    "DATE_IS_VALID": "有効な日付",
    "ONE_OF_RANGE": "次の範囲のいずれか",
    "ONE_OF_LIST": "次のいずれか",
    "BLANK": "空白",
    "NOT_BLANK": "空白でない",
    "BOOLEAN": "チェックボックス",
}


def _condition_text(condition):
    if not isinstance(condition, dict):
        return show(condition)
    kind = condition.get("type")
    text = _CONDITION_LABELS.get(kind, kind if isinstance(kind, str) else "不明")
    values = []
    for value in condition.get("values", []) if isinstance(condition.get("values"), list) else []:
        if isinstance(value, dict) and "userEnteredValue" in value:
            values.append(show(value["userEnteredValue"]))
        elif isinstance(value, dict) and "relativeDate" in value:
            values.append(_RELATIVE_DATE_LABELS.get(value["relativeDate"], show(value["relativeDate"])))
        else:
            values.append(show(value))
    return text + (" " + "，".join(values) if values else "")


def _api_color_text(color):
    if isinstance(color, dict) and isinstance(color.get("rgbColor"), dict):
        color = color["rgbColor"]
    if (
        isinstance(color, dict)
        and set(color) <= {"red", "green", "blue", "alpha"}
        and all(type(color.get(k, 0)) in (int, float) for k in ("red", "green", "blue"))
    ):
        return "#" + "".join(f"{round(float(color.get(k, 0)) * 255):02x}" for k in ("red", "green", "blue"))
    if isinstance(color, dict) and isinstance(color.get("themeColor"), str):
        return color["themeColor"]
    return show(color)


def _gradient_rule_text(rule):
    parts = []
    for label, key in (("最小", "minpoint"), ("中間", "midpoint"), ("最大", "maxpoint")):
        point = rule.get(key) if isinstance(rule, dict) else None
        if not isinstance(point, dict):
            continue
        text = f"{label} {_GRADIENT_POINT_LABELS.get(point.get('type'), point.get('type', ''))}"
        if "value" in point:
            text += f" {point['value']}"
        if "color" in point:
            text += f" {_api_color_text(point['color'])}"
        parts.append(text)
    return "，".join(parts) or show(rule)


def _format_text(fmt):
    if not isinstance(fmt, dict):
        return show(fmt)
    parts = []
    text_format = fmt.get("textFormat", {}) if isinstance(fmt.get("textFormat"), dict) else {}
    for key, label in (("bold", "太字"), ("italic", "斜体"), ("strikethrough", "取り消し線")):
        if key in text_format:
            parts.append(f"{label} {text_format[key]}")
    if "foregroundColorStyle" in text_format:
        parts.append("文字色 " + _format_value(text_format["foregroundColorStyle"]))
    if "backgroundColorStyle" in fmt:
        parts.append("背景色 " + _format_value(fmt["backgroundColorStyle"]))
    return "，".join(parts) if parts else show(fmt)


def _rule_text(rule, names):
    if not isinstance(rule, dict):
        return show(rule)
    from spsheet_get.compact import grid_range_a1

    ranges = [grid_range_a1(r, names) or show(r) for r in rule.get("ranges", [])]
    parts = ["範囲 " + "，".join(ranges)]
    boolean = rule.get("booleanRule")
    if isinstance(boolean, dict):
        if "condition" in boolean:
            parts.append(_condition_text(boolean["condition"]))
        if "format" in boolean:
            parts.append("書式 " + _format_text(boolean["format"]))
        extra = {k: v for k, v in boolean.items() if k not in ("condition", "format")}
        if extra:
            parts.append(show(extra))
    elif "booleanRule" in rule:
        parts.append(show(boolean))
    if "gradientRule" in rule:
        parts.append(
            "グラデーション "
            + (
                _gradient_rule_text(rule["gradientRule"])
                if isinstance(rule["gradientRule"], dict)
                else show(rule["gradientRule"])
            )
        )
    rest = {k: v for k, v in rule.items() if k not in ("ranges", "booleanRule", "gradientRule")}
    if rest:
        parts.append(show(rest))
    return "　".join(parts)


def _pivot_definition_text(pivot, names):
    if not isinstance(pivot, dict):
        return "ピボットテーブルなし"
    source = pivot.get("source", {})
    if isinstance(source, dict):
        title = names.get(source.get("sheetId", 0), f"sheet_id:{source.get('sheetId', 0)}")
        source_text = f"{show(title)}!{_range_a1(source)}"
        left = source.get("startColumnIndex", 0)
    else:
        source_text, left = show(source), 0
    groups = []
    for row in pivot.get("rows", []) if isinstance(pivot.get("rows"), list) else []:
        offset = row.get("sourceColumnOffset") if isinstance(row, dict) else None
        groups.append(
            f"{column(left + offset + 1)}列"
            if type(offset) is int and offset >= 0 and type(left) is int and left >= 0
            else show(row)
        )
    metrics = []
    for value in pivot.get("values", []) if isinstance(pivot.get("values"), list) else []:
        if (
            not isinstance(value, dict)
            or type(value.get("sourceColumnOffset")) is not int
            or value["sourceColumnOffset"] < 0
            or type(left) is not int
            or left < 0
        ):
            metrics.append(show(value))
            continue
        col = f"{column(left + value['sourceColumnOffset'] + 1)}列"
        func = FUNCTIONS.get(value.get("summarizeFunction"), value.get("summarizeFunction", ""))
        name = value.get("name")
        metrics.append(f"{name}（{col}の{func}）" if isinstance(name, str) and name else f"{col}の{func}")
    text = f"元データ {source_text}，分類 {'，'.join(groups) or 'なし'}，集計 {'，'.join(metrics) or 'なし'}"
    extra = _pivot_extra_text(pivot)
    return f"{text}，{extra}" if extra else text


def _pivot_proposal_text(item, names, plan):
    source_name = names.get(plan.tabs[item["source"]], item["source"])
    metrics = []
    for entry in item["metrics"]:
        metrics.append(f"{entry[2]}（{entry[1]}列の{FUNCTIONS[entry[0]]}）")
    return (
        f"元データ {show(source_name)}!{item['area']}，分類 {_describe_groups(item['groups'])}，"
        f"集計 {'，'.join(metrics)}"
    )


def _pivot_after_definition_text(item, names, plan, batch, number, old_pivot, gid):
    """After-side pivot text from the definition that will actually be sent.

    The review must describe the existing settings the proposal does not
    decide as kept, not the bare proposal. Merging the observed pivot into
    the compiled (or freshly built) definition is idempotent, so the text
    matches the payload whether or not the snapshot merge has run yet.
    """
    request = batch.compiled.get(number) if isinstance(getattr(batch, "compiled", None), dict) else None
    pivot = None
    if isinstance(request, dict):
        try:
            candidate = request["updateCells"]["rows"][0]["values"][0]["pivotTable"]
        except KeyError, IndexError, TypeError:
            candidate = None
        if isinstance(candidate, dict):
            pivot = candidate
    if pivot is None:
        try:
            pivot = Pivot(plan.tabs[item["source"]], item["area"], item["groups"], item["metrics"]).request(gid)[
                "updateCells"
            ]["rows"][0]["values"][0]["pivotTable"]
        except ValueError, TypeError, KeyError, IndexError:
            return _pivot_proposal_text(item, names, plan)
    if isinstance(old_pivot, dict):
        pivot = _merged_pivot_table(old_pivot, pivot)[0]
    return _pivot_definition_text(pivot, names)


def _pivot_core_changed(pivot, item, source_gid):
    try:
        new = Pivot(source_gid, item["area"], item["groups"], item["metrics"])
    except ValueError, TypeError, KeyError:
        return True
    if not isinstance(pivot, dict):
        return True
    source = pivot.get("source", {}) if isinstance(pivot.get("source"), dict) else {}
    left, top, right, bottom = new.bounds
    old_core = (
        (
            source.get("sheetId", 0),
            source.get("startRowIndex", 0),
            source.get("startColumnIndex", 0),
            source.get("endRowIndex"),
            source.get("endColumnIndex"),
        ),
        tuple(row.get("sourceColumnOffset") for row in pivot.get("rows", []) if isinstance(row, dict)),
        tuple(
            (v.get("sourceColumnOffset"), v.get("summarizeFunction"))
            for v in pivot.get("values", [])
            if isinstance(v, dict)
        ),
    )
    new_core = (
        (source_gid, top - 1, left, bottom, right),
        tuple(new.offset(col) for col in item["groups"]),
        tuple((new.offset(col), func) for func, col, _ in item["metrics"]),
    )
    return old_core != new_core


def _pivot_extra_text(pivot):
    """Non-core settings of an existing pivot, for the before/after display."""
    if not isinstance(pivot, dict):
        return ""
    source = pivot.get("source", {}) if isinstance(pivot.get("source"), dict) else {}
    left = source.get("startColumnIndex", 0) if type(source.get("startColumnIndex", 0)) is int else 0
    parts = []
    columns = pivot.get("columns")
    if isinstance(columns, list) and columns:
        letters = [
            f"{column(left + entry['sourceColumnOffset'] + 1)}列"
            for entry in columns
            if isinstance(entry, dict)
            and type(entry.get("sourceColumnOffset")) is int
            and entry["sourceColumnOffset"] >= 0
            and left >= 0
        ]
        if len(letters) == len(columns):
            parts.append(f"列分類 {'，'.join(letters)}")
        else:
            parts.append(f"列分類 {len(columns)}件")
    filters = pivot.get("filterSpecs") or pivot.get("criteria")
    if isinstance(filters, (list, dict)) and filters:
        parts.append(f"フィルタ {len(filters)}件")
    layout = pivot.get("valueLayout")
    if layout and layout != "HORIZONTAL":
        parts.append(f"値のレイアウト {layout}")
    displays = []
    for value in pivot.get("values", []) if isinstance(pivot.get("values"), list) else []:
        if isinstance(value, dict):
            for key in ("calculatedDisplayType", "showData"):
                if value.get(key) and value[key] not in displays:
                    displays.append(value[key])
    if displays:
        parts.append("集計表示 " + "，".join(displays))
    sorts = {
        entry.get("sortOrder")
        for entry in pivot.get("rows", [])
        if isinstance(entry, dict) and entry.get("sortOrder") not in (None, "ASCENDING")
    }
    if sorts:
        parts.append("並び " + "，".join(sorted(str(sort) for sort in sorts)))
    if any(
        isinstance(entry, dict) and entry.get("showTotals") is False
        for entry in pivot.get("rows", [])
        if isinstance(pivot.get("rows"), list)
    ):
        parts.append("総計なしの分類あり")
    return "，".join(parts)


def _merged_pivot_table(old, new):
    """Proposal pivot with the existing settings it does not decide kept.

    The proposal decides source, row groups (source/sort/total defaults) and
    values (source/function/name). Everything else -- column groups, filters,
    value layout, per-group sort/total settings and per-value display
    settings -- is carried over, remapping column offsets from the old
    source rectangle to the new one. A valueBucket's valuesIndex is remapped
    through the old-to-new value correspondence (column, function, then name
    when needed); a deleted or ambiguous reference stops the update.
    Settings that cannot be remapped make the update instead of being
    dropped silently; settings of groups/values the proposal removes are
    reported as lost.
    """
    if old is None:
        return copy.deepcopy(new), []
    error = "既存ピボットテーブルの設定を確認できません．手動で確認してください．"
    check(isinstance(old, dict), error, "manual_review_required")
    check(
        "dataSourceId" not in old,
        "外部データソースのピボットは更新できません．手動で確認してください．",
        "manual_review_required",
    )
    old_source = old.get("source")
    check(isinstance(old_source, dict), error, "manual_review_required")
    for key in ("sheetId", "startColumnIndex"):
        check(type(old_source.get(key, 0)) is int and old_source.get(key, 0) >= 0, error, "manual_review_required")
    new_source = new["source"]
    old_left = old_source.get("startColumnIndex", 0)
    new_left, new_right = new_source["startColumnIndex"], new_source["endColumnIndex"]

    def remap(offset):
        if type(offset) is not int or offset < 0 or old_source.get("sheetId", 0) != new_source["sheetId"]:
            return None
        converted = old_left + offset - new_left
        return converted if 0 <= converted < new_right - new_left else None

    result = copy.deepcopy(new)
    notes = []
    for key, value in old.items():
        if key in ("source", "rows", "values", "columns", "filterSpecs", "criteria"):
            continue
        result[key] = copy.deepcopy(value)
        if key == "valueLayout" and value != new.get(key):
            notes.append(f"値のレイアウト {value} を保持")
        elif key not in new:
            notes.append(f"{key} を保持")
    old_rows = old.get("rows", [])
    check(
        isinstance(old_rows, list) and all(isinstance(entry, dict) for entry in old_rows),
        error,
        "manual_review_required",
    )
    old_values = old.get("values", [])
    check(
        isinstance(old_values, list) and all(isinstance(entry, dict) for entry in old_values),
        error,
        "manual_review_required",
    )
    new_values = result.get("values", [])
    if not isinstance(new_values, list):
        new_values = []
    # An old value corresponds to a new one only by its remapped column and
    # function (and formula, for calculated values), narrowed by name when
    # that is needed to choose between candidates. Anything else is deleted
    # or ambiguous instead of being matched by position.
    value_map = {}
    ambiguous_values = set()
    for position, old_value in enumerate(old_values):
        converted = remap(old_value.get("sourceColumnOffset"))
        candidates = (
            []
            if converted is None
            else [
                new_position
                for new_position, new_value in enumerate(new_values)
                if isinstance(new_value, dict)
                and new_value.get("sourceColumnOffset") == converted
                and new_value.get("summarizeFunction") == old_value.get("summarizeFunction")
                and ("formula" not in old_value or new_value.get("formula") == old_value.get("formula"))
            ]
        )
        if len(candidates) > 1:
            old_name = old_value.get("name")
            named = [
                new_position
                for new_position in candidates
                if isinstance(old_name, str) and old_name and new_values[new_position].get("name") == old_name
            ]
            if len(named) == 1:
                candidates = named
            else:
                ambiguous_values.add(position)
                continue
        value_map[position] = candidates[0] if candidates else None
    claims = {}
    for position, new_position in value_map.items():
        if new_position is not None:
            claims.setdefault(new_position, []).append(position)
    for new_position, claimants in claims.items():
        if len(claimants) == 1:
            continue
        new_name = new_values[new_position].get("name")
        named = [
            position
            for position in claimants
            if isinstance(old_values[position].get("name"), str)
            and old_values[position]["name"]
            and old_values[position]["name"] == new_name
        ]
        if len(named) == 1:
            for position in claimants:
                if position != named[0]:
                    value_map[position] = None
        else:
            for position in claimants:
                ambiguous_values.add(position)
                value_map[position] = None
    value_reference_error = "既存ピボットの値参照は新しい集計項目で表せません．手動で確認してください．"

    def remap_value_bucket(entry):
        if "valueBucket" not in entry:
            return
        bucket = entry["valueBucket"]
        check(isinstance(bucket, dict), value_reference_error, "manual_review_required")
        if "valuesIndex" not in bucket:
            check(not bucket, value_reference_error, "manual_review_required")
            return
        index = bucket["valuesIndex"]
        check(
            type(index) is int
            and 0 <= index < len(old_values)
            and index not in ambiguous_values
            and value_map.get(index) is not None,
            value_reference_error,
            "manual_review_required",
        )
        bucket["valuesIndex"] = value_map[index]

    matched_rows = set()
    for new_row in result.get("rows", []):
        for position, old_row in enumerate(old_rows):
            if position not in matched_rows and remap(old_row.get("sourceColumnOffset")) == new_row.get(
                "sourceColumnOffset"
            ):
                matched_rows.add(position)
                for key, value in old_row.items():
                    if key != "sourceColumnOffset":
                        new_row[key] = copy.deepcopy(value)
                remap_value_bucket(new_row)
                break
    for position, old_row in enumerate(old_rows):
        if position in matched_rows:
            continue
        extras = {
            key: value
            for key, value in old_row.items()
            if key != "sourceColumnOffset"
            and not (key == "showTotals" and value is True)
            and not (key == "sortOrder" and value == "ASCENDING")
        }
        if not extras:
            continue
        # A missing or malformed offset cannot show the group is gone, so
        # its settings must not vanish behind the lost-settings note.
        offset = old_row.get("sourceColumnOffset")
        check(type(offset) is int and offset >= 0, error, "manual_review_required")
        notes.append("消える分類の設定は保持されません")
        break
    mapped_old_by_new = {
        new_position: position
        for position, new_position in value_map.items()
        if new_position is not None and position not in ambiguous_values
    }
    for new_position, new_value in enumerate(new_values):
        position = mapped_old_by_new.get(new_position)
        if position is None or not isinstance(new_value, dict):
            continue
        for key, value in old_values[position].items():
            if key not in ("sourceColumnOffset", "summarizeFunction", "name"):
                new_value[key] = copy.deepcopy(value)
    lost_value = False
    for position, old_value in enumerate(old_values):
        # A calculated (formula) value cannot be expressed by a proposal, so
        # one that no new value carries over must stop the update instead of
        # being dropped without a word.
        check(
            not ("formula" in old_value and value_map.get(position) is None),
            "既存ピボットに計算式の集計項目があり，変更案で表せません．手動で確認してください．",
            "manual_review_required",
        )
        extras = set(old_value) - {"sourceColumnOffset", "summarizeFunction", "name", "formula"}
        if position in ambiguous_values:
            check(
                not extras, "既存ピボットの集計項目を確認できません．手動で確認してください．", "manual_review_required"
            )
            continue
        if value_map.get(position) is not None:
            continue
        if extras and "formula" not in old_value:
            offset = old_value.get("sourceColumnOffset")
            check(type(offset) is int and offset >= 0, error, "manual_review_required")
        if extras:
            lost_value = True
    if lost_value:
        notes.append("消える集計の設定は保持されません")
    if old.get("columns"):
        check(
            isinstance(old["columns"], list) and all(isinstance(entry, dict) for entry in old["columns"]),
            error,
            "manual_review_required",
        )
        columns = []
        for entry in old["columns"]:
            converted = remap(entry.get("sourceColumnOffset"))
            check(
                converted is not None,
                "既存ピボットの列分類は新しい元範囲で表せません．手動で確認してください．",
                "manual_review_required",
            )
            copied = copy.deepcopy(entry)
            copied["sourceColumnOffset"] = converted
            remap_value_bucket(copied)
            columns.append(copied)
        result["columns"] = columns
        notes.append("列分類を保持")
    if old.get("filterSpecs"):
        check(
            isinstance(old["filterSpecs"], list) and all(isinstance(entry, dict) for entry in old["filterSpecs"]),
            error,
            "manual_review_required",
        )
        filters = []
        for entry in old["filterSpecs"]:
            converted = remap(entry.get("columnOffsetIndex"))
            check(
                converted is not None,
                "既存ピボットのフィルタは新しい元範囲で表せません．手動で確認してください．",
                "manual_review_required",
            )
            copied = copy.deepcopy(entry)
            copied["columnOffsetIndex"] = converted
            filters.append(copied)
        result["filterSpecs"] = filters
        notes.append("フィルタを保持")
    if "criteria" in old:
        check(
            isinstance(old["criteria"], dict),
            "既存ピボットのフィルタを確認できません．手動で確認してください．",
            "manual_review_required",
        )
        if old["criteria"]:
            criteria = {}
            for key, entry in old["criteria"].items():
                check(
                    isinstance(entry, dict),
                    "既存ピボットのフィルタを確認できません．手動で確認してください．",
                    "manual_review_required",
                )
                if type(key) is int and key >= 0:
                    offset = key
                elif isinstance(key, str) and key and all(char in "0123456789" for char in key):
                    offset = int(key)
                else:
                    offset = None
                converted = remap(offset) if offset is not None else None
                check(
                    converted is not None,
                    "既存ピボットのフィルタは新しい元範囲で表せません．手動で確認してください．",
                    "manual_review_required",
                )
                criteria[str(converted)] = copy.deepcopy(entry)
            result["criteria"] = criteria
            if "フィルタを保持" not in notes:
                notes.append("フィルタを保持")
    merged_rows = result.get("rows", [])
    if any(entry.get("sortOrder") not in (None, "ASCENDING") for entry in merged_rows):
        notes.append("並びを保持")
    if any(entry.get("showTotals") is False for entry in merged_rows):
        notes.append("総計の設定を保持")
    if any(
        isinstance(entry, dict) and set(entry) - {"sourceColumnOffset", "summarizeFunction", "name", "formula"}
        for entry in result.get("values", [])
        if isinstance(result.get("values", []), list)
    ):
        notes.append("集計表示の設定を保持")
    return result, list(dict.fromkeys(notes))


def _existing_pivot(meta, gid, y, x):
    """The pivotTable held by one cell of observed sheet data, if read."""
    sheet = _meta_sheet(meta, gid) if meta else None
    blocks = sheet.get("data", []) if sheet else []
    if not isinstance(blocks, list):
        return None
    for block in blocks:
        if not isinstance(block, dict):
            continue
        top, left = block.get("startRow", 0), block.get("startColumn", 0)
        if type(top) is not int or type(left) is not int:
            continue
        for dy, row in enumerate(block.get("rowData", []) if isinstance(block.get("rowData", []), list) else []):
            if top + dy != y or not isinstance(row, dict):
                continue
            for dx, entry in enumerate(row.get("values", []) if isinstance(row.get("values", []), list) else []):
                if left + dx == x and isinstance(entry, dict) and "pivotTable" in entry:
                    return entry["pivotTable"]
    return None


def _protect_pivot_updates(batch, previous):
    """Carry unexpressed existing pivot settings into the compiled requests.

    compile_changes runs before the ranged snapshot read, so the existing
    pivot definition is available only here. Unmappable column groups or
    filters reject the review instead of being lost without a word.
    """
    for number, name, grid, item in batch.observations:
        if item.get("op") != "pivotUpdate":
            continue
        gid = grid["sheetId"]
        y, x = grid["startRowIndex"], grid["startColumnIndex"]
        old = (
            previous.get((gid, y, x), {}).get("pivotTable") if isinstance(previous.get((gid, y, x), {}), dict) else None
        )
        if old is None:
            continue
        request = batch.compiled.get(number)
        if request is None:
            continue
        notes = _keep_pivot_settings(request, old)
        if notes and 0 < number <= len(batch.lines):
            fresh = [note for note in notes if note not in batch.lines[number - 1]]
            if fresh:
                batch.lines[number - 1] += "\n    " + "　".join(fresh)


def observed_rows(plan, batch, previous):
    artifacts = {}
    for number, name, grid, item in batch.observations:
        op = item.get("op")
        gid = grid["sheetId"]
        caption = {
            "format": "変更前の直接書式",
            "validation": "変更前の入力規則",
            "sort": "並べ替え前",
            "note": "メモの変更（変更前 → 変更後）",
            "merge": "結合前の値（結合後に残るのは，各結合の左上のセルだけです）",
            "textFormatRuns": "部分書式の変更（変更前 → 変更後）",
            "pivotUpdate": "変更前のピボットテーブル",
            "pivotDelete": "変更前のピボットテーブル",
            None: "照合のみ",
        }[op]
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
            after = (
                "指定の項目を反映 " + show(repeat["cell"]["userEnteredFormat"])
                if repeat
                else "範囲の罫線を設定 " + show({k: v for k, v in borders.items() if k != "range"})
            )
            caption = caption.replace(
                "変更前の直接書式",
                "直接書式の変更（変更前 → 変更後）"
                if repeat
                else "罫線の変更（変更前 → 変更後．範囲外の隣接セルは取得していません）",
            )
        elif op == "validation":
            request = batch.compiled.get(number) or formatting.compile_validation(grid, item)[0]
            rule = request["setDataValidation"].get("rule")
            after = show(rule) if rule else "設定なし"
        yield number, f"{caption}　{show(batch.names[gid])} (ID {gid}) {item['range']}"
        for y in range(top, grid["endRowIndex"]):
            for x in range(left, grid["endColumnIndex"]):
                data = previous.get((gid, y, x), {})
                if repeat:
                    text = format_diff(
                        data.get("userEnteredFormat", {}), repeat["cell"]["userEnteredFormat"], repeat["fields"]
                    )
                elif borders:
                    text = border_diff(previous, borders, y, x)
                elif op == "validation":
                    before = show(data["dataValidation"]) if "dataValidation" in data else "設定なし"
                    text = "変更なし　" + before if data.get("dataValidation") == rule else f"{before} → {after}"
                elif op == "textFormatRuns":
                    request = batch.compiled.get(number)
                    api_runs = (
                        request["updateCells"]["rows"][y - top]["values"][x - left].get("textFormatRuns", [])
                        if request
                        else formatting.compile_text_runs(item.get("runs") or [])
                    )
                    entered_value = (
                        data.get("userEnteredValue", {}) if isinstance(data.get("userEnteredValue"), dict) else {}
                    )
                    cell_text = (
                        entered_value.get("stringValue") if isinstance(entered_value.get("stringValue"), str) else None
                    )
                    before_runs = _existing_runs_text(data.get("textFormatRuns"), cell_text)
                    normalized = (
                        [
                            {"startIndex": run.get("startIndex"), "format": run.get("format", {})}
                            for run in data.get("textFormatRuns", [])
                            if isinstance(run, dict)
                        ]
                        if isinstance(data.get("textFormatRuns"), list)
                        else []
                    )
                    if normalized == api_runs:
                        text = f"変更なし　{show(cell_text) if cell_text is not None else display_observation(data)}　部分書式 {before_runs}"
                    else:
                        shown_text = show(cell_text) if cell_text is not None else display_observation(data)
                        text = f"{shown_text}　部分書式 {before_runs} → {_proposed_runs_text(api_runs, cell_text)}"
                    if data.get("chipRuns"):
                        text += "　スマートチップがあります"
                elif op == "note":
                    old_note = data.get("note") or None
                    new_note = item.get("text") or None
                    text = (
                        f"変更なし　{_note_display(old_note)}"
                        if old_note == new_note
                        else f"{_note_display(old_note)} → {_note_display(new_note)}"
                    )
                elif op == "merge":
                    text = display_observation(data)
                    if "note" in data:
                        text += "　メモ " + _note_display(data["note"])
                    if not _merge_discards(grid, item["mode"], y, x):
                        text += "　（左上：残ります）"
                    elif _lost_by_merge(data):
                        text += "　（失われます）"
                elif op in ("pivotUpdate", "pivotDelete"):
                    before = _pivot_definition_text(data.get("pivotTable"), batch.names)
                    if op == "pivotDelete":
                        text = f"{before} → 削除（集計結果も削除されます）"
                    else:
                        after_text = _pivot_after_definition_text(
                            item, batch.names, plan, batch, number, data.get("pivotTable"), gid
                        )
                        text = f"{before} → {after_text}"
                        if _pivot_core_changed(data.get("pivotTable"), item, plan.tabs[item["source"]]):
                            text += "　集計結果が変わります"
                else:
                    raw, effective = data.get("userEnteredValue"), data.get("effectiveValue")
                    if "artifact" in item:
                        target = shared.get((gid, cell(y + 1, x + 1)))
                        source = (
                            "formula"
                            if raw and "formulaValue" in raw
                            else "input"
                            if raw
                            else "calculated"
                            if effective
                            else "blank"
                        )
                        check(
                            target
                            and target["source"] == source
                            and not target.get("masked")
                            and (effective or raw or {}) == entered(target["value"]),
                            "共有した観測と照合できません．",
                            "observation_changed",
                        )
                    text = display_observation(data)
                    if op == "sort":
                        text += "　" + show(
                            {k: v for k, v in data.items() if k not in ("userEnteredValue", "effectiveValue")}
                        )
                yield number, f"    {cell(y + 1, x + 1)}　{text}"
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
                yield (
                    number,
                    f"更新するルール　[{item['index']}]　変更前 {_rule_text(rules[item['index']], batch.names)}",
                )
                yield number, f"    変更後 {new}"
            else:
                yield number, f"追加するルール　[0] {new}"
        yield number, "変更前の条件付き書式（優先順，先頭追加は既存ルールより優先）"
        if not rules:
            yield number, "    設定なし"
        for index, rule in enumerate(rules):
            yield number, f"    [{index}] {_rule_text(rule, batch.names)}"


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
        for number, text in batch.before_lines.items():
            details.setdefault(number, []).insert(0, (text, "warn"))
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
                if name in plan.tabs and blank(new) and (previous is None or not blank(old)):
                    risk, after = "danger", "消去（空白）"
                elif new:
                    risk = "warn" if old or "formulaValue" in new else ""
                    after = display(new)
                else:
                    risk, after = "", "空白"
                notes.append((f"    {cell(y + 1, x + 1)}　{prefix}{after}", risk))
        details[number] = notes or [("    値の変更なし", "")]
    if batch.rich:
        yield ReviewRow("部分書式やリンク，スマートチップが失われる可能性があります．", "warn")
        for ref in batch.rich:
            yield ReviewRow("    " + ref, "warn")
    if previous is not None:
        from .undo import build_undo_payload, undo_notice

        notice = undo_notice(build_undo_payload(plan, previous).reason)
        if notice:
            yield ReviewRow(notice, "warn")
    if any(item["op"] == "spreadsheetProperties" for item in plan.changes):
        yield ReviewRow(
            "スプレッドシート全体の地域・時刻の設定が変わります．ブック全体の日付・数値の解釈に影響します．", "warn"
        )
    if any(item["op"] == "protect" and not item["warningOnly"] for item in plan.changes):
        yield ReviewRow(
            "編集できる人を制限する保護を含みます．一覧にない編集者は，その範囲を編集できなくなります（自分が含まれるか確認してください）．",
            "warn",
        )
    counts = {number: count for number, count, _ in removed}
    if batch.removals:
        yield ReviewRow(
            "通常書式や他のセル・ファイルからの参照は未確認です．削除すると書式や参照先が失われる場合があります．",
            "danger",
        )
    for number, name, size, item in batch.removals:
        gid = plan.tabs[name]
        top, left, bottom, right = removal_bounds(size, item)
        cells = [
            (y, x, data)
            for (sheet_id, y, x), data in previous.items()
            if sheet_id == gid and top <= y + 1 <= bottom and left <= x + 1 <= right
        ]
        cells.sort(key=lambda entry: (entry[0], entry[1]))
        notes = []
        for y, x, data in cells[:SHOWN_REMOVED]:
            value = display_observation(data)
            note = "　メモ " + show(data["note"]) if "note" in data else ""
            notes.append(f"    {cell(y + 1, x + 1)}　{value}{note}")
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
        tag = "danger" if destructive(item, plan.tabs) or batch.merge_losses.get(number) else ""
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
    if (removal or "note" in kinds or "merge" in kinds) and "note" in value:
        kept["note"] = value["note"]
    if "format" in kinds and "userEnteredFormat" in value:
        kept["userEnteredFormat"] = value["userEnteredFormat"]
    if ("validation" in kinds or "merge" in kinds) and "dataValidation" in value:
        kept["dataValidation"] = value["dataValidation"]
    if ("pivotUpdate" in kinds or "pivotDelete" in kinds) and "pivotTable" in value:
        kept["pivotTable"] = value["pivotTable"]
    if "textFormatRuns" in kinds and value.get("textFormatRuns"):
        kept["textFormatRuns"] = value["textFormatRuns"]
    if "textFormatRuns" in kinds and value.get("chipRuns"):
        kept["chipRuns"] = True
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


def keep_seen_results(previous, seen):
    """Show an unchanged formula with the result the person saw, so only `observed_digest` judges recalculation."""
    kept = dict(previous)
    for key, data in previous.items():
        old, raw = seen.get(key, {}), data.get("userEnteredValue") or {}
        if "formulaValue" in raw and old.get("userEnteredValue") == raw:
            kept[key] = {k: v for k, v in data.items() if k != "effectiveValue"}
            if "effectiveValue" in old:
                kept[key]["effectiveValue"] = old["effectiveValue"]
    return kept


# Ranges whose calculated results matter: check-only, sorting, and the values a merge discards.
_RESULT_KINDS = {None, "sort", "merge"}
RANGE_CELLS = 50_000
REQUEST_CELLS = 200_000
SHOWN_REMOVED = 200
# Local GET budget. Reserve space for the endpoint, spreadsheet ID, fields and other parameters.
RANGE_QUERY_BYTES = 12_000

_CATALOG = "spreadsheetId,properties(title),namedRanges(namedRangeId,name,range),"
_TAB = (
    "properties(sheetId,title,index,sheetType,hidden,tabColorStyle,"
    "gridProperties(rowCount,columnCount,frozenRowCount,frozenColumnCount))"
)
FIELDS = _CATALOG + f"sheets({_TAB})"
_PIVOT_DATA = ",data(startRow,startColumn,rowData(values(pivotTable(source,dataSourceId))))"
REMOVAL_FIELDS = (
    _CATALOG + "commentsViewMode,"
    f"sheets({_TAB},merges,conditionalFormats,filterViews,protectedRanges,basicFilter,"
    "charts,bandedRanges,tables,slicers,drawings,embeddedImages,commentAnchors,"
    f"rowGroups,columnGroups,developerMetadata{_PIVOT_DATA})"
)
_CELL_FIELDS = "userEnteredValue,effectiveValue,textFormatRuns,chipRuns,note,dataValidation,pivotTable,dataSourceTable"
_DIMENSIONS = "rowMetadata(developerMetadata(metadataId)),columnMetadata(developerMetadata(metadataId))"
INCLUDED = "COMMENTS_VIEW_MODE_INCLUDED"


def observe(
    http,
    spreadsheet_id,
    *,
    removing=False,
    ranges=None,
    rules=False,
    objects=False,
    cell_fields=_CELL_FIELDS,
    merges=False,
    dimensions=False,
    book=False,
):
    """Bind the projection and comment permission check to one spreadsheets.get call."""
    if ranges is None:
        params = {"fields": REMOVAL_FIELDS if removing else FIELDS}
        if book and removing:
            params["fields"] = params["fields"].replace("properties(title)", "properties(title,locale,timeZone)", 1)
        if (rules or merges or objects or book) and not removing:
            sections = [_TAB]
            if merges:
                sections.append("merges")
            if rules:
                sections.append("conditionalFormats")
            if objects:
                sections.append("charts,bandedRanges,rowGroups,columnGroups,protectedRanges")
            catalog = (
                "spreadsheetId,properties(title,locale,timeZone),namedRanges(namedRangeId,name,range),"
                if book
                else _CATALOG
            )
            params["fields"] = catalog + f"sheets({','.join(sections)})"
    else:
        grid = f"startRow,startColumn,rowData(values({cell_fields}))"
        tab = "properties(sheetId,title,sheetType)"
        if dimensions:
            dim_grid = "startRow,startColumn,rowMetadata(pixelSize,hiddenByUser),columnMetadata(pixelSize,hiddenByUser)"
            fields = f"spreadsheetId,sheets({tab},data({dim_grid}))"
        else:
            fields = (
                f"spreadsheetId,commentsViewMode,sheets({tab},commentAnchors,data({grid},{_DIMENSIONS}))"
                if removing
                else f"spreadsheetId,sheets({tab},data({grid}))"
            )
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
        check(
            result.get("commentsViewMode") == INCLUDED,
            "コメントを含む削除対象を確認できません．変更を適用しません．",
            "manual_review_required",
        )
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
    result = http.fetch_sheet_metadata(
        spreadsheet_id, params=params | {"fields": params["fields"].replace(_PIVOT_DATA, "")}
    )
    try:
        sheets = metadata_sheets(result, spreadsheet_id)
    except ValueError:
        raise ReviewError("対象ファイルとタブを確認できません．変更を適用しません．", reason="target_changed") from None
    for sheet in sheets:
        props = sheet["properties"]
        if props.get("sheetType", "GRID") != "GRID":  # object sheets have no cells to hold a pivot
            continue
        part = http.fetch_sheet_metadata(
            spreadsheet_id,
            params={
                "fields": "spreadsheetId,sheets(properties(sheetId,title)" + _PIVOT_DATA + ")",
                "ranges": quote_sheet(props["title"]),
            },
        )
        try:
            found = metadata_sheets(part, spreadsheet_id)
        except ValueError:
            found = []
        check(
            len(found) == 1
            and found[0]["properties"]["sheetId"] == props["sheetId"]
            and found[0]["properties"]["title"] == props["title"],
            "確認中にタブが変わりました．",
            "target_changed",
        )
        sheet["data"] = found[0].get("data", [])
    return result | {"sheets": sheets}


def snapshot(http, plan, *, allocations=None):
    removing = any(item["op"] in ("delete", "remove") for item in plan.changes)
    meta = observe(
        http,
        plan.spreadsheet_id,
        removing=removing,
        rules=any(i["op"] == "conditional" and i["sheet"] in plan.tabs for i in plan.changes),
        merges=any(
            i["op"] in ("merge", "unmerge", "write", "note", "textFormatRuns", "sort") and i["sheet"] in plan.tabs
            for i in plan.changes
        ),
        book=any(i["op"] == "spreadsheetProperties" for i in plan.changes),
        objects=any(i["op"] in OBJECT_OPERATIONS for i in plan.changes),
    )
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
            a1 = (
                original
                if original and first == top and last == bottom
                else (cell(first, left) + ":" + cell(last, right))
            )
            ranges.append((name, a1, (first - 1, left - 1), (last - first + 1) * width, number, width))
            block_kinds.setdefault((plan.tabs[name], first - 1, left - 1), set()).add(kind)

    for _, name, grid, _, a1 in batch.writes:
        if name in plan.tabs:
            bands(
                name,
                grid["startRowIndex"] + 1,
                grid["startColumnIndex"] + 1,
                grid["endRowIndex"],
                grid["endColumnIndex"],
                None,
                a1,
                "write",
            )
    for _, name, grid, item in batch.observations:
        bands(
            name,
            grid["startRowIndex"] + 1,
            grid["startColumnIndex"] + 1,
            grid["endRowIndex"],
            grid["endColumnIndex"],
            None,
            item["range"],
            item.get("op"),
        )
    for number, name, size, item in batch.removals:
        bands(name, *removal_bounds(size, item), number, kind="remove")
    removed = {number: [0, {}] for number, *_ in batch.removals}
    dimensions = {
        number: (
            ("rowMetadata", "columnMetadata")
            if item["op"] == "delete"
            else ("rowMetadata",)
            if item["axis"] == "ROWS"
            else ("columnMetadata",)
        )
        for number, _, _, item in batch.removals
    }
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
        if kinds & {"pivotUpdate", "pivotDelete"}:
            fields.append("pivotTable")
    if {"format", "sort"} & kinds:
        fields.append("userEnteredFormat")
    if "note" in kinds and "note" not in fields:
        fields.append("note")
    if "textFormatRuns" in kinds:
        # Boundary checks and the before/after display read the entered
        # string itself, so a runs-only plan must fetch it too.
        for name_field in ("userEnteredValue", "textFormatRuns", "chipRuns"):
            if name_field not in fields:
                fields.append(name_field)
    if "merge" in kinds:
        for name_field in _CELL_FIELDS.split(","):
            if name_field not in fields:
                fields.append(name_field)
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
        result = observe(
            http, plan.spreadsheet_id, removing=bool(removed_tabs), ranges=requested, cell_fields=",".join(fields)
        )
        expected = {name for name, *_ in chunk}
        check(
            {sheet["properties"]["title"] for sheet in result["sheets"]} == expected,
            "入力対象をすべて確認できませんでした．",
            "target_changed",
        )
        for sheet in result["sheets"]:
            props = sheet["properties"]
            gid = by_title[props["title"]]
            check(props["sheetId"] == gid, "確認中にタブが変わりました．", "target_changed")
            # A ranged GET may only repeat anchors from the reviewed catalog.
            if props["title"] in removed_tabs:
                anchors = sheet.get("commentAnchors", [])
                known = next(s for s in meta["sheets"] if s["properties"]["sheetId"] == gid)
                check(
                    isinstance(anchors, list)
                    and all(
                        a in known.get("commentAnchors", []) and a["range"].get("sheetId", gid) == gid for a in anchors
                    ),
                    "削除範囲のコメントが変わりました．変更を適用しません．",
                    "manual_review_required",
                )
            owners = {
                pos: (number, size // width, width)
                for name, _, pos, size, number, width in chunk
                if name == props["title"]
            }
            starts = [(b.get("startRow", 0), b.get("startColumn", 0)) for b in sheet.get("data", [])]
            check(
                sorted(starts) == sorted(owners), "対象範囲の取得が不完全です．変更は適用しません．", "target_changed"
            )
            for block in sorted(sheet["data"], key=lambda b: (b.get("startRow", 0), b.get("startColumn", 0))):
                origin = (block.get("startRow", 0), block.get("startColumn", 0))
                number, height, width = owners[origin]
                if number is not None:
                    for key in dimensions[number]:
                        check(
                            all(d.get("developerMetadata", []) == [] for d in block.get(key, [])),
                            "削除対象の行・列に開発者メタデータがあります．手動で確認してください．",
                            "manual_review_required",
                        )
                check(
                    all(type(v) is int for v in origin)
                    and isinstance(block.get("rowData", []), list)
                    and len(block.get("rowData", [])) <= height,
                    "対象範囲外の行が返されました．変更は適用しません．",
                    "target_changed",
                )
                digest = hashlib.sha256()
                found_pivot = False
                cell_kinds = block_kinds.get((gid, origin[0], origin[1]), set())
                for y, row in enumerate(block.get("rowData", []), origin[0]):
                    check(
                        isinstance(row.get("values", []), list) and len(row.get("values", [])) <= width,
                        "対象範囲外の列が返されました．変更は適用しません．",
                        "target_changed",
                    )
                    for x, value in enumerate(row.get("values", []), origin[1]):
                        check(
                            isinstance(value, dict),
                            "対象セルの内容を確認できません．変更は適用しません．",
                            "target_changed",
                        )
                        if not value:
                            continue
                        found_pivot |= "pivotTable" in value
                        check(
                            "sort" not in cell_kinds or not {"pivotTable", "dataSourceTable"} & value.keys(),
                            "ピボットテーブルやデータソース表を含む範囲は並べ替えできません．",
                            "manual_review_required",
                        )
                        pinned = value
                        if "formulaValue" in (value.get("userEnteredValue") or {}) and not cell_kinds & _RESULT_KINDS:
                            # Recalculation alone (NOW, IMPORTRANGE, another cell) is not a change to this cell.
                            pinned = {k: v for k, v in value.items() if k != "effectiveValue"}
                        digest.update(canonical([y, x, pinned]) + b"\n")
                        if number is not None and "dataSourceTable" in value:
                            raise ReviewError("データソース表の影響を確認できません．", reason="manual_review_required")
                        if number is not None and "pivotTable" in value:
                            source = _pivot_source(value["pivotTable"])
                            check(source is not None, "外部ピボットの影響を確認できません．", "manual_review_required")
                            _impact(impacts, number, f"ピボット本体 {cell(y + 1, x + 1)} を削除")
                        if number is not None and "dataValidation" in value:
                            rule = value["dataValidation"]
                            condition = rule.get("condition") if isinstance(rule, dict) else None
                            check(
                                isinstance(condition, dict) and label(condition.get("type")),
                                "入力規則の種類を確認できません．",
                                "manual_review_required",
                            )
                            _impact(
                                impacts, number, f"入力規則 {cell(y + 1, x + 1)}（{show(condition['type'])}）を削除"
                            )
                        if number is None:
                            _store_cell(previous, (gid, y, x), _kept_cell(value, cell_kinds))
                            continue
                        removed[number][0] += 1
                        if removed[number][0] <= SHOWN_REMOVED:
                            # Only these cells are kept for display; the digest covers the rest.
                            _store_cell(previous, (gid, y, x), _kept_cell(value, cell_kinds, removal=True))
                if cell_kinds & {"pivotUpdate", "pivotDelete"}:
                    check(found_pivot, "対象のピボットテーブルがありません．", "target_changed")
                block_digests.append((gid, origin, height, width, digest.hexdigest()))
                if number is not None:
                    removed[number][1][origin] = digest.hexdigest()
    dimension_digest = []
    for index, item in enumerate(plan.changes, 1):
        if item["op"] == "freeze" and item["sheet"] in plan.tabs:
            gid = plan.tabs[item["sheet"]]
            gp = next(
                s["properties"]["gridProperties"] for s in meta["sheets"] if s["properties"].get("sheetId", 0) == gid
            )
            batch.before_lines[index] = (
                f"固定　行 {gp.get('frozenRowCount', 0)} → {item['frozenRows']}，"
                f"列 {gp.get('frozenColumnCount', 0)} → {item['frozenCols']}"
            )
        elif item["op"] == "unmerge" and item["sheet"] in plan.tabs:
            batch.before_lines[index] = f"結合範囲 {item['range']} を解除"
        elif item["op"] == "dimension" and item["sheet"] in plan.tabs:
            name = item["sheet"]
            gid = plan.tabs[name]
            gp = next(
                s["properties"]["gridProperties"] for s in meta["sheets"] if s["properties"].get("sheetId", 0) == gid
            )
            axis, start, count = item["axis"], item["start"], item["count"]
            if axis == "ROWS":
                a1 = f"{cell(start, 1)}:{cell(start + count - 1, gp['columnCount'])}"
            else:
                a1 = f"{cell(1, start)}:{cell(gp['rowCount'], start + count - 1)}"
            result = observe(http, plan.spreadsheet_id, ranges=[quote_sheet(name) + "!" + a1], dimensions=True)
            check(
                {s["properties"]["title"] for s in result["sheets"]} == {name}
                and result["sheets"][0]["properties"].get("sheetId", 0) == gid,
                "行・列の寸法を確認できませんでした．",
                "target_changed",
            )
            blocks = result["sheets"][0].get("data", [])
            block = blocks[0] if blocks else {}
            origin = block.get("startRow", 0) if axis == "ROWS" else block.get("startColumn", 0)
            check(origin == start - 1, "行・列の寸法の取得が不完全です．", "target_changed")
            key = "rowMetadata" if axis == "ROWS" else "columnMetadata"
            before = {}
            for offset, entry in enumerate(block.get(key, []) or []):
                entry = entry if isinstance(entry, dict) else {}
                before[(axis, origin + offset + 1)] = {
                    "pixelSize": entry.get("pixelSize"),
                    "hiddenByUser": entry.get("hiddenByUser") is True,
                }
            for i in range(start, start + count):
                before.setdefault((axis, i), {"pixelSize": None, "hiddenByUser": False})
            batch.dimensions[index] = before
            batch.before_lines[index] = _dimension_before(item, before)
            dimension_digest.extend(
                (index, axis, i, before[(axis, i)]["pixelSize"], before[(axis, i)]["hiddenByUser"])
                for i in range(start, start + count)
            )
    for number, name, grid, item in batch.observations:
        if item.get("op") != "merge":
            continue
        gid = grid["sheetId"]
        losses = []
        for y in range(grid["startRowIndex"], grid["endRowIndex"]):
            for x in range(grid["startColumnIndex"], grid["endColumnIndex"]):
                if not _merge_discards(grid, item["mode"], y, x):
                    continue
                data = previous.get((gid, y, x), {})
                if _lost_by_merge(data):
                    line = f"{show(name)}!{cell(y + 1, x + 1)} の値を結合で消去"
                    losses.append(line)
                    batch.deletions.append(line)
        if losses:
            batch.merge_losses[number] = losses
    for number, name, grid, item in batch.observations:
        if item.get("op") != "textFormatRuns":
            continue
        gid = grid["sheetId"]
        request = batch.compiled.get(number)
        api_runs = (
            request["updateCells"]["rows"][0]["values"][0].get("textFormatRuns", [])
            if request
            else formatting.compile_text_runs(item.get("runs") or [])
        )
        for y in range(grid["startRowIndex"], grid["endRowIndex"]):
            for x in range(grid["startColumnIndex"], grid["endColumnIndex"]):
                data = previous.get((gid, y, x), {})
                entered_value = (
                    data.get("userEnteredValue", {}) if isinstance(data.get("userEnteredValue"), dict) else {}
                )
                check(
                    isinstance(entered_value.get("stringValue"), str),
                    "部分書式は文字列のセルにだけ設定できます．数式・数値・空白のセルは対象外です．",
                    "target_changed",
                )
                text = entered_value["stringValue"]
                total = _utf16_length(text)
                for run in api_runs:
                    start = run["startIndex"]
                    check(
                        start < total and _utf16_boundary_ok(text, start),
                        "部分書式の位置が文字列の境界（UTF-16単位）として不正です．",
                        "target_changed",
                    )
                if data.get("textFormatRuns") or data.get("chipRuns"):
                    batch.rich.append(f"{show(name)}!{cell(y + 1, x + 1)}")
    omit_unchanged(plan, batch, previous)
    summary = tuple(
        (
            number,
            count,
            hashlib.sha256(
                "\n".join(f"{row},{col}:{value}" for (row, col), value in sorted(parts.items())).encode()
            ).hexdigest(),
        )
        for number, (count, parts) in sorted(removed.items())
    )
    observed = hashlib.sha256()
    observed.update(canonical([meta["properties"]["title"], meta, summary]) + b"\n")
    for gid, origin, height, width, value in sorted(block_digests):
        observed.update(canonical([gid, origin, height, width, value]) + b"\n")
    if dimension_digest:
        observed.update(canonical(["dimensions", sorted(dimension_digest)]) + b"\n")
    return Reviewed(
        meta["properties"]["title"],
        meta,
        previous,
        batch,
        summary,
        impacts=tuple(impacts),
        observed_digest=observed.digest(),
    )


def _bounds(a, size):
    if not isinstance(a, dict) or a.keys() - {
        "sheetId",
        "startRowIndex",
        "endRowIndex",
        "startColumnIndex",
        "endColumnIndex",
    }:
        raise ReviewError("構成物の影響範囲を判定できません．手動で確認してください．", reason="manual_review_required")
    top = a.get("startRowIndex", 0)
    left = a.get("startColumnIndex", 0)
    bottom = a.get("endRowIndex", size[0])
    right = a.get("endColumnIndex", size[1])
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in (top, left, bottom, right)
    ) or not (top < bottom <= size[0] and left < right <= size[1]):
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
        check(
            "source" not in pivot and isinstance(pivot["dataSourceId"], str) and pivot["dataSourceId"],
            error,
            "manual_review_required",
        )
        return None
    source = pivot.get("source")
    check(isinstance(source, dict) and integer(source.get("sheetId", 0), 0, 2**31 - 1), error, "manual_review_required")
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
                        check(
                            integer(grid.get("rowCount"), y + 1) and integer(grid.get("columnCount"), x + 1),
                            error,
                            "manual_review_required",
                        )
                        yield f"ピボット {show(props['title'])}!{cell(y + 1, x + 1)} の参照範囲", source


def _anchor_range(item, gid):
    anchor = item.get("position", {}).get("overlayPosition", {}).get("anchorCell")
    if not isinstance(anchor, dict):
        return None
    check(
        integer(anchor.get("rowIndex", 0), 0) and integer(anchor.get("columnIndex", 0), 0),
        "構成物の位置を判定できません．",
        "manual_review_required",
    )
    return {
        "sheetId": anchor.get("sheetId", gid),
        "startRowIndex": anchor.get("rowIndex", 0),
        "endRowIndex": anchor.get("rowIndex", 0) + 1,
        "startColumnIndex": anchor.get("columnIndex", 0),
        "endColumnIndex": anchor.get("columnIndex", 0) + 1,
    }


def _chart_sources(value):
    """All chart types represent grid inputs as ChartData.sourceRange.sources."""
    if isinstance(value, list):
        for member in value:
            yield from _chart_sources(member)
    elif isinstance(value, dict):
        for key, child in value.items():
            if key == "sourceRange":
                sources = child.get("sources") if isinstance(child, dict) else None
                check(
                    isinstance(sources, list) and sources,
                    "グラフの参照範囲を判定できません．",
                    "manual_review_required",
                )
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
            check(
                sources or "dataSourceChartProperties" in spec,
                "グラフの参照範囲を判定できません．",
                "manual_review_required",
            )
            for source in sources:
                yield f"グラフ {owner} #{i} の参照範囲", source


def validate_destructive_structure(meta, batch, *, impacts=None):
    """Only fully located impacts can be submitted for additional human approval."""
    if not batch.removals:
        return
    arrays = (
        "merges",
        "conditionalFormats",
        "filterViews",
        "protectedRanges",
        "charts",
        "bandedRanges",
        "tables",
        "slicers",
        "drawings",
        "embeddedImages",
        "commentAnchors",
        "rowGroups",
        "columnGroups",
        "developerMetadata",
    )
    references = {}
    for kind, area in _referenced_ranges(meta):
        check(
            isinstance(area, dict)
            and integer(area.get("sheetId", 0), 0, 2**31 - 1)
            and area.get("sheetId", 0) in batch.names,
            "参照先のタブを判定できません．手動で確認してください．",
            "manual_review_required",
        )
        references.setdefault(area.get("sheetId", 0), []).append((kind, area))
    for number, name, (height, width), item in batch.removals:
        sheet = next((s for s in meta["sheets"] if s["properties"]["title"] == name), None)
        check(
            sheet is not None and all(isinstance(sheet.get(key, []), list) for key in arrays),
            "削除対象の構成を取得できませんでした．",
            "manual_review_required",
        )
        sheet_id = sheet["properties"].get("sheetId", 0)
        check(
            not sheet.get("developerMetadata"), "削除対象タブに開発者メタデータがあります．", "manual_review_required"
        )
        axis = item.get("axis")
        start = item.get("start", 1) - 1
        end = start + item.get("count", 0)
        structures = [("結合範囲", r) for r in sheet.get("merges", [])]
        for rule in sheet.get("conditionalFormats", []):
            check(rule.get("ranges"), "条件付き書式の影響範囲を判定できません．", "manual_review_required")
            structures.extend(("条件付き書式", r) for r in rule["ranges"])
        for key, kind in (
            ("filterViews", "フィルタ"),
            ("protectedRanges", "保護範囲"),
            ("bandedRanges", "バンディング"),
            ("tables", "表"),
            ("commentAnchors", "コメント"),
        ):
            structures.extend((kind, obj.get("range")) for obj in sheet.get(key, []))
        if "basicFilter" in sheet:
            structures.append(("フィルタ", sheet["basicFilter"].get("range")))
        chart_anchors = []
        for obj in sheet.get("charts", []):
            chart_anchors.append(_anchor_range(obj, sheet_id))
        structures.extend(("グラフ", area) for area in chart_anchors)
        for key, kind in (("slicers", "スライサー"), ("drawings", "図形"), ("embeddedImages", "画像")):
            structures.extend((kind, _anchor_range(obj, sheet_id)) for obj in sheet.get(key, []))
        for dim, key, extent, unit in (("ROWS", "rowGroups", height, "行"), ("COLUMNS", "columnGroups", width, "列")):
            if axis and axis != dim:
                continue
            for group in sheet.get(key, []):
                span = group.get("range", {})
                first, last = span.get("startIndex", 0), span.get("endIndex", extent)
                check(
                    span.get("dimension") == dim
                    and span.get("sheetId", sheet_id) == sheet_id
                    and integer(first, 0, extent)
                    and integer(last, first + 1, extent),
                    "行・列グループの影響範囲を判定できません．",
                    "manual_review_required",
                )
                if not axis or (first < end and start < last):
                    _impact(impacts, number, f"{unit}グループ {first + 1}～{last} {unit}目")
        structures.extend(references.get(sheet_id, ()))
        for kind, area in structures:
            check(
                isinstance(area, dict) and integer(area.get("sheetId", sheet_id), 0, 2**31 - 1),
                "構成物の影響範囲を判定できません．",
                "manual_review_required",
            )
            if area.get("sheetId", sheet_id) != sheet_id:
                continue
            top, left, bottom, right = _bounds(area, (height, width))
            if axis == "ROWS" and (bottom <= start or end <= top):
                continue
            if axis == "COLUMNS" and (right <= start or end <= left):
                continue
            _impact(impacts, number, f"{kind}　{show(name)}!{cell(top + 1, left + 1)}:{cell(bottom, right)}")
        # A chart body extends past its anchor cell by an amount the fetched
        # row heights / column widths do not bound here, so deleting at or
        # after the anchor on its axis can move or resize it. Deletions
        # before the anchor keep the one-cell behaviour above.
        if axis in ("ROWS", "COLUMNS"):
            for area in chart_anchors:
                if area is None or area.get("sheetId", sheet_id) != sheet_id:
                    continue
                coord = area["startRowIndex"] if axis == "ROWS" else area["startColumnIndex"]
                if start <= coord and end > coord:
                    continue  # the anchor cell itself already reported above
                if start < coord:
                    continue
                text = (
                    f"グラフ　{show(name)}!{cell(area['startRowIndex'] + 1, area['startColumnIndex'] + 1)}"
                    " の位置や大きさが変わる可能性"
                )
                if impacts is not None and (number, text) in impacts:
                    continue
                _impact(impacts, number, text)


def changed_runs(update, previous, name, batch):
    """Emit exact rectangles. A range with holes would clear the skipped cells."""
    grid = update["range"]
    gid = grid["sheetId"]
    for y, row in enumerate(update["rows"], grid["startRowIndex"]):
        run = []
        for x, entry in enumerate(row["values"], grid["startColumnIndex"]):
            old = previous.get((gid, y, x), {})
            value = entry.get("userEnteredValue", {})
            check(
                not (
                    "pivotTable" in old
                    or "dataSourceTable" in old
                    or ("effectiveValue" in old and not old.get("userEnteredValue"))
                ),
                "計算結果・ピボット・データソース表のセルです．生成元を確認してください．",
                "manual_review_required",
            )
            old_value = old.get("userEnteredValue", {})
            changed = old_value != value
            if changed:
                if not run:
                    start = x
                run.append(entry)
                batch.overwrites += bool(old_value)
                if old.get("textFormatRuns") or old.get("chipRuns"):
                    batch.rich.append(f"{show(name)}!{cell(y + 1, x + 1)}")
                if blank(value) and not blank(old_value):
                    batch.deletions.append(f"{show(name)}!{cell(y + 1, x + 1)} の値を消去")
                if "formulaValue" in value:
                    batch.formulas = True
            if run and (x + 1 == grid["endColumnIndex"] or not changed):
                yield {
                    "updateCells": {
                        "range": dict(
                            sheetId=gid,
                            startRowIndex=y,
                            endRowIndex=y + 1,
                            startColumnIndex=start,
                            endColumnIndex=start + len(run),
                        ),
                        "rows": [{"values": run}],
                        "fields": "userEnteredValue",
                    }
                }
                run = []


def omit_unchanged(plan, batch, previous):
    # A recompiled batch (approval validation) must carry the same preserved
    # pivot settings as the reviewed one, or its payload would diverge.
    _protect_pivot_updates(batch, previous or {})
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
                        check(
                            len(requests) < MAX_REQUESTS,
                            "一括変更の操作数が安全な上限を超えています．分割して提案してください．",
                        )
                        requests.append(part)
                        rectangle = current
                    active[key] = rectangle
                continue
            batch.formulas |= any(
                "formulaValue" in v.get("userEnteredValue", {}) for row in update["rows"] for v in row["values"]
            )
        elif formula_expressions(item):
            batch.formulas = True
        requests.append(request)
        if item["op"] == "duplicate":
            # Keep one entry per proposal until the final batch expansion.
            requests.append(
                {
                    "updateSheetProperties": {
                        "fields": "hidden",
                        "properties": {
                            "sheetId": request["duplicateSheet"]["newSheetId"],
                            "hidden": item.get("hidden", False),
                        },
                    }
                }
            )
    batch.requests = requests
    batch.payload = check_batch_budget(batch)


def _text_runs_all_empty(item):
    runs = item.get("runs")
    return (
        isinstance(runs, list)
        and bool(runs)
        and all(
            isinstance(run, dict)
            and isinstance(run.get("style"), dict)
            and all(value is None for value in run["style"].values())
            for run in runs
        )
    )


def destructive(item, existing_tabs=None):
    return (
        item["op"]
        in ("delete", "remove", "unname", "chartDelete", "pivotDelete", "bandingDelete", "groupDelete", "unprotect")
        or item.get("action") == "delete"
        or item.get("clear") is True
        or (
            item["op"] == "write"
            and (existing_tabs is None or item["sheet"] in existing_tabs)
            and any(blank(v) for row in item["values"] for v in row)
        )
        or (item["op"] == "note" and not item.get("text") and (existing_tabs is None or item["sheet"] in existing_tabs))
        or (
            item["op"] == "textFormatRuns"
            and (not item.get("runs") or _text_runs_all_empty(item))
            and (existing_tabs is None or item["sheet"] in existing_tabs)
        )
    )


def definition_links(changes, members, analyses=None):
    """Yield (operation, definitions it names, definitions it may refer to) for each formula in *members*.

    A string literal is not a dependency. Unknown calls can construct a reference, so an
    uncertain formula may refer to every tab or named range that *members* define.
    """
    definitions = [i for i in members if changes[i]["op"] in ("add", "duplicate", "rename", "name", "redefine")]
    if not definitions:
        return
    from spsheet_get.formula import normalized_name, roles

    refs = {}
    analyses = {} if analyses is None else analyses
    for index in definitions:
        item = changes[index]
        kind = "sheet" if item["op"] in ("add", "duplicate", "rename") else "name"
        name = item.get("title", item["sheet"]) if kind == "sheet" else item["name"]
        refs.setdefault((kind, normalized_name(name)), set()).add(index)
    for i in members:
        for _expression, analysis in analyzed_expressions(changes[i], analyses):
            named, uncertain = set(), bool(analysis.warnings)
            for token, role, key in roles(analysis):
                if role in ("function", "unknown") or token.upper() in ("INDIRECT", "OFFSET"):
                    uncertain = True
                if token.type in ("COL", "COL_START") and role != "variable":
                    role, key = "name", str(token)
                if role in ("name", "sheet"):
                    named |= refs.get((role, normalized_name(key)), set())
            yield i, named, definitions if uncertain else ()


def approval_groups(plan, *, _analysis_cache=None):
    """Keep a tab, explicit groups and direct dependencies together, in proposal order."""
    changes = plan.changes
    roots = list(range(len(changes)))

    def root(i):
        while i != roots[i]:
            i = roots[i]
        return i

    owners = {}
    pivot_sources = {item["source"] for item in changes if item["op"] in ("pivot", "pivotUpdate")}
    for i, item in enumerate(changes):
        keys = []
        if "group" not in item or item["sheet"] not in plan.tabs or item["sheet"] in pivot_sources:
            keys.append(("sheet", item["sheet"]))
        if item["op"] in ("redefine", "unname"):
            keys.append(("range", item["id"]))
        if "group" in item:
            keys.append(("group", item["group"]))
        if item["op"] in ("pivot", "pivotUpdate"):
            keys.append(("sheet", item["source"]))
        for key in keys:
            roots[root(i)] = root(owners.setdefault(key, i))

    for i, named, possible in definition_links(changes, range(len(changes)), _analysis_cache):
        for index in (*named, *possible):
            roots[root(i)] = root(index)

    groups = {}
    for i in range(len(changes)):
        groups.setdefault(root(i), []).append(i)
    return list(groups.values())


def merge_loss_indices(plan, merge_losses, op_ids=None):
    """Original change indices whose merge on an existing tab discards values or notes.

    ``merge_losses`` is a ``Batch.merge_losses`` mapping: keys are 1-based
    operation numbers within the compiled plan and values are the loss lines.
    ``op_ids`` maps that compiled plan's positions to original change indices
    (for a selected sub-plan); it defaults to the identity for the full plan.
    Merges on tabs created by the same plan have no existing values to lose.
    """
    if not merge_losses:
        return ()
    ids = tuple(range(len(plan.changes))) if op_ids is None else tuple(op_ids)
    lost = set()
    for number, lines in merge_losses.items():
        if not lines or type(number) is not int or not 1 <= number <= len(ids):
            continue
        index = ids[number - 1]
        if not type(index) is int or not 0 <= index < len(plan.changes):
            continue
        item = plan.changes[index]
        if item["op"] == "merge" and item["sheet"] in plan.tabs:
            lost.add(index)
    return tuple(sorted(lost))


def default_choices(plan, groups, merge_losses=None):
    """A group with a deletion or clear starts unselected: the person opts in, and it is not read before.

    A merge on an existing tab that a read has shown would discard values or
    notes outside the top-left cell starts unselected too; a merge with no
    such loss keeps the usual selected default.
    """
    lost = set(merge_loss_indices(plan, merge_losses))
    return [not any(destructive(plan.changes[i], plan.tabs) or i in lost for i in group) for group in groups]


def selected_plan(plan, groups, selected, *, _analysis_cache=None):
    check(
        groups == approval_groups(plan, _analysis_cache=_analysis_cache) and all(type(on) is bool for on in selected),
        "選択肢が元の提案と一致しません．",
    )
    indices = {i for group, on in zip(groups, selected, strict=True) if on for i in group}
    changes = [item for i, item in enumerate(plan.changes) if i in indices]
    check(changes, "適用する変更を選んでください．")
    selected_plan = ChangePlan(plan.spreadsheet_id, plan.purpose, dict(plan.tabs), changes, plan.checks)
    ids = getattr(plan, "_op_ids", range(len(plan.changes)))
    object.__setattr__(selected_plan, "_op_ids", tuple(ids[i] for i in sorted(indices)))
    object.__setattr__(selected_plan, "_source_proposal", getattr(plan, "_source_proposal", plan))
    return selected_plan
