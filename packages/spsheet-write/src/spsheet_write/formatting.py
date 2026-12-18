"""Formatting, borders, data validation, and conditional format rule compilation."""
import re

from .plan import check, integer, label

THEME_COLORS = frozenset((
    "TEXT", "BACKGROUND", "ACCENT1", "ACCENT2", "ACCENT3", "ACCENT4", "ACCENT5", "ACCENT6", "LINK",
))
STYLE_KEYS = frozenset((
    "bold", "italic", "underline", "strikethrough", "fontFamily", "fontSize", "textColor",
    "background", "horizontalAlignment", "verticalAlignment", "wrap", "number", "pattern", "borders",
))
CONDITIONAL_STYLE_KEYS = frozenset(("bold", "italic", "strikethrough", "background", "textColor"))
NUMBER_TYPES = frozenset(("NUMBER", "PERCENT", "DATE", "TIME", "DATE_TIME", "CURRENCY", "TEXT", "SCIENTIFIC"))
BORDER_STYLES = frozenset(("NONE", "DOTTED", "DASHED", "SOLID", "SOLID_MEDIUM", "SOLID_THICK", "DOUBLE"))
CELL_BORDER_EDGES = ("top", "bottom", "left", "right")
RANGE_BORDER_EDGES = ("top", "bottom", "left", "right", "innerHorizontal", "innerVertical")
RANGE_BORDER_KEYS = frozenset(("scope", "outer", "inner", *RANGE_BORDER_EDGES))
RANGE_ONLY_BORDER_KEYS = frozenset(("outer", "inner", "innerHorizontal", "innerVertical"))
VALIDATION_EXTRA_KEYS = frozenset(("choices", "type", "source", "clear", "filteredRowsIncluded"))

EXTRA_LABELS = {
    "filteredRowsIncluded": "フィルタ非表示行を含む",
    "type": "種類",
    "source": "参照元",
    "clear": "解除",
    "action": "操作",
    "index": "位置",
}


def _formula(value):
    check(isinstance(value, str) and label(value, 50000) and value.startswith("=") and len(value) > 1,
          "数式は = で始まる文字列で指定してください．")
    return value


def color(value):
    check(isinstance(value, str) and re.fullmatch("#[0-9a-fA-F]{6}", value))
    return dict(zip(("red", "green", "blue"), [int(value[i:i + 2], 16) / 255 for i in (1, 3, 5)]))


def color_style(value):
    if isinstance(value, str) and value in THEME_COLORS:
        return {"themeColor": value}
    return {"rgbColor": color(value)}


def _border_spec(spec):
    check(isinstance(spec, dict) and set(spec) <= {"style", "color"})
    check(spec.get("style") in BORDER_STYLES)
    border = {"style": spec["style"]}
    if "color" in spec:
        border["colorStyle"] = color_style(spec["color"])
    return border


