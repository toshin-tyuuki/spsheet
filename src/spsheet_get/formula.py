"""Pure helpers for grouping Google Sheets formulas and finding dependencies.

No Google API access or filesystem access is performed by this module. Formula
parsing is deliberately conservative: unsupported or malformed syntax is
reported, and normalization falls back to a location-specific key so formulas
are never grouped based on a partial interpretation.
"""

from __future__ import annotations

import functools
import re


# Google Sheets caps a cell at 50,000 characters, but real formulas are far
# shorter. Longer input is reported as unparsed rather than analysed.
MAX_FORMULA_CHARS = 10_000
# Google Sheets limits sheet names to 100 characters. Bounding the name
# patterns keeps every regex scan linear: without a bound, each start position
# can rescan the rest of the formula and the total cost grows quadratically.
_MAX_SHEET_NAME_CHARS = 100
_QUOTED_NAME = rf"(?:[^']|''){{1,{_MAX_SHEET_NAME_CHARS}}}"
# Unquoted names cannot contain operators or separators; such names need '...'.
_PLAIN_NAME = rf"[^\s'!()+*/=,<>&\-^%:;{{}}\[\]\"$\x00]{{1,{_MAX_SHEET_NAME_CHARS}}}"

_STRING_RE = re.compile(r'"(?:""|[^"\"])*"')
_ERROR_RE = re.compile(
    r"#(?:ERROR!|NULL!|DIV/0!|VALUE!|REF!|NAME\?|NUM!|N/A|LOADING\.\.\.)",
    re.IGNORECASE,
)
_SUPPORTED_ERRORS = frozenset(
    {"#ERROR!", "#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A", "#LOADING..."}
)


_QUOTED_REF_RE = re.compile(rf"'(?P<name>{_QUOTED_NAME})'!")
# Match the outer delimiter first. A quoted tab can contain double quotes,
# and a string literal can itself contain a quoted tab reference.
_TOKEN_RE = re.compile(rf'{_QUOTED_REF_RE.pattern}|(?P<string>{_STRING_RE.pattern})|(?P<unfinished>"[\s\S]*\Z)')
_SHEET_PREFIX_SCAN_RE = re.compile(
    rf"(?<![A-Za-z0-9_.])(?:'(?P<quoted>{_QUOTED_NAME})'|(?P<plain>{_PLAIN_NAME}))!"
)
_R1C1_RE = re.compile(r"(?<![A-Za-z0-9_.])R[0-9]+C[0-9]+(?![A-Za-z0-9_.])", re.IGNORECASE)
_INCOMPLETE_RE = re.compile(r'[+*/^&=<>-]\s*(?:[),;}]|$)')
_BRACKET_RE = re.compile(r"[(){}\[\]]")


@functools.lru_cache(maxsize=8)
def _scan_cached(formula: str) -> tuple[str, tuple[str, ...]]:
    # normalize_formula and dependencies scan the same formula back to back, so a tiny cache halves the work.
    masked, warnings = _scan_formula(formula)
    return masked, tuple(warnings)


