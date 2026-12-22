"""What the names in an Apps Script project stand for, read from its syntax trees.

Pure and shared: the disclosure rules (gas_redact) and the inventory's reference extraction
(spsheet_auto.inventory_links) both ask this module which variable an identifier is, what it may
hold, and which spreadsheet or form an expression belongs to. Neither resolves names on its own.

All script files of a project share one global scope; every other scope is a block of one file.
The order of statements is ignored: a variable may hold any value assigned to it anywhere, so an
answer is definite only when every one of those values gives the same one.

A value inside a container is addressed by a path of steps: a property name, or ITEM for some
element of an array. The variable CONFIG and the path ("SHEETS", ITEM) address CONFIG.SHEETS[0].

What cannot be followed is never dropped. A definite answer (string, origins) becomes unknown, and
a literal inside an expression this module does not understand counts as used wherever the result
is used: the path then ends in DEEP, and the use is marked as joined.
"""

from __future__ import annotations

import re
from collections import defaultdict
from itertools import product
from typing import NamedTuple

ITEM = None  # The step to some element of an array, or to a property whose name is computed.
KEY = "\0key"  # The step to the property names of an object themselves.
CALL = "\0call"  # The step to what a function returns.
DEEP = "\0deep"  # Only the last step: this value or anything inside it.
MAX_PATH = 5  # A longer path ends in DEEP.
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
SAME_ITEMS = {"filter", "slice", "sort", "reverse", "toSorted", "toReversed"}
ONE_ITEM = {"find", "findLast", "at", "pop", "shift"}
# Other standard methods whose result may hold the items of the receiver or of the arguments.
HOLDERS = {
    *("values", "entries", "concat", "flat", "flatMap", "map", "splice", "toSpliced", "with", "fill"),
    *("from", "of", "assign", "fromEntries", "get", "next", "all"),
}
# Services whose methods turn their arguments into the result.
CONVERTERS = {"Object", "Array", "String", "JSON", "Utilities"}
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
    "setProperties": (ITEM,),
    "setFormulas": (ITEM, ITEM),
    "setFormulasR1C1": (ITEM, ITEM),
    "setValues": (ITEM, ITEM),
}
# Methods that put arguments, from this position on, into the array or Set.
ADDING_METHODS = {"push": 0, "unshift": 0, "add": 0, "set": 0, "fill": 0, "splice": 2}
# Methods that look for the first argument in the receiver, or the other way around.
MATCHING_METHODS = {
    *("includes", "indexOf", "lastIndexOf", "has", "get", "hasOwnProperty"),
    *("startsWith", "endsWith", "localeCompare", "match", "matchAll", "search", "replace", "replaceAll", "split"),
    *("test", "exec"),
}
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
MEMBERS = {"member_expression", "subscript_expression"}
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
    """Yield (name or property, path into the assigned value, default expression) for each target of a pattern."""
    pattern = unwrap(pattern)
    if pattern is None:
        return
    if pattern.type in NAMES or pattern.type in MEMBERS:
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


def clip(path):
    """The path itself, or a shorter one that ends in DEEP and covers it."""
    if DEEP in path:
        path = path[: path.index(DEEP) + 1]
    return path if len(path) <= MAX_PATH else (*path[: MAX_PATH - 1], DEEP)


def beyond(steps, path):
    """What is left of a path after the steps, or None when the steps lead to another place."""
    loose, inexact = steps[-1:] == (DEEP,), path[-1:] == (DEEP,)
    first, second = steps[:-1] if loose else steps, path[:-1] if inexact else path
    for one, other in zip(first, second):
        if one != other and (ITEM not in (one, other) or {one, other} & {KEY, CALL}):
            return None
    if KEY in second[len(first) :] + first[len(second) :] and (loose or inexact):
        return None  # the names of properties are not values inside the object
    if len(second) < len(first):
        return (DEEP,) if inexact else None
    return (DEEP,) if loose else path[len(first) :]


