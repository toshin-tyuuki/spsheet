"""Formatting, borders, data validation, and conditional format rule compilation."""

import re
import unicodedata
from datetime import date

from .plan import MAX_SAFE_INTEGER, check, formula_text, integer, label

THEME_COLORS = frozenset(
    (
        "TEXT",
        "BACKGROUND",
        "ACCENT1",
        "ACCENT2",
        "ACCENT3",
        "ACCENT4",
        "ACCENT5",
        "ACCENT6",
        "LINK",
    )
)
STYLE_KEYS = frozenset(
    (
        "bold",
        "italic",
        "underline",
        "strikethrough",
        "fontFamily",
        "fontSize",
        "textColor",
        "background",
        "horizontalAlignment",
        "verticalAlignment",
        "wrap",
        "number",
        "pattern",
        "borders",
    )
)
CONDITIONAL_STYLE_KEYS = frozenset(("bold", "italic", "strikethrough", "background", "textColor"))
NUMBER_TYPES = frozenset(("NUMBER", "PERCENT", "DATE", "TIME", "DATE_TIME", "CURRENCY", "TEXT", "SCIENTIFIC"))
BORDER_STYLES = frozenset(("NONE", "DOTTED", "DASHED", "SOLID", "SOLID_MEDIUM", "SOLID_THICK", "DOUBLE"))
CELL_BORDER_EDGES = ("top", "bottom", "left", "right")
RANGE_BORDER_EDGES = ("top", "bottom", "left", "right", "innerHorizontal", "innerVertical")
RANGE_BORDER_KEYS = frozenset(("scope", "outer", "inner", *RANGE_BORDER_EDGES))
RANGE_ONLY_BORDER_KEYS = frozenset(("outer", "inner", "innerHorizontal", "innerVertical"))
VALIDATION_EXTRA_KEYS = frozenset(("choices", "type", "source", "clear", "filteredRowsIncluded", "values"))

EXTRA_LABELS = {
    "filteredRowsIncluded": "フィルタ非表示行を含む",
    "type": "種類",
    "source": "参照元",
    "clear": "解除",
    "action": "操作",
    "index": "位置",
    "values": "条件値",
    "gradient": "グラデーション",
}

# ConditionType values usable in data validation and boolean conditional rules,
# grouped by how many ConditionValues they take. CONDITION_TYPE_UNSPECIFIED and
# FILTER_EXPRESSION (filter criteria only) are deliberately not accepted.
NO_VALUE_CONDITIONS = frozenset(
    (
        "BLANK",
        "NOT_BLANK",
        "DATE_IS_VALID",
        "BOOLEAN",
        "TEXT_IS_EMAIL",
        "TEXT_IS_URL",
    )
)
ONE_VALUE_CONDITIONS = frozenset(
    (
        "NUMBER_GREATER",
        "NUMBER_GREATER_THAN_EQ",
        "NUMBER_LESS",
        "NUMBER_LESS_THAN_EQ",
        "NUMBER_EQ",
        "NUMBER_NOT_EQ",
        "TEXT_CONTAINS",
        "TEXT_NOT_CONTAINS",
        "TEXT_STARTS_WITH",
        "TEXT_ENDS_WITH",
        "TEXT_EQ",
        "TEXT_NOT_EQ",
        "DATE_EQ",
        "DATE_NOT_EQ",
        "DATE_BEFORE",
        "DATE_AFTER",
        "DATE_ON_OR_BEFORE",
        "DATE_ON_OR_AFTER",
        "CUSTOM_FORMULA",
    )
)
TWO_VALUE_CONDITIONS = frozenset(
    (
        "NUMBER_BETWEEN",
        "NUMBER_NOT_BETWEEN",
        "DATE_BETWEEN",
        "DATE_NOT_BETWEEN",
    )
)
LIST_VALUE_CONDITIONS = frozenset(("ONE_OF_LIST", "ONE_OF_RANGE"))
CONDITION_TYPES = NO_VALUE_CONDITIONS | ONE_VALUE_CONDITIONS | TWO_VALUE_CONDITIONS | LIST_VALUE_CONDITIONS
RELATIVE_DATES = frozenset(("TODAY", "YESTERDAY", "TOMORROW"))
GRADIENT_POINT_KEYS = frozenset(("minpoint", "midpoint", "maxpoint"))


