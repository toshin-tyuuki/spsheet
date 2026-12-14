"""Grouping and dependency analysis over a single, bounded Sheets parse."""
from importlib.resources import files
import re
import unicodedata

from spsheet_core import column_number, extract_id
from .syntax import Analysis, indirect_sheet, parse, sheet_title

MAX_FORMULA_CHARS = 10_000
_CELL_RE = re.compile(r"(?P<col_abs>\$?)(?P<col>[A-Za-z]{1,3})(?P<row_abs>\$?)(?P<row>[1-9][0-9]*)")

# Google's own function names: shown as is when disclosure is limited, and resolved by dependency analysis.
BUILTINS = frozenset(
    line.strip() for line in files(__package__).joinpath("functions.txt").read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.startswith("#")
)
# Built-ins whose target is computed while the sheet runs; the rest only read their arguments.
DYNAMIC = frozenset({"INDIRECT", "OFFSET", "IMPORTRANGE"})
# Tokens every spreadsheet shares: references, numbers, operators, error values and table specifiers.
SYNTAX = frozenset({"CELL", "ROW", "ROW_START", "COL", "COL_START", "NUMBER", "ADD", "MUL", "CMP", "ERROR", "SPEC"})


def analyze(source, decimal_comma=False):
    """Parse one formula. decimal_comma: the locale's notation, None when unknown (see syntax.parse)."""
    if not isinstance(source, str):
        raise TypeError("formula must be a string")
    if len(source) > MAX_FORMULA_CHARS:
        return Analysis(warnings=("formula_too_long",))
    analysis = parse(source, decimal_comma)
    bound = dict(analysis.bindings)
    # Google does not say whether LET(indirect, …, INDIRECT(…)) calls the variable or the function.
    if any(t.start_pos in bound and t.upper() in BUILTINS for t, _ in analysis.calls):
        return Analysis(warnings=("ambiguous_name",))
    return analysis


def roles(analysis):
    """Yield (token, role, key) for every token, saying where its text came from.

    ``syntax`` is shared by every spreadsheet (including TRUE/FALSE and built-in
    function names). The other roles are text the sheet's author chose: literal,
    sheet, table, column, attribute (of a smart chip), variable (key: its
    declaration), function, name (named range, table, or unresolved identifier).
    ``unknown`` is a token this module cannot place; callers must not disclose it.
    """
    calls = {t.start_pos for t, _ in analysis.calls}
    bound = dict(analysis.bindings)
    for token in analysis.tokens:
        kind, pos = token.type, token.start_pos
        if pos in bound:
            yield token, "variable", bound[pos]
        elif kind in SYNTAX:
            yield token, "syntax", None
        elif kind == "STRING":
            yield token, "literal", None
        elif kind == "SHEET":
            yield token, "sheet", sheet_title(token)
        elif kind in {"LABEL", "FIELD"}:
            yield token, "attribute" if pos in analysis.attributes else "column", str(token)
        elif kind != "NAME":
            yield token, "unknown", None
        elif pos in analysis.tables:
            yield token, "table", token.casefold()
        elif pos in calls:
            yield (token, "syntax", None) if token.upper() in BUILTINS else (token, "function", token.casefold())
        elif token.upper() in {"TRUE", "FALSE"}:
            yield token, "syntax", None
        else:
            yield token, "name", token.casefold()


def _literal(token):
    return token[1:-1].replace('""', '"')


def authored_text(formula):
    """(role, text) for the author's text a full disclosure of the formula shows. None if it cannot be parsed."""
    analysis = analyze(formula, None)
    if analysis.warnings:
        return None
    out = []
    for token, role, _ in roles(analysis):
        if role == "unknown":
            return None
        if role != "syntax":
            out.append((role, _literal(token) if role == "literal" else sheet_title(token) if role == "sheet" else str(token)))
    return out


def _normalize_cell(match: re.Match[str], row: int, col: int) -> str:
    ref_col = column_number(match.group("col"))
    ref_row = int(match.group("row"))
    col_part = f"C{ref_col}" if match.group("col_abs") else f"C[{ref_col - col}]"
    row_part = f"R{ref_row}" if match.group("row_abs") else f"R[{ref_row - row}]"
    return row_part + col_part


def _normalize_analysis(formula, analysis, row, col):
    if row < 1 or col < 1:
        raise ValueError("row and col must be positive 1-based coordinates")
    if analysis.warnings:
        return f"UNPARSED@R{row}C{col}:"
    bound = {pos for pos, _ in analysis.bindings}
    out = []
    cursor = 0
    for token in analysis.tokens:
        if token.type == "CELL":
            replacement = _normalize_cell(_CELL_RE.fullmatch(token), row, col)
        elif token.type in {"COL", "COL_START", "ROW", "ROW_START"} and token.start_pos not in bound:
            label = token.lstrip("$")
            if token.type.startswith("COL"):
                axis, value, origin = "C", column_number(label), col
            else:
                axis, value, origin = "R", int(label), row
            replacement = f"{axis}{value}" if token.startswith("$") else f"{axis}[{value-origin}]"
        else:
            continue
        out.extend((formula[cursor:token.start_pos], replacement))
        cursor = token.end_pos
    return "".join(out) + formula[cursor:]


