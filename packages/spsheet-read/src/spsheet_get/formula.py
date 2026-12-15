"""Grouping and dependency analysis over a single, bounded Sheets parse."""
from dataclasses import dataclass
from enum import Enum
import hashlib
from importlib.resources import files
import json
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


class Resolution(str, Enum):
    RESOLVED = "Resolved"
    AMBIGUOUS = "Ambiguous"
    UNRESOLVED = "Unresolved"
    DYNAMIC = "Dynamic"


@dataclass(frozen=True, slots=True)
class FormulaReference:
    span: tuple[int, int]
    kind: str
    identity: tuple[str, str | int | None] | None
    relative_anchor: tuple[int | None, int | None] | None
    resolution: Resolution


@dataclass(frozen=True, slots=True)
class WorkbookCatalog:
    sheets: tuple[tuple[str, int], ...]
    named_ranges: tuple[tuple[str, str, int | None], ...]
    tables: tuple[tuple[str, int], ...]
    revision: str


@dataclass(frozen=True, slots=True)
class BoundFormula:
    source: str
    analysis: Analysis
    origin: tuple[int, int]
    sheet_id: int | None
    catalog_revision: str
    references: tuple[FormulaReference, ...]
    normal_form: str | None
    sheet_dependencies: tuple[str, ...]
    imports: tuple[tuple[str | None, bool], ...]
    dynamic_references: tuple[str, ...]

    @property
    def resolution(self) -> Resolution:
        if self.analysis.status == "ambiguous" or any(ref.resolution is Resolution.AMBIGUOUS for ref in self.references):
            return Resolution.AMBIGUOUS
        if self.analysis.status == "invalid" or self.analysis.status == "unsupported":
            return Resolution.UNRESOLVED
        states = {ref.resolution for ref in self.references}
        if Resolution.UNRESOLVED in states:
            return Resolution.UNRESOLVED
        if Resolution.DYNAMIC in states:
            return Resolution.DYNAMIC
        if self.dynamic_references:
            return Resolution.DYNAMIC
        return Resolution.RESOLVED


def workbook_catalog(meta) -> WorkbookCatalog:
    """Build identity-bearing lookup data from spreadsheet metadata only."""
    sheets, named_ranges, tables = [], [], []
    for item in meta.get("sheets", []):
        props = item.get("properties") if isinstance(item, dict) else None
        if not isinstance(props, dict):
            continue
        sid, title = props.get("sheetId"), props.get("title")
        if type(sid) is int and sid >= 0 and isinstance(title, str):
            sheets.append((title, sid))
        if type(sid) is int and sid >= 0:
            for table in item.get("tables", []):
                if isinstance(table, dict) and isinstance(table.get("name"), str):
                    tables.append((table["name"], sid))
    for item in meta.get("namedRanges", []):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        area = item.get("range")
        range_id = item.get("namedRangeId")
        sid = area.get("sheetId") if isinstance(area, dict) else None
        if isinstance(range_id, str) and range_id and (sid is None or type(sid) is int):
            named_ranges.append((item["name"], range_id, sid))
    sheets, named_ranges, tables = tuple(sheets), tuple(named_ranges), tuple(tables)
    version = hashlib.sha256(json.dumps([sheets, named_ranges, tables], ensure_ascii=False,
                                        separators=(",", ":")).encode("utf-8")).hexdigest()
    return WorkbookCatalog(sheets, named_ranges, tables, version)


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
    named_range_endpoints = {}

    def collect_named_range_endpoints(node):
        """Resolve a bare named range used as the second endpoint of A1:name."""
        if getattr(node, "data", None) == "interval" and len(getattr(node, "children", ())) == 2:
            left, right = node.children
            left_is_cell = getattr(left, "data", None) == "cell"
            right_tokens = getattr(right, "children", ()) if getattr(right, "data", None) else (right,)
            for endpoint in right_tokens:
                if left_is_cell and getattr(endpoint, "type", None) == "COL":
                    target = _target(ranges, endpoint)
                    if isinstance(target, str):
                        named_range_endpoints[endpoint.start_pos] = target
        for child in getattr(node, "children", ()):
            collect_named_range_endpoints(child)

    for args in calls.values():
        for argument in args:
            collect_named_range_endpoints(argument)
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
            elif token.start_pos in named_range_endpoints:
                sheets.add(named_range_endpoints[token.start_pos])
            elif token.type in {"COL", "COL_START"} and not token.startswith("$"):
                if normalized_name(token) in ranges:
                    dynamic.add("AMBIGUOUS_NAME_OR_COLUMN")
    return {
        "sheets": sorted(sheets),
        "imports": imports,
        "dynamic": bool(dynamic),
        "dynamic_references": sorted(dynamic),
        "unresolved_importrange_count": sum(not item["resolved"] for item in imports),
        "unparsed": bool(analysis.warnings),
        "parse_warnings": list(analysis.warnings),
    }


