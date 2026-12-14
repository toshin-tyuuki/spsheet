"""Sheets syntax and lexical scopes. Positions are Python string offsets."""
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
import re

from lark import Lark, Token, Tree, UnexpectedInput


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
    warnings: tuple[str, ...] = ()


def sheet_title(token):
    title = token[:-1]
    return title[1:-1].replace("''", "'") if title.startswith("'") else title


def _inspect(root):
    tokens, calls, bindings = [], [], {}
    warnings = set()
    tables = []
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
        elif kind == "unknown_error":
            warnings.add("unsupported_error_token")
        elif kind == "interval":
            for end in children:
                if isinstance(end, Tree) and end.data not in {"cell", "invoke", "name", "table", "grouped"}:
                    warnings.add("invalid_range")
        elif kind == "table":
            tables.append(children[0].start_pos)
        elif kind == "chip":
            base = children[0]
            simple_column = (base.data == "table" and children[1].type == "LABEL"
                             and getattr(base.children[1], "data", None) == "column")
            if base.data not in {"cell", "interval", "columns"} and not simple_column:
                warnings.add("invalid_chip")
        elif kind == "invoke":
            callee, arguments = children
            args = arguments.children
            if callee.data not in {"name", "invoke", "grouped"}:
                warnings.add("invalid_call")
            elif callee.data == "invoke":
                function, parameters = callee.children
                if (function.data == "name" and function.children[0].upper() == "LAMBDA"
                        and not scope.get("lambda") and len(args) != len(parameters.children) - 1):
                    warnings.add("invalid_invocation")
            elif callee.data == "name":
                token = callee.children[0]
                name = token.upper()
                calls.append((token, args))
                if name in {"LET", "LAMBDA"} and not scope.get(token.casefold()):
                    step = 2 if name == "LET" else 1
                    declarations = args[:-1:step]
                    if (len(args) <= step or (len(args)-1) % step
                            or any(n.data != "name" or n.children[0].upper() in {"TRUE", "FALSE"} for n in declarations)
                            or any(n.data == "omitted" for n in args)):
                        warnings.add("invalid_binding")
                    else:
                        # LET values see earlier bindings, never their own declaration.
                        events = [callee]
                        for i, decl in enumerate(declarations):
                            events.append(decl.children[0])
                            if step == 2:
                                events.append(args[2*i+1])
                            events.append(("bind", decl.children[0]))
                        events.append(args[-1])
                        events.extend(("leave", d.children[0]) for d in reversed(declarations))
                        stack.extend(reversed(events))
                        continue
        stack.extend(reversed(children))
    return Analysis(tokens=tuple(tokens), bindings=tuple(bindings.items()), calls=tuple(calls),
                    tables=frozenset(tables), warnings=tuple(sorted(warnings)))


def _parse(source, decimal_comma):
    try:
        return _inspect(parser(decimal_comma).parse(source, start="start"))
    except UnexpectedInput as error:
        unterminated = source[error.pos_in_stream:error.pos_in_stream+1] == '"'
    if decimal_comma or ";" in source or "\\" in source:
        try:
            return _inspect(parser(not decimal_comma).parse(source, start="start"))
        except UnexpectedInput:
            pass
    return Analysis(warnings=("unbalanced_double_quote" if unterminated else "invalid_syntax",))


# Bound retention separately for unusually large expressions.
_short = lru_cache(maxsize=32)(_parse)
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
