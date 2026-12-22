"""What the names in an Apps Script project stand for, read from its syntax trees.

Pure and shared: the disclosure rules (gas_redact) and the inventory's reference extraction
(spsheet_auto.inventory_links) both ask this module which variable an identifier is, what it may
hold, and which spreadsheet or form an expression belongs to. Neither resolves names on its own.

All script files of a project share one global scope; every other scope is a block of one file.
The order of statements is ignored: a variable may hold any value assigned to it anywhere, so an
answer is definite only when every one of those values gives the same one.

A value inside a container is addressed by a path of steps: a property name, or ITEM for some
element of an array. The variable CONFIG and the path ("SHEETS", ITEM) address CONFIG.SHEETS[0].
"""

from __future__ import annotations

import re
from collections import defaultdict
from itertools import product
from typing import NamedTuple

ITEM = None  # The step to some element of an array, or to a property whose name is computed.
MAX_PATH = 5
MAX_STRING = 100_000
MAX_VISITS = 5_000_000  # Steps for one project; ordinary projects stay far below.

APPS = ("SpreadsheetApp", "FormApp")
OPEN_METHODS = ("openById", "openByUrl")
ACTIVE_METHODS = {
    "SpreadsheetApp": {"getActiveSpreadsheet", "getActive", "getActiveSheet", "getActiveRange"},
    "FormApp": {"getActiveForm"},
}
SHEET_PRODUCERS = {
    "getSheetByName",
    "getActiveSheet",
    "getSheetById",
    "insertSheet",
    "getSheet",
    "duplicateActiveSheet",
    "setActiveSheet",
}
# Sheet methods that return the sheet itself.
SAME_SHEET = {
    "activate",
    "addDeveloperMetadata",
    "appendRow",
    "autoResizeColumn",
    "autoResizeColumns",
    "autoResizeRows",
    "clear",
    "clearContents",
    "clearFormats",
    "clearNotes",
    "collapseAllColumnGroups",
    "collapseAllRowGroups",
    "deleteColumn",
    "deleteRow",
    "expandAllColumnGroups",
    "expandAllRowGroups",
    "expandColumnGroupsUpToDepth",
    "expandRowGroupsUpToDepth",
    "hideSheet",
    "insertColumnAfter",
    "insertColumnBefore",
    "insertColumnsAfter",
    "insertColumnsBefore",
    "insertRowAfter",
    "insertRowBefore",
    "insertRowsAfter",
    "insertRowsBefore",
    "setColumnGroupControlPosition",
    "setColumnWidth",
    "setColumnWidths",
    "setHiddenGridlines",
    "setName",
    "setRightToLeft",
    "setRowGroupControlPosition",
    "setRowHeight",
    "setRowHeights",
    "setRowHeightsForced",
    "setTabColor",
    "setTabColorObject",
    "showSheet",
    "sort",
}
# Array methods that return some of the same items, and those that return one of them.
SAME_ITEMS = {"filter", "slice", "sort", "reverse"}
ONE_ITEM = {"find", "findLast", "at", "pop", "shift"}
# Calls whose result belongs to the same spreadsheet or form as the receiver.
CHAIN_METHODS = (
    SHEET_PRODUCERS
    | SAME_SHEET
    | SAME_ITEMS
    | ONE_ITEM
    | {
        "getSheets",
        "getRange",
        "getRangeByName",
        "getRangeList",
        "getDataRange",
        "getActiveRange",
        "getParent",
        "getCell",
        "offset",
        "getValue",
        "getValues",
        "setValue",
        "setValues",
        "getResponses",
        "getItemResponses",
    }
)
# What a callback's parameters receive, as paths from the array. CARRY: the accumulator of reduce().
CARRY = "carry"
OPAQUE = "opaque"
CALLBACK_PARAMETERS = {
    **dict.fromkeys(
        ("forEach", "map", "flatMap", "filter", "find", "findLast", "findIndex", "findLastIndex", "some", "every"),
        ((ITEM,), OPAQUE, ()),
    ),
    "sort": ((ITEM,), (ITEM,)),
    "reduce": (CARRY, (ITEM,), OPAQUE, ()),
    "reduceRight": (CARRY, (ITEM,), OPAQUE, ()),
}
# Methods whose first argument is an array of the values they use.
ARRAY_ARGUMENTS = {
    "getRangeList": (ITEM,),
    "setFormulas": (ITEM, ITEM),
    "setFormulasR1C1": (ITEM, ITEM),
    "setValues": (ITEM, ITEM),
}
# Methods that put arguments, from this position on, into the array or Set.
ADDING_METHODS = {"push": 0, "unshift": 0, "add": 0, "fill": 0, "splice": 2}
MEMBERSHIP_METHODS = ("includes", "indexOf", "lastIndexOf", "has")
FUNCTIONS = {
    "function_declaration",
    "function_expression",
    "generator_function",
    "generator_function_declaration",
    "arrow_function",
    "method_definition",
}
BLOCKS = FUNCTIONS | {"catch_clause", "statement_block", "switch_body", "for_statement", "for_in_statement"}
NAMES = {"identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"}
ESCAPE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|[\s\S])")