def _formula(value):
    check(formula_text(value), "数式は = で始まる文字列で指定してください．")
    return value


def _number_text(value):
    check(isinstance(value, str) and label(value, 100) and "_" not in value)
    try:
        number = float(value[:-1] if value.endswith("%") else value)
    except ValueError:
        number = float("nan")
    # NaN and infinity fail the comparison too.
    check(abs(number) <= MAX_SAFE_INTEGER, "数値の文字列（絶対値が2^53未満）で指定してください．")
    return value


_ERAS = {"明治": 1867, "M": 1867, "大正": 1911, "T": 1911, "昭和": 1925, "S": 1925, "平成": 1988, "H": 1988}
_ERAS |= {"令和": 2018, "R": 2018}
_MONTHS = "january february march april may june july august september october november december".split()
_TIME = re.compile(r"(?:\s+|T)\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:\s*[AP]M)?$", re.I)
_WEEKDAY = re.compile(
    r"^(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s*|\s*\((?:[月火水木金土日](?:曜日?)?|[a-z]{3,9})\)", re.I
)


def _month(word):
    return next((i for i, name in enumerate(_MONTHS, 1) if name.startswith(word.lower())), 0)


def _date_readings(text):
    """(year or None, month, day) readings of a typed date; empty when the text is not written as one."""
    if m := re.fullmatch(r"(明治|大正|昭和|平成|令和|[MTSHR])\s*(元|\d{1,2})[年./-](\d{1,2})[月./-](\d{1,2})日?", text):
        return [(_ERAS[m[1]] + (1 if m[2] == "元" else int(m[2])), int(m[3]), int(m[4]))]
    if m := re.fullmatch(r"(?:(\d{4}|\d{2})年\s*)?(\d{1,2})月(?:\s*(\d{1,2})日)?", text):
        return [(m[1] and int(m[1]), int(m[2]), int(m[3] or 1))] if m[1] or m[3] else []
    if m := re.fullmatch(r"(\d{1,4})([-/.])(\d{1,2})\2(\d{1,4})", text):
        a, b, c = int(m[1]), int(m[3]), int(m[4])
        if len(m[1]) == 4:
            return [(a, b, c)]
        # The book's locale decides between month/day/year, day/month/year and a short year first.
        return [(c, a, b), (c, b, a)] + ([(a, b, c)] if len(m[4]) <= 2 else [])
    if m := re.fullmatch(r"(\d{1,4})[-/](\d{1,4})", text):
        a, b = int(m[1]), int(m[2])
        if len(m[1]) == 4:
            return [(a, b, 1)]
        if len(m[2]) == 4:
            return [(b, a, 1)]
        return [(None, a, b), (None, b, a)]
    if m := re.fullmatch(r"([a-z]{3,9})\.?[\s-]*(\d{4})", text, re.I):
        return [(int(m[2]), _month(m[1]), 1)]
    if m := re.fullmatch(
        r"([a-z]{3,9})\.?[\s-]*(\d{1,2})(?:st|nd|rd|th)?(?:(?:,\s*|[\s-]+)(\d{4}|\d{2}))?", text, re.I
    ):
        return [(m[3] and int(m[3]), _month(m[1]), int(m[2]))]
    if m := re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?[\s-]*([a-z]{3,9})\.?(?:,?[\s-]*(\d{4}|\d{2}))?", text, re.I):
        return [(m[3] and int(m[3]), _month(m[2]), int(m[1]))]
    return []


def _date_text(value):
    text = unicodedata.normalize("NFKC", value).strip()
    for year, month, day in _date_readings(_WEEKDAY.sub("", _TIME.sub("", text))):
        try:
            # Without a year, accept any day that exists in some year.
            date(2000 if year is None else year + 2000 if year < 100 else year, month, day)
        except ValueError:
            continue
        return value
    check(False, "実在する日付を YYYY-MM-DD などの形式で指定してください（数式と relativeDate も使えます）．")


