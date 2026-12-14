"""Field-aware redaction for AI-facing compact structure output."""
from __future__ import annotations

import re

from . import formula


HIDDEN = "=〈数式を非開示〉"
_PUNCTUATION = re.compile(r"[\s=():,;\\{}\[\].&^%]*")
_PREFIX = {"table": "表", "column": "項目", "attribute": "属性", "function": "関数", "name": "識別子"}


class Aliases:
    """Pseudonyms shared by every formula of one spreadsheet: one name, one pseudonym.

    A table can also be written bare (=SUM(orders)), so tables and other names
    share one namespace; the first use decides whether it reads 表 or 識別子.
    """

    def __init__(self):
        self.known = {}
        self.counts = {}

    def __call__(self, role, key):
        space = "name" if role == "table" else role
        if (space, key) not in self.known:
            self.counts[role] = self.counts.get(role, 0) + 1
            self.known[space, key] = f"{_PREFIX[role]}{self.counts[role]}"
        return self.known[space, key]


def _formula(value, sheets, names, decimal_comma=False, aliases=None):
    if not isinstance(value, str):
        return HIDDEN
    analysis = formula.analyze(value, decimal_comma)
    if analysis.warnings:
        return HIDDEN
    aliases = aliases if aliases is not None else Aliases()
    variables = {}  # scoped to one formula: the key is a declaration's offset
    out, cursor = [], 0
    for token, role, key in formula.roles(analysis):
        gap = value[cursor:token.start_pos]
        if not _PUNCTUATION.fullmatch(gap):
            return HIDDEN
        out.append(gap)
        if role == "syntax":
            if token.type in {"COL", "COL_START"} and not token.startswith("$") and token.casefold() in names:
                replacement = names[token.casefold()]
            else:
                replacement = token.upper() if token.type == "NAME" else token
        elif role == "literal":
            replacement = '"〈伏せ字〉"'
        elif role == "sheet":
            index = sheets.get(key)
            title = f"シート{index}" if index is not None else "sheet_ref"
            replacement = f"'{title}'!" if token.startswith("'") else title + "!"
        elif role == "variable":
            replacement = variables.setdefault(key, f"変数{len(variables)+1}")
        elif role in _PREFIX:
            replacement = (role == "name" and names.get(key)) or aliases(role, key)
        else:
            return HIDDEN
        out.append(replacement)
        cursor = token.end_pos
    tail = value[cursor:]
    return "".join(out) + tail if _PUNCTUATION.fullmatch(tail) else HIDDEN


def _ranges(value, sheets):
    if isinstance(value, str) and value.startswith("'") and value.endswith("'"):
        index = sheets.get(value[1:-1].replace("''", "'"))
        return f"シート{index}" if index is not None else "sheet_ref"
    if isinstance(value, str):
        coord = value.rsplit("!", 1)[-1]
        if re.fullmatch(r"[A-Z0-9]+(?::[A-Z0-9]+)?", coord):
            if coord == value:
                return coord
            title = formula.sheet_title(value[:-len(coord)])
            index = sheets.get(title)
            return (f"シート{index}!" if index is not None else "sheet_ref!") + coord
    return "range_ref"


def _import_ref(ref):
    ident = ref.get("spreadsheet_id")
    if not isinstance(ident, str) or not re.fullmatch(r"<spreadsheet-[0-9]+>", ident):
        ident = None
    return {"spreadsheet_id": ident, "resolved": bool(ref.get("resolved") and ident)}


def _settings(values, sheets, names, decimal_comma, aliases):
    """Mask compact-v2 validation/formatting constants, retaining structure."""
    if not isinstance(values, list):
        return []
    out = []
    for item in values:
        if not isinstance(item, dict):
            continue
        safe = {}
        for key, value in item.items():
            if key == "ranges" and isinstance(value, list):
                safe[key] = [_ranges(v, sheets) for v in value]
            elif key == "values" and isinstance(value, list):
                safe[key] = [
                    {"relative_date": v["relative_date"]} if isinstance(v, dict) and "relative_date" in v
                    else _formula(v, sheets, names, decimal_comma, aliases) if item.get("type") != "ONE_OF_LIST" and isinstance(v, str) and v.startswith("=")
                    else "〈伏せ字〉"
                    for v in value
                ]
            elif key == "input_message":
                if value:
                    safe[key] = "〈伏せ字〉"
            elif key == "format":
                # Formatting can contain links and custom text; retain visual style only.
                if isinstance(value, dict):
                    visual = {k: value[k] for k in ("backgroundColor", "horizontalAlignment", "verticalAlignment") if k in value}
                    text = value.get("textFormat")
                    if isinstance(text, dict):
                        visual["textFormat"] = {k: text[k] for k in (
                            "bold", "italic", "strikethrough", "underline", "fontFamily", "fontSize", "foregroundColor"
                        ) if k in text}
                    safe[key] = visual
            elif key == "gradient" and isinstance(value, dict):
                safe[key] = {point: {"type": spec["type"]} for point, spec in value.items()
                             if point in {"minpoint", "midpoint", "maxpoint"}
                             and isinstance(spec, dict) and "type" in spec}
            elif key in {"type", "strict", "dropdown", "relative_date"}:
                safe[key] = value
            # Unknown extension fields are dropped in limited mode.
        out.append(safe)
    return out


