"""Find statically visible Google Sheets references in Python source.

Pure static analysis over ``ast``: the source is parsed, never executed or
imported, and nothing here touches the filesystem or the network.

A reference is reported only when the spreadsheet is identified by a literal
(or a name bound to one literal everywhere it is assigned), or when the call
shape itself is distinctive of gspread / the Sheets API. Anything dynamic
(configuration, environment, arguments) is reported with ``book=None`` when
the call shape is a known Sheets entry point, and ignored otherwise, so an
unrelated ``dict.get`` is not mistaken for a sheet read. Environment values
are never read, but the names read through ``os.getenv`` / ``os.environ``
are kept in ``env_names`` as evidence. Names that look like credentials are
never resolved, so a token cannot leak into the result through a constant,
and a book counts as resolved only when it has the shape of a real
spreadsheet ID. A batch call naming several ranges yields one reference
per range, with dynamic elements left unresolved. A range is taken only from
the argument that serves that role for the method (the ``range``/``ranges``
keyword or the designated positional), never from option or value literals
such as ``RAW`` or cell text, and a dynamic designated range on a Sheets API
call leaves the tab unresolved. A tab reached directly from ``add_worksheet``
/ ``insert_sheet`` (chained, or through a name bound to that call) is marked
``created_sheet=True`` on the reference.

The analysis is scope-blind and conservative: a name assigned two different
literals, or assigned anything non-literal, stops being resolved, and so does
a name bound as a parameter or loop target anywhere in the file, since such a
binding shadows any outer constant of the same name. It finds statically
visible calls only; dynamically built method names, ``getattr`` dispatch and
values built at runtime stay unresolved. Generic method names such as
``open`` and ``create`` are reported only on a receiver that is visibly a
gspread client, so file and database calls are not mistaken for Sheets calls.
"""

from __future__ import annotations

import ast
import heapq
import re
from collections import deque

from spsheet_core import unquote_sheet

from .cell_selection import parse_range, split_quoted_ranges

_SENSITIVE = re.compile(
    r"(?i)token|secret|passw|pwd|credential|api[-_]?key|apikey|private[-_]?key"
    r"|access[-_]?key|bearer|session|cookie"
)
_OPEN_BY_KEY = {"open_by_key", "open_by_id", "openById"}
_OPEN_BY_URL = {"open_by_url", "openByUrl"}
_SHEET_SELECT = {"worksheet", "get_worksheet", "get_worksheet_by_id", "add_worksheet", "insert_sheet"}
_SHEET_CREATE = {"add_worksheet", "insert_sheet"}
_SHEET_TITLE = {"worksheet", "add_worksheet", "insert_sheet"}
_API_WRITE = {"update", "batchUpdate", "append", "clear", "batchClear"}
_SHEET_READ = {"get_all_values", "get_all_records", "get_values", "batch_get", "range"}
_SHEET_WRITE = {
    "append",
    "append_row",
    "append_rows",
    "update",
    "insert_row",
    "insert_rows",
    "update_cell",
    "update_cells",
    "batch_update",
    "batch_clear",
    "delete_row",
    "delete_rows",
    "delete_dimension",
    "clear",
    "format",
}
# ``range`` is a Python builtin and a common method name, so it counts only
# on a receiver already known to be a worksheet (kind == "sheet" below).
_DISTINCTIVE = (_SHEET_READ - {"range"}) | (_SHEET_WRITE - {"append", "update", "clear", "format"})
_CLIENT_CTORS = {
    "service_account",
    "service_account_from_dict",
    "service_account_from_json",
    "authorize",
    "oauth",
    "oauth_from_dict",
}
_BOOK_ID = re.compile(r"^[A-Za-z0-9_-]{20,}$")
_NO_RANGE = {
    "update_cell",
    "update_cells",
    "insert_row",
    "insert_rows",
    "delete_row",
    "delete_rows",
    "delete_dimension",
}
_URL_ID = re.compile(r"/spreadsheets/d/([^/\s?#]+)")
# Sheet names, IDs and ranges are short. Capping literal length keeps constant
# concatenation from expanding a small source into a huge string.
_MAX_LITERAL = 4096


def _inorder(node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(list(ast.iter_child_nodes(current))))


def _dependents(deps_of, indexes):
    out = {}
    for index in indexes:
        for dep in deps_of[index]:
            out.setdefault(dep, []).append(index)
    return out


def _fixpoint(deps_of, indexes, step):
    """Run ``step(index)`` over the assignments until nothing changes.

    ``step`` returns the name whose visible state it changed, or None. An
    assignment runs again only when a name in its right-hand side changed. A
    change from assignment i schedules later assignments in the same pass and
    earlier ones in the next pass, matching repeated full passes in file order.
    """
    dependents = _dependents(deps_of, indexes)
    versions = {}
    seen = {}
    pending = [(1, index) for index in indexes]
    heapq.heapify(pending)
    scheduled = set(pending)
    while pending:
        pass_no, index = heapq.heappop(pending)
        scheduled.discard((pass_no, index))
        current = tuple(versions.get(dep, 0) for dep in deps_of[index])
        if seen.get(index) == current:
            continue
        seen[index] = current
        name = step(index)
        if name is None:
            continue
        versions[name] = versions.get(name, 0) + 1
        for dependent in dependents.get(name, ()):
            when = (pass_no, dependent) if dependent > index else (pass_no + 1, dependent)
            if when not in scheduled:
                scheduled.add(when)
                heapq.heappush(pending, when)