def _condition_value(kind, value):
    if isinstance(value, dict):
        check(
            set(value) == {"relativeDate"} and value["relativeDate"] in RELATIVE_DATES and kind.startswith("DATE_"),
            "相対日付は DATE 系の条件でのみ指定できます．",
        )
        return {"relativeDate": value["relativeDate"]}
    if type(value) in (int, float) and kind.startswith("NUMBER_"):
        return {"userEnteredValue": _number_text(str(value))}
    check(label(value, 50000) or formula_text(value), "条件値を確認してください．")
    if kind in ("CUSTOM_FORMULA", "ONE_OF_RANGE"):
        return {"userEnteredValue": _formula(value)}
    if kind == "ONE_OF_LIST":
        check(not value.startswith("="), "選択肢に = で始まる文字列は指定できません．")
    elif kind.startswith("NUMBER_"):
        _number_text(value)
    elif kind.startswith("DATE_"):
        (_formula if value.startswith("=") else _date_text)(value)
    return {"userEnteredValue": value}


def condition(kind, values=None):
    """Compile one BooleanCondition. Returns (condition, has_formula)."""
    check(kind in CONDITION_TYPES, "条件の種類を確認してください．")
    check(values is None or isinstance(values, list), "条件値は配列で指定してください．")
    values = values or []
    if kind in NO_VALUE_CONDITIONS:
        check(not values, f"{kind} の条件に条件値は指定できません．")
        return {"type": kind}, False
    if kind in ONE_VALUE_CONDITIONS:
        check(len(values) == 1, f"{kind} の条件には条件値を1つ指定してください．")
    elif kind in TWO_VALUE_CONDITIONS:
        check(len(values) == 2, f"{kind} の条件には条件値を2つ指定してください．")
    elif kind == "ONE_OF_RANGE":
        check(len(values) == 1, "ONE_OF_RANGE の条件には参照範囲を1つ指定してください．")
    else:  # ONE_OF_LIST
        check(
            values and all(isinstance(v, str) for v in values),
            "ONE_OF_LIST の条件には1つ以上の選択肢を指定してください．",
        )
    compiled = [_condition_value(kind, value) for value in values]
    has_formula = kind in ("CUSTOM_FORMULA", "ONE_OF_RANGE") or any(
        isinstance(value, str) and value.startswith("=") for value in values
    )
    return {"type": kind, "values": compiled}, has_formula


def _gradient_point(point):
    check(
        isinstance(point, dict)
        and set(point) <= {"type", "value", "color"}
        and point.get("type") in ("MIN", "MAX", "NUMBER", "PERCENT", "PERCENTILE")
        and "color" in point,
        "グラデーションの位置（type・value・color）を確認してください．",
    )
    out = {"color": color_style(point["color"]), "type": point["type"]}
    if point["type"] in ("MIN", "MAX"):
        check("value" not in point, "MIN・MAX のグラデーション点に value は指定できません．")
    else:
        check("value" in point, "グラデーションの数値点には value を指定してください．")
        value = point["value"]
        if type(value) in (int, float):
            value = str(value)
        out["value"] = _number_text(value)
    return out


def gradient(spec):
    """Compile a gradientRule from minpoint / midpoint / maxpoint points."""
    check(
        isinstance(spec, dict) and set(spec) <= GRADIENT_POINT_KEYS and {"minpoint", "maxpoint"} <= set(spec),
        "グラデーションには minpoint と maxpoint を指定してください．",
    )
    return {key: _gradient_point(spec[key]) for key in ("minpoint", "midpoint", "maxpoint") if key in spec}


def color(value):
    check(isinstance(value, str) and re.fullmatch("#[0-9a-fA-F]{6}", value))
    return dict(zip(("red", "green", "blue"), [int(value[i : i + 2], 16) / 255 for i in (1, 3, 5)]))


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
    for key, allowed in (
        ("horizontalAlignment", ("LEFT", "CENTER", "RIGHT")),
        ("verticalAlignment", ("TOP", "MIDDLE", "BOTTOM")),
    ):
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
            check(
                not (set(borders) & RANGE_ONLY_BORDER_KEYS),
                "scope: cells では outer・inner・innerHorizontal・innerVertical を指定できません．",
            )
            rest = {k: v for k, v in borders.items() if k != "scope"}
            check(rest, "罫線の辺を指定してください．")
            fmt, fields = style({**options, "borders": rest})
            return {"repeatCell": {"range": grid, "cell": {"userEnteredFormat": fmt}, "fields": fields}}
        check(set(options) == {"borders"}, "外枠・内枠の罫線指定は他の書式と別の format 操作に分けてください．")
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


TEXT_FORMAT_KEYS = frozenset(
    (
        "bold",
        "italic",
        "underline",
        "strikethrough",
        "fontFamily",
        "fontSize",
        "textColor",
    )
)