def normalize_formula(formula, row, col, decimal_comma=False, *, _analysis=None):
    if row < 1 or col < 1:
        raise ValueError("row and col must be positive 1-based coordinates")
    return _normalize_analysis(formula, _analysis if _analysis is not None else analyze(formula, decimal_comma), row, col)


def uses_decimal_comma(locale):
    """The locale's preferred notation, or None when the locale is unknown.

    API responses can also use canonical separators, so syntax.parse falls back to the other.
    """
    if not isinstance(locale, str) or not re.fullmatch(r"[A-Za-z]{2,3}(?:[_-][A-Za-z0-9]+)*", locale):
        return None
    language, _, country = locale.replace("-", "_").partition("_")
    country = country.partition("_")[0]
    if country.upper() in {"MX", "PE", "CH", "DO", "GT", "PA"}:
        return False
    return language.lower() in {
        "bg", "ca", "cs", "da", "de", "el", "es", "et", "fi", "fr", "hr", "hu",
        "id", "it", "lt", "lv", "nb", "nl", "no", "pl", "pt", "ro", "ru", "sk",
        "sl", "sr", "sv", "tr", "uk", "vi",
    }


def normalized_name(value):
    return unicodedata.normalize("NFC", value).casefold()


def _targets(entries):
    # Keep exact spellings only where folded lookup would be ambiguous.
    groups = {}
    for spelling, target in entries:
        group = groups.setdefault(normalized_name(spelling), {})
        group[spelling] = target if spelling not in group else None
    return {key: next(iter(group.values())) if len(group) == 1 else group for key, group in groups.items()}


def _target(index, token):
    target = index.get(normalized_name(token))
    return target.get(str(token)) if isinstance(target, dict) else target


def workbook_names(meta):
    """Resolve to tabs only. No values or table rows are needed."""
    tabs = {}
    for sheet in meta.get("sheets", []):
        props = sheet.get("properties")
        if isinstance(props, dict) and "title" in props:
            sid = props.get("sheetId", 0)
            tabs[sid] = props["title"] if sid not in tabs else None
    ranges = _targets((n["name"], tabs.get(n["range"].get("sheetId", 0)))
                      for n in meta.get("namedRanges", []) if isinstance(n.get("range"), dict))
    tables = _targets((t["name"], s["properties"]["title"])
                      for s in meta.get("sheets", []) for t in s.get("tables", []))
    return ranges, tables


def _dependencies_analysis(analysis, names=None):
    ranges, tables = names or ({}, {})
    calls = {token.start_pos: args for token, args in analysis.calls}
    sheets, dynamic, imports = set(), set(), []
    for token, role, key in roles(analysis):
        if role == "sheet":
            sheets.add(key)
        elif role in {"table", "name"}:
            # A table can also be named bare (=SUM(orders)).
            index = ranges if role == "name" and normalized_name(token) in ranges else tables
            target = _target(index, token)
            if target is None:
                dynamic.add("UNRESOLVED_NAME")
            else:
                sheets.add(target)
        elif role == "function":
            dynamic.add("UNRESOLVED_FUNCTION")
        elif role == "syntax":
            if token.start_pos in calls:
                _builtin_call(token.upper(), calls[token.start_pos], sheets, dynamic, imports)
            elif token.type in {"COL", "COL_START"} and not token.startswith("$"):
                target = _target(ranges, token)
                if target is not None:
                    sheets.add(target)
                elif normalized_name(token) in ranges:
                    dynamic.add("UNRESOLVED_NAME")
    return {
        "sheets": sorted(sheets),
        "imports": imports,
        "dynamic": bool(dynamic),
        "dynamic_references": sorted(dynamic),
        "unresolved_importrange_count": sum(not item["resolved"] for item in imports),
        "unparsed": bool(analysis.warnings),
        "parse_warnings": list(analysis.warnings),
    }


def dependencies(formula, names=None, decimal_comma=False, *, _analysis=None):
    return _dependencies_analysis(_analysis if _analysis is not None else analyze(formula, decimal_comma), names)


def _builtin_call(name, args, sheets, dynamic, imports):
    """Record what a built-in call refers to: a constant IMPORTRANGE or INDIRECT target, or a dynamic one."""
    if name not in DYNAMIC:
        return
    value = _literal(args[0].children[0]) if args and args[0].data == "string" else None
    if name == "IMPORTRANGE":
        candidate = extract_id(value) if len(args) == 2 and args[1].data != "omitted" else None
        imports.append({"spreadsheet_id": candidate, "resolved": candidate is not None})
        if candidate:
            return
    elif name == "INDIRECT":
        mode = "TRUE" if len(args) == 1 else None
        if len(args) == 2 and args[1].data == "name":
            mode = args[1].children[0].upper()
        if value and mode in {"TRUE", "FALSE"}:
            valid, title = indirect_sheet(value, mode == "FALSE")
            if valid:
                if title:
                    sheets.add(title)
                return
    dynamic.add(name)