def _matches(entries, name, name_index=0):
    return [item for item in entries if normalized_name(item[name_index]) == normalized_name(name)]


def _sheet_resolution(catalog, title):
    matches = list(dict.fromkeys(sid for name, sid in catalog.sheets
                                 if normalized_name(name) == normalized_name(title)))
    if len(matches) == 1:
        return ("sheet", matches[0]), Resolution.RESOLVED
    return None, Resolution.AMBIGUOUS if matches else Resolution.UNRESOLVED


def _relative_anchor(token, row, col):
    if token.type == "CELL":
        match = _CELL_RE.fullmatch(token)
        return (None if match.group("row_abs") else int(match.group("row")) - row,
                None if match.group("col_abs") else column_number(match.group("col")) - col)
    if token.type in {"COL", "COL_START"}:
        return (None, None if token.startswith("$") else column_number(token.lstrip("$")) - col)
    if token.type in {"ROW", "ROW_START"}:
        return (None if token.startswith("$") else int(token.lstrip("$")) - row, None)
    return None


def bind(source, row=1, col=1, *, sheet_id=None, names=None,
         catalog: WorkbookCatalog | None = None, decimal_comma=False, mode="A1", _analysis=None) -> BoundFormula:
    """Bind one parsed formula to its workbook catalog and source coordinate."""
    if row < 1 or col < 1:
        raise ValueError("row and col must be positive 1-based coordinates")
    if sheet_id is not None and (isinstance(sheet_id, bool) or not isinstance(sheet_id, int) or sheet_id < 0):
        raise ValueError("sheet_id must be a non-negative integer")
    if mode not in {"A1", "R1C1"}:
        raise ValueError("mode must be A1 or R1C1")
    analysis = _analysis if _analysis is not None else analyze(source, decimal_comma)
    # shortcut: full-expression R1C1 parsing is unsupported, upgrade when the input contract accepts R1C1 formulas.
    if mode == "R1C1" and not analysis.warnings:
        analysis = Analysis(warnings=("unsupported_reference_mode",))
    catalog = catalog or WorkbookCatalog((), (), (), "")
    catalog_names = ({normalized_name(name) for name, _, _ in catalog.named_ranges} |
                     {normalized_name(name) for name in (names[0] if names else {})})
    role_by_pos = {token.start_pos: (token, role, key) for token, role, key in roles(analysis)}
    references = []
    pending_sheet = None
    pending_sheet_end = None
    prior_reference_end = None
    prior_reference_identity = None
    calls = {token.start_pos: token for token, _ in analysis.calls}
    for token in analysis.tokens:
        item = role_by_pos.get(token.start_pos, (token, "syntax", None))
        _, role, key = item
        start, end = token.start_pos, token.end_pos
        if token.type == "SHEET":
            title = sheet_title(token)
            identity, resolution = _sheet_resolution(catalog, title)
            references.append(FormulaReference((start, end), "sheet", identity, None, resolution))
            pending_sheet, pending_sheet_end = identity, end
            continue
        named_column = (role != "variable" and token.type in {"COL", "COL_START"} and not token.startswith("$")
                        and normalized_name(token) in catalog_names)
        if token.type == "CELL" or (token.type in {"COL", "COL_START", "ROW", "ROW_START"}
                                     and role != "variable" and not named_column):
            if pending_sheet_end is not None and pending_sheet_end == start:
                identity, resolution = pending_sheet, (Resolution.RESOLVED if pending_sheet else Resolution.UNRESOLVED)
            elif prior_reference_end is not None and source[prior_reference_end:start].strip() == ":":
                identity = prior_reference_identity
                resolution = Resolution.RESOLVED if identity is not None else Resolution.UNRESOLVED
            else:
                identity, resolution = (("sheet", sheet_id), Resolution.RESOLVED)
            kind = {"CELL": "cell", "COL": "column", "COL_START": "column",
                    "ROW": "row", "ROW_START": "row"}[token.type]
            references.append(FormulaReference((start, end), kind, identity,
                                                _relative_anchor(token, row, col), resolution))
            prior_reference_end, prior_reference_identity = end, identity
        elif role == "name":
            exact = _matches(catalog.named_ranges, str(token), 0)
            identities = list(dict.fromkeys(item[1] for item in exact))
            if len(identities) == 1:
                identity, resolution = ("named_range", identities[0]), Resolution.RESOLVED
            elif len(identities) > 1:
                identity, resolution = None, Resolution.AMBIGUOUS
            else:
                target = _target(names[0], token) if names and normalized_name(token) in names[0] else None
                identity, resolution = _sheet_resolution(catalog, target) if isinstance(target, str) else (None, Resolution.UNRESOLVED)
            references.append(FormulaReference((start, end), "name", identity, None, resolution))
        elif role == "table":
            matches = _matches(catalog.tables, str(token), 0)
            ids = list(dict.fromkeys(item[1] for item in matches))
            if len(ids) == 1:
                identity, resolution = ("table", f"{ids[0]}:{normalized_name(token)}"), Resolution.RESOLVED
            elif len(ids) > 1:
                identity, resolution = None, Resolution.AMBIGUOUS
            else:
                identity, resolution = None, Resolution.UNRESOLVED
            references.append(FormulaReference((start, end), "table", identity, None, resolution))
        elif role == "function":
            references.append(FormulaReference((start, end), "function", None, None, Resolution.UNRESOLVED))
        elif named_column:
            references.append(FormulaReference((start, end), "named_range_or_column", None, None,
                                                Resolution.AMBIGUOUS))
        elif token.start_pos in calls and token.upper() in DYNAMIC:
            pass
        pending_sheet = None
        pending_sheet_end = None
    dependency = _dependencies_analysis(analysis, names)
    for name in dependency["dynamic_references"]:
        if name in DYNAMIC:
            token = next((token for token, _ in analysis.calls if token.upper() == name), None)
            if token is not None:
                references.append(FormulaReference((token.start_pos, token.end_pos), "dynamic", None, None,
                                                    Resolution.DYNAMIC))
    normalized = None
    if analysis.status == "parsed" and all(ref.resolution is Resolution.RESOLVED for ref in references):
        normalized = _normalize_analysis(source, analysis, row, col)
    imports = tuple((item.get("spreadsheet_id"), bool(item.get("resolved")))
                    for item in dependency["imports"])
    dynamic_references = tuple(name for name in dependency["dynamic_references"]
                               if name != "AMBIGUOUS_NAME_OR_COLUMN")
    return BoundFormula(source, analysis, (row, col), sheet_id, catalog.revision,
                        tuple(references), normalized, tuple(dependency["sheets"]), imports,
                        dynamic_references)


def derive(bound: BoundFormula) -> dict:
    """Return stable dependency facts derived from one bound formula."""
    return {"sheets": list(bound.sheet_dependencies),
            "imports": [{"spreadsheet_id": ident, "resolved": resolved} for ident, resolved in bound.imports],
            "dynamic": bool(bound.dynamic_references),
            "dynamic_references": list(bound.dynamic_references),
            "unresolved_importrange_count": sum(not resolved for _, resolved in bound.imports),
            "unparsed": bool(bound.analysis.warnings),
            "parse_warnings": list(bound.analysis.warnings),
            "resolution": bound.resolution.value,
            "parse_status": bound.analysis.status}


def dependencies(formula, names=None, decimal_comma=False, *, _analysis=None):
    if _analysis is None:
        result = derive(bind(formula, names=names, decimal_comma=decimal_comma))
        return {key: result[key] for key in ("sheets", "imports", "dynamic", "dynamic_references",
                                              "unresolved_importrange_count", "unparsed", "parse_warnings")}
    return _dependencies_analysis(_analysis, names)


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