class _Analyzer:
    def __init__(self, tree):
        self.tree = tree
        # One preorder walk shared by every fact collector below; collectors
        # iterate this list instead of re-traversing the tree each time.
        self._nodes = list(_inorder(tree))
        self._parents = {child: node for node in self._nodes for child in ast.iter_child_nodes(node)}
        self._env_cache = {}
        self.values = {}  # name -> set of literal strings it may hold
        self.poisoned = set()  # names that no longer resolve to a literal
        self.dicts = {}  # name -> {key: literal} for plain dict constants
        self.bindings = {}  # name -> set of (book, tab, kind, created) chain bindings
        self.client_vars = set()  # names visibly bound to a gspread client
        self.client_attrs = set()  # dotted attributes bound to a gspread client
        self.shadowed = set()  # names bound as parameters or loop targets
        self._dict_dead = self._dict_poison_names()
        self._dict_conflicts = set()
        self._gspread_modules, self._client_ctor_names = self._gspread_aliases()
        self.env_taint = {}  # name -> environment variable names it came from
        self._collect_constants()
        self._collect_clients()
        self._collect_bindings()
        self._collect_env()

    # --- literal evaluation ---------------------------------------------------
    def literal(self, node, depth=0):
        if node is None or depth > 24:
            return None
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                return node.value if len(node.value) <= _MAX_LITERAL else None
            return None
        if isinstance(node, ast.Name):
            if node.id in self.poisoned or _SENSITIVE.search(node.id):
                return None
            values = self.values.get(node.id, ())
            return next(iter(values)) if len(values) == 1 else None
        if isinstance(node, ast.NamedExpr):
            if _SENSITIVE.search(node.target.id) or node.target.id in self.shadowed or self._scope_unknown(node):
                return None
            return self.literal(node.value, depth + 1)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self.literal(node.left, depth + 1), self.literal(node.right, depth + 1)
            if left is None or right is None or len(left) + len(right) > _MAX_LITERAL:
                return None
            return left + right
        # Percent- and format-style string building is deliberately not
        # evaluated: a huge field width in the analyzed source could make
        # the evaluation allocate far more than the source itself. Such
        # values stay unresolved.
        if isinstance(node, ast.JoinedStr):
            parts, size = [], 0
            for item in node.values:
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    parts.append(item.value)
                elif isinstance(item, ast.FormattedValue):
                    if item.conversion != -1:
                        return None
                    if item.format_spec is not None and not (
                        isinstance(item.format_spec, ast.JoinedStr)
                        and all(isinstance(p, ast.Constant) and p.value == "" for p in item.format_spec.values)
                    ):
                        return None
                    text = self.literal(item.value, depth + 1)
                    if text is None:
                        return None
                    parts.append(text)
                else:
                    return None
                size += len(parts[-1])
                if size > _MAX_LITERAL:
                    return None
            return "".join(parts)
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            if node.value.id in self._dict_dead or _SENSITIVE.search(node.value.id):
                return None
            table = self.dicts.get(node.value.id)
            key = self.literal(node.slice, depth + 1)
            if table is None or key is None or _SENSITIVE.search(key):
                return None
            return table.get(key)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "get" and isinstance(node.func.value, ast.Name):
                if node.func.value.id in self._dict_dead or _SENSITIVE.search(node.func.value.id):
                    return None
                table = self.dicts.get(node.func.value.id)
                key = self.literal(node.args[0], depth + 1) if node.args else None
                if table is not None and key is not None and not _SENSITIVE.search(key):
                    if key in table:
                        return table[key]
                    return self.literal(node.args[1], depth + 1) if len(node.args) > 1 else None
        return None

    def literal_dict(self, node):
        if not isinstance(node, ast.Dict):
            return None
        out = {}
        for key_node, value_node in zip(node.keys, node.values):
            key = self.literal(key_node) if key_node is not None else None
            value = self.literal(value_node)
            if key is None or value is None:
                return None
            out[key] = value
        return out

    def _poison(self, name):
        self.poisoned.add(name)
        self.values.pop(name, None)
        self.dicts.pop(name, None)

    def _scope_unknown(self, node):
        """Whether a walrus target's scope cannot be treated as a plain assign.

        Comprehensions may bind zero or many times and lambdas/classes bind
        in their own scope, so a name bound only there must not settle a
        reference (or an earlier binding of the same name) anywhere else.
        Function bodies keep the analyzer's scope-blind assign treatment.
        """
        current = self._parents.get(node)
        while current is not None:
            if isinstance(
                current, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Lambda, ast.ClassDef)
            ):
                return True
            current = self._parents.get(current)
        return False

    def _dict_poison_names(self):
        """Dict names mutated anywhere in the file.

        Such a dict may hold a different value at a use site than at its
        literal assignment, so it never resolves, wherever the mutation
        appears in the file. A change through another name (``alias = CONFIG``)
        counts too.
        """
        names, pairs = set(), []
        for node in self._nodes:
            if isinstance(node, (ast.Assign, ast.Delete)):
                targets = node.targets
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            else:
                targets = []
            for target in targets:
                if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                    names.add(target.value.id)
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    self._constant_pairs(target, node.value, pairs)
            if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                names.add(node.target.id)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"clear", "pop", "popitem", "setdefault", "update"}
                and isinstance(node.func.value, ast.Name)
            ):
                names.add(node.func.value.id)
        same = {}
        for name, value in pairs:
            if isinstance(value, ast.Name):
                same.setdefault(name, []).append(value.id)
                same.setdefault(value.id, []).append(name)
        queue = list(names)
        while queue:
            for name in same.pop(queue.pop(), ()):
                names.add(name)
                queue.append(name)
        return names

    def _constant_pairs(self, target, value_node, out):
        """Append (name, value node) for every name *target* binds; None where no literal can be taken."""
        if isinstance(target, ast.Name):
            out.append((target.id, value_node))
        elif (
            isinstance(target, (ast.Tuple, ast.List))
            and isinstance(value_node, (ast.Tuple, ast.List))
            and len(value_node.elts) == len(target.elts)
            and not any(isinstance(item, ast.Starred) for item in (*target.elts, *value_node.elts))
        ):
            for item, value in zip(target.elts, value_node.elts):
                self._constant_pairs(item, value, out)
        else:
            out.extend((name, None) for name in self._target_names(target))

    @staticmethod
    def _target_names(target):
        if isinstance(target, ast.Name):
            return {target.id}
        if isinstance(target, (ast.Tuple, ast.List)):
            names = set()
            for item in target.elts:
                names.update(_Analyzer._target_names(item))
            return names
        if isinstance(target, ast.Starred):
            return _Analyzer._target_names(target.value)
        return set()

    def _shadowed_names(self):
        """Names with scope-dependent bindings or augmented assignments.

        Such a binding shadows an outer constant of the same name inside that
        scope; resolving it to the outer literal would be wrong, so these
        names never resolve (a deliberately coarse substitute for scope
        analysis).
        """
        names = set()
        for node in self._nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                arguments = node.args
                params = list(arguments.posonlyargs) + list(arguments.args) + list(arguments.kwonlyargs)
                if arguments.vararg is not None:
                    params.append(arguments.vararg)
                if arguments.kwarg is not None:
                    params.append(arguments.kwarg)
                names.update(param.arg for param in params)
                if not isinstance(node, ast.Lambda):
                    names.add(node.name)
            elif isinstance(node, ast.ClassDef):
                names.add(node.name)
            elif isinstance(node, ast.ExceptHandler):
                if node.name:
                    names.add(node.name)
            elif isinstance(node, ast.NamedExpr):
                if self._scope_unknown(node):
                    names.update(self._target_names(node.target))
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                names.update(self._target_names(node.target))
            elif isinstance(node, ast.comprehension):
                names.update(self._target_names(node.target))
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        names.update(self._target_names(item.optional_vars))
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                # A later assignment must not change earlier call-site values.
                names.add(node.target.id)
        return names

    def _collect_constants(self):
        self.shadowed = self._shadowed_names()
        self._dict_dead |= self.shadowed
        assignments = []  # (name, value node)
        dead = set(self.shadowed)
        for node in self._nodes:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    self._constant_pairs(target, node.value, assignments)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                self._constant_pairs(node.target, node.value, assignments)
            elif isinstance(node, ast.NamedExpr) and not self._scope_unknown(node):
                self._constant_pairs(node.target, node.value, assignments)
            elif isinstance(node, ast.Delete):
                dead.update(t.id for t in node.targets if isinstance(t, ast.Name))
        dead.update(name for name, _value in assignments if _SENSITIVE.search(name))
        self._dict_dead |= dead
        for name in dead:
            self._poison(name)
        deps_of = [self._names_in(value) for _name, value in assignments]
        conflicts = set()  # dict names assigned two different tables

        def grow(index):
            name, value = assignments[index]
            changed = False
            text = None if name in self.poisoned else self.literal(value)
            if text is not None:
                seen = self.values.setdefault(name, set())
                # Two values already mean "unresolved", so more would change nothing.
                if text not in seen and len(seen) < 2:
                    seen.add(text)
                    changed = True
            table = self.literal_dict(value)
            if table is not None and name not in self._dict_dead and name not in conflicts:
                known = self.dicts.setdefault(name, table)
                if known is table:
                    changed = True
                elif known != table:
                    del self.dicts[name]
                    conflicts.add(name)
                    changed = True
            return name if changed else None

        _fixpoint(deps_of, range(len(assignments)), grow)

        # Any assignment that is not (or no longer) a literal unsettles its name,
        # and then every name built from it. State only shrinks from here.
        dependents = _dependents(deps_of, range(len(assignments)))
        pending = deque(range(len(assignments)))
        while pending:
            name, value = assignments[pending.popleft()]
            changed = False
            if name not in self.poisoned and self.literal(value) is None:
                self.poisoned.add(name)
                self.values.pop(name, None)
                changed = True
            if name in self.dicts and self.literal_dict(value) is None:
                del self.dicts[name]
                changed = True
            if changed:
                pending.extend(dependents.get(name, ()))

    @staticmethod
    def _names_in(node):
        """Names an expression reads: what its evaluation can depend on."""
        if node is None:
            return ()
        if isinstance(node, ast.Name):
            return (node.id,)
        return tuple({child.id for child in _inorder(node) if isinstance(child, ast.Name)})

    # --- receiver chains --------------------------------------------------------
    def _method_of(self, node):
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
        if isinstance(node.func, ast.Name):
            return node.func.id
        return ""

    def _kw(self, node):
        """Keyword arguments by lower-cased name, so spreadsheetId matches."""
        return {kw.arg.lower(): kw.value for kw in node.keywords if kw.arg}

    def _arg(self, node, index, *names):
        if index < len(node.args):
            return self.literal(node.args[index])
        keywords = self._kw(node)
        for name in names:
            if name.lower() in keywords:
                return self.literal(keywords[name.lower()])
        return None

    def _list_items(self, node):
        """Literal elements of a list/tuple node, or None when not one.

        Elements that do not resolve stay as None placeholders so each one
        is reported instead of being dropped or joined into a neighbour.
        """
        if not isinstance(node, (ast.List, ast.Tuple)):
            return None
        return [self.literal(item) for item in node.elts]

    def _expand_ranges(self, items):
        expanded = []
        for item in items:
            if item is None:
                expanded.append(None)
            else:
                expanded.extend(piece.strip() or None for piece in split_quoted_ranges(item))
        return expanded

    def chain(self, node, depth=0):
        """(book, tab, kind, created) for an expression.

        ``kind`` is book/sheet/spreadsheets/values or None. ``created`` is
        True only when the expression denotes a tab made directly by
        ``add_worksheet`` / ``insert_sheet`` or a name bound to such a call.
        """
        if node is None or depth > 24:
            return None, None, None, False
        if isinstance(node, ast.Await):
            return self.chain(node.value, depth + 1)
        if isinstance(node, ast.NamedExpr):
            if _SENSITIVE.search(node.target.id) or node.target.id in self.shadowed or self._scope_unknown(node):
                return None, None, None, False
            return self.chain(node.value, depth + 1)
        if isinstance(node, ast.Name):
            values = self.bindings.get(node.id, ())
            return next(iter(values)) if len(values) == 1 else (None, None, None, False)
        if isinstance(node, ast.Subscript):
            book, _tab, kind, _created = self.chain(node.value, depth + 1)
            return book, None, kind, False
        if isinstance(node, ast.Attribute):
            book, tab, _kind, created = self.chain(node.value, depth + 1)
            return book, tab, None, created
        if isinstance(node, ast.Call):
            method = self._method_of(node)
            receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
            book, tab, kind, created = (
                self.chain(receiver, depth + 1) if receiver is not None else (None, None, None, False)
            )
            if method in _OPEN_BY_KEY:
                return self._arg(node, 0, "key", "spreadsheet_id", "spreadsheetid", "id"), None, "book", False
            if method in _OPEN_BY_URL:
                url = self._arg(node, 0, "url")
                match = _URL_ID.search(url) if url else None
                return (match.group(1) if match else None), None, "book", False
            if method in _SHEET_SELECT:
                selected = self._arg(node, 0, "title", "name") if method in _SHEET_TITLE else None
                return book, selected, "sheet", method in _SHEET_CREATE
            if method == "spreadsheets":
                return book, tab, "spreadsheets", False
            if method == "values":
                return book, tab, "values", False
            if method == "worksheets":
                return book, None, "sheet", False
            if method in _SHEET_READ or method in _SHEET_WRITE or method in _API_WRITE:
                return None, None, None, False
            return book, tab, None, created
        return None, None, None, False

    def _inherited_names(self, node):
        """Names whose chain binding this expression inherits book/tab from.

        Mirrors the receiver walk in ``chain``: open-by-key/url calls take
        the book from their argument and terminal read/write calls discard
        the receiver, so neither inherits. Other calls, attributes,
        subscripts and awaits pass the receiver binding through.
        """
        names = set()
        stack = [(node, 0)]
        while stack:
            current, depth = stack.pop()
            if current is None or depth > 24:
                continue
            if isinstance(current, ast.Await):
                stack.append((current.value, depth + 1))
            elif isinstance(current, ast.NamedExpr):
                if (
                    not _SENSITIVE.search(current.target.id)
                    and current.target.id not in self.shadowed
                    and not self._scope_unknown(current)
                ):
                    stack.append((current.value, depth + 1))
            elif isinstance(current, ast.Name):
                names.add(current.id)
            elif isinstance(current, ast.Attribute):
                stack.append((current.value, depth + 1))
            elif isinstance(current, ast.Subscript):
                stack.append((current.value, depth + 1))
            elif isinstance(current, ast.Call):
                method = self._method_of(current)
                if (
                    method in _OPEN_BY_KEY
                    or method in _OPEN_BY_URL
                    or method in _SHEET_READ
                    or method in _SHEET_WRITE
                    or method in _API_WRITE
                ):
                    continue
                if isinstance(current.func, ast.Attribute):
                    stack.append((current.func.value, depth + 1))
        return names

    def _collect_bindings(self):
        assignments = []  # (name, value node) for plain name targets
        poisoned = set()
        for node in self._nodes:
            if isinstance(node, ast.Assign):
                assignments.extend((t.id, node.value) for t in node.targets if isinstance(t, ast.Name))
            elif isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target, ast.Name):
                assignments.append((node.target.id, node.value))
            elif isinstance(node, ast.NamedExpr) and not self._scope_unknown(node):
                assignments.append((node.target.id, node.value))
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                poisoned.add(node.target.id)
            elif isinstance(node, ast.Delete):
                poisoned.update(t.id for t in node.targets if isinstance(t, ast.Name))
        # Fixpoint: a chain may go through a name bound later in the file.
        # Any other assignment to a name poisons its earlier chain binding,
        # so a reassignment never leaves a stale binding behind. chain() reads
        # bindings only through the names in the right-hand side.
        eligible = [not _SENSITIVE.search(name) and name not in self.shadowed for name, _value in assignments]
        deps_of = [self._names_in(value) for _name, value in assignments]
        indexes = [index for index, ok in enumerate(eligible) if ok]
        dependents = _dependents(deps_of, indexes)
        inherited_of = [self._inherited_names(value) for _name, value in assignments]
        known = {}
        self.bindings = known

        def step(index):
            name, value = assignments[index]
            entry = self.chain(value)
            if entry[2] is None or entry in known.get(name, ()):
                return None
            known.setdefault(name, set()).add(entry)
            return name

        _fixpoint(deps_of, indexes, step)
        # Poisoning propagates: an alias of a poisoned name loses its chain
        # once the poisoned binding is filtered out. Bindings only shrink
        # here, so a chain that loses its kind stays lost; re-check only
        # assignments whose right-hand side mentions a newly poisoned name.
        # A worksheet/spreadsheets/values call keeps its kind even when the
        # receiver binding is gone, so inheriting book/tab from a poisoned
        # name is bad too: the entry recorded from the stale binding must
        # not survive just because the kind does.
        working = {name: values for name, values in known.items() if name not in poisoned}
        self.bindings = working
        bad = [False] * len(assignments)
        newly = deque()
        for index, (name, value) in enumerate(assignments):
            if not eligible[index] or self.chain(value)[2] is None or inherited_of[index] & poisoned:
                bad[index] = True
                if name not in poisoned:
                    poisoned.add(name)
                    working.pop(name, None)
                    newly.append(name)
        while newly:
            for index in dependents.get(newly.popleft(), ()):
                if bad[index]:
                    continue
                name, value = assignments[index]
                if self.chain(value)[2] is not None and not inherited_of[index] & poisoned:
                    continue
                bad[index] = True
                if name not in poisoned:
                    poisoned.add(name)
                    working.pop(name, None)
                    newly.append(name)
        self.bindings = working

    def _gspread_aliases(self):
        """Module names and constructor names bound to gspread in this file."""
        modules = {"gspread"}
        ctor_names = set()
        for node in self._nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "gspread":
                        modules.add(alias.asname or "gspread")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (node.module == "gspread" or node.module.startswith("gspread."))
            ):
                for alias in node.names:
                    if alias.name in _CLIENT_CTORS:
                        ctor_names.add(alias.asname or alias.name)
        return modules, ctor_names

    def _is_client_expr(self, node, known=()):
        """Whether an expression visibly denotes a gspread client."""
        if isinstance(node, ast.Name):
            return node.id in self.client_vars or ("name", node.id) in known
        if isinstance(node, ast.Attribute):
            dotted = self._dotted(node)
            return dotted in self.client_attrs or ("attr", dotted) in known
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                return node.func.id in self._client_ctor_names
            if isinstance(node.func, ast.Attribute) and node.func.attr in _CLIENT_CTORS:
                base = self._dotted(node.func.value)
                return base.split(".")[0] in self._gspread_modules or base == "gspread" or base.endswith(".gspread")
        return False

    def _target_key(self, target):
        if isinstance(target, ast.Name):
            return ("name", target.id)
        if isinstance(target, ast.Attribute):
            dotted = self._dotted(target)
            return ("attr", dotted) if dotted else None
        return None

    def _collect_clients(self):
        assignments = []  # ((kind, ident), value node); ident is a name or dotted attribute
        poisoned = set()
        for node in self._nodes:
            if isinstance(node, ast.Assign):
                pairs = [(t, node.value) for t in node.targets]
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                pairs = [(node.target, node.value)]
            elif isinstance(node, ast.NamedExpr) and not self._scope_unknown(node):
                pairs = [(node.target, node.value)]
            elif isinstance(node, ast.AugAssign):
                key = self._target_key(node.target)
                if key is not None:
                    poisoned.add(key)
                continue
            elif isinstance(node, ast.Delete):
                for target in node.targets:
                    key = self._target_key(target)
                    if key is not None:
                        poisoned.add(key)
                continue
            else:
                continue
            for target, value in pairs:
                key = self._target_key(target)
                if key is not None:
                    assignments.append((key, value))
        # Fixpoint for client aliases (``other = gc``); any assignment of a
        # non-client value poisons the name or attribute for good.
        # _is_client_expr reads `known` only for a plain name or attribute
        # right-hand side, so each assignment has at most one such
        # dependency; call right-hand sides are decided statically.
        dep_of = []
        dependents = {}
        for index, (_key, value) in enumerate(assignments):
            if isinstance(value, ast.Name):
                dep = ("name", value.id)
            elif isinstance(value, ast.Attribute):
                dep = ("attr", self._dotted(value))
            else:
                dep = None
            dep_of.append(dep)
            if dep is not None:
                dependents.setdefault(dep, []).append(index)
        known = set()
        queue = deque(index for index, dep in enumerate(dep_of) if dep is None)
        while queue:
            key, value = assignments[queue.popleft()]
            if key in known or (key[0] == "name" and key[1] in self.shadowed):
                continue
            if self._is_client_expr(value, known):
                known.add(key)
                queue.extend(dependents.get(key, ()))
        # Poisoning propagates to aliases of a poisoned client. Effective
        # clients only shrink here, so an assignment that stops looking
        # like a client stays that way; re-check only its dependents.
        effective = known - poisoned
        bad = [False] * len(assignments)
        newly = deque()
        for index, (key, value) in enumerate(assignments):
            if not self._is_client_expr(value, effective):
                bad[index] = True
                if key not in poisoned:
                    poisoned.add(key)
                    effective.discard(key)
                    newly.append(key)
        while newly:
            for index in dependents.get(newly.popleft(), ()):
                if bad[index]:
                    continue
                key, value = assignments[index]
                if self._is_client_expr(value, effective):
                    continue
                bad[index] = True
                if key not in poisoned:
                    poisoned.add(key)
                    effective.discard(key)
                    newly.append(key)
        for kind, ident in known - poisoned:
            if kind == "name":
                if ident not in self.shadowed:
                    self.client_vars.add(ident)
            else:
                self.client_attrs.add(ident)

    def _dotted(self, node):
        parts = []
        current = node
        while True:
            if isinstance(current, ast.Name):
                parts.append(current.id)
                break
            if isinstance(current, ast.Attribute):
                parts.append(current.attr)
                current = current.value
            elif isinstance(current, ast.Call):
                current = current.func
            elif isinstance(current, ast.Subscript):
                current = current.value
            elif isinstance(current, ast.Await):
                current = current.value
            elif isinstance(current, ast.NamedExpr):
                current = current.value
            else:
                break
        parts.reverse()
        return ".".join(parts)

    # --- environment names (values are never read) -----------------------------
    def _collect_env(self):
        self._os_modules = {"os"}
        self._getenv_names = {"getenv"}
        self._environ_names = {"environ"}
        for node in self._nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "os":
                        self._os_modules.add(alias.asname or "os")
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if alias.name == "getenv":
                        self._getenv_names.add(alias.asname or alias.name)
                    elif alias.name == "environ":
                        self._environ_names.add(alias.asname or alias.name)
        assignments = []
        for node in self._nodes:
            if isinstance(node, ast.Assign):
                assignments.extend((self._target_names(t), node.value) for t in node.targets)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                assignments.append((self._target_names(node.target), node.value))
            elif isinstance(node, ast.NamedExpr) and not self._scope_unknown(node):
                assignments.append((self._target_names(node.target), node.value))
        # Extract each assignment's facts once (direct environment reads and
        # referenced names); propagation then runs over these small sets
        # instead of re-walking every right-hand side on each fixpoint round.
        facts = []
        for names, value in assignments:
            if not names:
                continue
            refs = {child.id for child in _inorder(value) if isinstance(child, ast.Name)}
            facts.append((names, self._direct_env_names(value), refs))
        # Taint only grows, so a fact needs re-checking only when a name
        # it references gains taint (or it reads the environment itself).
        dependents = {}
        for index, (_names, _direct, refs) in enumerate(facts):
            for ref in refs:
                dependents.setdefault(ref, []).append(index)
        queue = deque(index for index, (_n, direct, _r) in enumerate(facts) if direct)
        queued = set(queue)
        while queue:
            index = queue.popleft()
            queued.discard(index)
            names, direct, refs = facts[index]
            found = set(direct)
            for ref in refs:
                found.update(self.env_taint.get(ref, ()))
            if not found:
                continue
            for name in names:
                if found <= self.env_taint.get(name, set()):
                    continue
                self.env_taint.setdefault(name, set()).update(found)
                for dependent in dependents.get(name, ()):
                    if dependent not in queued:
                        queued.add(dependent)
                        queue.append(dependent)

    def _direct_env_names(self, node):
        found = set()
        for child in _inorder(node):
            if isinstance(child, ast.Call) and child.args:
                name = self.literal(child.args[0])
                if name is None:
                    continue
                func = child.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "getenv"
                    and self._dotted(func.value).split(".")[-1] in self._os_modules
                ):
                    found.add(name)
                elif (
                    isinstance(func, ast.Attribute)
                    and func.attr == "get"
                    and self._dotted(func.value).split(".")[-1] in self._environ_names
                ):
                    found.add(name)
                elif isinstance(func, ast.Name) and func.id in self._getenv_names:
                    found.add(name)
            elif isinstance(child, ast.Subscript) and self._dotted(child.value).split(".")[-1] in self._environ_names:
                name = self.literal(child.slice)
                if name is not None:
                    found.add(name)
        return found

    def _env_names_in(self, node):
        # A batch call emits one reference per range from the same node, so
        # its environment names are computed once (taint is final by then).
        cached = self._env_cache.get(id(node))
        if cached is None:
            found = self._direct_env_names(node)
            for child in _inorder(node):
                if isinstance(child, ast.Name):
                    found.update(self.env_taint.get(child.id, ()))
            cached = frozenset(found)
            self._env_cache[id(node)] = cached
        return set(cached)

    def _range_entries(self, argument, batch, api):
        """Range entries for one designated range argument node.

        Keyword and positional range arguments share this post-processing:
        batch arguments expand one entry per range, a single literal is one
        entry, and a dynamic argument is ``[None]`` on an API call (the tab
        stays unresolved) or None on a worksheet (the tab still comes from
        the receiver chain).
        """
        if batch:
            items = self._list_items(argument)
            if items is not None:
                return self._expand_ranges(items)
            text = self.literal(argument)
            if text is not None:
                return self._expand_ranges([text])
            return [None] if api else None
        text = self.literal(argument)
        if text is not None:
            return [text]
        return [None] if api else None

    def _ranges_of(self, node, method, api=False, is_values=False):
        """Range texts for one call, taken only from the range argument.

        The range role is the ``range``/``range_name``/``ranges`` keyword (or
        ``table_range``/``cell_range`` on a worksheet) or the designated
        positional: index 1 on Sheets API values calls (index 2 for the
        ``ranges`` of ``spreadsheets.get``), index 0 for worksheet
        reads/updates, index 1 for ``table_range`` on ``append``, and index 3
        for ``table_range`` on ``append_row``/``append_rows`` (whose index 1
        is ``value_input_option``). A values-first worksheet ``update``
        (``update(values, range_name)``) takes its range at index 1 when the
        first argument is a values list. Literals in any other position are
        options or cell values (``RAW``, ``USER_ENTERED``, ``'ABC123'``) and
        are never treated as a range.

        Returns a list with one entry per range (None for a dynamic element),
        or None when the call has no range argument at all (spreadsheet
        metadata without ``ranges``, ``batchUpdate``, a worksheet read of
        the whole sheet).
        """
        if method in _NO_RANGE:
            return None
        if api and method == "batchUpdate":
            return None
        batch = method in {"batchGet", "batch_get", "batchClear", "batch_clear"}
        keywords = self._kw(node)
        if api and method == "get" and not is_values:
            # spreadsheets.get: only an explicit ranges argument is a range;
            # without one this is book metadata with no tab claim.
            if "ranges" in keywords:
                return self._range_entries(keywords["ranges"], True, True)
            if len(node.args) >= 3:
                return self._range_entries(node.args[2], True, True)
            return None
        if api and method == "batchClear" and "body" in keywords:
            body = keywords["body"]
            entries = zip(body.keys, body.values) if isinstance(body, ast.Dict) else ()
            ranges = [value for key, value in entries if key is not None and self.literal(key) == "ranges"]
            return self._range_entries(ranges[-1], True, True) if ranges else [None]
        if api:
            kw_names = ("range", "range_name", "ranges")
        else:
            kw_names = ("range", "range_name", "table_range", "ranges", "cell_range")
            if method == "range":
                kw_names = kw_names + ("name",)
        for name in kw_names:
            if name in keywords:
                return self._range_entries(keywords[name], batch or name == "ranges", api)
        if api:
            if method in {"batchGet", "batchClear"}:
                index, is_batch = 1, True
            elif method in {"get", "update", "append", "clear"}:
                index, is_batch = 1, False
            else:
                return None
        elif method in {"batch_get", "batch_clear"}:
            index, is_batch = 0, True
        elif method == "append":
            index, is_batch = 1, False
        elif method in {"append_row", "append_rows"}:
            index, is_batch = 3, False
        elif method == "update":
            index, is_batch = 0, False
            if node.args and self._list_items(node.args[0]) is not None:
                index = 1  # values-first update(values, range_name)
        elif method in {"get", "get_values", "range", "format"}:
            index, is_batch = 0, False
        else:
            return None
        if index >= len(node.args):
            return None
        return self._range_entries(node.args[index], is_batch, api)

    @staticmethod
    def _sheet_from_range(value):
        if "!" not in value:
            return None
        try:
            return parse_range(value, max_cells=None).sheet or None
        except ValueError:
            pass
        # Fallback for a comma-separated batch text: the tab is taken from
        # the first range, ignoring commas inside quoted sheet names.
        first = split_quoted_ranges(value)[0].strip()
        try:
            return parse_range(first, max_cells=None).sheet or None
        except ValueError:
            prefix = first.rsplit("!", 1)[0].strip() if "!" in first else ""
            unquoted = unquote_sheet(prefix)
            return (unquoted if unquoted is not None else prefix) or None

    def scan(self):
        results = []

        def emit(node, method, operation, book, tab, cell_range, title=None, tab_unresolved=False, created_sheet=False):
            results.append(
                {
                    "line": node.lineno,
                    "column": node.col_offset + 1,
                    "book": book,
                    "book_title": title,
                    "tab": tab,
                    "range": cell_range,
                    "operation": operation,
                    "method": method,
                    "resolved": bool(book and _BOOK_ID.fullmatch(book)) and not tab_unresolved,
                    "created_sheet": bool(created_sheet),
                    "env_names": sorted(self._env_names_in(node)),
                }
            )

        for node in self._nodes:
            if not isinstance(node, ast.Call):
                continue
            method = self._method_of(node)
            if not method:
                continue
            receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
            book, tab, kind, created = self.chain(receiver) if receiver is not None else (None, None, None, False)
            if method in _OPEN_BY_KEY:
                emit(
                    node, method, "open", self._arg(node, 0, "key", "spreadsheet_id", "spreadsheetid", "id"), None, None
                )
            elif method in _OPEN_BY_URL:
                url = self._arg(node, 0, "url")
                match = _URL_ID.search(url) if url else None
                emit(node, method, "open", match.group(1) if match else None, None, None)
            elif method == "open" and self._is_client_expr(receiver):
                emit(node, method, "open", None, None, None, title=self._arg(node, 0, "title"))
            elif method == "create" and self._is_client_expr(receiver):
                emit(node, method, "create", None, None, None, title=self._arg(node, 0, "title"))
            elif method in _SHEET_SELECT:
                selected = self._arg(node, 0, "title", "name") if method in _SHEET_TITLE else None
                operation = "create" if method in _SHEET_CREATE else "reference"
                emit(
                    node,
                    method,
                    operation,
                    book,
                    selected,
                    None,
                    tab_unresolved=selected is None,
                    created_sheet=method in _SHEET_CREATE,
                )
            elif method in {"get", "batchGet", "update", "batchUpdate", "append", "clear", "batchClear"} and (
                kind in {"spreadsheets", "values"}
                or (kind is None and re.search(r"(^|\.)spreadsheets(\.|$)", self._dotted(node.func).lower()))
            ):
                api_book = self._arg(node, 0, "spreadsheet_id", "spreadsheetid")
                dotted = self._dotted(node.func).lower()
                is_values = kind == "values" or ".values" in dotted
                ranges = self._ranges_of(node, method, api=True, is_values=is_values)
                operation = "read" if method in {"get", "batchGet"} else "write"
                book = api_book if api_book is not None else book
                if ranges is None:
                    emit(node, method, operation, book, tab, None, created_sheet=created)
                else:
                    for item in ranges:
                        item_tab = self._sheet_from_range(item) if item is not None else None
                        if item_tab is None:
                            item_tab = tab
                        emit(
                            node,
                            method,
                            operation,
                            book,
                            item_tab,
                            item,
                            tab_unresolved=item is None,
                            created_sheet=created,
                        )
            elif receiver is not None and (method in _SHEET_READ or method in _SHEET_WRITE or method == "get"):
                if kind != "sheet" and method not in _DISTINCTIVE:
                    continue
                operation = "read" if method in _SHEET_READ or method == "get" else "write"
                ranges = None if method in {"get_all_values", "get_all_records"} else self._ranges_of(node, method)
                if ranges is None:
                    emit(node, method, operation, book, tab, None, tab_unresolved=tab is None, created_sheet=created)
                else:
                    for item in ranges:
                        item_tab = self._sheet_from_range(item) if item is not None else None
                        if item_tab is None:
                            item_tab = tab
                        emit(
                            node,
                            method,
                            operation,
                            book,
                            item_tab,
                            item,
                            tab_unresolved=item is None or item_tab is None,
                            created_sheet=created,
                        )
        return sorted(results, key=lambda item: item["line"])


def analyze(source: str) -> list[dict]:
    """Return literal Sheets references and unresolved dynamic calls with line numbers.

    Raises ``SyntaxError`` when the source cannot be parsed; callers that scan
    many files should record that file as skipped instead of failing outright.
    """
    return _Analyzer(ast.parse(source)).scan()