def components(node):
    """The expressions that the result of an operation this module does not follow may be made from."""
    if node.type == "call_expression":
        _, receiver, args = call_parts(node)
        arguments = node.child_by_field_name("arguments")
        tagged = [arguments] if arguments is not None and arguments.type == "template_string" else []
        return [*([receiver] if receiver is not None else []), *args, *tagged]
    if node.type == "new_expression":
        arguments = node.child_by_field_name("arguments")
        return elements(arguments) if arguments is not None else []
    if node.type == "augmented_assignment_expression":
        return [node.child_by_field_name("left"), node.child_by_field_name("right")]
    if is_sum(node) or node.type == "template_string":
        return [part for part in parts(node) if not isinstance(part, str)]
    return elements(node) if node.type == "yield_expression" else []


# --- names and values ----------------------------------------------------------------------------


class Project:
    """The variables of one Apps Script project and the values they may hold.

    trees: the script files, and any other code that runs with their global scope. include() adds a
    tree that sees the global scope but does not change it, such as the script of an HTML page.
    """

    consumers = frozenset()  # the methods whose arguments uses() reports; "getName" for compared tab names

    def __init__(self, trees=()):
        self.scopes = {}  # identifier -> the scope it is written in
        self.outer = {}  # scope -> the scope around it; the root of a tree has None
        self.entries = {}  # variable -> [Entry]. A variable is (scope or None for global, name).
        self.members = defaultdict(list)  # variable -> [(path, Entry)]: values assigned to its properties
        self.names = defaultdict(set)  # (root, name) -> the variables of that name in one tree
        self.flows = defaultdict(dict)  # literal or (variable, path) -> {key: (Use or (variable, path), joined)}
        self.reads = defaultdict(set)  # variable -> the paths of it that flow somewhere
        self.visits = 0
        roots = [tree.root_node for tree in trees]
        self._shared = set(roots)
        self._results = {}
        self._active = set()
        self._uses = {}
        self._formulas = {}
        self._objects = {}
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
        calls, writes = [], []
        # An assignment may precede the declaration, also in another file.
        for assignments in [self._declare(root, values, calls, writes) for root in roots]:
            self._assign(assignments, values, writes)
        self._connect(calls, writes, values)
        if not self.consumers:
            return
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
            if node.type not in MEMBERS:
                break
            path = (property_name(node), *path)
            node = node.child_by_field_name("object")
        return None

    # Reading a tree
    def _declare(self, root, values, calls, writes):
        """Record the scopes and declarations of a tree; return its assignments for _assign()."""
        assignments, stack = [], [(root, None)]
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
                step = ITEM if text(node.child_by_field_name("operator")) == "of" else KEY
                kind = text(node.child_by_field_name("kind"))
                if kind:
                    owner = self._function(scope) if kind == "var" else scope
                    self._bind(values, root, owner, left, right, (step,))
                else:
                    assignments.append((left, right, (step,)))
            elif node.type == "catch_clause":
                self._bind(values, root, node, node.child_by_field_name("parameter"), opaque=True)
            elif node.type in ("assignment_expression", "augmented_assignment_expression"):
                operator = text(node.child_by_field_name("operator")) or "="
                # After another operator, such as +=, the value is the whole expression.
                value = node.child_by_field_name("right") if operator in ("=", "||=", "&&=", "??=") else node
                assignments.append((node.child_by_field_name("left"), value, ()))
            elif node.type == "call_expression":
                calls.append(node)
                method, receiver, args = call_parts(node)
                if method in ADDING_METHODS and receiver is not None:
                    writes.extend((receiver, (ITEM,), Entry(value)) for value in args[ADDING_METHODS[method] :])
                elif method == "assign" and text(receiver) == "Object":
                    writes.extend((args[0], (), Entry(value)) for value in args[1:])
                elif method == "defineProperty" and len(args) > 2:
                    writes.append((args[0], (literal(args[1]),), Entry(args[2], ("value",))))
            elif node.type in FUNCTIONS:
                self._parameters(values, root, node)
            if node.type in ("function_declaration", "generator_function_declaration"):
                self._bind(values, root, self._function(around or node), node.child_by_field_name("name"), node)
            elif node.type in ("function_expression", "generator_function", "class_declaration"):
                self._bind(values, root, scope, node.child_by_field_name("name"), node)
            stack.extend((child, scope) for child in reversed(node.children))
        return assignments

    def _parameters(self, values, root, function):
        """What the parameters receive: known for a function written inside the call that runs it."""
        parent = outer_expression(function).parent
        call = parent.parent if parent and parent.type == "arguments" else None
        _, receiver, args = call_parts(call)
        inline = receiver is not None and args and unwrap(args[0]) == function
        given = self._given(call, function) if inline else {}
        for index, parameter in enumerate(parameters(function)):
            sources = given.get(index, ()) if parameter.type != "rest_pattern" else ()
            for source in sources:
                self._bind(values, root, function, parameter, *source)
            if not sources:
                self._bind(values, root, function, parameter, opaque=True)

    @staticmethod
    def _given(call, function):
        """{position: [(expression, path)]} for the function that is the first argument of an array method."""
        method, receiver, args = call_parts(call)
        given = {}
        for index, path in enumerate(CALLBACK_PARAMETERS.get(method, ())):
            if path == CARRY:
                # The initial value or, without one, the first element; then whatever the callback returns.
                first = (args[1], ()) if len(args) > 1 else (receiver, (ITEM,))
                given[index] = [first, *((value, ()) for value in returned(function))]
            elif path != OPAQUE:
                given[index] = [(receiver, path)]
        return given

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

    def _assign(self, assignments, values, writes):
        for left, value, path in assignments:
            for name, steps, default in targets(left, path):
                if name.type in MEMBERS:
                    holder, index = name.child_by_field_name("object"), name.child_by_field_name("index")
                    for entry in (Entry(value, steps), Entry(default)):
                        if not is_empty(entry.node):
                            writes.append((holder, (property_name(name),), entry))
                    if index is not None and index.type != "number":
                        writes.append((holder, (KEY,), Entry(index)))
                    continue
                variable = self.variable(name)
                if self._changeable(name, variable):
                    self._add(values, self._root(name), variable, name, value, steps, default, False)

    def _connect(self, calls, writes, values):
        """Give parameters what the calls pass, and a changed container the change under all its names.

        Either may reveal another function or another name, so repeat until nothing is added."""
        done, grown = set(), True
        while grown:
            grown = False
            self._results.clear()
            for call in calls:
                for function, parameter, entry, steps in self._passed(call):
                    if (function, parameter, entry) not in done:
                        done.add((function, parameter, entry))
                        grown = True
                        self._pass(values, function, parameter, entry, steps)
            for holder, steps, entry in writes:
                for variable, path in self._places(holder):
                    place = variable, clip(path + steps)
                    if (place, entry) not in done and self._changeable(holder, variable):
                        done.add((place, entry))
                        grown = True
                        self.members[variable].append((place[1], entry))
                        values.append((entry, place))
        self._results.clear()

    def _passed(self, call):
        """(function, parameter, Entry, steps) for each value a call gives to a function of the project."""
        method, receiver, args = call_parts(call)
        for function in self._functions(unwrap(call.child_by_field_name("function"))) - {None}:
            if self._root(function) in self._shared and self._root(call) not in self._shared:
                continue
            several = parameters(function)
            for index, parameter in enumerate(several):
                rest = parameter.type == "rest_pattern"
                spread = next((i for i, arg in enumerate(args) if arg.type == "spread_element"), len(args))
                # From a spread on, any argument may arrive at any later position.
                for position, arg in enumerate(args):
                    if position == index or (rest and position > index) or (position >= spread and index >= spread):
                        yield function, parameter, Entry(arg), (ITEM,) if rest else ()
        if method in CALLBACK_PARAMETERS and receiver is not None and args and unwrap(args[0]).type not in FUNCTIONS:
            for function in self._functions(unwrap(args[0])) - {None}:
                given = self._given(call, function)
                for index, parameter in enumerate(parameters(function)):
                    for source in given.get(index, ()):
                        yield function, parameter, Entry(*source), ()

    def _pass(self, values, function, parameter, entry, steps):
        if not steps:
            self._bind(values, self._root(function), function, parameter, entry.node, entry.path)
            return
        for name, path, _ in targets(parameter):
            variable = function, text(name)
            self.members[variable].append((path + steps, entry))
            values.append((entry, (variable, path + steps)))

    def _places(self, holder):
        """Every (variable, path) by which the container an expression evaluates to can be reached."""
        found, pending = set(), [Entry(holder)]
        while pending:
            node, path, opaque = pending.pop()
            self._spend()
            if opaque:
                continue
            if node.type in NAMES:
                place = self.variable(node), path
                if place not in found:
                    found.add(place)
                    pending.extend(self._values(*place))
            elif (following := self._step(node, path)) is not None:
                pending.extend(Entry(*item) for item in following)
            elif node.type == "call_expression":
                method, receiver, args = call_parts(node)
                if method == "assign" and args:
                    pending.append(Entry(args[0], path))
                elif method in ("sort", "reverse") and receiver is not None:
                    pending.append(Entry(receiver, path))
                elif method not in CHAIN_METHODS and (path or method in ("get", "next") or method not in HOLDERS):
                    pending.extend(Entry(part, (DEEP,)) for part in components(node))
            elif node.type == "new_expression" and path:  # the container is new, what it holds is not
                pending.extend(Entry(part, (DEEP,)) for part in components(node))
        return found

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
        if node.type == "parenthesized_expression":
            inner = unwrap(node)
            return [(inner, path)] if inner is not node else None
        if node.type == "await_expression":
            return [(child, path) for child in elements(node)]
        if node.type == "sequence_expression":
            return [(elements(node)[-1], path)]
        if node.type == "spread_element":
            return [(child, clip((ITEM, *path))) for child in elements(node)]
        if branches := alternatives(node):
            return [(branch, path) for branch in branches]
        if node.type in MEMBERS:
            return [(node.child_by_field_name("object"), clip((property_name(node), *path)))]
        if node.type == "call_expression":
            return self._result(node, path)
        if not path:
            return None
        step, rest = path[0], path if path[0] == DEEP else path[1:]
        if node.type in FUNCTIONS:
            return [(value, rest) for value in returned(node)] if step in (CALL, DEEP) else None
        if node.type == "object":
            return self._property(node, step, rest, path)
        if step not in (ITEM, DEEP) and not step.isdigit():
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
        return None

    def _members(self, node, step):
        """The children of an object that a step may lead to. Indexed: a large settings object is read key by key."""
        if node not in self._objects:
            children, named, loose = elements(node), defaultdict(list), []
            for child in children:
                key = ITEM
                if child.type == "shorthand_property_identifier":
                    key = text(child)
                elif child.type == "pair":
                    key = pair_key(child)
                elif child.type == "method_definition":
                    key = text(child.child_by_field_name("name"))
                (loose if key is ITEM else named[key]).append(child)
            self._objects[node] = children, named, loose
        children, named, loose = self._objects[node]
        return children if step in (ITEM, DEEP, KEY) else [*named.get(step, ()), *loose]

    def _property(self, node, step, rest, path):
        found = []
        for child in self._members(node, step):
            if child.type == "spread_element":
                found.extend((inner, path) for inner in elements(child))
            elif child.type == "shorthand_property_identifier":
                if step in (ITEM, DEEP, text(child)):
                    found.append((child, rest))
            elif child.type == "pair" and step == KEY:
                key = child.child_by_field_name("key")
                found.append((elements(key)[0] if key.type == "computed_property_name" else key, rest))
            elif child.type in ("pair", "method_definition"):
                method = child.type == "method_definition"
                key = text(child.child_by_field_name("name")) if method else pair_key(child)
                if step in (ITEM, DEEP, key) or (key is ITEM and step != CALL):
                    found.append((child if method else child.child_by_field_name("value"), rest))
        return found

    def _result(self, node, path):
        """_step() for a call: of a function of the project, or of a standard method that passes items on."""
        method, receiver, args = call_parts(node)
        function = unwrap(node.child_by_field_name("function"))
        if self._functions(function) - {None}:
            return [(function, clip((CALL, *path)))]
        if receiver is None:
            return None
        if method in ONE_ITEM:
            return [(receiver, clip((ITEM, *path)))]
        if method in ("reduce", "reduceRight") and args and (functions := self._functions(unwrap(args[0])) - {None}):
            first = (args[1], path) if len(args) > 1 else (receiver, clip((ITEM, *path)))
            return [first, *((value, path) for function in functions for value in returned(function))]
        static = text(receiver) in ("Object", "Array")
        if static and method in ("freeze", "seal") and args:
            return [(args[0], path)]
        if not path or path[0] not in (ITEM, DEEP) or (static and not args):
            return None
        source, rest = args[0] if static else receiver, path if path[0] == DEEP else path[1:]
        if method == "keys" and static:
            return [(source, (KEY,))]
        if method == "entries":
            if rest and rest[0] is ITEM:
                keys = [(source, (KEY,))] if static and len(rest) == 1 else []
                return [(source, (ITEM, *rest[1:])), *keys]
            return [(source, (DEEP,)), *([(source, (KEY,))] if static else [])]
        if method in SAME_ITEMS or method == "values" or (static and method == "from" and len(args) == 1):
            return [(source, path)]
        if method == "concat":
            return [(receiver, path)] + [
                item for arg in args for item in ([(arg, path)] + ([(arg, rest)] if arg.type != "array" else []))
            ]
        if method in ("map", "flatMap") and args and (functions := self._functions(unwrap(args[0])) - {None}):
            inner = rest if method == "map" else path
            return [(value, inner) for function in functions for value in returned(function)]
        return None

    def _function_value(self, node, path, opaque):
        return node if not opaque and not path and node.type in FUNCTIONS else None

    def _functions(self, node):
        """The functions of the project an expression may be, and None when it may be anything else."""
        if node is None:
            return set()
        if node.type not in FUNCTIONS and ((found := self.reference(node)) is None or found[0] not in self.entries):
            return set()
        return self._collect(Project._function_value, [Entry(node)])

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
        found = [Entry(node, clip(steps + path), opaque) for node, steps, opaque in self.entries.get(variable, ())]
        for steps, (node, inner, opaque) in self.members.get(variable, ()):
            if (rest := beyond(steps, path)) is not None:
                found.append(Entry(node, clip(inner + rest), opaque))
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
        if receiver is None:
            return False
        if method == "getSheets":
            return path[:1] in ((ITEM,), (DEEP,))
        if method in HOLDERS:
            return [Entry(part, (DEEP,)) for part in components(node)]
        if path not in ((), (DEEP,)):
            return False
        if method in SAME_SHEET:
            return [Entry(receiver)]
        return method in SHEET_PRODUCERS or method == "copyTo"  # Sheet.copyTo(book); Range.copyTo returns nothing

    def is_sheet(self, node):
        """A sheet rather than something else with a name: a variable counts when it may hold one."""
        return node is not None and True in self._collect(Project._sheet, [Entry(node)])

    def _title(self, node, path, opaque):
        """The sheet whose name the value is or is made from."""
        if opaque:
            return None
        method, receiver, args = call_parts(node)
        if receiver is not None and not args:
            # Only a sheet and a spreadsheet (its active sheet) have getSheetName; files and forms have getName.
            if method == "getSheetName" or (method == "getName" and self.is_sheet(receiver)):
                return receiver
        if method in CHAIN_METHODS - SAME_ITEMS or method in MATCHING_METHODS - {"replace", "replaceAll", "split"}:
            return None  # cells, sheets and the results of a search, whatever name was used to get them
        inside = components(node)
        if receiver is not None and method not in HOLDERS and text(receiver) not in CONVERTERS:
            inside = [receiver]  # a method of another service may take the name only to look something up
        return [Entry(part, (DEEP,)) for part in inside]

    # Where a value is used
    def _follow(self, root):
        """Record which arguments and comparisons of a tree its values reach."""
        for node in walk(root):
            if node.type == "call_expression":
                method, receiver, args = call_parts(node)
                first = len(args)
                for index, argument in enumerate(args) if method in self.consumers else ():
                    if argument.type == "spread_element":
                        first = min(first, index)  # what follows may arrive at any position from here on
                    path = ARRAY_ARGUMENTS.get(method, ()) if index == 0 else ()
                    self._flow(argument, path, Use(method, receiver, min(index, first), node))
            sides = compared(node) if "getName" in self.consumers else []
            for index, (side, paths) in enumerate(sides):
                others = sides[:index] + sides[index + 1 :]
                for path in paths:
                    for sheet in self._collect(Project._title, [Entry(side, path)]) - {None}:
                        for other, steps in ((other, steps) for other, several in others for steps in several):
                            # NAME.startsWith("x") or NAME.includes("x") compares a part of the name.
                            part = node.type == "call_expression" and not {ITEM, KEY} & {*path, *steps}
                            self._flow(other, steps, Use("getName", sheet, 0), node if part else None)

    def _record(self, source, target, joined):
        # The same assignment written many times leads to the same place.
        self.flows[source].setdefault((target, joined is None, self.is_formula(joined)), (target, joined))

    def is_formula(self, joined):
        """A joined text with a piece that starts a formula, or that may hold such a text."""
        if joined is not None and joined not in self._formulas:
            self._formulas[joined] = True in self._collect(Project._starts_formula, [Entry(joined)])
        return joined is not None and self._formulas[joined]

    def _starts_formula(self, node, path, opaque):
        if opaque or path:
            return False
        found = parts(node)
        if any(isinstance(part, str) and part.startswith("=") for part in found):
            return True
        return [Entry(part) for part in found if not isinstance(part, str) and part != node]

    def _flow(self, node, path, target, joined=None):
        pending = [(node, path, target, joined)]
        while pending:
            node, path, target, joined = pending.pop()
            self._spend()
            if node.type in NAMES:
                variable = self.variable(node)
                self.reads[variable].add(path)
                self._record((variable, path), target, joined)
                continue
            if (following := self._step(node, path)) is not None:
                pending.extend((*item, target, joined) for item in following)
                continue
            if literal(node) is not None or node.type == "regex":
                self._record(node, target, node if path else joined)
                continue
            if not path and self._unpack(node, target, joined, pending):
                continue
            method, receiver, args = call_parts(node)
            if method in SAME_ITEMS and receiver is not None:
                # As an argument it is a string: NAME.slice(0, 3) is only part of the name.
                pending.append((receiver, path, target, joined or (node if isinstance(target, Use) else None)))
                continue
            if method in CHAIN_METHODS:
                continue  # sheets, ranges and cells are not made from the names used to get them
            if is_sum(node) or node.type == "template_string":
                joined = node if joined is None or self.is_formula(node) else joined
                if node.type == "template_string":
                    self._record(node, target, joined)
                pending.extend((part, (), target, joined) for part in self._pieces(node))
                continue
            if not isinstance(target, Use):
                target = target[0], clip((*target[1], DEEP))
            pending.extend((part, (DEEP,), target, joined or node) for part in components(node))

    @staticmethod
    def _pieces(node):
        if node.type != "template_string":
            return [node.child_by_field_name("left"), node.child_by_field_name("right")]
        return [part for child in node.children if child.type == "template_substitution" for part in elements(child)]

    def _unpack(self, node, target, joined, pending):
        """Trace the values inside a container that a variable holds; False when the node is no such container."""
        if isinstance(target, Use):
            return node.type in ("object", "array")
        variable, steps = target

        def inside(value, step):
            pending.append((value, (), (variable, clip((*steps, step))), joined))

        if node.type == "object":
            for child in elements(node):
                if child.type == "pair":
                    inside(child.child_by_field_name("value"), pair_key(child))
                    key = child.child_by_field_name("key")
                    inside(elements(key)[0] if key.type == "computed_property_name" else key, KEY)
                elif child.type == "shorthand_property_identifier":
                    inside(child, text(child))
                elif child.type == "method_definition":
                    inside(child, text(child.child_by_field_name("name")))
                elif child.type == "spread_element":
                    pending.extend((inner, (), target, joined) for inner in elements(child))
        elif node.type == "array":
            for child in elements(node):
                if child.type == "spread_element":
                    pending.extend((inner, (), target, joined) for inner in elements(child))
                else:
                    inside(child, ITEM)
        elif node.type in FUNCTIONS:
            for value in returned(node):
                inside(value, CALL)
        elif node.type == "new_expression" and text(node.child_by_field_name("constructor")) == "Set":
            pending.extend((part, (), target, joined) for part in components(node)[:1])
        elif call_parts(node)[0] == "map" and (args := call_parts(node)[2]):
            functions = self._functions(unwrap(args[0])) - {None}
            for function in functions:
                for value in returned(function):
                    inside(value, ITEM)
            return bool(functions)
        else:
            return False
        return True

    def uses(self, node):
        """[(Use, joined, names)]: every use a literal reaches, directly or through variables.

        joined: the expression that holds the literal on the way when the value used is not the
        literal itself for certain (a concatenation, a template, a conversion), or None.
        names: the (variable, path) pairs it passes through."""
        if node in self._uses:
            return self._uses[node]
        found, seen = [], set()
        pending = [(target, (), joined, ()) for target, joined in self.flows.get(node, {}).values()]
        while pending:
            target, rest, joined, names = pending.pop()
            self._spend()
            if isinstance(target, Use):
                if rest in ((), (DEEP,)):
                    found.append((target, joined or (node if rest else None), names))
                continue
            variable, path = target[0], clip(target[1] + rest)
            state = variable, path, joined is None, self.is_formula(joined)
            if state in seen:
                continue
            seen.add(state)
            names += ((variable, path),)
            for steps in self._readers(variable, path):
                left = beyond(steps, path)
                if left is None:
                    continue
                for following, part in self.flows.get((variable, steps), {}).values():
                    part = part if joined is None or self.is_formula(part) else joined
                    pending.append((following, left, part, names))
        self._uses[node] = found
        return found

    def _readers(self, variable, path):
        """The recorded paths of a variable that may reach the path."""
        recorded = self.reads.get(variable, ())
        if path[-1:] == (DEEP,) or len(recorded) <= 2 ** len(path):
            self.visits += len(recorded) // 16
            return recorded
        # CONFIG[key] may read any property.
        return {
            steps + end
            for length in range(len(path) + 1)
            for steps in product(*({step, ITEM} for step in path[:length]))
            for end in ((), (DEEP,))
        }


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
    """[(expression, paths)] whose values the node compares: ===, a switch case, LIST.includes(...), MAP[...]."""
    whole = ((),)
    if node.type == "binary_expression":
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        operator = text(node.child_by_field_name("operator"))
        if operator in ("===", "==", "!==", "!="):
            return [(left, whole), (right, whole)]
        return [(right, ((KEY,),)), (left, whole)] if operator == "in" else []
    if node.type == "subscript_expression":
        index = unwrap(node.child_by_field_name("index"))
        return [(node.child_by_field_name("object"), ((KEY,),)), (index, whole)] if index.type != "number" else []
    if node.type == "switch_case":
        value, switch = node.child_by_field_name("value"), node.parent.parent if node.parent else None
        subject = switch.child_by_field_name("value") if switch is not None else None
        return [(subject, whole), (value, whole)] if subject is not None and value is not None else []
    method, receiver, args = call_parts(node)
    if method in MATCHING_METHODS and receiver is not None and args:
        paths = ((KEY,),) if method == "hasOwnProperty" else ((ITEM,), ())
        return [(receiver, paths), (args[0], whole)]
    return []
