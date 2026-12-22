"""Grouping and dependency analysis over a single, bounded Sheets parse."""

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from importlib.resources import files
from types import MappingProxyType

from spsheet_core import CELL_RE as _CELL_RE
from spsheet_core import column_number, extract_id, json_bytes

from .syntax import Analysis, indirect_sheet, parse, sheet_title

MAX_FORMULA_CHARS = 10_000

# Google's own function names: shown as is when disclosure is limited, and resolved by dependency analysis.
BUILTINS = frozenset(
    line.strip()
    for line in files(__package__).joinpath("functions.txt").read_text(encoding="utf-8").splitlines()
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
class CatalogIndex:
    sheet_titles: Mapping[int, str]
    sheets: Mapping[str, tuple[int, ...]]
    named_ranges: Mapping[str, tuple[tuple[str, str, int | None], ...]]
    tables: Mapping[str, tuple[tuple[str, int], ...]]

    def sheet_ids(self, name):
        return self.sheets.get(normalized_name(name), ())

    def named(self, name):
        return self.named_ranges.get(normalized_name(name), ())

    def table(self, name):
        return self.tables.get(normalized_name(name), ())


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
        if self.analysis.status == "ambiguous" or any(
            ref.resolution is Resolution.AMBIGUOUS for ref in self.references
        ):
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
        sid = area.get("sheetId", 0) if isinstance(area, dict) else None
        if isinstance(range_id, str) and range_id and (sid is None or type(sid) is int):
            named_ranges.append((item["name"], range_id, sid))
    sheets, named_ranges, tables = tuple(sheets), tuple(named_ranges), tuple(tables)
    version = hashlib.sha256(json_bytes([sheets, named_ranges, tables], separators=(",", ":"))).hexdigest()
    return WorkbookCatalog(sheets, named_ranges, tables, version)


@lru_cache(maxsize=32)
def catalog_index(catalog: WorkbookCatalog) -> CatalogIndex:
    """Build each normalized workbook lookup once per immutable catalog."""
    sheets = {}
    named, tables = {}, {}
    for title, sid in catalog.sheets:
        sheets.setdefault(normalized_name(title), set()).add(sid)
    for item in catalog.named_ranges:
        named.setdefault(normalized_name(item[0]), []).append(item)
    for item in catalog.tables:
        tables.setdefault(normalized_name(item[0]), []).append(item)
    return CatalogIndex(
        MappingProxyType({sid: title for title, sid in catalog.sheets}),
        MappingProxyType({key: tuple(sorted(ids)) for key, ids in sheets.items()}),
        MappingProxyType({key: tuple(items) for key, items in named.items()}),
        MappingProxyType({key: tuple(items) for key, items in tables.items()}),
    )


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
            out.append(
                (role, _literal(token) if role == "literal" else sheet_title(token) if role == "sheet" else str(token))
            )
    return out


def _normalize_cell(match: re.Match[str], row: int, col: int) -> str:
    ref_col = column_number(match.group("col"))
    ref_row = int(match.group("row"))
    col_part = f"C{ref_col}" if match.group("col_abs") else f"C[{ref_col - col}]"
    row_part = f"R{ref_row}" if match.group("row_abs") else f"R[{ref_row - row}]"
    return row_part + col_part


def _normalize_token(token, row, col, bound, *, _match=None, _preserved=frozenset()):
    """Return the coordinate-relative spelling of one token, or None if unchanged."""
    if token.type == "CELL":
        match = _match if _match is not None else _CELL_RE.fullmatch(token)
        if match is None:
            raise ValueError("unrecognized cell reference")
        return _normalize_cell(match, row, col)
    if (
        token.type in {"COL", "COL_START", "ROW", "ROW_START"}
        and token.start_pos not in bound
        and token.start_pos not in _preserved
    ):
        label = token.lstrip("$")
        if token.type.startswith("COL"):
            axis, value, origin = "C", column_number(label), col
        else:
            axis, value, origin = "R", int(label), row
        return f"{axis}{value}" if token.startswith("$") else f"{axis}[{value - origin}]"
    return None


def normalize_formula(formula, row, col, decimal_comma=False):
    if row < 1 or col < 1:
        raise ValueError("row and col must be positive 1-based coordinates")
    analysis = analyze(formula, decimal_comma)
    if analysis.warnings:
        return f"UNPARSED@R{row}C{col}:"
    bound = {pos for pos, _ in analysis.bindings}
    out = []
    cursor = 0
    for token in analysis.tokens:
        replacement = _normalize_token(token, row, col, bound)
        if replacement is None:
            continue
        out.extend((formula[cursor : token.start_pos], replacement))
        cursor = token.end_pos
    return "".join(out) + formula[cursor:]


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
        "bg",
        "ca",
        "cs",
        "da",
        "de",
        "el",
        "es",
        "et",
        "fi",
        "fr",
        "hr",
        "hu",
        "id",
        "it",
        "lt",
        "lv",
        "nb",
        "nl",
        "no",
        "pl",
        "pt",
        "ro",
        "ru",
        "sk",
        "sl",
        "sr",
        "sv",
        "tr",
        "uk",
        "vi",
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
    ranges = _targets(
        (n["name"], tabs.get(n["range"].get("sheetId", 0)))
        for n in meta.get("namedRanges", [])
        if isinstance(n.get("range"), dict)
    )
    tables = _targets(
        (t["name"], s["properties"]["title"]) for s in meta.get("sheets", []) for t in s.get("tables", [])
    )
    return ranges, tables


def _named_range_endpoints(analysis, index, names=None):
    """Bind range endpoints captured during the one iterative syntax-tree walk."""
    result = {}
    for endpoint in analysis.range_name_endpoints:
        matches = index.named(endpoint)
        sheet_ids = {item[2] for item in matches}
        if len(matches) == 1 and len(sheet_ids) == 1:
            result[endpoint.start_pos] = matches[0]
        elif matches:
            result[endpoint.start_pos] = None
        elif names and isinstance(_target(names[0], endpoint), str):
            result[endpoint.start_pos] = ("compat", str(endpoint), _target(names[0], endpoint))
    return result


def _sheet_resolution(index, title):
    matches = index.sheet_ids(title)
    if len(matches) == 1:
        return ("sheet", matches[0]), Resolution.RESOLVED
    return None, Resolution.AMBIGUOUS if matches else Resolution.UNRESOLVED


def _relative_anchor(token, row, col, *, _match=None):
    if token.type == "CELL":
        match = _match if _match is not None else _CELL_RE.fullmatch(token)
        return (
            None if match.group("row_abs") else int(match.group("row")) - row,
            None if match.group("col_abs") else column_number(match.group("col")) - col,
        )
    if token.type in {"COL", "COL_START"}:
        return (None, None if token.startswith("$") else column_number(token.lstrip("$")) - col)
    if token.type in {"ROW", "ROW_START"}:
        return (None if token.startswith("$") else int(token.lstrip("$")) - row, None)
    return None


def _qualifies(source, sheet_end, start):
    """Whether the sheet prefix ending at *sheet_end* qualifies the token at *start* (spaces may follow "!")."""
    return sheet_end is not None and not source[sheet_end:start].strip()


def bind(
    source,
    row=1,
    col=1,
    *,
    sheet_id=None,
    names=None,
    catalog: WorkbookCatalog | None = None,
    decimal_comma=False,
    mode="A1",
    _analysis=None,
    _index=None,
) -> BoundFormula:
    """Bind one parsed formula to its workbook catalog and source coordinate.

    ``_index`` may carry a :func:`catalog_index` built once for the whole
    workbook (see ``structure.formula_groups``); without it the index is the
    cached one for ``catalog``.
    """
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
    catalog_observed = catalog is not None
    catalog = catalog or WorkbookCatalog((), (), (), "")
    index = _index if _index is not None else catalog_index(catalog)
    named_indexes = (index.named_ranges, names[0] if names else {})
    role_by_pos = {token.start_pos: (token, role, key) for token, role, key in roles(analysis)}
    named_endpoints = {
        start: endpoint
        for start, endpoint in _named_range_endpoints(analysis, index, names).items()
        if role_by_pos.get(start, (None, None, None))[1] != "variable"
    }
    # A uniquely resolved (or compat-resolved) name endpoint keeps its name in
    # the normal form; ambiguous endpoints (None) and plain columns do not.
    preserved_endpoints = frozenset(start for start, endpoint in named_endpoints.items() if endpoint is not None)
    references = []
    sheet_dependencies, dynamic_references, imports = set(), set(), []
    pending_sheet = None
    pending_sheet_end = None
    prior_reference_end = None
    prior_reference_identity = None
    call_resolutions = {}
    calls = {token.start_pos: (token, args) for token, args in analysis.calls}
    # Assemble the normalized form during this same token walk using the
    # standalone normalizer's single-token replacement rule; a second walk
    # would only repeat the CELL matches and column computations already done here.
    bound = dict(analysis.bindings)
    normalized_parts = []
    normalized_cursor = 0
    normalized_failed = False
    # Once a reference is not resolved the normal form is discarded (see the
    # end of this function), so stop assembling it at that point.
    normalized_dead = analysis.status != "parsed"
    checked_refs = 0
    for token in analysis.tokens:
        if not normalized_dead and len(references) != checked_refs:
            normalized_dead = any(ref.resolution is not Resolution.RESOLVED for ref in references[checked_refs:])
            checked_refs = len(references)
        item = role_by_pos.get(token.start_pos, (token, "syntax", None))
        _, role, key = item
        start, end = token.start_pos, token.end_pos
        cell_match = _CELL_RE.fullmatch(token) if token.type == "CELL" else None
        replacement = None
        if not normalized_dead:
            if token.type == "CELL" and cell_match is None:
                normalized_failed = True
            else:
                replacement = _normalize_token(
                    token, row, col, bound, _match=cell_match, _preserved=preserved_endpoints
                )
        if replacement is not None:
            normalized_parts.append(source[normalized_cursor:start])
            normalized_parts.append(replacement)
            normalized_cursor = end
        if token.type == "SHEET":
            title = sheet_title(token)
            identity, resolution = _sheet_resolution(index, title)
            references.append(FormulaReference((start, end), "sheet", identity, None, resolution))
            sheet_dependencies.add(index.sheet_titles.get(identity[1], title) if identity else title)
            pending_sheet, pending_sheet_end = identity, end
            continue
        endpoint = named_endpoints.get(start, ...)
        if endpoint is not ...:
            if endpoint is None:
                references.append(FormulaReference((start, end), "named_range", None, None, Resolution.AMBIGUOUS))
            elif endpoint[0] == "compat":
                title = endpoint[2]
                sheet_dependencies.add(title)
                references.append(FormulaReference((start, end), "name", ("sheet", title), None, Resolution.RESOLVED))
            else:
                title = index.sheet_titles.get(endpoint[2])
                resolution = Resolution.RESOLVED if title is not None else Resolution.UNRESOLVED
                references.append(
                    FormulaReference((start, end), "name", ("named_range", endpoint[1]), None, resolution)
                )
                if title is not None:
                    sheet_dependencies.add(title)
            pending_sheet = None
            pending_sheet_end = None
            continue
        qualified = _qualifies(source, pending_sheet_end, start)
        named_column = (
            role != "variable"
            and token.type in {"COL", "COL_START"}
            and not token.startswith("$")
            and not qualified
            and any(normalized_name(token) in lookup for lookup in named_indexes)
        )
        if token.type == "CELL" or (
            token.type in {"COL", "COL_START", "ROW", "ROW_START"} and role != "variable" and not named_column
        ):
            if qualified:
                identity, resolution = pending_sheet, (Resolution.RESOLVED if pending_sheet else Resolution.UNRESOLVED)
            elif prior_reference_end is not None and source[prior_reference_end:start].strip() == ":":
                identity = prior_reference_identity
                resolution = Resolution.RESOLVED if identity is not None else Resolution.UNRESOLVED
            else:
                identity, resolution = (("sheet", sheet_id), Resolution.RESOLVED)
            kind = {"CELL": "cell", "COL": "column", "COL_START": "column", "ROW": "row", "ROW_START": "row"}[
                token.type
            ]
            references.append(
                FormulaReference(
                    (start, end), kind, identity, _relative_anchor(token, row, col, _match=cell_match), resolution
                )
            )
            prior_reference_end, prior_reference_identity = end, identity
        elif role == "name":
            exact = index.named(str(token))
            identities = list(dict.fromkeys(item[1] for item in exact))
            table_matches = index.table(str(token))
            if len(identities) == 1 and table_matches:
                identity, resolution = None, Resolution.AMBIGUOUS
            elif len(identities) == 1 and len(exact) == 1 and exact[0][2] in index.sheet_titles:
                identity, resolution = ("named_range", identities[0]), Resolution.RESOLVED
                sheet_dependencies.add(index.sheet_titles[exact[0][2]])
            elif len(identities) > 1:
                identity, resolution = None, Resolution.AMBIGUOUS
            elif len(identities) == 1:
                identity, resolution = ("named_range", identities[0]), Resolution.UNRESOLVED
            else:
                target = _target(names[0], token) if names and normalized_name(token) in names[0] else None
                if isinstance(target, str) and table_matches:
                    identity, resolution, target = None, Resolution.AMBIGUOUS, None
                elif not isinstance(target, str) and table_matches:
                    table_ids = {item[1] for item in table_matches}
                    if len(table_ids) == 1:
                        sid = next(iter(table_ids))
                        identity, resolution = ("table", f"{sid}:{normalized_name(token)}"), Resolution.RESOLVED
                        if sid in index.sheet_titles:
                            sheet_dependencies.add(index.sheet_titles[sid])
                        target = None
                    else:
                        identity, resolution, target = None, Resolution.AMBIGUOUS, None
                elif not isinstance(target, str):
                    target = _target(names[1], token) if names and normalized_name(token) in names[1] else None
                if not table_matches and isinstance(target, str):
                    ids = index.sheet_ids(target)
                    identity, resolution = (
                        (("sheet", ids[0]), Resolution.RESOLVED)
                        if len(ids) == 1
                        else (("sheet", target), Resolution.RESOLVED)
                    )
                elif not table_matches:
                    identity, resolution = None, Resolution.UNRESOLVED
                if not table_matches and isinstance(target, str):
                    sheet_dependencies.add(target)
            if resolution is Resolution.UNRESOLVED:
                dynamic_references.add("UNRESOLVED_NAME")
            references.append(FormulaReference((start, end), "name", identity, None, resolution))
        elif role == "table":
            matches = index.table(str(token))
            ids = list(dict.fromkeys(item[1] for item in matches))
            if len(ids) == 1:
                identity, resolution = ("table", f"{ids[0]}:{normalized_name(token)}"), Resolution.RESOLVED
                if ids[0] in index.sheet_titles:
                    sheet_dependencies.add(index.sheet_titles[ids[0]])
            elif len(ids) > 1:
                identity, resolution = None, Resolution.AMBIGUOUS
            else:
                target = _target(names[1], token) if names and normalized_name(token) in names[1] else None
                if isinstance(target, str):
                    identity, resolution = ("sheet", target), Resolution.RESOLVED
                    sheet_dependencies.add(target)
                else:
                    identity, resolution = None, Resolution.UNRESOLVED
            if resolution is Resolution.UNRESOLVED:
                dynamic_references.add("UNRESOLVED_NAME")
            references.append(FormulaReference((start, end), "table", identity, None, resolution))
        elif role == "function":
            dynamic_references.add("UNRESOLVED_FUNCTION")
            references.append(FormulaReference((start, end), "function", None, None, Resolution.UNRESOLVED))
        elif named_column:
            references.append(FormulaReference((start, end), "named_range_or_column", None, None, Resolution.AMBIGUOUS))
        elif role == "syntax" and start in calls:
            status = _builtin_call(
                token.upper(), calls[start][1], sheet_dependencies, dynamic_references, imports, index, catalog_observed
            )
            if status is not None:
                call_resolutions[start] = status
        pending_sheet = None
        pending_sheet_end = None
    for token, _ in analysis.calls:
        status = call_resolutions.get(token.start_pos)
        if status is not None:
            references.append(FormulaReference((token.start_pos, token.end_pos), "dynamic", None, None, status))
    normalized = None
    if (
        analysis.status == "parsed"
        and not normalized_failed
        and all(ref.resolution is Resolution.RESOLVED for ref in references)
    ):
        normalized = "".join(normalized_parts) + source[normalized_cursor:]
    imports = tuple((item.get("spreadsheet_id"), bool(item.get("resolved"))) for item in imports)
    return BoundFormula(
        source,
        analysis,
        (row, col),
        sheet_id,
        catalog.revision,
        tuple(references),
        normalized,
        tuple(sorted(sheet_dependencies)),
        imports,
        tuple(sorted(dynamic_references)),
    )


def derive(bound: BoundFormula) -> dict:
    """Return stable dependency facts derived from one bound formula."""
    return {
        "sheets": list(bound.sheet_dependencies),
        "imports": [{"spreadsheet_id": ident, "resolved": resolved} for ident, resolved in bound.imports],
        "dynamic": any(ref.kind == "dynamic" and ref.resolution is Resolution.DYNAMIC for ref in bound.references),
        "dynamic_references": list(bound.dynamic_references),
        "unresolved_importrange_count": sum(not resolved for _, resolved in bound.imports),
        "unparsed": bool(bound.analysis.warnings),
        "parse_warnings": list(bound.analysis.warnings),
        "resolution": bound.resolution.value,
        "parse_status": bound.analysis.status,
    }


def dependencies(formula, names=None, decimal_comma=False, *, _analysis=None):
    bound = bind(formula, names=names, decimal_comma=decimal_comma, _analysis=_analysis)
    result = derive(bound)
    return {
        key: result[key]
        for key in (
            "sheets",
            "imports",
            "dynamic",
            "dynamic_references",
            "unresolved_importrange_count",
            "unparsed",
            "parse_warnings",
        )
    }


def _builtin_call(name, args, sheets, dynamic, imports, index, catalog_observed=True):
    """Record what a built-in call refers to: a constant IMPORTRANGE or INDIRECT target, or a dynamic one."""
    if name not in DYNAMIC:
        return None
    value = _literal(args[0].children[0]) if args and args[0].data == "string" else None
    if name == "IMPORTRANGE":
        candidate = extract_id(value) if len(args) == 2 and args[1].data != "omitted" else None
        imports.append({"spreadsheet_id": candidate, "resolved": candidate is not None})
        if candidate:
            return None
    elif name == "INDIRECT":
        mode = "TRUE" if len(args) == 1 else None
        if len(args) == 2 and args[1].data == "name":
            mode = args[1].children[0].upper()
        if value and mode in {"TRUE", "FALSE"}:
            valid, title = indirect_sheet(value, mode == "FALSE")
            if valid:
                if title:
                    ids = index.sheet_ids(title)
                    if len(ids) == 1:
                        sheets.add(index.sheet_titles[ids[0]])
                        return None
                    if not catalog_observed:
                        sheets.add(title)  # Preserve the literal spelling without claiming a binding.
                        return Resolution.UNRESOLVED
                    dynamic.add("AMBIGUOUS_INDIRECT_TARGET" if ids else "UNRESOLVED_INDIRECT_TARGET")
                    return Resolution.AMBIGUOUS if ids else Resolution.UNRESOLVED
                return None
    dynamic.add(name)
    return Resolution.DYNAMIC
