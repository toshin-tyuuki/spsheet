"""Mask credentials and business text in Apps Script sources while keeping their structure.

Pure: the caller supplies the source text, the project's pseudonyms and the spreadsheet the
script is bound to. Nothing here reads files or the network; the book containers alone ask the
caller's store for a book's stored limit or policy revision.

Policy, from most to least strict:
- Credentials are hidden at every disclosure level: known token formats, high-entropy strings,
  URL secrets, and values assigned to or sent under sensitive names (token, password,
  Authorization, setProperty values, ...).
- "limited" hides every string, template text, regular expression and comment, except values
  whose role is structural and safe: A1 ranges, HTTP methods, MIME types, date formats, property
  keys and trigger function names. Spreadsheet IDs, tab names and named ranges become the same
  project labels as in the limited Sheets structure. URLs keep only the scheme and host.
- "full" keeps text that is not a credential, like the detailed Sheets structure.

Code (keywords, operators, identifiers, numbers) is kept as written. A token this module does
not recognise is hidden, and a file with a syntax error is withheld as a whole, because error
recovery can mistake a string for code. Line numbers are kept.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit

from spsheet_core import ID

from . import syntax

SECRET = "〈秘密〉"
UNKNOWN = "〈不明〉"
SECRET_PATTERNS = re.compile(
    "|".join(
        [
            r"xox[abposre]-[0-9A-Za-z-]{8,}",
            r"xapp-\d-[0-9A-Za-z-]{8,}",
            r"https?://hooks\.slack\.com/\S+",
            r"https?://(?:www\.)?discord(?:app)?\.com/api/webhooks/\S+",
            r"AIza[0-9A-Za-z_-]{30,}",
            r"(?:AKIA|ASIA)[0-9A-Z]{16}",
            r"gh[pousr]_[A-Za-z0-9]{30,}",
            r"github_pat_\w{20,}",
            r"glpat-[\w-]{20,}",
            r"sk-[A-Za-z0-9_-]{20,}",
            r"[rs]k_(?:live|test)_[0-9A-Za-z]{10,}",
            r"eyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{8,}",
            r"ya29\.[\w-]{20,}",
            r"1//[\w-]{20,}",
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
            r"(?i:\b(?:bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,})",
            r"(?i:\b(?:password|passwd|pwd|secret|token|api[-_]?key|access[-_]?token|client[-_]?secret)"
            r"\s*[:=]\s*[\"']?[^\s\"',;&]{4,})",
            r"(?i:[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@\S*)",
        ]
    )
)
SENSITIVE_NAME = re.compile(
    r"(?i:token|secret|passw|pwd|api[-_]?key|access[-_]?key|private[-_]?key|credential|auth"
    r"|bearer|webhook|signature|cookie|session|hook[-_]?url|(?:^|[_-])key$)|[a-z0-9]Key$"
)
SENSITIVE_QUERY = re.compile(r"(?i)key|token|secret|sig|pass|pwd|auth|code|session|credential")
SECRET_HOSTS = ("hooks.slack.com", "discord.com", "discordapp.com")
TOKEN = re.compile(r"[A-Za-z0-9+/=_.~-]{20,}")
A1 = re.compile(r"\$?[A-Z]{1,3}\$?\d*(?::\$?[A-Z]{1,3}\$?\d*)?|\$?\d+:\$?\d+|R\d*C\d*(?::R\d*C\d*)?")
# Fragments of A1 references split around ${...}, e.g. "!A1:B2", "A1:", ":C", "!A", "$10".
_A1_PART = r"(?:\$?[A-Z]{1,3}\$?\d*|\$?\d+)"
TEMPLATE_A1 = re.compile(rf"!{_A1_PART}?(?::(?:{_A1_PART})?)?|{_A1_PART}:(?:{_A1_PART})?|:{_A1_PART}?|\$\d+")
METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}
MIME = re.compile(r"(?:application|text|image|multipart|audio|video)/[\w.+-]+(?:;\s*charset=[\w-]+)?", re.I)
DATE_FORMAT = re.compile(r"[yMdHhmsSaEuzZXL'/\-.:, 年月日時分秒]{2,40}")
SAFE_PUNCTUATION = re.compile(r"[\s,.;:|/\\\-_+*#=~^()\[\]{}<>!?'\"`]{1,8}")
PROPERTY_KEY = re.compile(r"[A-Za-z_][\w.-]{0,63}")
IDENT = re.compile(r"[A-Za-z_$\u00A0-\uFFFF][\w$\u00A0-\uFFFF]*")
NUMBER = re.compile(r"[0-9a-fA-FxXoObBn._eE+-]+")
SAFE_NAMED = {
    "identifier",
    "property_identifier",
    "shorthand_property_identifier",
    "shorthand_property_identifier_pattern",
    "statement_identifier",
    "private_property_identifier",
    "number",
    "true",
    "false",
    "null",
    "undefined",
    "this",
    "super",
}
FIRST_ARGUMENT = {
    "openById": "file",
    "getFileById": "file",
    "getFolderById": "file",
    "openByUrl": "url",
    "getSheetByName": "sheet",
    "insertSheet": "sheet",
    "getName": "sheet",
    "setName": "sheet",  # only on a sheet; see Redactor.kind()
    "getRange": "range",
    "getRangeList": "range",
    "getRangeByName": "named",
    "getProperty": "property",
    "setProperty": "property",
    "deleteProperty": "property",
    "setFormula": "formula",
    "setFormulaR1C1": "formula",
    "newTrigger": "trigger",
    "setFormulas": "value",
    "setFormulasR1C1": "value",
    "setValues": "value",
    "setValue": "value",
}
# Values passed to these become credentials or signatures: user:password, signing keys.
SECRET_ARGUMENT_METHODS = {
    "base64Encode",
    "base64EncodeWebSafe",
    "computeHmacSignature",
    "computeHmacSha256Signature",
    "computeRsaSha256Signature",
    "computeRsaSignature",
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
# Calls on a spreadsheet, sheet or range whose result belongs to the same spreadsheet.
CHAIN_METHODS = (
    SHEET_PRODUCERS
    | SAME_SHEET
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
    }
)
# Array methods that return some of the same items or one of them, and those that pass each item to a callback first.
SAME_ITEMS = {"filter", "slice", "sort", "reverse"}
ONE_ITEM = {"find", "findLast", "at", "pop", "shift"}
# Callback parameter positions that receive elements of the array.
ITEM_PARAMETERS = {
    **dict.fromkeys(
        ("forEach", "map", "flatMap", "filter", "find", "findLast", "findIndex", "findLastIndex", "some", "every"), (0,)
    ),
    "sort": (0, 1),
    "reduce": (1,),
    "reduceRight": (1,),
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
ESCAPE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|[\s\S])")
SCRIPTLET = re.compile(r"<\?(=|!=)?([\s\S]*?)\?>")
LIMIT = 1_000_000
MAX_CHAIN_VISITS = 500_000

_PARSER = None


def parser():
    global _PARSER
    if _PARSER is None:
        import tree_sitter_javascript
        from tree_sitter import Language, Parser

        _PARSER = Parser(Language(tree_sitter_javascript.language()))
    return _PARSER


class Withheld(Exception):
    """The source cannot be processed safely; nothing of it is shared."""


@dataclass
class Context:
    pseudonyms: object  # redact.Pseudonyms
    disclosure: str  # "limited" or "full"
    bound: str | None = None  # the container spreadsheet's ID; None for a standalone script
    # Spreadsheets allowed detailed disclosure for this run: the books the person selected in
    # the preview, or the set recorded when an earlier release was shared. A reference to any
    # other spreadsheet, or to one that cannot be determined, keeps its label even in "full".
    full_books: object = None  # a container: book in full_books; None means only the bound spreadsheet
    revealed: set = field(default_factory=set)  # spreadsheets shown in detail, to recheck before saving
    seen: set = field(default_factory=set)  # every spreadsheet a reference resolved to, shown or not
    # Books revealed while processing the current file; process() resets this per file so
    # each file records what it actually showed, whichever file showed a book first.
    file_revealed: set = field(default_factory=set, repr=False)
    # Optional revision sink (BookRevisions): a book is observed when it is actually
    # shown in detail, never by the disclosure decision alone. Callers recheck the
    # observed revisions before publishing or exporting.
    revisions: object = field(default=None, repr=False)

    def reveals(self, book, *, seen=True) -> bool:
        """seen=False: the ID may belong to another kind of file, so do not offer it as a spreadsheet."""
        if seen and isinstance(book, str) and book:
            self.seen.add(book)
        if self.disclosure != "full" or book is None:
            return False
        allowed = self.full_books if self.full_books is not None else {self.bound}
        decide = allowed.allows if hasattr(allowed, "allows") else lambda candidate: candidate in allowed
        if decide(book):
            if self.revisions is not None:
                self.revisions.observe(book)
            self.revealed.add(book)
            self.file_revealed.add(book)
            return True
        return False


class SelectedBooks:
    """The spreadsheets the person picked for detailed disclosure in this preview.

    ``books`` is the live selection: the preview adds a book when it is checked and removes it
    when unchecked, and every reload re-decides from the same set. This is only the disclosure
    decision -- ``allows``/``in`` never observes a policy revision. A caller that also needs
    the recheck hands its ``BookRevisions`` sink to the processing context instead
    (``prepare`` forwards the ``revisions`` kept here, for compatibility), so a book is
    observed when it is actually shown in detail and a change before publishing or
    exporting can be refused.
    """

    def __init__(self, books=(), revisions=None):
        self.books = set(books)
        self.revisions = revisions

    def allows(self, book):
        return isinstance(book, str) and book in self.books

    def __contains__(self, book):
        return self.allows(book)


class BookRevisions:
    """The policy revision first observed for each referenced spreadsheet.

    Recording revisions is separate from deciding disclosure: the processing
    context observes a book when it actually shows it in detail, and before
    publishing or exporting the recorded revisions are compared with the
    current ones -- a change stops the operation.
    """

    def __init__(self, store):
        self.store = store
        self.versions = {}

    def observe(self, book):
        self.versions.setdefault(book, self.store.policy_revision(book))

    def changed(self, books):
        return any(self.versions.get(book) != self.store.policy_revision(book) for book in books)


@dataclass
class Result:
    name: str
    text: str | None  # None: withheld
    reason: str = ""
    counts: Counter = field(default_factory=Counter)
    references: list = field(default_factory=list)
    # Executor only, never shared. Scripts: the (original, shared) text of each token and gap, in order.
    pieces: list | None = None
    # label -> the original values it stands for, so a proposed change can reuse a label.
    aliases: dict = field(default_factory=dict)
    # Spreadsheets shown in detail while processing this file, recorded independently of
    # other files. The share-time set is the union over the files actually shared.
    revealed: frozenset = frozenset()


def entropy(value: str) -> float:
    counts = Counter(value)
    return -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values())


def high_entropy(token: str) -> bool:
    return (
        len(token) >= 20
        and entropy(token) >= 3.5
        and any(c.isdigit() for c in token)
        and any(c.isalpha() for c in token)
    )


def contains_secret(value: str) -> bool:
    return bool(SECRET_PATTERNS.search(value)) or any(high_entropy(t) for t in TOKEN.findall(value))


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


def text(node) -> str:
    return node.text.decode("utf-8") if node is not None else ""


def elements(node):
    """Comments in the syntax tree do not occupy argument or parameter positions."""
    return [child for child in node.named_children if child.type != "comment"]


def parameters(function):
    single = function.child_by_field_name("parameter")
    several = function.child_by_field_name("parameters")
    return [single] if single else elements(several) if several else []


def scope_chain(node):
    """Lexical scopes from the use site to the file root."""
    while node is not None:
        if node.type in BLOCKS or node.parent is None:
            yield node
        node = node.parent


def declaration_scope(node, kind):
    """var belongs to the enclosing function, let and const to the nearest block."""
    return next(
        scope for scope in scope_chain(node) if kind != "var" or scope.type in FUNCTIONS or scope.parent is None
    )


def binding_targets(pattern, item=False, default=None):
    """Yield (name node, array element or None for an unknown projection, default expression)."""
    if pattern is None:
        return
    if pattern.type in ("identifier", "shorthand_property_identifier_pattern"):
        yield pattern, item, default
    elif pattern.type in ("assignment_pattern", "object_assignment_pattern"):
        yield from binding_targets(pattern.child_by_field_name("left"), item, pattern.child_by_field_name("right"))
    elif pattern.type == "pair_pattern":
        yield from binding_targets(pattern.child_by_field_name("value"), None)
    elif pattern.type in ("object_pattern", "array_pattern", "rest_pattern"):
        element = True if pattern.type == "array_pattern" and item is False else None
        for child in elements(pattern):
            yield from binding_targets(child, element)


def constant_string(node, resolve, depth=0):
    """Read a literal, template or concatenation, using resolve for identifiers."""
    if node is None or depth > 8:
        return None
    if node.type == "string":
        return unescape(text(node)[1:-1])
    if node.type == "template_string":
        parts = []
        for child in node.children:
            if child.type in ("string_fragment", "escape_sequence"):
                parts.append(unescape(text(child)))
            elif child.type == "template_substitution":
                expressions = elements(child)
                if len(expressions) != 1:
                    return None
                value = constant_string(expressions[0], resolve, depth + 1)
                if value is None:
                    return None
                parts.append(value)
            elif child.is_named:
                return None
        return "".join(parts)
    if node.type == "parenthesized_expression":
        inner = unwrap(node)
        return constant_string(inner, resolve, depth + 1) if inner is not node else None
    if node.type == "binary_expression" and text(node.child_by_field_name("operator")) == "+":
        left = constant_string(node.child_by_field_name("left"), resolve, depth + 1)
        right = constant_string(node.child_by_field_name("right"), resolve, depth + 1)
        return left + right if left is not None and right is not None else None
    return resolve(node, depth)


def call_parts(call):
    if call is None or call.type != "call_expression":
        return None, None, []
    function, arguments = call.child_by_field_name("function"), call.child_by_field_name("arguments")
    args = elements(arguments) if arguments is not None and arguments.type == "arguments" else []
    if function is not None and function.type == "member_expression":
        prop = function.child_by_field_name("property")
        return (text(prop) if prop is not None else None), function.child_by_field_name("object"), args
    if function is not None and function.type == "identifier":
        return text(function), None, args
    return None, None, args


def file_id(value: str, url: bool) -> str | None:
    if url:
        match = re.search(r"/d/([a-zA-Z0-9_-]{20,})", value)
        return match.group(1) if match else None
    return value if ID.fullmatch(value) else None


def quote(value: str, mark: str) -> str:
    body = json.dumps(value, ensure_ascii=False)[1:-1]
    if mark == "'":
        body = body.replace('\\"', '"').replace("'", "\\'")
    return mark + body + mark


class Scripts:
    """Bindings across the script files of one Apps Script project, which share one global scope.

    A name (NAME, or OBJECT.KEY for a constant object literal) resolves only when every assignment
    to it gives the same value. Anything else is unresolved.
    """

    def __init__(self, context: Context, trees=()):
        self.context = context
        self.decls = {}
        self.usages = {}
        self.local_declarations = {None: {}}  # Only file-level bindings are shared across trees.
        self.books = {}  # What each variable resolved to; filled only after every tree is collected.
        for tree in trees:
            root = tree.root_node
            names = bindings(root)
            self.local_declarations[root] = names
            for name, scopes in names.items():
                if root in scopes:
                    self.local_declarations[None].setdefault(name, []).extend(scopes[root])
        for tree in trees:
            self.collect(tree.root_node)

    def collect(self, root):
        for node in walk(root):
            target = value = None
            if node.type == "variable_declarator":
                target, value = node.child_by_field_name("name"), node.child_by_field_name("value")
            elif node.type == "assignment_expression":
                target, value = node.child_by_field_name("left"), node.child_by_field_name("right")
            name = key_of(target)
            if name is not None and value is not None:
                self.decls.setdefault(name, []).append(value)
                if value.type == "object" and "." not in name:
                    for pair in value.named_children:
                        if pair.type == "pair":
                            member = pair_key(pair)
                            if member is not None:
                                self.decls.setdefault(f"{name}.{member}", []).append(pair.child_by_field_name("value"))
            if node.type == "call_expression":
                method, receiver, args = call_parts(node)
                for index, arg in enumerate(args):
                    name = key_of(unwrap(arg))
                    if method and name is not None:
                        self.usages.setdefault(name, []).append((method, receiver, index))
            sheet = sheet_name_subject(node, self.local_declarations)
            if sheet is not None:
                for side in (
                    node.child_by_field_name("left"),
                    node.child_by_field_name("right"),
                    node.child_by_field_name("value"),
                    call_parts(node)[1],
                ):
                    name = key_of(unwrap(side))
                    if name is not None:
                        self.usages.setdefault(name, []).append(("getName", sheet, 0))

    def values(self, node):
        name = key_of(node)
        if name is None:
            return []
        owner = name.split(".", 1)[0]
        if "." in name and len(self.decls.get(owner, [])) != 1:
            return []  # the object itself is reassigned somewhere: its members are not constant
        return self.decls.get(name, [])

    @staticmethod
    def _single(values):
        found = None
        for value in values:  # Stop at the first unknown: the rest cannot change the answer.
            if value is None or (found is not None and value != found):
                return None
            found = value
        return found

    def string(self, node, depth=0):
        """The constant string an expression always evaluates to, or None."""

        def resolve(expression, level):
            values = self.values(expression)
            return self._single(self.string(value, level + 1) for value in values) if values else None

        return constant_string(node, resolve, depth)

    def _variable_book(self, key, values):
        if key not in self.books:
            self.books[key] = None  # Variables defined through each other never resolve.
            self.books[key] = self._single(self.book(v) for v in values if not self._from_itself(v, key))
        return self.books[key]

    def _from_itself(self, node, key):
        """r = r.offset(1, 0): the variable stays in the book its other values belong to."""
        node = unwrap(node)
        while node.type == "call_expression":
            method, receiver, _ = call_parts(node)
            if receiver is None or method not in CHAIN_METHODS - {"setActiveSheet"}:
                return False
            node = unwrap(receiver)
        if node.type != "identifier":
            return False
        # The same name may be another variable: s.getSheets().forEach(s => ...).
        return binding(node, self.local_declarations) == key

    def book(self, node, depth=0):
        """The spreadsheet ID an expression (a spreadsheet, a sheet or a range) belongs to, or None."""
        if node is None or depth > 12:
            return None
        if node.type == "parenthesized_expression":
            inner = unwrap(node)
            return self.book(inner, depth + 1) if inner is not node else None
        if node.type == "await_expression" and node.named_child_count == 1:
            return self.book(node.named_children[0], depth + 1)
        if branches := alternatives(node):
            return self._single(self.book(branch, depth + 1) for branch in branches)
        if node.type == "subscript_expression":  # ss.getSheets()[0]
            return self.book(node.child_by_field_name("object"), depth + 1)
        if node.type == "call_expression":
            method, receiver, args = call_parts(node)
            if method in ("copyTo", "setActiveSheet") and args:  # the destination, or the sheet itself
                return self.book(args[0], depth + 1)
            if receiver is not None and text(receiver) == "SpreadsheetApp":
                if method in ("getActiveSpreadsheet", "getActive", "getActiveSheet", "getActiveRange"):
                    return self.context.bound
                if method in ("openById", "openByUrl") and args:
                    value = self.string(args[0], depth + 1)
                    return file_id(value, method == "openByUrl") if value is not None else None
                return None
            if method in CHAIN_METHODS | SAME_ITEMS | ONE_ITEM and receiver is not None:
                return self.book(receiver, depth + 1)
            return None
        if node.type == "member_expression":
            # The event object of a simple trigger belongs to the bound spreadsheet.
            obj, prop = node.child_by_field_name("object"), node.child_by_field_name("property")
            if text(prop) in ("source", "range") and text(obj) in ("e", "event"):
                return self.context.bound
        if node.type == "identifier":
            entries = binding(node, self.local_declarations)
            if entries and None not in entries:
                return self._variable_book(entries, (value for value, _item in entries))
        return self._variable_book(key_of(node), self.values(node))


def key_of(node):
    """NAME or OBJECT.KEY for an identifier or a one-level member access, else None."""
    if node is None:
        return None
    if node.type == "identifier":
        return text(node)
    if node.type == "member_expression":
        obj, prop = node.child_by_field_name("object"), node.child_by_field_name("property")
        if obj is not None and obj.type == "identifier" and prop is not None and prop.type == "property_identifier":
            return f"{text(obj)}.{text(prop)}"
    return None


def pair_key(pair):
    key = pair.child_by_field_name("key")
    if key is None:
        return None
    if key.type == "property_identifier":
        return text(key)
    if key.type == "string":
        return unescape(text(key)[1:-1])
    return None


def sheet_name_subject(node, local_declarations):
    """X when the node compares X.getName() (X a sheet) with something: ===, a switch, NAMES.includes(...)."""
    if node.type == "binary_expression" and text(node.child_by_field_name("operator")) in ("===", "==", "!==", "!="):
        candidates = node.child_by_field_name("left"), node.child_by_field_name("right")
    elif (
        node.type == "switch_case"
        and node.parent
        and node.parent.parent
        and node.parent.parent.type == "switch_statement"
    ):
        candidates = (node.parent.parent.child_by_field_name("value"),)
    elif node.type == "call_expression" and call_parts(node)[0] in ("includes", "indexOf", "lastIndexOf", "has"):
        candidates = call_parts(node)[2][:1]
    else:
        return None
    for side in candidates:
        method, receiver, args = call_parts(unwrap(side))
        if method == "getName" and not args and is_sheet(receiver, local_declarations):
            return receiver
    return None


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
    return [branch for branch in branches if branch is not None and branch.type not in ("null", "undefined")]


def is_sheet(node, local_declarations):
    """A sheet rather than another getName() producer: a variable counts when it may hold one."""
    pending, seen = [(node, False)], set()  # True: the expression must be an array of sheets
    while pending:
        node, many = pending.pop()
        node = unwrap(node)
        if node is None or (node, many) in seen:
            continue
        seen.add((node, many))
        if node.type == "subscript_expression" and not many:
            pending.append((node.child_by_field_name("object"), True))
        elif branches := alternatives(node):
            pending.extend((branch, many) for branch in branches)
        elif node.type != "identifier":
            method, receiver, _ = call_parts(node)
            if method in (SAME_ITEMS if many else ONE_ITEM):
                pending.append((receiver, True))
            elif method in SAME_SHEET and not many:
                pending.append((receiver, False))
            elif method == "copyTo" and not many:  # Sheet.copyTo(book); Range.copyTo returns nothing
                return True
            elif method in ({"getSheets"} if many else SHEET_PRODUCERS):
                return True
        else:
            entries = binding(node, local_declarations)
            if None in entries:  # Unknown, such as a parameter: judge by every variable of that name in the file.
                scopes = declarations(node, local_declarations).get(text(node), {})
                entries = [entry for scope in (*scopes.values(), entries) for entry in scope if entry is not None]
            key = tuple(entries), many
            if key not in seen:
                seen.add(key)
                pending.extend((value, many or item) for value, item in entries if not (many and item))
    return False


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


def declarations(node, cache):
    """The bindings of the source tree the node is in. Index each tree at most once."""
    while node.parent is not None:
        node = node.parent
    if node not in cache:
        cache[node] = bindings(node)
    return cache[node]


def binding(node, cache):
    """What the variable in scope at an identifier may hold: ((expression, whether it is one item of it), ...).

    None among them stands for a value that cannot be followed: an ordinary parameter, or a global that other
    files may set."""
    name = text(node)
    scopes = declarations(node, cache).get(name, {})
    for scope in scope_chain(node):
        if scope.parent is None and name in cache[None]:
            return tuple(cache[None][name])
        if scope in scopes:
            return tuple(scopes[scope])
    return ()


def bindings(root):
    """{variable name: {scope: [(expression, item) or None]}} in one source tree. See binding()."""
    names, assignments = {}, []

    def add(pattern, scope, value=None, item=False):
        pattern = unwrap(pattern)
        for part, element, default in binding_targets(pattern, item):
            scopes = names.setdefault(text(part), {})
            owner = scope
            if owner is None:  # Reassignment belongs to the nearest declaration, or to the global scope.
                owner = next((s for s in scope_chain(part) if s in scopes), root)
            entries = scopes.setdefault(owner, [] if scope is not None else [None])
            entries.append((value, element) if element is not None and value is not None else None)
            if default is not None and default.type not in ("null", "undefined"):
                entries.append((default, False))

    for node in walk(root):
        if node.type == "variable_declarator":
            name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
            kind = text(node.parent.child_by_field_name("kind")) or "var"
            scope = declaration_scope(node, kind)
            if value is None or value.type in ("null", "undefined"):
                names.setdefault(text(name), {}).setdefault(scope, [])
            else:
                add(name, scope, value)
            if kind != "const" and scope.parent is None:
                add(name, scope)
        elif node.type == "for_in_statement":
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            value = right if text(node.child_by_field_name("operator")) == "of" else None
            kind = text(node.child_by_field_name("kind"))
            if not kind:
                assignments.append((left, value, True))
            else:
                scope = declaration_scope(node, kind)
                add(left, scope, value, True)
        elif node.type == "catch_clause":
            add(node.child_by_field_name("parameter"), node)
        elif node.type in FUNCTIONS:
            parent = outer_expression(node).parent
            method, receiver, args = call_parts(parent.parent if parent and parent.type == "arguments" else None)
            items = ITEM_PARAMETERS.get(method, ()) if args and unwrap(args[0]) == node else ()
            for index, parameter in enumerate(parameters(node)):
                add(parameter, node, receiver if index in items else None, True)
        elif node.type in ("assignment_expression", "augmented_assignment_expression"):
            assignments.append((node.child_by_field_name("left"), node.child_by_field_name("right"), False))
    for target, value, item in assignments:
        if text(value) not in ("null", "undefined"):
            add(target, None, value, item)
    return names


class _SheetLabels:
    """Tab labels for a formula the script writes: redact._formula looks tab names up with .get()."""

    def __init__(self, redactor, book):
        self.redactor, self.book = redactor, book

    def get(self, title, default=None):
        return self.redactor.sheet_label(self.book, title) if isinstance(title, str) else default


class Redactor:
    """One pass over one parsed script, producing its shareable text."""

    def __init__(self, scripts: Scripts, name: str):
        self.scripts = scripts
        self.context = scripts.context
        self.names = scripts.context.pseudonyms
        self.limited = scripts.context.disclosure != "full"
        self.name = name
        self.counts = Counter()
        self.references = []
        self.aliases = {}
        self.chain_visits = 0
        self._contexts = {}
        self._roots = {}
        self._secrets = {}
        self._undisclosed = {}

    # --- labels ------------------------------------------------------------------------------
    def alias(self, label: str, value: str) -> str:
        self.aliases.setdefault(label, set()).add(value)
        return label

    def merge(self, result):
        self.counts.update(result.counts)
        self.references.extend(result.references)
        for label, values in result.aliases.items():
            self.aliases.setdefault(label, set()).update(values)

    def hidden(self, kind: str, value: str, label: str = "文字列") -> str:
        self.counts[kind] += 1
        return self.alias(f"〈{label}_{self.names.text(kind, value)}〉", value)

    def secret(self) -> str:
        self.counts["secret"] += 1
        return SECRET

    def book_label(self, book):
        if book is None:
            return None
        return book if self.context.reveals(book) else self.names.spreadsheet(book)

    def sheet_label(self, book, title):
        if self.context.reveals(book):
            return title
        if book is None:
            return self.hidden("unresolved", title, "未解決シート")
        return self.alias(self.names.sheet(book, title), title)

    def refer(self, node, api, book, target=None, *, matched=True):
        self.references.append(
            {
                "file": self.name,
                "line": node.start_point[0] + 1,
                "api": api,
                "spreadsheet": self.book_label(book),
                "target": target,
                "resolved": book is not None and matched,
            }
        )

    # --- text --------------------------------------------------------------------------------
    def url(self, value: str) -> str:
        try:
            parts = urlsplit(value)
            host = parts.hostname or ""
            port = parts.port
        except ValueError:
            return self.hidden("url", value, "URL")
        if not parts.scheme or not host:
            return self.hidden("url", value, "URL")
        base = f"{parts.scheme}://{host}" + (f":{port}" if port else "")
        if host.rstrip(".").endswith(SECRET_HOSTS) or "@" in parts.netloc:
            self.counts["secret"] += 1
            return base + "/" + SECRET
        sheet = re.match(r"/spreadsheets/d/([a-zA-Z0-9_-]{20,})(.*)", parts.path) if host == "docs.google.com" else None
        if sheet and not self.context.reveals(sheet.group(1)):
            self.counts["id"] += 1
            rest = sheet.group(2).strip("/") or parts.query or parts.fragment
            label = self.alias(self.names.spreadsheet(sheet.group(1)), sheet.group(1))
            return base + "/spreadsheets/d/" + label + ("/〈パス〉" if rest else "")
        if self.limited:
            self.counts["url"] += 1
            return base + ("/〈パス〉" if parts.path.strip("/") else "") + ("?〈クエリ〉" if parts.query else "")
        path = "/".join(
            SECRET if high_entropy(seg) and not (sheet and seg == sheet.group(1)) else seg
            for seg in parts.path.split("/")
        )
        query = "&".join(
            f"{k}={SECRET}" if SENSITIVE_QUERY.search(k) or high_entropy(v) else f"{k}={v}"
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        )
        hidden = path.count(SECRET) + query.count(SECRET)
        if hidden:
            self.counts["secret"] += hidden
        rest = path + (f"?{query}" if query else "") + (f"#{parts.fragment}" if parts.fragment else "")
        checked = rest.replace(SECRET, "")
        if sheet:
            checked = checked.replace(sheet.group(1), "")
        if contains_secret(checked):
            self.counts["secret"] += 1
            return base + "/" + SECRET
        return base + rest

    def free_text(self, value: str) -> str:
        """Full disclosure: keep the text, hiding credentials and URL secrets inside it."""
        value = SECRET_PATTERNS.sub(lambda m: self.secret(), value)
        value = re.sub(r"https?://[^\s\"'<>`]+", lambda m: self.url(m.group(0)), value)
        return TOKEN.sub(lambda m: self.secret() if high_entropy(m.group(0)) else m.group(0), value)

    def safe_constant(self, value: str) -> bool:
        return (
            value == ""
            or bool(SAFE_PUNCTUATION.fullmatch(value))
            or value.casefold() in METHODS
            or bool(MIME.fullmatch(value))
            or bool(A1.fullmatch(value) and re.search(r"[\d:]", value))
            or bool(DATE_FORMAT.fullmatch(value))
            or value in ("UTF-8", "utf-8")
        )

    def plain(self, value: str) -> str:
        """A string with no structural role."""
        if re.fullmatch(r"https?://\S+", value):
            return self.url(value)
        if self.limited:
            return value if self.safe_constant(value) else self.hidden("text", value)
        return self.free_text(value)

    # --- string literals ---------------------------------------------------------------------
    def sensitive_context(self, node) -> bool:
        """The literal is assigned to, stored under, encoded into or sent as a credential."""
        child, parent = node, node.parent
        path = []
        while parent is not None and parent.type in (
            "binary_expression",
            "parenthesized_expression",
            "ternary_expression",
            "array",
            "template_substitution",
            "template_string",
        ):
            if parent in self._contexts:
                return self._contexts[parent]
            path.append(parent)
            child, parent = parent, parent.parent
        result = self._sensitive_parent(child, parent)
        for part in path:
            self._contexts[part] = result
        return result

    @staticmethod
    def _sensitive_parent(child, parent):
        if parent is None:
            return False
        if parent.type == "variable_declarator":
            return bool(SENSITIVE_NAME.search(text(parent.child_by_field_name("name"))))
        if parent.type == "assignment_expression":
            left = parent.child_by_field_name("left")
            if left is not None and left.type in ("member_expression", "subscript_expression"):
                left = left.child_by_field_name("property") or left.child_by_field_name("index")
            return bool(SENSITIVE_NAME.search(text(left).strip("'\"`")))
        if parent.type == "pair" and parent.child_by_field_name("value") == child:
            if SENSITIVE_NAME.search(text(parent.child_by_field_name("key")).strip("'\"`")):
                return True
            # Values stored in script properties are configuration, often credentials.
            holder = parent.parent.parent if parent.parent is not None else None
            return holder is not None and holder.type == "arguments" and call_parts(holder.parent)[0] == "setProperties"
        if parent.type == "arguments":
            method, _, args = call_parts(parent.parent)
            if method in SECRET_ARGUMENT_METHODS:
                return True
            return method == "setProperty" and bool(args) and child != args[0]
        return False

    def split_secret(self, node) -> bool:
        """A credential split into pieces: 'xoxb-' + '1234-...'. Checks the literal pieces of the whole + chain."""
        top = node
        path = []
        while (parent := top.parent) is not None and (
            parent.type == "parenthesized_expression"
            or (parent.type == "binary_expression" and text(parent.child_by_field_name("operator")) == "+")
        ):
            if parent in self._roots:
                top = self._roots[parent]
                break
            path.append(parent)
            top = parent
        if top is node:
            return False
        for part in path:
            self._roots[part] = top
        if top not in self._secrets:
            pieces = []
            for part in walk(top):
                self.chain_visits += 1
                if self.chain_visits > MAX_CHAIN_VISITS:
                    raise Withheld("連結式の解析予算を超えたため，本文を共有しません．")
                if part.type == "string":
                    pieces.append(unescape(text(part)[1:-1]))
            # walk uses a LIFO stack, so the literal leaves arrive in reverse source order.
            whole = self.scripts.string(top)
            self._secrets[top] = any(contains_secret(v) for v in (whole, "".join(reversed(pieces))) if v)
        return self._secrets[top]

    def roles(self, node):
        """(method, receiver, argument index) for each use of this literal, directly or through its constant."""
        node = outer_expression(node)
        parent = node.parent
        if parent is None:
            return []
        if parent.type == "arguments":
            method, receiver, args = call_parts(parent.parent)
            return [(method, receiver, next((i for i, a in enumerate(args) if a == node), None))]
        if parent.type == "array":
            # setFormulas([['=A1', ...]]) and setValues: climb the nested arrays to the call.
            outer = outer_expression(parent)
            while outer.parent is not None and outer.parent.type == "array":
                outer = outer_expression(outer.parent)
            if outer.parent is not None and outer.parent.type == "arguments":
                call = outer.parent.parent
                if call.type == "new_expression" and text(call.child_by_field_name("constructor")) == "Set":
                    outer = outer_expression(call)
                method, receiver, args = call_parts(call)
                if method == "getRangeList" and args and args[0] == outer:
                    return [(method, receiver, 0)]
                if method in ("setFormulas", "setFormulasR1C1", "setValues"):
                    return [(method, receiver, 0)]
            if outer.parent is not None and outer.parent.type == "member_expression":  # ['name'].includes(...)
                subject = sheet_name_subject(outer.parent.parent, self.scripts.local_declarations)
                return [("getName", subject, 0)] if subject is not None else []
            uses = self.scripts.usages.get(self._constant_name(outer), ())
            return [use for use in uses if use[0] == "getName"]
        subject = sheet_name_subject(parent, self.scripts.local_declarations)
        if subject is not None:
            return [("getName", subject, 0)]
        name = self._constant_name(node)
        return list(self.scripts.usages.get(name, [])) if name else []

    @staticmethod
    def _constant_name(node):
        """NAME or OBJECT.KEY that this literal is directly assigned to, or None."""
        parent = node.parent
        if parent is None:
            return None
        if parent.type in ("variable_declarator", "assignment_expression"):
            return key_of(parent.child_by_field_name("name") or parent.child_by_field_name("left"))
        if parent.type == "pair" and parent.child_by_field_name("value") == node:
            holder = parent.parent.parent if parent.parent is not None else None
            if holder is not None and holder.type == "variable_declarator":
                owner, member = key_of(holder.child_by_field_name("name")), pair_key(parent)
                if owner is not None and member is not None:
                    return f"{owner}.{member}"
        return None

    def _constant_is_unique(self, node) -> bool:
        """Whether this literal's named constant has one value everywhere.

        Mirrors Scripts.values: a name (or OBJECT.KEY) resolves only when
        every declaration/assignment collected for it gives the same string.
        A literal reached directly (not through such a name) is unique.
        """
        name = self._constant_name(node)
        if name is None:
            return True
        if "." in name and len(self.scripts.decls.get(name.split(".", 1)[0], [])) != 1:
            return False
        values = self.scripts.decls.get(name, [])
        if not values:
            return True
        resolved = {self.scripts.string(item) for item in values}
        return len(resolved) == 1 and None not in resolved

    def kind(self, method, receiver, index):
        """What the literal in this position names, or None."""
        if index != 0 or (method == "setName" and not is_sheet(receiver, self.scripts.local_declarations)):
            return None  # setName on a file, form or named range is not a tab name
        return FIRST_ARGUMENT.get(method)

    def string_value(self, node, value: str) -> str:
        # A constant may also be logged or compared; only its structural uses decide what it names.
        roles = []
        kinds = set()
        for method, receiver, index in self.roles(node):
            kind = self.kind(method, receiver, index)
            if method == "addItem" and index == 1:
                kind = "trigger"  # the function a custom menu item runs
            if kind:
                roles.append((method, receiver))
                kinds.add(kind)
        if kinds == {"value"}:
            kinds = {"formula"} if value.startswith("=") and len(value) > 1 else set()
        is_file_id = kinds <= {"file", "url"} and bool(kinds) and bool(file_id(value, "file" not in kinds))
        if value.strip().casefold() in ("bearer", "basic", "token"):
            return value  # the scheme of an Authorization header, never the credential itself
        if self.sensitive_context(node) or self.split_secret(node):
            return self.secret()
        if re.fullmatch(r"https?://\S+", value) and not is_file_id:
            return self.url(value)  # keeps the host; hides user info, webhook paths and secret parameters
        if kinds != {"formula"} and contains_secret(value) and not is_file_id:
            return self.secret()
        if len(kinds) == 1:
            books = {self.scripts.book(receiver) for _, receiver in roles}
            book = books.pop() if len(books) == 1 else None
            methods = {method for method, _ in roles}
            replaced = self.structural(
                node,
                kinds.pop(),
                value,
                book,
                "openById" if "openById" in methods else roles[0][0],
                unique=self._constant_is_unique(node),
            )
            if replaced is not None:
                return replaced
        elif len(kinds) > 1 and not self.limited and (kinds - {"property", "trigger"}):
            books = {self.scripts.book(receiver) for _, receiver in roles}
            if any(not self.context.reveals(book) for book in books):
                return self.hidden("text", value)
        parent = node.parent
        if (
            parent is not None
            and parent.type == "pair"
            and parent.child_by_field_name("key") == node
            and PROPERTY_KEY.fullmatch(value)
        ):
            return value
        return self.fragment(node, value)

    def fragment(self, node, value: str) -> str:
        """Text with no structural role of its own: hidden when it helps name something in a book not shown."""
        kinds = frozenset() if self.limited else self.undisclosed_use(node)
        if (
            not kinds
            or self.safe_constant(value)
            or TEMPLATE_A1.fullmatch(value)
            or (kinds == {"range"} and A1.fullmatch(value))
        ):
            return self.plain(value)
        return self.secret() if contains_secret(value) else self.hidden("text", value)

    def undisclosed_use(self, node) -> frozenset:
        """What the whole expression around a literal (template, concatenation, choice) names in books not shown."""
        top, path = node, [node]
        while top not in self._undisclosed and (parent := top.parent) is not None:
            if not (
                parent.type
                in ("parenthesized_expression", "ternary_expression", "template_substitution", "template_string")
                or (
                    parent.type == "binary_expression"
                    and text(parent.child_by_field_name("operator")) in ("+", "||", "&&", "??")
                )
            ):
                break
            top = parent
            path.append(top)
        if top not in self._undisclosed:
            kinds = set()
            for method, receiver, index in self.roles(top):
                kind = self.kind(method, receiver, index)
                if kind == "value" and re.search(r"[`'\"]=", text(top)):
                    kind = "formula"
                if kind in ("file", "sheet", "range", "named", "formula") and not self.context.reveals(
                    self.scripts.book(receiver)
                ):
                    kinds.add(kind)
            self._undisclosed[top] = frozenset(kinds)
        for part in path:
            self._undisclosed[part] = self._undisclosed[top]
        return self._undisclosed[top]

    def structural(self, node, kind, value, book, method, *, unique=True):
        # unique=False only downgrades the recorded reference below; the
        # label/masking returned for this literal stays exactly as before.
        if kind == "file" and ID.fullmatch(value):
            spreadsheet = method == "openById"
            self.refer(node, method, value if spreadsheet and unique else None)
            if spreadsheet:
                if self.context.reveals(value):
                    return value
                self.counts["id"] += 1
                return self.alias(self.names.spreadsheet(value), value)
            # It may be the ID of a spreadsheet not selected for detail: shown only when it is a selected one.
            return value if self.context.reveals(value, seen=False) else self.hidden("id", value, "ファイルID")
        if kind == "url":
            self.refer(node, method, file_id(value, True) if unique else None)
            return self.url(value)
        if kind == "sheet":
            existing = method != "insertSheet"
            label = self.sheet_label(book if existing else None, value)
            self.refer(
                node,
                method,
                book,
                label,
                matched=bool(existing and book and unique and self.names.resolve(book, "sheet", value)),
            )
            return label
        if kind == "named":
            if self.context.reveals(book):
                label = value
            elif book is None:
                label = self.hidden("unresolved", value, "未解決名前付き範囲")
            else:
                label = self.alias(self.names.named_range(book, value), value)
            self.refer(
                node, method, book, label, matched=bool(book and unique and self.names.resolve(book, "named", value))
            )
            return label
        if kind == "range":
            sheet, sep, coord = value.rpartition("!")
            if not sep:
                return value if A1.fullmatch(coord) else None
            parsed = syntax.parse_sheet_prefix(sheet + "!")
            if parsed is None or not A1.fullmatch(coord):
                self.refer(node, method, book, matched=False)
                return self.free_text(value) if self.context.reveals(book) else self.hidden("text", value)
            title, quoted = parsed
            label = self.sheet_label(book, title)
            self.refer(
                node, method, book, label, matched=bool(book and unique and self.names.resolve(book, "sheet", title))
            )
            return value if self.context.reveals(book) else syntax.format_sheet_prefix(label, quoted) + coord
        if kind == "formula":
            if self.context.reveals(book):
                return self.free_text(value)
            from .redact import Aliases, ReferenceNames, _formula

            self.counts["formula"] += 1
            # The same rules and labels as formulas in the limited structure; tabs of an unknown file stay unresolved.
            return _formula(value, _SheetLabels(self, book), ReferenceNames(self.names, book, "named"), None, Aliases())
        if kind in ("property", "trigger") and PROPERTY_KEY.fullmatch(value):
            return value
        return None

    # --- the walk ----------------------------------------------------------------------------
    def run(self, tree, source: bytes) -> str:
        self._contexts.clear()
        self._roots.clear()
        self._secrets.clear()
        self._undisclosed.clear()
        self.source, self.pos, self.pieces = source, 0, []
        self.emit(tree.root_node)
        self.gap(len(source))
        return "".join(shown for _, shown in self.pieces)

    def gap(self, start):
        if start == self.pos:
            return
        between = self.source[self.pos : start].decode("utf-8")
        if between.strip():
            raise Withheld("解析できない文字があります．")
        self.piece(start, between)

    def piece(self, end, value):
        """Emit value in place of the original bytes up to end."""
        self.pieces.append((self.source[self.pos : end].decode("utf-8"), value))
        self.pos = end

    def put(self, node, value):
        self.gap(node.start_byte)
        self.piece(node.end_byte, value)

    def _literal_will_record(self, node, method) -> bool:
        """このリテラルが openById/openByUrl の構造参照として記録されるか．"""
        if node.type == "string":
            value = unescape(text(node)[1:-1])
        elif node.type == "template_string" and not any(
            child.type == "template_substitution" for child in node.children
        ):
            value = unescape(text(node)[1:-1])
        else:
            return False
        if method == "openById" and not ID.fullmatch(value):
            return False
        if method == "openByUrl" and file_id(value, True) is None:
            return False
        if self.sensitive_context(node) or self.split_secret(node):
            return False
        parent = node.parent
        if parent is not None and parent.type == "pair" and parent.child_by_field_name("value") == node:
            # roles が数えるのは変数宣言のオブジェクトメンバーのみである．
            holder = parent.parent.parent if parent.parent is not None else None
            return holder is not None and holder.type == "variable_declarator"
        return parent is not None and parent.type in ("variable_declarator", "assignment_expression", "arguments")

    def _open_call_recorded_here(self, arg, method) -> bool:
        """呼び出し側ファイル内で，この引数のリテラル参照が記録されるか．

        定義が別ファイルにある場合は追跡を広げず記録されないとみなす
        （定義側ファイルでの記録は従来どおりに残る）．
        """
        if arg is None:
            return False
        if arg.type in ("string", "template_string"):
            return self._literal_will_record(arg, method)
        name = key_of(unwrap(arg))
        if name is None:
            return False
        arg_root = arg
        while arg_root.parent is not None:
            arg_root = arg_root.parent
        for value in self.scripts.decls.get(name, []):
            if value is None:
                continue
            root = value
            while root.parent is not None:
                root = root.parent
            if root == arg_root and self._literal_will_record(value, method):
                return True
        return False

    def emit(self, node):
        if node.type == "string":
            self.put(node, quote(self.string_value(node, unescape(text(node)[1:-1])), text(node)[0]))
        elif node.type == "template_string":
            self.template(node)
        elif node.type == "regex":
            pattern = text(node.child_by_field_name("pattern"))
            flags = text(node.child_by_field_name("flags"))
            if contains_secret(pattern):
                body = self.secret()
            elif self.limited:
                body = self.hidden("regex", pattern, "正規表現")
            else:
                body = pattern
            self.put(node, f"/{body}/{flags}")
        elif node.type == "comment":
            body = text(node)
            if self.limited:
                self.counts["comment"] += 1
                hidden = (
                    "// 〈コメント〉" if body.startswith("//") else "/* 〈コメント〉" + "\n" * body.count("\n") + " */"
                )
            elif body.startswith("/*") and body.endswith("*/") and len(body) >= 4:
                hidden = "/*" + self.free_text(body[2:-2]).replace("*/", "* /") + "*/"
            else:
                hidden = self.free_text(body)
            self.put(node, hidden)
        elif node.child_count == 0:
            value = text(node)
            if (
                (not node.is_named and value == node.type)
                or (node.type in SAFE_NAMED and (IDENT.fullmatch(value) or NUMBER.fullmatch(value)))
                or (node.type == "optional_chain" and value == "?.")
                or (node.type == "private_property_identifier" and IDENT.fullmatch(value[1:]) and value[0] == "#")
            ):
                self.put(node, value)
            else:
                self.counts["unknown"] += 1
                self.put(node, UNKNOWN)
        else:
            for child in node.children:
                self.emit(child)
            if node.type == "call_expression":
                method, receiver, args = call_parts(node)
                if text(receiver) == "SpreadsheetApp" and method in ("getActiveSpreadsheet", "getActive"):
                    self.refer(node, method, self.context.bound)
                elif (
                    receiver is not None
                    and method in ("openById", "openByUrl")
                    and args
                    and not self._open_call_recorded_here(args[0], method)
                ):
                    # 別ファイルや判定できない値を渡す呼び出しは，このファイルの
                    # 参照に残らないため，呼び出し行に未解決として記録する．
                    # 値の追跡範囲と伏せ字の判定は変えない．
                    self.refer(node, method, None)

    def template(self, node):
        statics = [unescape(text(c)) for c in node.children if c.type in ("string_fragment", "escape_sequence")]
        secret = contains_secret("\0".join(statics)) or self.sensitive_context(node)
        static = not any(c.type == "template_substitution" for c in node.children)
        run = []

        def flush():
            if not run:
                return
            raw = "".join(text(c) for c in run)
            value = unescape(raw)
            if static:
                # A static template is a string literal: the same classification and
                # disclosure rules as a quoted string, whatever the spelling. In
                # particular string_value, not the blanket secret check above, decides
                # (a spreadsheet ID is high-entropy yet a structural label, not a secret).
                piece = self.string_value(node, value)
            elif secret:
                piece = self.secret()
            elif self.limited:
                piece = value if TEMPLATE_A1.fullmatch(value) else self.plain(value)
            else:
                piece = self.fragment(node, value)
            piece = piece.replace("\\", "\\\\").replace("`", "\\`").replace("${", "$\\{")
            self.gap(run[0].start_byte)
            self.piece(run[-1].end_byte, piece + "\n" * max(0, raw.count("\n") - piece.count("\n")))
            run.clear()

        for child in node.children:
            if child.type in ("string_fragment", "escape_sequence"):
                run.append(child)
                continue
            flush()
            if child.type in ("template_substitution", "`"):
                self.emit(child)
            else:
                raise Withheld("テンプレートを解析できません．")
        flush()


# --- files -------------------------------------------------------------------------------------


def parse(source: str):
    data = source.encode("utf-8")
    tree = parser().parse(data)
    return tree, data


def script(name: str, source: str, scripts: Scripts, tree=None, data=None) -> Result:
    if tree is None:
        tree, data = parse(source)
    redactor = Redactor(scripts, name)
    if tree.root_node.has_error or any(n.type.startswith("jsx") for n in walk(tree.root_node)):
        return Result(name, None, "構文を解析できないため，本文を共有しません．")
    try:
        body = redactor.run(tree, data)
    except RecursionError:
        return Result(name, None, "式の入れ子が深いため，本文を共有しません．")
    except Withheld as exc:
        return Result(name, None, str(exc))
    return Result(
        name,
        body,
        counts=redactor.counts,
        references=redactor.references,
        pieces=redactor.pieces,
        aliases=redactor.aliases,
    )


def walk(node):
    stack = [node]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(node.children)


def manifest(name: str, source: str, context: Context) -> Result:
    """appsscript.json: keep the settings that describe behaviour, hide the rest."""
    redactor = Redactor(Scripts(context), name)
    keep = {
        "timeZone",
        "runtimeVersion",
        "exceptionLogging",
        "executeAs",
        "access",
        "userSymbol",
        "version",
        "developmentMode",
        "webapp",
        "executionApi",
        "addOns",
        "sheets",
    }
    known = keep | {
        "dependencies",
        "libraries",
        "libraryId",
        "enabledAdvancedServices",
        "serviceId",
        "oauthScopes",
        "urlFetchWhitelist",
        "addOnType",
        "logoUrl",
        "name",
        "enabled",
        "useLocaleFromApp",
        "homepageTrigger",
        "onFileScopeGrantedTrigger",
        "openLinkUrlPrefixes",
        "universalActions",
        "function",
        "parameters",
        "action",
        "actionName",
        "source",
    }
    try:
        document = json.loads(source)
    except ValueError, RecursionError:
        return Result(name, None, "JSONとして読めないため，本文を共有しません．")

    def clean(value, key=""):
        if isinstance(value, dict):
            output = {}
            for field_name, item in value.items():
                if SENSITIVE_NAME.search(field_name) and field_name.casefold() != "oauthscopes":
                    redactor.counts["secret"] += 1
                    output[SECRET] = SECRET
                elif context.disclosure != "full" and field_name not in known:
                    redactor.counts["unknown_manifest_field"] += 1
                else:
                    output[
                        field_name if PROPERTY_KEY.fullmatch(field_name) else redactor.hidden("text", field_name)
                    ] = clean(item, field_name)
            return output
        if isinstance(value, list):
            return [clean(v, key) for v in value]
        if not isinstance(value, str):
            return value
        if key == "oauthScopes" and re.fullmatch(r"https://www\.googleapis\.com/auth/[\w./-]+", value):
            return value
        if key in ("libraryId", "scriptId"):
            return (
                value
                if not redactor.limited and not contains_secret(value)
                else redactor.hidden("id", value, "スクリプトID")
            )
        if key == "urlFetchWhitelist":
            return redactor.url(value) if not contains_secret(value) else redactor.secret()
        if key in keep and re.fullmatch(r"[\w./+-]{0,64}", value) and not contains_secret(value):
            return value
        return redactor.plain(value) if not contains_secret(value) else redactor.secret()

    body = json.dumps(clean(document), ensure_ascii=False, indent=2) + "\n"
    return Result(name, body, counts=redactor.counts)


def _joined_hides_secret(value: str, *, url_attr: bool) -> bool:
    """Whether removing scriptlet markers exposes a secret split across them.

    Per-piece checks cannot see a credential or a sensitive query name that a
    scriptlet sits inside; the joined value gets the same contains_secret and
    URL checks url() would apply to the whole attribute value.
    """
    combined = re.sub(r"__spsheet_scriptlet_\d+__", "", value)
    if contains_secret(combined):
        return True
    if not url_attr:
        return False
    if re.match(r"https?://", combined):
        try:
            parts = urlsplit(combined)
            _ = parts.port
        except ValueError:
            return True
        if "@" in parts.netloc or (parts.hostname or "").rstrip(".").endswith(SECRET_HOSTS):
            return True
        sheet = (
            re.match(r"/spreadsheets/d/([a-zA-Z0-9_-]{20,})", parts.path)
            if parts.hostname == "docs.google.com"
            else None
        )
        if any(high_entropy(seg) and not (sheet and seg == sheet.group(1)) for seg in parts.path.split("/")):
            return True
        pairs = parse_qsl(parts.query, keep_blank_values=True)
    else:
        pairs = parse_qsl(combined.split("?", 1)[1].split("#", 1)[0] if "?" in combined else "", keep_blank_values=True)
    return any(SENSITIVE_QUERY.search(k) or high_entropy(v) for k, v in pairs)


class _Html(HTMLParser):
    """Rebuild an HtmlService template: tags and attribute names stay, text is treated like strings."""

    SAFE_ATTRS = {"id", "class", "type", "rel", "charset", "method", "lang", "for", "role", "name"}

    def __init__(self, redactor: Redactor):
        super().__init__(convert_charrefs=False)
        self.redactor = redactor
        self.out = []
        self.in_script = self.in_style = False

    def keep_markers(self, value, replace):
        """Scriptlet markers stay in place; only the text around them is replaced."""
        parts = re.split(r"(__spsheet_scriptlet_\d+__)", value)
        return "".join(p if i % 2 else (replace(p) if p.strip() else p) for i, p in enumerate(parts))

    def value(self, value):
        r = self.redactor
        return self.keep_markers(value, lambda part: r.secret() if contains_secret(part) else r.plain(part))

    def handle_starttag(self, tag, attrs):
        self.out.append(self.tag(tag, attrs, ">"))
        self.in_script = tag == "script" and all(
            v in (None, "", "text/javascript", "module") for k, v in attrs if k == "type"
        )
        self.in_style = tag == "style"

    def handle_startendtag(self, tag, attrs):
        self.out.append(self.tag(tag, attrs, " />"))

    def tag(self, tag, attrs, end):
        parts = [tag]
        for key, value in attrs:
            if not re.fullmatch(r"[\w:.-]+", key):
                raise Withheld("HTMLの属性を解析できません．")
            if value is None:
                parts.append(key)
                continue
            if key.startswith("on"):
                replaced = self.code(value)
            elif "__spsheet_scriptlet_" in value:
                # A scriptlet inside the value must survive rebuilding; url() would
                # drop the path, query or fragment it stands in and lose the marker.
                # The joined value still gets the whole-value secret checks, so a
                # credential split by a scriptlet is hidden as a whole.
                if _joined_hides_secret(value, url_attr=key in ("href", "src", "action")):
                    replaced = self.keep_markers(value, lambda part: self.redactor.secret())
                else:
                    replaced = self.value(value)
            elif key in ("href", "src", "action"):
                replaced = self.redactor.url(value) if re.match(r"https?://", value) else self.value(value)
            elif (
                key in self.SAFE_ATTRS
                and re.fullmatch(r"[A-Za-z0-9_ .:/-]{0,64}", value)
                and not contains_secret(value)
            ):
                replaced = value
            else:
                replaced = self.value(value)
            parts.append(f'{key}="{replaced.replace(chr(34), "&quot;")}"')
        return "<" + " ".join(parts) + end

    def code(self, value):
        result = script(self.redactor.name, value, self.redactor.scripts)
        if result.text is None:
            return self.redactor.secret() if contains_secret(value) else self.redactor.hidden("text", value, "コード")
        self.redactor.merge(result)
        return result.text

    def handle_endtag(self, tag):
        self.in_script = self.in_style = False
        self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if self.in_script:
            self.out.append(self.code(data))
        elif not data.strip():
            self.out.append(data)
        elif self.in_style and self.redactor.limited:
            r = self.redactor
            # Only newlines inside replaced pieces are lost; whitespace-only pieces
            # and scriptlet markers already carry theirs, so counting the whole
            # data would double-count them and grow the shared text's line count.
            pieces, lost = [], 0
            for index, part in enumerate(re.split(r"(__spsheet_scriptlet_\d+__)", data)):
                if index % 2 or not part.strip():
                    pieces.append(part)
                else:
                    lost += part.count("\n")
                    pieces.append(r.secret() if contains_secret(part) else r.hidden("text", part, "スタイル"))
            self.out.append("".join(pieces) + "\n" * lost)
        else:
            r = self.redactor

            def replace(part):
                lead = part[: len(part) - len(part.lstrip())]
                tail = part[len(part.rstrip()) :]
                body = part.strip()
                if r.limited:
                    shown = r.secret() if contains_secret(body) else r.hidden("text", body, "テキスト")
                else:
                    shown = r.free_text(body)
                return lead + shown + tail

            self.out.append(self.keep_markers(data, replace))

    def handle_comment(self, data):
        r = self.redactor
        r.counts["comment"] += 1
        self.out.append("<!-- 〈コメント〉 -->" if r.limited else f"<!--{r.free_text(data).replace('--', '- -')}-->")

    def handle_entityref(self, name):
        self.out.append(f"&{name};" if re.fullmatch(r"\w{1,10}", name) else UNKNOWN)

    def handle_charref(self, name):
        self.out.append(f"&#{name};" if re.fullmatch(r"x?[0-9a-fA-F]{1,6}", name) else UNKNOWN)

    def handle_decl(self, decl):
        self.out.append(f"<!{decl}>" if decl.lower().startswith("doctype") else UNKNOWN)

    def handle_pi(self, data):
        raise Withheld("HTMLの処理命令を解析できません．")

    def unknown_decl(self, data):
        raise Withheld("HTMLの宣言を解析できません．")


def html(name: str, source: str, scripts: Scripts) -> Result:
    """Scriptlets (<? ?>, <?= ?>, <?!= ?>) are code; they are processed as script and put back in place."""
    redactor = Redactor(scripts, name)
    pieces = {}

    def stash(match):
        marker = f"__spsheet_scriptlet_{len(pieces)}__"
        code = match.group(2)
        if (match.group(1) or "") in ("=", "!="):
            processed = script(name, "(" + code + ")", scripts)
            body = processed.text[1:-1] if processed.text is not None else None
        else:
            processed = script(name, code, scripts)
            body = processed.text
        if body is None:
            raise Withheld(processed.reason)
        redactor.merge(processed)
        pieces[marker] = f"<?{match.group(1) or ''}{body}?>"
        return marker

    try:
        rebuilt = SCRIPTLET.sub(stash, source)
        builder = _Html(redactor)
        builder.feed(rebuilt)
        builder.close()
        body = "".join(builder.out)
    except Withheld as exc:
        return Result(name, None, str(exc))
    for marker, value in pieces.items():
        if marker not in body:
            return Result(name, None, "HTMLとスクリプトの境界を解析できません．")
        body = body.replace(marker, value)
    if "__spsheet_scriptlet_" in body:
        return Result(name, None, "HTMLとスクリプトの境界を解析できません．")
    return Result(name, body, counts=redactor.counts, references=redactor.references, aliases=redactor.aliases)


def process(files: dict[str, str], context: Context) -> list[Result]:
    """Process one Apps Script project: {file name: text} -> results in the same order."""
    trees = {}
    for name, source in files.items():
        if name.lower().endswith((".gs", ".js")) and len(source) <= LIMIT:
            trees[name] = parse(source)
    scripts = Scripts(context, [tree for tree, _ in trees.values()])
    for name, source in files.items():
        if len(source) <= LIMIT and name.lower().endswith((".html", ".htm")):
            for match in SCRIPTLET.finditer(source):
                tree, _ = parse(match.group(2))
                if not tree.root_node.has_error:
                    scripts.collect(tree.root_node)
    results = []
    for name, source in files.items():
        context.file_revealed.clear()
        if len(source) > LIMIT:
            result = Result(name, None, "大きすぎるため，本文を共有しません．")
        elif name in trees:
            tree, data = trees[name]
            result = script(name, source, scripts, tree, data)
        elif name.lower().endswith((".html", ".htm")):
            result = html(name, source, scripts)
        elif name.rsplit("/", 1)[-1] == "appsscript.json":
            result = manifest(name, source, context)
        else:
            result = Result(name, None, "対象外のファイルです．")
        result.revealed = frozenset(context.file_revealed)
        results.append(result)
    return results