def _scan_formula(formula: str) -> tuple[str, list[str]]:
    """Blank string literals and identify syntax that cannot be safely parsed.

    Warnings are fixed categories only; formula contents are never copied into
    diagnostics. The returned text preserves offsets for later regex matching.
    """
    if len(formula) > MAX_FORMULA_CHARS:
        return "", ["formula_too_long"]
    warnings: set[str] = set()

    def mask_string(match):
        if match["name"] is not None:
            return match[0]
        if match["unfinished"] is not None:
            warnings.add("unbalanced_double_quote")
        return " " * len(match[0])

    masked = _TOKEN_RE.sub(mask_string, formula)
    # Single quotes are only valid as escaped sheet-name delimiters followed by !.
    quoted_ref = _QUOTED_REF_RE
    quoted_spans = [match.span() for match in quoted_ref.finditer(masked)]
    quote_positions = [m.start() for m in re.finditer("'", masked)]
    if len(quote_positions) % 2:
        warnings.add("unbalanced_single_quote")
    elif quote_positions:
        covered = {pos for start, end in quoted_spans for pos in range(start, end) if masked[pos] == "'"}
        if any(pos not in covered for pos in quote_positions):
            warnings.add("unsupported_reference_syntax")

    # A ! must belong to a valid quoted or unquoted sheet qualifier.
    sheet_prefix = _SHEET_PREFIX_SCAN_RE
    # A ! inside a quoted sheet name is part of the name; only the closing one counts.
    inside_quoted_name = {pos for start, end in quoted_spans for pos in range(start, end - 1)}
    bangs = {m.start() for m in re.finditer("!", masked) if m.start() not in inside_quoted_name}
    recognized_bangs = {m.end() - 1 for m in sheet_prefix.finditer(masked)}
    if bangs - recognized_bangs:
        warnings.add("unsupported_reference_syntax")

    # Known Sheets error literals are opaque tokens; unknown # forms are not
    # interpreted as sheet names or partially normalized references.
    without_errors = _ERROR_RE.sub(" ", quoted_ref.sub("sheet!", masked))
    if "#" in without_errors:
        warnings.add("unsupported_error_token")
    if _R1C1_RE.search(without_errors):
        warnings.add("unsupported_reference_syntax")

    syntax = _TOKEN_RE.sub(lambda m: "sheet!" if m["name"] is not None else '"text"', formula)
    if _INCOMPLETE_RE.search(syntax):
        warnings.add('incomplete_expression')

    if "[" in without_errors or "]" in without_errors:
        warnings.add("unsupported_reference_syntax")

    stack: list[str] = []
    pairs = {")": "(", "}": "{", "]": "["}
    for char in _BRACKET_RE.findall(without_errors):
        if char in "({[":
            stack.append(char)
        else:
            if not stack or stack.pop() != pairs[char]:
                warnings.add("unbalanced_delimiter")
                break
    if stack:
        warnings.add("unbalanced_delimiter")

    return masked, sorted(warnings)


def string_literals(formula: str) -> list[str]:
    """The text of every double-quoted literal, unescaped. Nothing else is interpreted."""
    return [m[0][1:-1].replace('""', '"') for m in _TOKEN_RE.finditer(formula)
            if m["string"] is not None]


def has_unterminated_literal(formula: str) -> bool:
    return any(m["unfinished"] is not None for m in _TOKEN_RE.finditer(formula))


_SHEET_PREFIX = rf"(?:(?:'(?P<quoted>{_QUOTED_NAME})'|(?P<plain>{_PLAIN_NAME}))!)?"
_CELL_RE = re.compile(
    rf"(?<![A-Za-z0-9_.]){_SHEET_PREFIX}"
    r"(?P<col_abs>\$?)(?P<col>[A-Za-z]{1,3})"
    r"(?P<row_abs>\$?)(?P<row>[1-9][0-9]*)"
    r"(?![A-Za-z0-9_.(])"
)
_OPEN_COLUMN_RE = re.compile(
    rf"(?<![A-Za-z0-9_.]){_SHEET_PREFIX}"
    r"(?P<col_abs>\$?)(?P<col>[A-Za-z]{1,3})(?P<row_abs>\$?)(?P<row>[1-9][0-9]*):"
    r"(?P<end_abs>\$?)(?P<end>[A-Za-z]{1,3})(?![A-Za-z0-9_.])"
)
_WHOLE_COLUMN_RE = re.compile(
    rf"(?<![A-Za-z0-9_.]){_SHEET_PREFIX}"
    r"(?P<left_abs>\$?)(?P<left>[A-Za-z]{1,3}):"
    r"(?P<right_abs>\$?)(?P<right>[A-Za-z]{1,3})"
    r"(?![A-Za-z0-9_.])"
)
_WHOLE_ROW_RE = re.compile(
    rf"(?<![A-Za-z0-9_.]){_SHEET_PREFIX}"
    r"(?P<left_abs>\$?)(?P<left>[1-9][0-9]*):"
    r"(?P<right_abs>\$?)(?P<right>[1-9][0-9]*)"
    r"(?![A-Za-z0-9_.])"
)