def style(options, conditional=False):
    """Compile style options into (CellFormat, fieldMask).

    When conditional is False, a None value resets that attribute via the FieldMask
    by omitting it from CellFormat while still listing it in fields.
    """
    check(isinstance(options, dict) and options and set(options) <= STYLE_KEYS)
    result, fields = {}, []
    if conditional:
        check(set(options) <= CONDITIONAL_STYLE_KEYS)
    text_format = {}
    for key in ("bold", "italic", "underline", "strikethrough"):
        if key in options:
            val = options[key]
            if val is None:
                check(not conditional)
            else:
                check(type(val) is bool)
                text_format[key] = val
            fields.append(f"userEnteredFormat.textFormat.{key}")
    if "fontFamily" in options:
        val = options["fontFamily"]
        if val is None:
            check(not conditional)
        else:
            check(label(val, 100) and not any(ord(c) < 32 for c in val))
            text_format["fontFamily"] = val
        fields.append("userEnteredFormat.textFormat.fontFamily")
    if "fontSize" in options:
        val = options["fontSize"]
        if val is None:
            check(not conditional)
        else:
            check(integer(val, 1, 400))
            text_format["fontSize"] = val
        fields.append("userEnteredFormat.textFormat.fontSize")
    if "textColor" in options:
        val = options["textColor"]
        if val is None:
            check(not conditional)
        else:
            text_format["foregroundColorStyle"] = color_style(val)
        fields.append("userEnteredFormat.textFormat.foregroundColorStyle")
    if text_format:
        result["textFormat"] = text_format
    if "background" in options:
        val = options["background"]
        if val is None:
            check(not conditional)
        else:
            result["backgroundColorStyle"] = color_style(val)
        fields.append("userEnteredFormat.backgroundColorStyle")
    if "number" in options or "pattern" in options:
        num = options.get("number")
        pat = options.get("pattern")
        if ("number" in options and num is None) or ("number" not in options and "pattern" in options and pat is None):
            check(not conditional and pat is None)
        else:
            kind = options.get("number", "NUMBER")
            check(kind in NUMBER_TYPES)
            result["numberFormat"] = {"type": kind}
            if "pattern" in options and pat is not None:
                check(label(pat, 250))
                result["numberFormat"]["pattern"] = pat
        fields.append("userEnteredFormat.numberFormat")
    if "borders" in options:
        borders = options["borders"]
        if borders is None:
            check(not conditional)
            fields.append("userEnteredFormat.borders")
        else:
            check(isinstance(borders, dict) and borders and set(borders) <= set(CELL_BORDER_EDGES))
            compiled = {}
            for edge, spec in borders.items():
                if spec is not None:
                    compiled[edge] = _border_spec(spec)
                fields.append(f"userEnteredFormat.borders.{edge}")
            if compiled:
                result["borders"] = compiled
    for key, allowed in (("horizontalAlignment", ("LEFT", "CENTER", "RIGHT")),
                         ("verticalAlignment", ("TOP", "MIDDLE", "BOTTOM"))):
        if key in options:
            val = options[key]
            check(not conditional)
            if val is not None:
                check(val in allowed)
                result[key] = val
            fields.append(f"userEnteredFormat.{key}")
    if "wrap" in options:
        val = options["wrap"]
        check(not conditional)
        if val is not None:
            check(val in ("OVERFLOW_CELL", "CLIP", "WRAP"))
            result["wrapStrategy"] = val
        fields.append("userEnteredFormat.wrapStrategy")
    return result, ",".join(fields)


def compile_format(grid, options):
    """Compile a format operation into either repeatCell or updateBorders."""
    check(isinstance(options, dict) and options)
    borders = options.get("borders")
    if isinstance(borders, dict) and (set(borders) & RANGE_ONLY_BORDER_KEYS or "scope" in borders):
        check(set(borders) <= RANGE_BORDER_KEYS, "罫線の指定項目を確認してください．")
        scope = borders.get("scope")
        if "scope" in borders:
            check(scope in ("cells", "range"), "borders.scope は cells または range で指定してください．")
        if scope == "cells":
            check(not (set(borders) & RANGE_ONLY_BORDER_KEYS),
                  "scope: cells では outer・inner・innerHorizontal・innerVertical を指定できません．")
            rest = {k: v for k, v in borders.items() if k != "scope"}
            check(rest, "罫線の辺を指定してください．")
            fmt, fields = style({**options, "borders": rest})
            return {"repeatCell": {"range": grid, "cell": {"userEnteredFormat": fmt}, "fields": fields}}
        check(set(options) == {"borders"},
              "外枠・内枠の罫線指定は他の書式と別の format 操作に分けてください．")
        resolved = {}
        if "outer" in borders:
            spec = {"style": "NONE"} if borders["outer"] is None else _border_spec(borders["outer"])
            for edge in CELL_BORDER_EDGES:
                resolved[edge] = dict(spec)
        if "inner" in borders:
            spec = {"style": "NONE"} if borders["inner"] is None else _border_spec(borders["inner"])
            for edge in ("innerHorizontal", "innerVertical"):
                resolved[edge] = dict(spec)
        for edge in RANGE_BORDER_EDGES:
            if edge in borders:
                resolved[edge] = {"style": "NONE"} if borders[edge] is None else _border_spec(borders[edge])
        check(resolved, "罫線の辺を指定してください．")
        return {"updateBorders": {"range": grid, **resolved}}
    fmt, fields = style(options)
    return {"repeatCell": {"range": grid, "cell": {"userEnteredFormat": fmt}, "fields": fields}}