def limited(document: dict, dialects=()) -> dict:
    """Return a compact structure with authored labels and constants masked.

    This is deliberately schema-aware: unexpected fields are dropped instead of
    being recursively copied into the AI-facing document.
    """
    from .structure import mask_ids
    result = mask_ids({"unfollowed_import_ids": [], **document})
    safe_result = {"format_version": result.get("format_version", 2)}
    if "extracted_at_utc" in result:
        safe_result["extracted_at_utc"] = result["extracted_at_utc"]
    spreadsheets = []
    for index, spreadsheet in enumerate(result.get("spreadsheets", [])):
        decimal_comma = dialects[index] if index < len(dialects) else None  # None: locale unknown
        if not isinstance(spreadsheet, dict):
            continue
        sheets = spreadsheet.get("sheets", [])
        if not isinstance(sheets, list):
            sheets = []
        sheet_names = {s.get("name"): i for i, s in enumerate(sheets, 1)
                       if isinstance(s, dict) and isinstance(s.get("name"), str)}
        named = {n["name"].casefold(): f"名前付き範囲{i}" for i, n in enumerate(spreadsheet.get("named_ranges", []), 1)
                 if isinstance(n, dict) and isinstance(n.get("name"), str)}

        aliases = Aliases()
        out = {"spreadsheet_id": spreadsheet.get("spreadsheet_id"), "title": "スプレッドシート"}
        if isinstance(spreadsheet.get("overview"), list):
            overview = []
            for i, item in enumerate(spreadsheet["overview"], 1):
                if not isinstance(item, dict):
                    continue
                row = {k: item[k] for k in ("rows", "cols", "formula_groups", "formula_cells", "error_cells", "imports", "dynamic_cells", "unparsed_cells") if k in item}
                row["sheet"] = f"シート{sheet_names[item['sheet']]}" if item.get("sheet") in sheet_names else f"シート{i}"
                if isinstance(item.get("refers_to"), list):
                    row["refers_to"] = [f"シート{sheet_names[x]}" if x in sheet_names else "sheet_ref" for x in item["refers_to"]]
                overview.append(row)
            out["overview"] = overview
        if isinstance(spreadsheet.get("named_ranges"), list):
            out["named_ranges"] = [
                {"name": f"名前付き範囲{i}", "range": _ranges(n.get("range"), sheet_names)}
                for i, n in enumerate(spreadsheet["named_ranges"], 1) if isinstance(n, dict)
            ]

        safe_sheets = []
        for i, sheet in enumerate(sheets, 1):
            if not isinstance(sheet, dict):
                continue
            safe = {"name": f"シート{i}"}
            for key in ("sheet_id", "rows", "cols", "hidden", "type", "frozen_rows", "frozen_cols"):
                if key in sheet:
                    safe[key] = sheet[key]
            for key in ("formulas", "errors", "dependencies", "dynamic_references", "formula_analysis_issues"):
                values = sheet.get(key)
                if not isinstance(values, list):
                    continue
                entries = []
                for entry in values:
                    if isinstance(entry, str):
                        if key == "dynamic_references" and re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]*", entry):
                            entries.append(entry)
                        continue
                    if not isinstance(entry, dict):
                        continue
                    item = {}
                    for field in ("count", "ranges", "ranges_omitted", "by_column", "type", "cell", "unparsed", "warnings", "formula"):
                        if field not in entry:
                            continue
                        val = entry[field]
                        if field == "formula":
                            val = _formula(val, sheet_names, named, decimal_comma, aliases)
                        elif field == "ranges" and isinstance(val, list):
                            val = [_ranges(x, sheet_names) for x in val]
                        elif field == "warnings":
                            val = ["解析情報" for _ in val] if isinstance(val, list) else []
                        item[field] = val
                    if "reference" in entry:
                        ref = entry["reference"]
                        if isinstance(ref, dict):
                            item["reference"] = _import_ref(ref)
                        elif isinstance(ref, str):
                            item["reference"] = f"シート{sheet_names[ref]}" if ref in sheet_names else "sheet_ref"
                    entries.append(item)
                if entries:
                    safe[key] = entries
            for key in ("data_validations", "conditional_formats"):
                if key in sheet:
                    safe[key] = _settings(sheet[key], sheet_names, named, decimal_comma, aliases)
            if isinstance(sheet.get("setting_dependencies"), list):
                safe["setting_dependencies"] = [
                    {"location": {k: [_ranges(v, sheet_names) for v in val]
                                   if k == "validation_ranges" and isinstance(val, list) else val
                                   for k, val in x.get("location", {}).items()
                                   if k in {"conditional_format_index", "validation_ranges"}},
                     "dependencies": {
                         "sheets": [f"シート{sheet_names[s]}" if s in sheet_names else "sheet_ref"
                                    for s in x.get("dependencies", {}).get("sheets", [])],
                         "imports": [_import_ref(ref) for ref in x["dependencies"].get("imports", [])
                                     if isinstance(ref, dict)],
                         "dynamic": bool(x.get("dependencies", {}).get("dynamic")),
                         "unparsed": bool(x.get("dependencies", {}).get("unparsed")),
                     }}
                    for x in sheet["setting_dependencies"] if isinstance(x, dict) and isinstance(x.get("dependencies"), dict)]
            safe_sheets.append(safe)
        out["sheets"] = safe_sheets
        spreadsheets.append(out)
    safe_result["spreadsheets"] = spreadsheets
    if result.get("unfollowed_import_ids"):
        safe_result["unfollowed_import_ids"] = result["unfollowed_import_ids"]
    if isinstance(result.get("reviewed_cells"), list):
        safe_result["reviewed_cells"] = result["reviewed_cells"]
    return safe_result