def _column_number(label: str) -> int:
    value = 0
    for char in label.upper():
        value = value * 26 + ord(char) - ord("A") + 1
    return value


def _normalize_cell(match: re.Match[str], row: int, col: int) -> str:
    prefix = match.group(0)[: match.start("col_abs") - match.start(0)]
    ref_col = _column_number(match.group("col"))
    ref_row = int(match.group("row"))
    col_part = f"C{ref_col}" if match.group("col_abs") else f"C[{ref_col - col}]"
    row_part = f"R{ref_row}" if match.group("row_abs") else f"R[{ref_row - row}]"
    return f"{prefix}{row_part}{col_part}"


def _prefix_before(match: re.Match[str], group: str) -> str:
    return match.group(0)[: match.start(group) - match.start(0)]


def _normalize_whole_column(match: re.Match[str], _row: int, col: int) -> str:
    prefix = _prefix_before(match, "left_abs")
    left = _column_number(match.group("left"))
    right = _column_number(match.group("right"))
    left_token = f"C{left}" if match.group("left_abs") else f"C[{left - col}]"
    right_token = f"C{right}" if match.group("right_abs") else f"C[{right - col}]"
    return f"{prefix}{left_token}:{right_token}"


def _normalize_whole_row(match: re.Match[str], row: int, _col: int) -> str:
    prefix = _prefix_before(match, "left_abs")
    left, right = int(match.group("left")), int(match.group("right"))
    left_token = f"R{left}" if match.group("left_abs") else f"R[{left - row}]"
    right_token = f"R{right}" if match.group("right_abs") else f"R[{right - row}]"
    return f"{prefix}{left_token}:{right_token}"


def _normalize_supported(formula: str, row: int, col: int) -> str:
    literals: list[str] = []
    generated: list[str] = []

    def hold(match: re.Match[str]) -> str:
        token = f"\x00#{len(literals)}#\x00"
        literals.append(match[0])
        return token

    protected = _TOKEN_RE.sub(hold, formula)

    def hold_generated(value: str) -> str:
        token = f"\x00@{len(generated)}@\x00"
        generated.append(value)
        return token

    def open_range(match):
        end = _column_number(match.group("end"))
        end_token = f"C{end}" if match.group("end_abs") else f"C[{end-col}]"
        return hold_generated(f"{_normalize_cell(match, row, col)}:{end_token}")

    normalized = _OPEN_COLUMN_RE.sub(open_range, protected)
    normalized = _WHOLE_COLUMN_RE.sub(
        lambda m: hold_generated(_normalize_whole_column(m, row, col)), normalized
    )
    normalized = _WHOLE_ROW_RE.sub(
        lambda m: hold_generated(_normalize_whole_row(m, row, col)), normalized
    )
    normalized = _CELL_RE.sub(lambda m: _normalize_cell(m, row, col), normalized)
    for index, value in enumerate(generated):
        normalized = normalized.replace(f"\x00@{index}@\x00", value)
    for index, literal in enumerate(literals):
        normalized = normalized.replace(f"\x00#{index}#\x00", literal)
    return normalized


def normalize_formula(formula: str, row: int, col: int) -> str:
    """Normalize supported A1 references to relative/absolute R1C1-like tokens.

    ``row`` and ``col`` are the 1-based formula location. String literals and
    supported error literals are preserved. If syntax is malformed or outside
    the parser's known forms, return a position-specific unparsed key so no
    other formula can be grouped with it by assumption.
    """
    if not isinstance(formula, str):
        raise TypeError("formula must be a string")
    if row < 1 or col < 1:
        raise ValueError("row and col must be positive 1-based coordinates")
    _masked, warnings = _scan_cached(formula)
    if warnings:
        return f"UNPARSED@R{row}C{col}:{formula}"
    return _normalize_supported(formula, row, col)