_PARSER = None


class Exhausted(Exception):
    """Following the values took too many steps; no answer may be assumed."""


class Use(NamedTuple):
    """A value passed as an argument, or compared with the name of a tab (method "getName", no call)."""

    method: str
    receiver: object
    index: int
    call: object = None


class Entry(NamedTuple):
    """One value of a variable: a path into an expression.

    opaque: the value comes from outside; the expression is then the name it is bound to."""

    node: object
    path: tuple = ()
    opaque: bool = False


# --- syntax --------------------------------------------------------------------------------------


def parser():
    global _PARSER
    if _PARSER is None:
        import tree_sitter_javascript
        from tree_sitter import Language, Parser

        _PARSER = Parser(Language(tree_sitter_javascript.language()))
    return _PARSER


def walk(node):
    """Every node, in source order."""
    stack = [node]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))


def text(node) -> str:
    return node.text.decode("utf-8") if node is not None else ""


def unescape(value: str) -> str:
    def replace(match):
        code = match.group(1)
        try:
            if code.startswith("u{"):
                return chr(int(code[2:-1], 16))
            if code[0] in "ux" and len(code) > 1:
                return chr(int(code[1:], 16))
        except ValueError, OverflowError:
            return ""
        if code in ("\n", "\r\n", "\r", "\u2028", "\u2029"):
            return ""
        return {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}.get(code, code)

    return ESCAPE.sub(replace, value)


def elements(node):
    """Comments in the syntax tree do not occupy argument or parameter positions."""
    return [child for child in node.named_children if child.type != "comment"]


def parameters(function):
    single = function.child_by_field_name("parameter")
    several = function.child_by_field_name("parameters")
    return [single] if single else elements(several) if several else []


def returned(function):
    """The expressions a function may return."""
    body = function.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return [body] if body is not None else []
    found, stack = [], [body]
    while stack:
        node = stack.pop()
        if node.type == "return_statement":
            found.extend(elements(node))
        elif node.type not in FUNCTIONS:
            stack.extend(node.children)
    return found


def unwrap(node):
    """The expression inside redundant parentheses."""
    while node is not None and node.type == "parenthesized_expression":
        inner = elements(node)
        if len(inner) != 1:
            break
        node = inner[0]
    return node


def outer_expression(node):
    """Include any redundant parentheses when checking the surrounding syntax."""
    while node.parent is not None and node.parent.type == "parenthesized_expression":
        node = node.parent
    return node


def alternatives(node):
    """The expressions whose value the node takes: A ? B : C, A || B, A ?? B, A && B, or X = B."""
    if node.type == "ternary_expression":
        fields = "consequence", "alternative"
    elif node.type == "assignment_expression":
        fields = ("right",)
    elif node.type == "binary_expression":
        fields = {"||": ("left", "right"), "??": ("left", "right"), "&&": ("right",)}.get(
            text(node.child_by_field_name("operator")), ()
        )
    else:
        return []
    branches = [unwrap(node.child_by_field_name(name)) for name in fields]
    return [branch for branch in branches if not is_empty(branch)]