def compile_text_runs(runs):
    """Compile textFormatRuns runs into API TextFormatRun dicts (startIndex, format).

    Each run is {"startIndex": int, "style": {...}} where startIndex is a
    UTF-16 code-unit offset into the cell text. An empty list clears all runs.
    Boundary checks against the actual text happen in changes.snapshot,
    which is the first place the existing string is observed.
    """
    check(isinstance(runs, list), "runs は配列で指定してください．")
    compiled = []
    starts = []
    for run in runs:
        check(
            isinstance(run, dict) and set(run) == {"startIndex", "style"},
            "runs の各要素には startIndex と style を指定してください．",
        )
        start = run["startIndex"]
        check(type(start) is int and start >= 0, "runs の startIndex は0以上の整数（UTF-16の位置）で指定してください．")
        options = run["style"]
        check(
            isinstance(options, dict) and set(options) <= TEXT_FORMAT_KEYS,
            "部分書式の style には文字の書式だけを指定してください．",
        )
        if options:
            fmt, _ = style(options)
            text_format = fmt.get("textFormat", {})
        else:
            text_format = {}
        compiled.append({"startIndex": start, "format": text_format})
        starts.append(start)
    check(
        starts == sorted(starts) and len(set(starts)) == len(starts),
        "runs の startIndex は重複なく昇順に指定してください．",
    )
    if compiled:
        check(compiled[0]["startIndex"] == 0, "runs の先頭は startIndex 0 から指定してください．")
    if compiled and all(not run["format"] for run in compiled):
        return []
    return compiled


def check_item_keys(op, item, keys):
    """Validate allowed keys for op, supporting variant schemas on validation and conditional."""
    provided = set(item) - {"op", "sheet", "group"}
    if op in ("add", "duplicate"):
        provided.discard("position")
        if op == "duplicate":
            provided.discard("hidden")
    if op == "chartPosition":
        check(
            {"id"} <= provided <= {"id", "anchor", "width", "height"} and provided & {"anchor", "width", "height"},
            "必須項目の欠落または未知の項目があります．anchor・width・height のいずれかを指定してください．",
        )
        return [k for k in ("id", "anchor", "width", "height") if k in item]
    if op == "spreadsheetProperties":
        check(
            provided and provided <= {"locale", "timeZone"},
            "必須項目の欠落または未知の項目があります．locale・timeZone のいずれかを指定してください．",
        )
        return [k for k in ("locale", "timeZone") if k in item]
    if op == "protect":
        check(
            {"warningOnly"} <= provided <= {"range", "warningOnly", "editors"},
            "必須項目の欠落または未知の項目があります．warningOnly を指定してください．",
        )
        return [k for k in ("range", "warningOnly", "editors") if k in item]
    if op == "textFormatRuns":
        check(provided == {"range", "runs"}, "必須項目の欠落または未知の項目があります．")
        return ["range", "runs"]
    if op == "dimension":
        check(
            {"axis", "start", "count"} <= provided <= {"axis", "start", "count", "size", "hidden"}
            and not {"size", "hidden"} <= provided,
            "必須項目の欠落または未知の項目があります．size と hidden は同時に指定できません．",
        )
        return [k for k in ("axis", "start", "count", "size", "hidden") if k in item]
    if op == "validation":
        check(
            "range" in provided and provided <= {"range", *VALIDATION_EXTRA_KEYS},
            "必須項目の欠落または未知の項目があります．",
        )
        return [
            k for k in ("range", "type", "choices", "source", "values", "clear", "filteredRowsIncluded") if k in item
        ]
    if op == "conditional":
        action = item.get("action", "add")
        check(action in ("add", "update", "delete"), "条件付き書式の action は add，update，delete のいずれかです．")
        order = ("range", "action", "index", "type", "values", "formula", "style", "gradient")
        if action == "delete":
            check(provided == {"range", "action", "index"}, "必須項目の欠落または未知の項目があります．")
            return ["range", "action", "index"]
        body = provided - ({"action", "index"} if action == "update" else {"action"})
        formula_form = body == {"range", "formula", "style"}
        condition_form = (
            "range" in body and "type" in body and "style" in body and body <= {"range", "type", "values", "style"}
        )
        gradient_form = body == {"range", "gradient"}
        check(formula_form or condition_form or gradient_form, "必須項目の欠落または未知の項目があります．")
        return [k for k in order if k in item]
    check(provided == set(keys.split()), "必須項目の欠落または未知の項目があります．")
    return keys.split()