def check_item_keys(op, item, keys):
    """Validate allowed keys for op, supporting variant schemas on validation and conditional."""
    provided = set(item) - {"op", "sheet", "group"}
    if op in ("add", "duplicate"):
        provided.discard("position")
        if op == "duplicate":
            provided.discard("hidden")
    if op == "validation":
        check("range" in provided and provided <= {"range", *VALIDATION_EXTRA_KEYS},
              "必須項目の欠落または未知の項目があります．")
        return [k for k in ("range", "type", "choices", "source", "clear", "filteredRowsIncluded") if k in item]
    if op == "conditional":
        action = item.get("action", "add")
        check(action in ("add", "update", "delete"),
              "条件付き書式の action は add，update，delete のいずれかです．")
        if action == "add":
            check(provided - {"action"} == {"range", "formula", "style"},
                  "必須項目の欠落または未知の項目があります．")
            return [k for k in ("range", "action", "formula", "style") if k in item]
        if action == "update":
            check(provided == {"range", "action", "index", "formula", "style"},
                  "必須項目の欠落または未知の項目があります．")
            return ["range", "action", "index", "formula", "style"]
        check(provided == {"range", "action", "index"},
              "必須項目の欠落または未知の項目があります．")
        return ["range", "action", "index"]
    check(provided == set(keys.split()), "必須項目の欠落または未知の項目があります．")
    return keys.split()


def compile_validation(grid, item):
    """Compile validation op -> (request, has_formula)."""
    body = {"range": grid}
    if "filteredRowsIncluded" in item:
        check(type(item["filteredRowsIncluded"]) is bool,
              "filteredRowsIncluded は真偽値で指定してください．")
        body["filteredRowsIncluded"] = item["filteredRowsIncluded"]
    has_formula = False
    if "clear" in item:
        check(item["clear"] is True, "入力規則の解除には clear: true を指定してください．")
        check(not ({"choices", "type", "source"} & set(item)),
              "入力規則の解除は choices・type・source と併用できません．")
        return {"setDataValidation": body}, False
    kind = item.get("type")
    if kind == "BOOLEAN":
        check(not ({"choices", "source"} & set(item)),
              "BOOLEAN の入力規則には choices・source を指定できません．")
        condition = {"type": "BOOLEAN"}
    elif kind == "ONE_OF_RANGE":
        check("source" in item and "choices" not in item,
              "ONE_OF_RANGE の入力規則には source を指定し，choices は指定しないでください．")
        source = _formula(item["source"])
        condition = {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": source}]}
        has_formula = True
    elif kind in (None, "ONE_OF_LIST") and "choices" in item:
        check("source" not in item, "ONE_OF_LIST の入力規則には source を指定できません．")
        choices = item["choices"]
        check(isinstance(choices, list) and choices and all(label(v) and not v.startswith("=") for v in choices))
        condition = {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in choices]}
    else:
        check(False, "入力規則の指定を確認してください．")
    body["rule"] = {"condition": condition, "strict": True, "showCustomUi": True}
    return {"setDataValidation": body}, has_formula


def compile_conditional(gid, grid, item, cond_state):
    """Compile conditional op (add / update / delete) -> (request, has_formula)."""
    action = item.get("action", "add")
    entry = cond_state.setdefault(gid, {"added": False, "touched": set(), "min_deleted": None})
    if action == "add":
        check(not entry["touched"],
              "同じタブで条件付き書式の追加と更新・削除を混在させないでください．")
        entry["added"] = True
    else:
        idx = item["index"]
        check(integer(idx, 0, 10_000), "条件付き書式の index は 0 以上の整数で指定してください．")
        check(not entry["added"],
              "同じタブで条件付き書式の追加と更新・削除を混在させないでください．")
        check(idx not in entry["touched"],
              "同じタブの同じ index の条件付き書式を複数回変更できません．")
        if entry["min_deleted"] is not None:
            check(idx < entry["min_deleted"],
                  "条件付き書式の削除後に同じか大きい index を更新・削除できません．削除は index の大きい順に指定してください．")
        entry["touched"].add(idx)
        if action == "delete":
            entry["min_deleted"] = idx
            return {"deleteConditionalFormatRule": {"sheetId": gid, "index": idx}}, False
    fmt, _ = style(item["style"], True)
    formula = _formula(item["formula"])
    rule = {"ranges": [grid], "booleanRule": {"condition": {
        "type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": formula}]}, "format": fmt}}
    if action == "add":
        return {"addConditionalFormatRule": {"rule": rule, "index": 0}}, True
    return {"updateConditionalFormatRule": {"sheetId": gid, "index": idx, "rule": rule}}, True