def is_empty(node):
    return node is None or node.type in ("null", "undefined")


def literal(node):
    """The value of a quoted string or of a template without substitutions, else None."""
    if node is None or node.type not in ("string", "template_string"):
        return None
    if any(child.type == "template_substitution" for child in node.children):
        return None
    return unescape(text(node)[1:-1])


def parts(node):
    """Split a + chain or a template into its pieces in order: text, or an expression."""
    found, stack = [], [node]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            found.append(node)
        elif (value := literal(node)) is not None:
            found.append(value)
        elif node.type == "template_string":
            for child in reversed(node.children):
                if child.type in ("string_fragment", "escape_sequence"):
                    stack.append(unescape(text(child)))
                elif child.type == "template_substitution":
                    inner = elements(child)
                    stack.append(inner[0] if len(inner) == 1 else child)
        elif is_sum(node):
            stack += [node.child_by_field_name("right"), node.child_by_field_name("left")]
        elif (inner := unwrap(node)) is not node:
            stack.append(inner)
        else:
            found.append(node)
    return found


def is_sum(node):
    return node.type == "binary_expression" and text(node.child_by_field_name("operator")) == "+"


def pair_key(pair):
    """The constant property name of a pair, or ITEM for a computed one."""
    key = pair.child_by_field_name("key")
    if key is not None and key.type in ("property_identifier", "number"):
        return text(key)
    if key is not None and key.type == "computed_property_name":
        key = unwrap(elements(key)[0]) if elements(key) else None
    return literal(key)


def property_name(node):
    """The property a member or subscript expression reads, or ITEM when it is computed or an index."""
    if node.type == "member_expression":
        return text(node.child_by_field_name("property"))
    return literal(unwrap(node.child_by_field_name("index")))


def call_parts(call):
    """(method, receiver, arguments): o.name(...), o["name"](...), or name(...) without a receiver."""
    if call is None or call.type != "call_expression":
        return None, None, []
    function, arguments = unwrap(call.child_by_field_name("function")), call.child_by_field_name("arguments")
    args = elements(arguments) if arguments is not None and arguments.type == "arguments" else []
    if function is not None and function.type in ("member_expression", "subscript_expression"):
        return property_name(function), function.child_by_field_name("object"), args
    if function is not None and function.type == "identifier":
        return text(function), None, args
    return None, None, args


def targets(pattern, path=(), default=None):
    """Yield (name node, path into the assigned value, default expression) for each name a pattern binds."""
    pattern = unwrap(pattern)
    if pattern is None:
        return
    if pattern.type in NAMES:
        if pattern.type == "shorthand_property_identifier_pattern":
            path += (text(pattern),)
        yield pattern, path, default
    elif pattern.type in ("assignment_pattern", "object_assignment_pattern"):
        yield from targets(pattern.child_by_field_name("left"), path, pattern.child_by_field_name("right"))
    elif pattern.type == "pair_pattern":
        yield from targets(pattern.child_by_field_name("value"), (*path, pair_key(pattern)))
    elif pattern.type in ("object_pattern", "rest_pattern"):
        for child in elements(pattern):
            yield from targets(child, path)
    elif pattern.type == "array_pattern":
        for child in elements(pattern):
            yield from targets(child, path if child.type == "rest_pattern" else (*path, ITEM))


# --- names and values ----------------------------------------------------------------------------