_SHEET_REF_RE = re.compile(
    rf"(?<![A-Za-z0-9_.])(?:'(?P<quoted>{_QUOTED_NAME})'|(?P<plain>{_PLAIN_NAME}))!"
)
_FUNCTION_RE = re.compile(r"(?i)\b(?P<name>INDIRECT|OFFSET|IMPORTRANGE)\s*\(")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,}$")
_URL_ID_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]{20,})(?:[/?#]|$)", re.IGNORECASE)


_FIRST_LITERAL_RE = re.compile(rf"\s*({_STRING_RE.pattern})\s*(?=[,;)])")


def _import_candidate(value: str | None) -> str | None:
    if value is None:
        return None
    url_match = _URL_ID_RE.search(value)
    if url_match:
        return url_match.group(1)
    if _ID_RE.fullmatch(value):
        return value
    return None


def dependencies(formula: str) -> dict[str, object]:
    """Extract confidently identified sheet references and import candidates.

    Existing keys are stable. ``unparsed`` and ``parse_warnings`` expose
    incomplete interpretation; warnings are fixed categories and contain no
    formula text or literal values.
    """
    if not isinstance(formula, str):
        raise TypeError("formula must be a string")

    without_strings, scanned = _scan_cached(formula)
    warnings = list(scanned)
    if "formula_too_long" in warnings:
        # Nothing was analysed: report it as unparsed, never as "no dependencies".
        return {
            "sheets": [],
            "imports": [],
            "dynamic": False,
            "dynamic_references": [],
            "unresolved_importrange_count": 0,
            "unparsed": True,
            "parse_warnings": warnings,
        }
    # Protect quoted sheet names before stripping error-like text; a legal tab
    # may itself contain strings such as #VALUE! in its title.
    quoted_ref = _QUOTED_REF_RE
    function_text = quoted_ref.sub(lambda m: " " * len(m[0]), without_strings)
    sheets = {m["name"].replace("''", "'") for m in quoted_ref.finditer(without_strings)}
    without_errors = _ERROR_RE.sub(" ", function_text)
    # Unknown hash tokens are not sheet names. Excluding them avoids false
    # dependencies even when the overall expression is marked unparsed.
    without_errors = re.sub(r"#[^\s()+*/=,<>&;{}]+", " ", without_errors)
    sheets.update(m["plain"] for m in _SHEET_REF_RE.finditer(without_errors) if m["plain"])
    imports: list[dict[str, object]] = []
    dynamic_references: list[str] = []

    for match in _FUNCTION_RE.finditer(function_text):
        name = match.group("name").upper()
        if name == "OFFSET":
            dynamic_references.append(name)
            continue
        literal = _FIRST_LITERAL_RE.match(formula, match.end())
        value = literal[1][1:-1].replace('""', '"') if literal else None
        if name == "INDIRECT":
            if value is None:
                dynamic_references.append(name)
            else:
                ref = _SHEET_REF_RE.match(value.strip())
                if ref:
                    sheets.add((ref["quoted"] or ref["plain"]).replace("''", "'"))
        elif name == "IMPORTRANGE":
            candidate = _import_candidate(value) if literal and formula[literal.end()] == "," else None
            resolved = candidate is not None
            if not resolved:
                dynamic_references.append("IMPORTRANGE")
            imports.append({"spreadsheet_id": candidate, "resolved": resolved})

    return {
        "sheets": sorted(sheets),
        "imports": imports,
        "dynamic": bool(dynamic_references),
        "dynamic_references": sorted(set(dynamic_references)),
        "unresolved_importrange_count": sum(not item["resolved"] for item in imports),
        "unparsed": bool(warnings),
        "parse_warnings": warnings,
    }
