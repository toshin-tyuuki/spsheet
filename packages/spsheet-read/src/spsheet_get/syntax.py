"""Sheets syntax and lexical scopes. Positions are Python string offsets."""

import re
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files

from lark import Lark, Token, Tree, UnexpectedInput
from spsheet_core import quote_sheet, unquote_sheet


@lru_cache(maxsize=2)
def parser(decimal_comma=False):
    grammar = files(__package__).joinpath("sheets.lark").read_text(encoding="utf-8")
    decimal, arg, column = (",", ";", "\\\\") if decimal_comma else (r"\.", ",", ",")
    grammar = grammar.replace("DECIMAL", decimal).replace("_ARG", f'"{arg}"').replace("_ARRAY_SEP", f'"{column}"')
    return Lark(grammar, parser="lalr", maybe_placeholders=False, start=["start", "address"])


@dataclass(frozen=True, slots=True)
class Analysis:
    tokens: tuple[Token, ...] = ()
    # The key is the source offset of a use or declaration, the value its binder.
    bindings: tuple[tuple[int, int], ...] = ()
    calls: tuple[tuple[Token, list], ...] = ()
    tables: frozenset[int] = frozenset()
    # Offsets of chip attributes (A1.Title, A1.[file name]); other labels are table columns.
    attributes: frozenset[int] = frozenset()
    range_name_endpoints: tuple[Token, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def status(self):
        if not self.warnings:
            return "parsed"
        if any(item.startswith("ambiguous") for item in self.warnings):
            return "ambiguous"
        if any(
            item.startswith("unsupported") or item in {"invalid_chip", "invalid_invocation"} for item in self.warnings
        ):
            return "unsupported"
        return "invalid"

    def signature(self):
        """What two readings of one source must share to mean the same: token kinds and
        extents, call arities and omitted arguments, scopes, tables and attributes."""
        return (
            [(t.type, t.start_pos, t.end_pos) for t in self.tokens],
            [(t.start_pos, [a.data for a in args]) for t, args in self.calls],
            self.bindings,
            self.tables,
            self.attributes,
            [(t.start_pos, t.end_pos) for t in self.range_name_endpoints],
        )


SHEET_PREFIX = re.compile(r"(?:'(?:[^']|''){1,100}'|[\w.]{1,100})!")


def sheet_title(token):
    title = token[:-1]
    unquoted = unquote_sheet(title)
    return unquoted if unquoted is not None else title


def parse_sheet_prefix(token):
    """Parse a valid '<sheet>!' prefix into (title, quoted), or return None."""
    if not isinstance(token, str) or not SHEET_PREFIX.fullmatch(token):
        return None
    return sheet_title(token), token.startswith("'")


def format_sheet_prefix(title, quoted=False):
    """Format a sheet title as '<sheet>!', preserving single quotes when requested."""
    return f"{quote_sheet(title)}!" if quoted else f"{title}!"


def _inspect(root):
    tokens, calls, bindings = [], [], {}
    warnings = set()
    tables, attributes, range_name_endpoints = [], [], []
    scope = {}
    # Explicit enter/leave events keep arbitrarily nested input off the call stack.
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, tuple):
            action, token = node
            name = token.casefold()
            if action == "bind":
                scope.setdefault(name, []).append(token.start_pos)
                bindings[token.start_pos] = token.start_pos
            else:
                scope[name].pop()
            continue
        if isinstance(node, Token):
            tokens.append(node)
            continue
        children = node.children
        kind = node.data
        if kind == "name":
            token = children[0]
            if re.fullmatch(r"R[0-9]+C[0-9]+", token, re.I):
                warnings.add("unsupported_reference_syntax")
            if scope.get(token.casefold()):
                bindings[token.start_pos] = scope[token.casefold()][-1]
        elif kind == "columns":
            for child in children:
                if (
                    isinstance(child, Token)
                    and child.type in {"COL_START", "COL"}
                    and not child.startswith("$")
                    and scope.get(child.casefold())
                ):
                    bindings[child.start_pos] = scope[child.casefold()][-1]
        elif kind == "from_column":
            left, right = children[-2:]
            if len(children) == 2 and not left.startswith("$"):
                if scope.get(left.casefold()):
                    bindings[left.start_pos] = scope[left.casefold()][-1]
                elif right.data == "cell":
                    range_name_endpoints.append(left)
            if right.data not in {"cell", "invoke", "name", "table", "grouped"}:
                warnings.add("invalid_range")
        elif kind == "unknown_error":
            warnings.add("unsupported_error_token")
        elif kind == "interval":
            left, right = children
            endpoints = right.children if isinstance(right, Tree) else (right,)
            if getattr(left, "data", None) == "cell":
                range_name_endpoints.extend(
                    endpoint for endpoint in endpoints if isinstance(endpoint, Token) and endpoint.type == "COL"
                )
            for end in children:
                if isinstance(end, Tree) and end.data not in {"cell", "invoke", "name", "table", "grouped"}:
                    warnings.add("invalid_range")
                elif (
                    isinstance(end, Token)
                    and end.type == "COL"
                    and not end.startswith("$")
                    and scope.get(end.casefold())
                ):
                    bindings[end.start_pos] = scope[end.casefold()][-1]
            # Only a cell may open a range bounded by a bare row (B2:2).
            if isinstance(children[-1], Token) and children[-1].type == "ROW" and children[0].data != "cell":
                warnings.add("invalid_range")
        elif kind == "table":
            tables.append(children[0].start_pos)
        elif kind == "chip":
            base = children[0]
            attributes.append(children[1].start_pos)
            simple_column = (
                base.data == "table"
                and children[1].type == "LABEL"
                and getattr(base.children[1], "data", None) == "column"
            )
            if base.data not in {"cell", "interval", "columns", "from_column"} and not simple_column:
                warnings.add("invalid_chip")
        elif kind == "invoke":
            callee, arguments = children
            args = arguments.children
            if callee.data not in {"name", "invoke", "grouped"}:
                warnings.add("invalid_call")
            elif callee.data == "invoke":
                function, parameters = callee.children
                if (
                    function.data == "name"
                    and function.children[0].upper() == "LAMBDA"
                    and not scope.get("lambda")
                    and len(args) != len(parameters.children) - 1
                ):
                    warnings.add("invalid_invocation")
            elif callee.data == "name":
                token = callee.children[0]
                name = token.upper()
                calls.append((token, args))
                if name in {"LET", "LAMBDA"} and not scope.get(token.casefold()):
                    step = 2 if name == "LET" else 1
                    declarations = args[:-1:step]
                    if (
                        len(args) <= step
                        or (len(args) - 1) % step
                        or any(n.data != "name" or n.children[0].upper() in {"TRUE", "FALSE"} for n in declarations)
                        or any(n.data == "omitted" for n in args)
                    ):
                        warnings.add("invalid_binding")
                    else:
                        # LET values see earlier bindings, never their own declaration.
                        events = [callee]
                        for i, decl in enumerate(declarations):
                            events.append(decl.children[0])
                            if step == 2:
                                events.append(args[2 * i + 1])
                            events.append(("bind", decl.children[0]))
                        events.append(args[-1])
                        events.extend(("leave", d.children[0]) for d in reversed(declarations))
                        stack.extend(reversed(events))
                        continue
        stack.extend(reversed(children))
    return Analysis(
        tokens=tuple(tokens),
        bindings=tuple(bindings.items()),
        calls=tuple(calls),
        tables=frozenset(tables),
        attributes=frozenset(attributes),
        range_name_endpoints=tuple(range_name_endpoints),
        warnings=tuple(sorted(warnings)),
    )