def compile_validation(grid, item):
    """Compile validation op -> (request, has_formula)."""
    body = {"range": grid}
    if "filteredRowsIncluded" in item:
        check(type(item["filteredRowsIncluded"]) is bool, "filteredRowsIncluded は真偽値で指定してください．")
        body["filteredRowsIncluded"] = item["filteredRowsIncluded"]
    has_formula = False
    if "clear" in item:
        check(item["clear"] is True, "入力規則の解除には clear: true を指定してください．")
        check(
            not ({"choices", "type", "source", "values"} & set(item)),
            "入力規則の解除は choices・type・source・values と併用できません．",
        )
        return {"setDataValidation": body}, False
    kind = item.get("type")
    if kind == "BOOLEAN":
        check(
            not ({"choices", "source", "values"} & set(item)),
            "BOOLEAN の入力規則には choices・source・values を指定できません．",
        )
        rule_condition = {"type": "BOOLEAN"}
    elif kind == "ONE_OF_RANGE":
        check(
            ("source" in item) != ("values" in item) and "choices" not in item,
            "ONE_OF_RANGE の入力規則には source または values の一方を指定してください．",
        )
        if "source" in item:
            source = _formula(item["source"])
        else:
            check(
                isinstance(item["values"], list) and len(item["values"]) == 1,
                "ONE_OF_RANGE の入力規則には参照範囲を1つ指定してください．",
            )
            source = _formula(item["values"][0])
        rule_condition = {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": source}]}
        has_formula = True
    elif kind in (None, "ONE_OF_LIST") and ("choices" in item or "values" in item):
        check(
            not ("choices" in item and "values" in item) and "source" not in item,
            "ONE_OF_LIST の入力規則には choices または values の一方を指定してください．",
        )
        choices = item.get("choices", item.get("values"))
        check(
            isinstance(choices, list) and choices and all(label(v, 50_000) and not v.startswith("=") for v in choices)
        )
        rule_condition = {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in choices]}
    elif kind:
        check(
            "choices" not in item and "source" not in item, f"{kind} の入力規則には choices・source を指定できません．"
        )
        rule_condition, has_formula = condition(kind, item.get("values"))
    else:
        check(False, "入力規則の指定を確認してください．")
    body["rule"] = {"condition": rule_condition, "strict": True, "showCustomUi": True}
    return {"setDataValidation": body}, has_formula


def compile_conditional(gid, grid, item, cond_state):
    """Compile conditional op (add / update / delete) -> (request, has_formula)."""
    action = item.get("action", "add")
    entry = cond_state.setdefault(gid, {"added": False, "touched": set(), "min_deleted": None})
    if action == "add":
        check(not entry["touched"], "同じタブで条件付き書式の追加と更新・削除を混在させないでください．")
        entry["added"] = True
    else:
        idx = item["index"]
        check(integer(idx, 0, 10_000), "条件付き書式の index は 0 以上の整数で指定してください．")
        check(not entry["added"], "同じタブで条件付き書式の追加と更新・削除を混在させないでください．")
        check(idx not in entry["touched"], "同じタブの同じ index の条件付き書式を複数回変更できません．")
        if entry["min_deleted"] is not None:
            check(
                idx < entry["min_deleted"],
                "条件付き書式の削除後に同じか大きい index を更新・削除できません．削除は index の大きい順に指定してください．",
            )
        entry["touched"].add(idx)
        if action == "delete":
            entry["min_deleted"] = idx
            return {"deleteConditionalFormatRule": {"sheetId": gid, "index": idx}}, False
    if "gradient" in item:
        rule = {"ranges": [grid], "gradientRule": gradient(item["gradient"])}
        has_formula = False
    else:
        fmt, _ = style(item["style"], True)
        if "formula" in item:
            rule_condition = {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": _formula(item["formula"])}]}
            has_formula = True
        else:
            rule_condition, has_formula = condition(item["type"], item.get("values"))
        rule = {"ranges": [grid], "booleanRule": {"condition": rule_condition, "format": fmt}}
    if action == "add":
        return {"addConditionalFormatRule": {"rule": rule, "index": 0}}, has_formula
    return {"updateConditionalFormatRule": {"sheetId": gid, "index": idx, "rule": rule}}, has_formula