class Project:
    """The variables of one Apps Script project and the values they may hold.

    trees: the script files, and any other code that runs with their global scope. include() adds a
    tree that sees the global scope but does not change it, such as the script of an HTML page.
    """

    def __init__(self, trees=()):
        self.scopes = {}  # identifier -> the scope it is written in
        self.outer = {}  # scope -> the scope around it; the root of a tree has None
        self.entries = {}  # variable -> [Entry]. A variable is (scope or None for global, name).
        self.members = defaultdict(list)  # variable -> [(path, Entry)]: values assigned to its properties
        self.names = defaultdict(set)  # (root, name) -> the variables of that name in one tree
        self.flows = defaultdict(dict)  # literal or (variable, path) -> {key: (Use or (variable, path), joined)}
        self.visits = 0
        roots = [tree.root_node for tree in trees]
        self._shared = set(roots)
        self._results = {}
        self._active = set()
        self._uses = {}
        self._formulas = {}
        self._read(roots)

    def _spend(self):
        self.visits += 1
        if self.visits > MAX_VISITS:
            raise Exhausted

    def include(self, root):
        if root not in self.outer:
            self._read([root])

    def _read(self, roots):
        values = []  # (Entry, target): what _follow() has to trace
        # An assignment may precede the declaration, also in another file.
        for assignments, added in [self._declare(root, values) for root in roots]:
            self._assign(assignments, values)
            for container, value, path in added:
                spread = value.type == "spread_element"
                self._put(container, path, Entry(elements(value)[0], (ITEM,)) if spread else Entry(value), values)
        for entry, target in values:
            if not entry.opaque:
                self._flow(entry.node, entry.path, target)
        for root in roots:
            self._follow(root)

    # Which variable
    def variable(self, node):
        """The variable an identifier refers to. One without an entry is not defined in the project."""
        return self._find(self.scopes[node], text(node))

    def _find(self, scope, name):
        while self.outer[scope] is not None:
            if (scope, name) in self.entries:
                return scope, name
            scope = self.outer[scope]
        return self._global(scope, name)

    def _global(self, root, name):
        return (None if root in self._shared or (None, name) in self.entries else root), name

    def _function(self, scope):
        while self.outer[scope] is not None and scope.type not in FUNCTIONS:
            scope = self.outer[scope]
        return scope

    def reference(self, node):
        """(variable, path) for NAME, NAME.KEY, NAME["KEY"], NAME[0].KEY, ..., else None."""
        path = ()
        while (node := unwrap(node)) is not None:
            if node.type in NAMES:
                return self.variable(node), path
            if node.type not in ("member_expression", "subscript_expression"):
                break
            path = (property_name(node), *path)
            node = node.child_by_field_name("object")
        return None

    # Reading a tree
    def _declare(self, root, values):
        """Record the scopes and declarations of a tree; return its assignments for _assign()."""
        assignments, added, stack = [], [], [(root, None)]
        while stack:
            node, scope = stack.pop()
            around = scope
            if scope is None or node.type in BLOCKS:
                self.outer[node] = scope
                scope = node
            if node.type in NAMES:
                self.scopes[node] = scope
            elif node.type == "variable_declarator":
                kind = text(node.parent.child_by_field_name("kind")) or "var"
                owner = self._function(scope) if kind == "var" else scope
                self._bind(values, root, owner, node.child_by_field_name("name"), node.child_by_field_name("value"))
            elif node.type == "for_in_statement":
                left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
                looped = text(node.child_by_field_name("operator")) == "of"
                kind = text(node.child_by_field_name("kind"))
                if kind:
                    owner = self._function(scope) if kind == "var" else scope
                    self._bind(values, root, owner, left, right, (ITEM,), opaque=not looped)
                else:
                    assignments.append((left, right, (ITEM,), not looped))
            elif node.type == "catch_clause":
                self._bind(values, root, node, node.child_by_field_name("parameter"), opaque=True)
            elif node.type in ("assignment_expression", "augmented_assignment_expression"):
                operator = text(node.child_by_field_name("operator")) or "="
                known = operator in ("=", "||=", "&&=", "??=")
                assignments.append((node.child_by_field_name("left"), node.child_by_field_name("right"), (), not known))
            elif node.type == "call_expression":
                method, receiver, args = call_parts(node)
                if method in ADDING_METHODS and receiver is not None:
                    added.extend((receiver, value, (ITEM,)) for value in args[ADDING_METHODS[method] :])
                elif method == "assign" and text(receiver) == "Object":
                    added.extend((args[0], value, ()) for value in args[1:])
            elif node.type in FUNCTIONS:
                self._parameters(values, root, node)
            if node.type in ("function_declaration", "generator_function_declaration"):
                self._bind(values, root, self._function(around or node), node.child_by_field_name("name"), node)
            elif node.type in ("function_expression", "generator_function", "class_declaration"):
                self._bind(values, root, scope, node.child_by_field_name("name"), node)
            stack.extend((child, scope) for child in reversed(node.children))
        return assignments, added

    def _parameters(self, values, root, function):
        parent = outer_expression(function).parent
        method, receiver, args = call_parts(parent.parent if parent and parent.type == "arguments" else None)
        callback = receiver is not None and args and unwrap(args[0]) == function
        known = CALLBACK_PARAMETERS.get(method, ()) if callback else ()
        for index, parameter in enumerate(parameters(function)):
            path = known[index] if index < len(known) and parameter.type != "rest_pattern" else OPAQUE
            if path == OPAQUE:
                self._bind(values, root, function, parameter, opaque=True)
            elif path == CARRY:
                # The initial value or, without one, the first element; then whatever the callback returns.
                first = (args[1], ()) if len(args) > 1 else (receiver, (ITEM,))
                self._bind(values, root, function, parameter, *first)
                for value in returned(function):
                    self._bind(values, root, function, parameter, value)
            else:
                self._bind(values, root, function, parameter, receiver, path)

    def _bind(self, values, root, scope, pattern, value=None, path=(), *, opaque=False):
        for name, steps, default in targets(pattern, path):
            if scope == root:
                variable = self._global(root, text(name))
                if variable[0] is None and root not in self._shared:
                    continue  # see _changeable()
            else:
                variable = scope, text(name)
            self._add(values, root, variable, name, value, steps, default, opaque)

    def _add(self, values, root, variable, name, value, path, default, opaque):
        self.names[root, variable[1]].add(variable)
        added = [Entry(name, path, True)] if opaque else [] if is_empty(value) else [Entry(value, path)]
        if not is_empty(default):
            added.append(Entry(default))
        self.entries.setdefault(variable, []).extend(added)
        values.extend((entry, (variable, ())) for entry in added)

    def _assign(self, assignments, values):
        for left, value, path, opaque in assignments:
            left = unwrap(left)
            if left is None:
                continue
            if left.type in ("member_expression", "subscript_expression"):
                if not is_empty(value):
                    self._put(left, (), Entry(left, (), True) if opaque else Entry(value, path), values)
                continue
            for name, steps, default in targets(left, path):
                variable = self.variable(name)
                if self._changeable(name, variable):
                    self._add(values, self._root(name), variable, name, value, steps, default, opaque)

    def _put(self, container, path, entry, values):
        """The entry becomes a value of the property, element or container an expression names."""
        found = self.reference(container)
        if found and self._changeable(container, found[0]):
            variable, steps = found
            self.members[variable].append((steps + path, entry))
            values.append((entry, (variable, steps + path)))

    def _root(self, node):
        node = self.scopes.get(node, node)
        while (around := self.outer.get(node) or node.parent) is not None:
            node = around
        return node

    def _changeable(self, node, variable):
        """A page cannot change what a global of the project holds."""
        return variable[0] is not None or self._root(node) in self._shared

    # What an expression may be
    def _step(self, node, path):
        """The expressions a value comes from, as (node, path), or None when the node itself is the source."""
        if len(path) > MAX_PATH:
            return None
        if node.type == "parenthesized_expression":
            inner = unwrap(node)
            return [(inner, path)] if inner is not node else None
        if node.type == "await_expression":
            return [(child, path) for child in elements(node)]
        if branches := alternatives(node):
            return [(branch, path) for branch in branches]
        if node.type in ("member_expression", "subscript_expression"):
            return [(node.child_by_field_name("object"), (property_name(node), *path))]
        if not path:
            return None
        step, rest = path[0], path[1:]
        if node.type == "object":
            found = []
            for child in elements(node):
                if child.type == "spread_element":
                    found.extend((inner, path) for inner in elements(child))
                elif child.type == "shorthand_property_identifier":
                    if step in (ITEM, text(child)):
                        found.append((child, rest))
                elif child.type == "pair":
                    key = pair_key(child)
                    if ITEM in (step, key) or step == key:
                        found.append((child.child_by_field_name("value"), rest))
            return found
        if step is not ITEM:
            return None
        if node.type == "array":
            return [
                (inner, path) if child.type == "spread_element" else (child, rest)
                for child in elements(node)
                for inner in (elements(child) if child.type == "spread_element" else [child])
            ]
        if node.type == "new_expression" and text(node.child_by_field_name("constructor")) == "Set":
            arguments = node.child_by_field_name("arguments")
            return [(child, path) for child in elements(arguments)[:1]] if arguments is not None else []
        method, receiver, args = call_parts(node)
        if receiver is not None and method in SAME_ITEMS:
            return [(receiver, path)]
        if receiver is not None and method == "map" and args and (function := unwrap(args[0])).type in FUNCTIONS:
            return [(value, rest) for value in returned(function)]
        return None

    def _collect(self, kind, start, seen=None):
        """The answers of kind (a method taking a source) over every value the start may have.

        With seen, the question is about one variable: the variables it depends on are followed here,
        each once, so variables defined through each other add nothing of their own."""
        results, pending = set(), list(start)
        while pending:
            node, path, opaque = pending.pop()
            self._spend()
            if not opaque and node.type in NAMES:
                variable = self.variable(node)
                key = variable, path
                if (kind, key) in self._results or (seen is None and variable in self.entries):
                    results |= self._variable(kind, key)
                    continue
                if seen is not None:
                    if key in seen:
                        continue
                    seen.add(key)
                pending.extend(self._values(variable, path))
                if variable in self.entries:
                    continue
            elif not opaque and (following := self._step(node, path)) is not None:
                pending.extend(Entry(*item) for item in following)
                continue
            answer = kind(self, node, path, opaque)
            if isinstance(answer, list):
                pending.extend(answer)
            else:
                results.add(answer)
        return results

    def _variable(self, kind, key):
        if (kind, key) not in self._results:
            if (kind, key) in self._active:
                return set()  # x = x + "a": no definite value
            self._active.add((kind, key))
            try:
                self._results[kind, key] = self._collect(kind, self._values(*key), {key})
            finally:
                self._active.discard((kind, key))
        return self._results[kind, key]

    def _values(self, variable, path):
        """What a path into a variable may hold: from its own values, or assigned to that property."""
        if len(path) > MAX_PATH:
            return [Entry(self.entries[variable][0].node, path, True)] if self.entries.get(variable) else []
        found = [Entry(node, steps + path, opaque) for node, steps, opaque in self.entries.get(variable, ())]
        for steps, (node, inner, opaque) in self.members.get(variable, ()):
            if len(steps) <= len(path) and all(ITEM in pair or pair[0] == pair[1] for pair in zip(steps, path)):
                found.append(Entry(node, inner + path[len(steps) :], opaque))
        return found

    @staticmethod
    def single(results):
        return next(iter(results)) if len(results) == 1 else None

    def _string(self, node, path, opaque):
        if opaque or path:
            return None
        value = literal(node)
        if value is None and (is_sum(node) or node.type == "template_string"):
            found, size = [], 0
            for part in parts(node):
                part = part if isinstance(part, str) else self.string(part)
                size += len(part) if part is not None else 0
                if part is None or size > MAX_STRING:
                    return None
                found.append(part)
            self.visits += size // 16
            return "".join(found)
        return value

    def string(self, node):
        """The constant string an expression always evaluates to, or None."""
        return self.single(self._collect(Project._string, [Entry(node)])) if node is not None else None

    def constant(self, variable, path):
        return self.single(self._variable(Project._string, (variable, path)))

    def _app(self, node, path, opaque):
        return text(node) if not opaque and not path and node.type in NAMES and text(node) in APPS else None

    def app(self, node):
        """SpreadsheetApp or FormApp when the expression is that service itself, not a name redefined."""
        return self.single(self._collect(Project._app, [Entry(node)])) if node is not None else None

    def _origin(self, node, path, opaque):
        if opaque:
            return ("event", None, path[0], None) if len(path) == 1 and is_event(node, path[0]) else None
        method, receiver, args = call_parts(node)
        if receiver is None or any(step is not ITEM for step in path):
            return None
        app = self.app(receiver)
        if app and method in OPEN_METHODS:
            return "open", app, method, self.string(args[0]) if args else None
        if app and method in ACTIVE_METHODS[app]:
            return "active", app, method, None
        if method in ("copyTo", "setActiveSheet") and args:  # the destination, or the sheet itself
            return [Entry(args[0])]
        return [Entry(receiver)] if method in CHAIN_METHODS and not app else None

    def origins(self, node):
        """Where the spreadsheet or form an expression belongs to comes from.

        A set of ("open", service, method, the constant argument or None), ("active", service, method, None),
        ("event", None, "source" or "range", None), or None for a value that cannot be followed."""
        return self._collect(Project._origin, [Entry(node)]) if node is not None else set()

    def _sheet(self, node, path, opaque):
        if opaque:
            # Unknown, such as a parameter: judge by every variable of that name in the file.
            root = self._root(node)
            return [
                entry
                for variable in self.names[root, text(node)]
                for entry in self.entries[variable]
                if not entry.opaque
            ]
        method, receiver, _ = call_parts(node)
        if receiver is None or path not in ((), (ITEM,)):
            return False
        if path:
            return method == "getSheets"
        if method in ONE_ITEM:
            return [Entry(receiver, (ITEM,))]
        if method in SAME_SHEET:
            return [Entry(receiver)]
        return method in SHEET_PRODUCERS or method == "copyTo"  # Sheet.copyTo(book); Range.copyTo returns nothing

    def is_sheet(self, node):
        """A sheet rather than something else with a name: a variable counts when it may hold one."""
        return node is not None and True in self._collect(Project._sheet, [Entry(node)])

    def _title(self, node, path, opaque):
        method, receiver, args = call_parts(node) if not opaque and not path else (None, None, None)
        if receiver is None or args:
            return None
        # Only a sheet and a spreadsheet (its active sheet) have getSheetName; files and forms have getName.
        return receiver if method == "getSheetName" or (method == "getName" and self.is_sheet(receiver)) else None

    # Where a value is used
    def _follow(self, root):
        """Record which arguments and comparisons of a tree its values reach."""
        for node in walk(root):
            if node.type == "call_expression":
                method, receiver, args = call_parts(node)
                for index, argument in enumerate(args) if method else ():
                    path = ARRAY_ARGUMENTS.get(method, ()) if index == 0 else ()
                    self._flow(argument, path, Use(method, receiver, index, node))
            sides = compared(node)
            for index, (side, path) in enumerate(sides):
                others = sides[:index] + sides[index + 1 :]
                for sheet in self._collect(Project._title, [Entry(side, path)]) - {None}:
                    for other, steps in others:
                        self._flow(other, steps, Use("getName", sheet, 0))

    def _record(self, source, target, joined):
        # The same assignment written many times leads to the same place.
        self.flows[source].setdefault((target, joined is None, self.is_formula(joined)), (target, joined))

    def is_formula(self, joined):
        """A joined text with a piece that starts a formula."""
        if joined is not None and joined not in self._formulas:
            self._formulas[joined] = any(isinstance(part, str) and part.startswith("=") for part in parts(joined))
        return joined is not None and self._formulas[joined]

    def _flow(self, node, path, target):
        pending = [(node, path, target, None)]
        while pending:
            node, path, target, joined = pending.pop()
            self._spend()
            if node.type in NAMES:
                self._record((self.variable(node), path), target, joined)
                continue
            method, receiver, _ = call_parts(node)
            if (following := self._step(node, path)) is not None:
                pending.extend((*item, target, joined) for item in following)
            elif method in ONE_ITEM and receiver is not None:
                pending.append((receiver, (ITEM, *path), target, joined))
            elif method in SAME_ITEMS and receiver is not None and not path:
                # As an argument it is a string: NAME.slice(0, 3) is only part of the name.
                pending.append((receiver, path, target, joined or (node if isinstance(target, Use) else None)))
            elif literal(node) is not None:
                self._record(node, target, node if path else joined)
            elif path:
                continue
            elif is_sum(node) or node.type == "template_string":
                joined = joined or node
                if node.type == "template_string":
                    self._record(node, target, joined)
                    inner = [
                        part
                        for child in node.children
                        if child.type == "template_substitution"
                        for part in elements(child)
                    ]
                else:
                    inner = [node.child_by_field_name("left"), node.child_by_field_name("right")]
                pending.extend((part, (), target, joined) for part in inner)
            elif not isinstance(target, Use) and len(target[1]) < MAX_PATH:
                variable, steps = target
                if node.type == "object":
                    for child in elements(node):
                        if child.type == "pair":
                            to = variable, (*steps, pair_key(child))
                            pending.append((child.child_by_field_name("value"), (), to, joined))
                        elif child.type == "shorthand_property_identifier":
                            pending.append((child, (), (variable, (*steps, text(child))), joined))
                        elif child.type == "spread_element":
                            pending.extend((inner, (), target, joined) for inner in elements(child))
                elif node.type == "array":
                    for child in elements(node):
                        if child.type == "spread_element":
                            pending.extend((inner, (), target, joined) for inner in elements(child))
                        else:
                            pending.append((child, (), (variable, (*steps, ITEM)), joined))
                elif node.type == "new_expression" and node.child_by_field_name("arguments") is not None:
                    if text(node.child_by_field_name("constructor")) == "Set":
                        inner = elements(node.child_by_field_name("arguments"))[:1]
                        pending.extend((part, (), target, joined) for part in inner)

    def uses(self, node):
        """[(Use, joined, names)]: every use a literal reaches, directly or through variables.

        joined: the concatenation or template that holds the literal on the way, or None.
        names: the (variable, path) pairs it passes through."""
        if node in self._uses:
            return self._uses[node]
        found, seen = [], set()
        pending = [(target, (), joined, ()) for target, joined in self.flows.get(node, {}).values()]
        while pending:
            target, rest, joined, names = pending.pop()
            self._spend()
            if isinstance(target, Use):
                if not rest:
                    found.append((target, joined, names))
                continue
            variable, path = target[0], target[1] + rest
            state = variable, path, joined is None, self.is_formula(joined)
            if len(path) > MAX_PATH or state in seen:
                continue
            seen.add(state)
            names += ((variable, path),)
            for length in range(len(path) + 1):
                # CONFIG[key] may read any property.
                for steps in set(product(*({step, ITEM} for step in path[:length]))):
                    for following, part in self.flows.get((variable, steps), {}).values():
                        part = part if joined is None or self.is_formula(part) else joined
                        pending.append((following, path[length:], part, names))
        self._uses[node] = found
        return found


def is_event(name, prop):
    """e.source and e.range in a function that a trigger can call; an inline callback gets something else."""
    if prop not in ("source", "range") or text(name) not in ("e", "event"):
        return False
    function = name.parent
    while function is not None and function.type not in FUNCTIONS:
        function = function.parent
    return (
        function is not None
        and next((found for found, _, _ in targets(next(iter(parameters(function)), None))), None) == name
        and getattr(outer_expression(function).parent, "type", None) != "arguments"
    )


def compared(node):
    """[(expression, path)] whose values the node compares: ===, a switch case, LIST.includes(...)."""
    if node.type == "binary_expression" and text(node.child_by_field_name("operator")) in ("===", "==", "!==", "!="):
        return [(node.child_by_field_name("left"), ()), (node.child_by_field_name("right"), ())]
    if node.type == "switch_case":
        value, switch = node.child_by_field_name("value"), node.parent.parent if node.parent else None
        subject = switch.child_by_field_name("value") if switch is not None else None
        return [(subject, ()), (value, ())] if subject is not None and value is not None else []
    method, receiver, args = call_parts(node)
    if method in MEMBERSHIP_METHODS and receiver is not None and args:
        return [(receiver, (ITEM,)), (args[0], ())]
    return []