def _try(source, decimal_comma):
    try:
        return _inspect(parser(decimal_comma).parse(source, start="start")), False
    except UnexpectedInput as error:
        return None, source[error.pos_in_stream : error.pos_in_stream + 1] == '"'


def _parse(source, decimal_comma):
    """decimal_comma: True/False is the locale's preference, None an unknown locale.

    A known preference falls back to the other notation, because the API may
    return either. With an unknown locale, a formula both notations read
    differently (=SUM(1,5)) is rejected instead of guessed.
    """
    analysis, unterminated = _try(source, bool(decimal_comma))
    if decimal_comma is not None:
        # ; and \ only separate in the decimal-comma notation; , is an error there unless it is a decimal point.
        if analysis is None and (decimal_comma or ";" in source or "\\" in source):
            analysis, _ = _try(source, not decimal_comma)
    elif any(c in source for c in ",;\\"):  # without these both notations read the same
        other, _ = _try(source, True)
        if analysis is None or (analysis.warnings and other is not None):
            analysis = other
        elif (
            other is not None
            and not other.warnings
            and not analysis.warnings
            and other.signature() != analysis.signature()
        ):
            return Analysis(warnings=("ambiguous_locale",))
    if analysis is None:
        return Analysis(warnings=("unbalanced_double_quote" if unterminated else "invalid_syntax",))
    return analysis


# Bound retention separately for unusually large expressions.
_short = lru_cache(maxsize=256)(_parse)
_long = lru_cache(maxsize=2)(_parse)


def parse(source, decimal_comma=False):
    return (_short if len(source) <= 1024 else _long)(source, decimal_comma)


def indirect_sheet(value, r1c1):
    """Only literal addresses, never nested formulas or arbitrary expressions."""
    try:
        tree = parser().parse(value.strip(), start="address")
    except UnexpectedInput:
        return False, None
    if any(t.type == "R1C1" for t in tree.children) != r1c1:
        return False, None
    return True, next((sheet_title(t) for t in tree.children if t.type == "SHEET"), None)
