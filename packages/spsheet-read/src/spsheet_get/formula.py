"""Grouping and dependency analysis over a single, bounded Sheets parse."""
import re

from .syntax import Analysis, indirect_sheet, parse, sheet_title

MAX_FORMULA_CHARS = 10_000
_CELL_RE = re.compile(r"(?P<col_abs>\$?)(?P<col>[A-Za-z]{1,3})(?P<row_abs>\$?)(?P<row>[1-9][0-9]*)")

# Only these canonical spellings may survive limited disclosure as function names.
BUILTINS = frozenset("""
ABS AND ARRAYFORMULA AVERAGE AVERAGEIF AVERAGEIFS BYCOL BYROW CHOOSE COLUMN COLUMNS
CONCAT CONCATENATE COUNT COUNTA COUNTBLANK COUNTIF COUNTIFS DATE DAY EDATE EOMONTH
EXACT FALSE FILTER FIND FLATTEN HLOOKUP HSTACK IF IFERROR IFNA IFS IMPORTRANGE
INDEX INDIRECT INT ISBLANK ISERROR ISNA ISNUMBER ISTEXT JOIN LAMBDA LEFT LEN LET
LOG LOG10 LOOKUP LOWER MAKEARRAY MAP MATCH MAX MAXIFS MID MIN MINIFS MOD MONTH
NA NOT NOW OFFSET OR PROPER QUERY REDUCE REGEXEXTRACT REGEXMATCH REGEXREPLACE
RIGHT ROUND ROUNDDOWN ROUNDUP ROW ROWS SCAN SEARCH SEQUENCE SORT SORTN SPLIT
SUBSTITUTE SUBTOTAL SUM SUMIF SUMIFS SUMPRODUCT SWITCH TEXT TEXTJOIN TODAY
TRANSPOSE TRIM TRUE UNIQUE UPPER VALUE VLOOKUP VSTACK XLOOKUP YEAR
""".split())


def analyze(source, decimal_comma=False):
    if not isinstance(source, str):
        raise TypeError("formula must be a string")
    if len(source) > MAX_FORMULA_CHARS:
        return Analysis(warnings=("formula_too_long",))
    return parse(source, decimal_comma)


def _literal(token):
    return token[1:-1].replace('""', '"')


def string_literals(formula):
    return [_literal(t) for t in analyze(formula).tokens if t.type == "STRING"]


def has_unterminated_literal(formula):
    return "unbalanced_double_quote" in analyze(formula).warnings


def _column_number(label: str) -> int:
    value = 0
    for char in label.upper():
        value = value * 26 + ord(char) - ord("A") + 1
    return value


def _normalize_cell(match: re.Match[str], row: int, col: int) -> str:
    ref_col = _column_number(match.group("col"))
    ref_row = int(match.group("row"))
    col_part = f"C{ref_col}" if match.group("col_abs") else f"C[{ref_col - col}]"
    row_part = f"R{ref_row}" if match.group("row_abs") else f"R[{ref_row - row}]"
    return row_part + col_part


_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,}$")
_URL_ID_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]{20,})(?:[/?#]|$)", re.IGNORECASE)


def _import_candidate(value: str | None) -> str | None:
    if value is None:
        return None
    url_match = _URL_ID_RE.search(value)
    if url_match:
        return url_match.group(1)
    if _ID_RE.fullmatch(value):
        return value
    return None


def normalize_formula(formula, row, col, decimal_comma=False):
    if row < 1 or col < 1:
        raise ValueError("row and col must be positive 1-based coordinates")
    analysis = analyze(formula, decimal_comma)
    if analysis.warnings:
        return f"UNPARSED@R{row}C{col}:"
    out = []
    cursor = 0
    for token in analysis.tokens:
        if token.type == "CELL":
            replacement = _normalize_cell(_CELL_RE.fullmatch(token), row, col)
        elif token.type in {"COL", "COL_START", "ROW", "ROW_START"}:
            label = token.lstrip("$")
            if token.type.startswith("COL"):
                axis, value, origin = "C", _column_number(label), col
            else:
                axis, value, origin = "R", int(label), row
            replacement = f"{axis}{value}" if token.startswith("$") else f"{axis}[{value-origin}]"
        else:
            continue
        out.extend((formula[cursor:token.start_pos], replacement))
        cursor = token.end_pos
    return "".join(out) + formula[cursor:]


def uses_decimal_comma(locale):
    # Preference for ambiguous inputs. API responses can also use canonical separators.
    language, _, country = locale.replace("-", "_").partition("_")
    if country.upper() in {"MX", "PE", "CH", "DO", "GT", "PA"}:
        return False
    return language in {
        "bg", "ca", "cs", "da", "de", "el", "es", "et", "fi", "fr", "hr", "hu",
        "id", "it", "lt", "lv", "nb", "nl", "no", "pl", "pt", "ro", "ru", "sk",
        "sl", "sr", "sv", "tr", "uk", "vi",
    }


def workbook_names(meta):
    """Resolve to tabs only. No values or table rows are needed."""
    tabs = {s["properties"]["sheetId"]: s["properties"]["title"] for s in meta.get("sheets", [])
            if "sheetId" in s["properties"]}
    ranges = {n["name"].casefold(): tabs[n["range"]["sheetId"]]
              for n in meta.get("namedRanges", []) if n.get("range", {}).get("sheetId") in tabs}
    tables = {t["name"].casefold(): s["properties"]["title"]
              for s in meta.get("sheets", []) for t in s.get("tables", [])}
    return ranges, tables


def dependencies(formula, names=None, decimal_comma=False):
    analysis = analyze(formula, decimal_comma)
    sheets = {sheet_title(t) for t in analysis.tokens if t.type == "SHEET"}
    ranges, tables = names or ({}, {})
    bound = dict(analysis.bindings)
    calls = {token.start_pos: args for token, args in analysis.calls}
    dynamic = set()
    imports = []
    for token in analysis.tokens:
        if token.type != "NAME" or token.start_pos in bound:
            continue
        name = token.upper()
        args = calls.get(token.start_pos)
        if args is None:
            if name in {"TRUE", "FALSE"}:
                continue
            registry = tables if token.start_pos in analysis.tables else ranges
            target = registry.get(token.casefold()) or tables.get(token.casefold())
            if target is None:
                dynamic.add("UNRESOLVED_NAME")
            else:
                sheets.add(target)
            continue
        value = _literal(args[0].children[0]) if args and args[0].data == "string" else None
        if name == "IMPORTRANGE":
            candidate = _import_candidate(value) if len(args) == 2 and args[1].data != "omitted" else None
            imports.append({"spreadsheet_id": candidate, "resolved": candidate is not None})
            if not candidate:
                dynamic.add(name)
        elif name == "INDIRECT":
            mode = "TRUE" if len(args) == 1 else None
            if len(args) == 2 and args[1].data == "name":
                mode = args[1].children[0].upper()
            if value and mode in {"TRUE", "FALSE"}:
                valid, title = indirect_sheet(value, mode == "FALSE")
                if valid:
                    if title:
                        sheets.add(title)
                    continue
            dynamic.add(name)
        elif name == "OFFSET":
            dynamic.add(name)
        elif name not in BUILTINS:
            dynamic.add("UNRESOLVED_FUNCTION")
    return {
        "sheets": sorted(sheets),
        "imports": imports,
        "dynamic": bool(dynamic),
        "dynamic_references": sorted(dynamic),
        "unresolved_importrange_count": sum(not item["resolved"] for item in imports),
        "unparsed": bool(analysis.warnings),
        "parse_warnings": list(analysis.warnings),
    }
