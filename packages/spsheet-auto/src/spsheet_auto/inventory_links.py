"""棚卸し用の純粋なローカル参照抽出．

構造JSONは ``spsheet_get.dependencies.load_structure`` の結果だけを使い，
GASソースは構文木を静的に辿る．コードを実行せず，外部へ接続せず，
生のソース・数式・URL・セル値・シート名は出力しない．

各リンクは ``fromKind``，``fromId``，``relation``，``toKind``，``toId``，
``resolved`` を持つ．種別は ``script``，``form``，``spreadsheet`` のいずれかで，
種別が確定しないイベント参照だけ ``unknown`` とする．
確定できない ``toId`` は ``None`` である．``fromId`` が確定できない場合も
``None`` とする（構造JSONの未追跡・失敗 import など）．GASのリンクには
非機密な行番号だけを追加する．

``gas_links`` の ``parent_id`` / ``parent_kind`` は，コンテナの active 参照
（``SpreadsheetApp.getActiveSpreadsheet()`` など）とトリガーの ``e.source`` /
``e.range`` を解決するためだけに使う．親そのものへのリンクは，ソースに
参照がなくても追加しない．``parent_kind`` は ``spreadsheet`` / ``form`` /
``script`` のほか，棚卸しの ``bound`` といった表記も受け付ける．
親IDがあっても種別が ``unknown``（または未指定）の場合はシートと
断定せず，イベント参照は ``unknown`` の未確定リンクにする．
"""

from __future__ import annotations

from spsheet_core import ID
from spsheet_get import gas_redact
from spsheet_get.dependencies import load_structure

from .inventory_fetch import _link

_APPS = ("SpreadsheetApp", "FormApp")
_ACTIVE_SPREADSHEET = {
    "getActiveSpreadsheet",
    "getActive",
    "getActiveSheet",
    "getActiveRange",
}
# 値の取得・書き込みなどの末端呼び出しと，ブックの受け手を辿る連鎖の呼び出し．
# getSheetByName / getRange 自体は候補辺にせず，末端呼び出しの受け手解決に使う．
_READ_METHODS = {"getValues", "getValue"}
_FORM_READ_METHODS = {"getResponses", "getItemResponses"}
_WRITE_METHODS = {"setValues", "setValue", "appendRow"}
_CHAIN_METHODS = {
    "getSheetByName",
    "getSheets",
    "getSheetById",
    "getRange",
    "getRangeByName",
    "getDataRange",
    "getRangeList",
    "getParent",
    "getCell",
    "offset",
}
_ALL_READ_METHODS = _READ_METHODS | _FORM_READ_METHODS
_BOOK_METHODS = _CHAIN_METHODS | _ALL_READ_METHODS | _WRITE_METHODS
_BAD = object()


def _is_book_id(value):
    return isinstance(value, str) and bool(value) and bool(ID.fullmatch(value))


def _is_book_label(value):
    """実IDの形か，構造JSONのブック仮名の形か．"""
    if _is_book_id(value):
        return True
    try:
        from spsheet_get import redact

        return bool(redact.is_book_pseudonym(value))
    except Exception:
        return False


def _structure_to_id(candidate, from_id, resolved):
    if not isinstance(candidate, str) or not candidate:
        return None
    if resolved or candidate == from_id or _is_book_label(candidate):
        return candidate
    return None


def _structure_relation(entry):
    if entry.get("api") == "IMPORTRANGE":
        return "IMPORTRANGE"
    category = (entry.get("detail") or {}).get("category")
    if category == "named-range":
        return "named-range"
    if category == "pivot":
        return "pivot"
    if category == "dynamic":
        return "dynamic"
    if category in ("formula-issue", "setting-issue"):
        return "unresolved"
    return "reference"


def structure_links(path):
    """構造JSONからブック別の参照リンクを抽出する．

    ``load_structure`` が返す一覧を写す．IMPORTRANGE は参照元ブックから
    参照先ブックへのリンクにし，他の参照は同じブック内の参照として表す．
    未解決の参照も，参照先が確定できる場合はそのIDを残して
    ``resolved=False`` とする．重複するリンクは1件にまとめる．
    証拠文字列，タブ名，範囲，数式は出力しない．
    """
    try:
        _source, entries, _inventory, _keys = load_structure(path)
    except RecursionError:
        raise ValueError("構造JSONを確認できません．") from None
    links, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        detail = entry.get("detail") if isinstance(entry.get("detail"), dict) else {}
        origin = detail.get("origin_spreadsheet")
        from_id = origin if isinstance(origin, str) and origin else None
        target = entry.get("spreadsheet")
        if entry.get("api") != "IMPORTRANGE" and from_id is None and isinstance(target, str) and target:
            from_id = target
        resolved = entry.get("resolved") is True
        to_id = _structure_to_id(target, from_id, resolved)
        link = _link(
            "spreadsheet", from_id, _structure_relation(entry), "spreadsheet", to_id, resolved and to_id is not None
        )
        key = (link["fromKind"], link["fromId"], link["relation"], link["toKind"], link["toId"], link["resolved"])
        if key not in seen:
            seen.add(key)
            links.append(link)
    return links


def _parent_kind(parent_kind):
    if isinstance(parent_kind, str):
        kind = parent_kind.strip().lower()
        if kind == "unknown":
            return "unknown"
        if "form" in kind:
            return "form"
        if "script" in kind:
            return "script"
        if kind in ("spreadsheet", "sheet", "bound") or "sheet" in kind or "spreadsheet" in kind:
            return "spreadsheet"
    return None


class _SharedRoot:
    """プロジェクト全ファイルの最上位スコープだけを共有する表．

    関数スコープは共有しないため，あるファイルの関数内の宣言や引数が
    他のファイルに漏れることはない．各ファイルの最上位の宣言・代入・
    メンバー代入・オブジェクトメンバーを1回ずつ集めてまとめる．
    """

    __slots__ = ("declarators", "assignments", "member_assignments", "object_members", "root_ids")

    def __init__(self):
        self.declarators = {}
        self.assignments = {}
        self.member_assignments = {}
        self.object_members = {}
        self.root_ids = set()

    @classmethod
    def from_scopes(cls, scopes_list):
        shared = cls()
        for scopes in scopes_list:
            root_id = scopes._root_id
            shared.root_ids.add(root_id)
            for name, values in scopes.declarators.get(root_id, {}).items():
                shared.declarators.setdefault(name, []).extend(values)
            for name, values in scopes.assignments.get(root_id, {}).items():
                shared.assignments.setdefault(name, []).extend(values)
            for key, values in scopes.member_assignments.get(root_id, {}).items():
                shared.member_assignments.setdefault(key, []).extend(values)
            for (scope_id, name, member), values in scopes.object_members.items():
                if scope_id == root_id:
                    shared.object_members.setdefault((name, member), []).extend(values)
        return shared


class _Scopes:
    """1ファイル内の宣言を，関数とブロックのスコープごとに集める．

    最上位スコープの表だけは，プロジェクト共有（``_shared``）が付いた
    場合に全ファイル分を参照する．関数スコープはファイル内に閉じる．
    """

    def __init__(self, root):
        self.declarators = {}
        self.assignments = {}
        self.member_assignments = {}
        self.object_members = {}
        self.params = {root.id: set()}
        self._root_id = root.id
        self._shared = None
        assigned = []
        self._visit(root, (root.id,), assigned)
        for node, scopes in assigned:  # 後で現れる宣言にも結び付けるため，宣言を集めた後に登録する．
            self._assignment(node, scopes)

    def _declarators_for(self, scope, name):
        # 共有時は他ファイルの最上位スコープも共有表で引く．値ノードが
        # 別ファイルから辿られてきた場合も同様に扱うためである．
        if self._shared is not None and scope.id in self._shared.root_ids:
            return self._shared.declarators.get(name)
        return self.declarators.get(scope.id, {}).get(name)

    def _assignments_for(self, scope, name):
        if self._shared is not None and scope.id in self._shared.root_ids:
            return self._shared.assignments.get(name, [])
        return self.assignments.get(scope.id, {}).get(name, [])

    def _member_assignments_for(self, scope, key):
        if self._shared is not None and scope.id in self._shared.root_ids:
            return self._shared.member_assignments.get(key, [])
        return self.member_assignments.get(scope.id, {}).get(key, [])

    def _object_members_for(self, decl_scope_id, name, member):
        if self._shared is not None and decl_scope_id in self._shared.root_ids:
            return self._shared.object_members.get((name, member), [])
        return self.object_members.get((decl_scope_id, name, member), [])

    def _bucket(self, table, scope_id):
        return table.setdefault(scope_id, {})

    def _register_object(self, scope_id, name, value):
        if value is None or value.type != "object":
            return
        for pair in value.named_children:
            if pair.type != "pair":
                continue
            member = gas_redact.pair_key(pair)
            if member is None:
                continue
            member_value = pair.child_by_field_name("value")
            self.object_members.setdefault((scope_id, name, member), []).append(
                member_value if member_value is not None else _BAD
            )

    def _owner(self, scopes, name):
        """代入先の変数を宣言したスコープ．関数内に宣言がなければ，その関数のスコープ．"""
        return next(s for s in scopes if s in self.params or name in self.declarators.get(s, {}))

    def _shadow(self, pattern, scope_id):
        for part, _, _ in gas_redact.binding_targets(pattern):
            self._bucket(self.declarators, scope_id).setdefault(gas_redact.text(part), []).append(_BAD)

    def _visit(self, node, scopes, assigned):
        """scopes は内側から最上位までのスコープのID．self.params にあるものは関数か最上位である．"""
        function = next(s for s in scopes if s in self.params)
        if node.type in gas_redact.FUNCTIONS:
            if node.type in ("function_declaration", "generator_function_declaration"):
                name_node = node.child_by_field_name("name")
                if name_node is not None and name_node.type == "identifier":
                    self._bucket(self.declarators, function).setdefault(gas_redact.text(name_node), []).append(node)
            self.params[node.id] = {
                gas_redact.text(part)
                for parameter in gas_redact.parameters(node)
                for part, _, _ in gas_redact.binding_targets(parameter)
            }
        if node.type in gas_redact.BLOCKS:
            scopes = (node.id, *scopes)
        if node.type == "variable_declarator":
            kind = gas_redact.text(node.parent.child_by_field_name("kind")) or "var"
            self._declarator(node, gas_redact.declaration_scope(node, kind).id)
        elif node.type == "for_in_statement" and (kind := node.child_by_field_name("kind")) is not None:
            self._shadow(node.child_by_field_name("left"), gas_redact.declaration_scope(node, gas_redact.text(kind)).id)
        elif node.type == "catch_clause":
            self._shadow(node.child_by_field_name("parameter"), node.id)
        elif node.type == "assignment_expression":
            assigned.append((node, scopes))
        for child in node.children:
            self._visit(child, scopes, assigned)

    def _declarator(self, node, scope_id):
        name_node = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        bucket = self._bucket(self.declarators, scope_id)
        if name_node is not None and name_node.type == "identifier":
            name = gas_redact.text(name_node)
            bucket.setdefault(name, []).append(value if value is not None else _BAD)
            self._register_object(scope_id, name, value)
        else:
            self._shadow(name_node, scope_id)

    def _assignment(self, node, scopes):
        left = node.child_by_field_name("left")
        value = node.child_by_field_name("right")
        # assignment_expression の演算子は名前付きフィールドではないため子から探す．
        plain = not any(
            not child.is_named
            and gas_redact.text(child)
            in ("+=", "-=", "*=", "/=", "%=", "**=", "<<=", ">>=", ">>>=", "&=", "^=", "|=", "&&=", "||=", "??=")
            for child in node.children
        )
        stored = value if (plain and value is not None) else _BAD
        if left is None:
            return
        if left.type == "identifier":
            name = gas_redact.text(left)
            scope_id = self._owner(scopes, name)
            self._bucket(self.assignments, scope_id).setdefault(name, []).append(stored)
            if plain:
                self._register_object(scope_id, name, value)
        elif left.type == "member_expression":
            obj = left.child_by_field_name("object")
            prop = left.child_by_field_name("property")
            if obj is not None and obj.type == "identifier" and prop is not None and prop.type == "property_identifier":
                key = (gas_redact.text(obj), gas_redact.text(prop))
                self._bucket(self.member_assignments, self._owner(scopes, key[0])).setdefault(key, []).append(stored)
        else:
            for part, _, _ in gas_redact.binding_targets(left):
                name = gas_redact.text(part)
                self._bucket(self.assignments, self._owner(scopes, name)).setdefault(name, []).append(_BAD)

    def name_values(self, name_node):
        """名前の宣言・代入値の一覧．影になる宣言があればそこで止める．"""
        name = gas_redact.text(name_node)
        collected = []
        for scope in gas_redact.scope_chain(name_node):
            if name in self.params.get(scope.id, ()):
                collected.append(_BAD)
                break
            declarators = self._declarators_for(scope, name)
            assignments = self._assignments_for(scope, name)
            if declarators is not None:
                collected.extend(declarators)
                collected.extend(assignments)
                break
            collected.extend(assignments)
        return collected

    def string(self, node, depth=0):
        if node is None or node is _BAD or depth > 8:
            return None
        return gas_redact.constant_string(node, self._string_reference, depth)

    def _string_reference(self, node, depth):
        if node.type == "member_expression":
            return self.member_string(node, depth)
        if node.type == "identifier":
            return self._resolved_values(self.name_values(node), depth)
        return None

    def _single_string(self, values, depth):
        results = set()
        for value in values:
            if value is _BAD or value is None:
                return None
            resolved = self.string(value, depth + 1)
            if resolved is None:
                return None
            results.add(resolved)
        return results.pop() if len(results) == 1 else None

    def _resolved_values(self, values, depth):
        if not values:
            return None
        return self._single_string(values, depth)

    def member_string(self, node, depth=0):
        if node is None or depth > 8 or node.type != "member_expression":
            return None
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is None or obj.type != "identifier" or prop is None or prop.type != "property_identifier":
            return None
        return self._member(gas_redact.text(obj), gas_redact.text(prop), node, depth)

    def _member(self, obj_name, member, use_node, depth):
        chain = list(gas_redact.scope_chain(use_node))
        decl_scope_id, decl_values = None, []
        for scope in chain:
            if obj_name in self.params.get(scope.id, ()):
                return None
            declarators = self._declarators_for(scope, obj_name)
            assignments = self._assignments_for(scope, obj_name)
            if declarators is not None:
                decl_scope_id = scope.id
                decl_values = list(declarators) + list(assignments)
                break
            if assignments:
                decl_values.extend(assignments)
        if decl_scope_id is None:
            return None
        candidates = []
        for value in decl_values:
            if value is _BAD or value is None:
                return None
            if value.type == "object":
                members = self._object_members_for(decl_scope_id, obj_name, member)
                if not members:
                    return None
                candidates.extend(members)
            elif value.type == "identifier" and gas_redact.text(value) == obj_name:
                return None
            elif value.type in ("identifier", "member_expression"):
                # オブジェクト自体の別名はメンバーを辿らず未解決とする．
                return None
            else:
                return None
        for scope in chain:
            candidates.extend(self._member_assignments_for(scope, (obj_name, member)))
            if scope.id == decl_scope_id:
                break
        return self._single_string(candidates, depth)

    def app_name(self, node, depth=0):
        """識別子が SpreadsheetApp / FormApp 自体を指すか．"""
        if node is None or node.type != "identifier" or depth > 8:
            return None
        values = self.name_values(node)
        if not values:
            name = gas_redact.text(node)
            return name if name in _APPS else None
        apps = set()
        for value in values:
            if value is _BAD or value is None or value.type != "identifier":
                return None
            resolved = self.app_name(value, depth + 1)
            if resolved is None:
                return None
            apps.add(resolved)
        return apps.pop() if len(apps) == 1 else None

    def is_event_param(self, node):
        name = gas_redact.text(node)
        chain = list(gas_redact.scope_chain(node))
        for scope in chain:
            if name in self.params.get(scope.id, ()):
                return True
        return not self._declarators_for(chain[-1], name) and not self.name_values(node)


def _line(node):
    try:
        return int(node.start_point[0]) + 1
    except Exception:
        return None


def _gas_links_in_tree(script_id, root, scopes, parent, effective_kind):
    """1ファイルの構文木から参照リンクを出す（行番号はこのファイルのもの）．"""
    links = []

    def argument(node):
        if node is None:
            return None
        if node.type == "member_expression":
            return scopes.member_string(node)
        return scopes.string(node)

    def open_target(app, method, args):
        value = argument(args[0]) if args else None
        if method == "openById":
            to_kind = "spreadsheet" if app == "SpreadsheetApp" else "form"
            return to_kind, value if _is_book_id(value) else None
        to_id = gas_redact.file_id(value, True) if value is not None else None
        if value is not None and "/forms/" in value:
            to_kind = "form"
        elif value is not None and "/spreadsheets/" in value:
            to_kind = "spreadsheet"
        else:
            to_kind = "spreadsheet" if app == "SpreadsheetApp" else "form"
        return to_kind, to_id

    def event_target():
        if effective_kind in ("spreadsheet", "form"):
            return effective_kind, parent
        if parent is not None:
            return "unknown", parent
        return "spreadsheet", None

    def book(node, depth=0):
        """式が属するブックを (種別, ID) の組で返す．辿れない受け手は None．"""
        if node is None or depth > 12:
            return None
        if node.type == "parenthesized_expression":
            inner = gas_redact.unwrap(node)
            return book(inner, depth + 1) if inner is not node else None
        if node.type == "subscript_expression":
            return book(node.child_by_field_name("object"), depth + 1)
        if node.type == "call_expression":
            method, receiver, args = gas_redact.call_parts(node)
            app = scopes.app_name(receiver)
            if app is not None and method in ("openById", "openByUrl"):
                return open_target(app, method, args)
            if app == "SpreadsheetApp" and method in _ACTIVE_SPREADSHEET:
                return "spreadsheet", parent if effective_kind == "spreadsheet" else None
            if app == "FormApp" and method == "getActiveForm":
                return "form", parent if effective_kind == "form" else None
            if receiver is not None and method in _BOOK_METHODS:
                return book(receiver, depth + 1)
            return None
        if node.type == "member_expression":
            obj = node.child_by_field_name("object")
            prop = node.child_by_field_name("property")
            if (
                obj is not None
                and obj.type == "identifier"
                and gas_redact.text(obj) in ("e", "event")
                and prop is not None
                and prop.type == "property_identifier"
                and gas_redact.text(prop) in ("source", "range")
                and scopes.is_event_param(obj)
            ):
                return event_target()
            return None
        if node.type != "identifier":
            return None
        books = set()
        for value in scopes.name_values(node):
            if value is _BAD or value is None:
                return None
            found = book(value, depth + 1)
            if found is None:
                return None
            books.add(found)
        if len(books) == 1:
            return books.pop()
        # 候補が割れても種別がそろえば，受け手の種別だけは分かる．
        # IDは一意でないため相手不明として残し，種別まで割れる場合は辿れない．
        kinds = {kind for kind, _ident in books}
        return (kinds.pop(), None) if len(kinds) == 1 else None

    def visit(node):
        if node.type == "call_expression":
            method, receiver, args = gas_redact.call_parts(node)
            app = scopes.app_name(receiver)
            if app is not None and method in ("openById", "openByUrl"):
                to_kind, to_id = open_target(app, method, args)
                links.append(_link("script", script_id, method, to_kind, to_id, to_id is not None, line=_line(node)))
            elif app == "SpreadsheetApp" and method in _ACTIVE_SPREADSHEET:
                to_id = parent if effective_kind == "spreadsheet" else None
                links.append(
                    _link("script", script_id, method, "spreadsheet", to_id, to_id is not None, line=_line(node))
                )
            elif app == "FormApp" and method == "getActiveForm":
                to_id = parent if effective_kind == "form" else None
                links.append(_link("script", script_id, method, "form", to_id, to_id is not None, line=_line(node)))
            elif receiver is not None and method in _ALL_READ_METHODS:
                target = book(receiver)
                if target is not None:
                    links.append(
                        _link(
                            "script",
                            script_id,
                            "readCandidate",
                            target[0],
                            target[1],
                            target[0] != "unknown" and target[1] is not None,
                            line=_line(node),
                        )
                    )
            elif receiver is not None and method in _WRITE_METHODS:
                target = book(receiver)
                if target is not None:
                    links.append(
                        _link(
                            "script",
                            script_id,
                            "writeCandidate",
                            target[0],
                            target[1],
                            target[0] != "unknown" and target[1] is not None,
                            line=_line(node),
                        )
                    )
        elif node.type == "member_expression":
            obj = node.child_by_field_name("object")
            prop = node.child_by_field_name("property")
            if (
                obj is not None
                and obj.type == "identifier"
                and gas_redact.text(obj) in ("e", "event")
                and prop is not None
                and prop.type == "property_identifier"
                and gas_redact.text(prop) in ("source", "range")
                and scopes.is_event_param(obj)
            ):
                to_kind, to_id = event_target()
                links.append(
                    _link(
                        "script",
                        script_id,
                        f"event.{gas_redact.text(prop)}",
                        to_kind,
                        to_id,
                        to_kind != "unknown" and to_id is not None,
                        line=_line(node),
                    )
                )
        for child in node.children:
            visit(child)

    visit(root)
    return links


def _source_text(source):
    if isinstance(source, (bytes, bytearray)):
        return bytes(source).decode("utf-8-sig")
    if isinstance(source, str):
        return source
    raise TypeError("GASのソースは文字列で渡してください．")


def gas_links_project(script_id, sources, *, parent_id=None, parent_kind=None):
    """プロジェクト内の複数ファイルから静的に参照リンクを抽出する．

    GASでは全ファイルが同じグローバルスコープを共有するため，最上位の
    宣言・代入・オブジェクトメンバーはファイル間で共有して解決する．
    関数内の引数やローカル宣言はファイル内に閉じ，影になる場合はそちらを
    優先する．同じ名前が複数ファイルで宣言・代入されて値が一意に決まら
    ない場合は未解決とし，受け手がシートのブックだと分かる読み書きは
    相手不明の辺として残す．行番号は呼び出し側ファイルのものを保つ．
    各ファイルの解析は1回だけ行い，実行も外部接続もしない．
    """
    if not isinstance(script_id, str) or not script_id:
        raise ValueError("scriptIdを確認してください．")
    parent = parent_id if isinstance(parent_id, str) and parent_id else None
    effective_kind = _parent_kind(parent_kind)
    parsed = []
    for source in sources:
        tree = gas_redact.parser().parse(_source_text(source).encode("utf-8"))
        parsed.append((tree, _Scopes(tree.root_node)))
    shared = _SharedRoot.from_scopes([scopes for _tree, scopes in parsed])
    links = []
    for tree, scopes in parsed:
        scopes._shared = shared
        links.extend(_gas_links_in_tree(script_id, tree.root_node, scopes, parent, effective_kind))
    return links


def gas_links(script_id, source, parent_id=None, parent_kind=None):
    """GAS文字列から静的に参照リンクを抽出する．

    ``SpreadsheetApp`` / ``FormApp`` の ``openById`` / ``openByUrl`` と，
    コンテナの active 参照，トリガーの ``e.source`` / ``e.range`` を対象にする．
    さらに，直接チェーン（``openById(...).getSheetByName(...).getRange(...)
    .getValues()`` など）と，値が定まる単一代入の変数経由の受け手について，
    ``getValues`` / ``getValue`` とフォームの ``getResponses`` 系を
    ``readCandidate``，``setValues`` / ``setValue`` / ``appendRow`` を
    ``writeCandidate`` として追加する（実行されればそれぞれ対象→GAS，
    GAS→対象へ流れる候補であり，実績や転送は確定しない）．
    引数は文字列リテラル，文字列連結，および同じスコープで一度だけ値が定まる
    定数・オブジェクトメンバーから解決する．再代入で値が割れる名前，関数
    引数などの影になる宣言，コメント・文字列・正規表現リテラル中の記述は
    参照として扱わない（文字列中にあるものは解決対象の文字列としてだけ読む）．
    受け手を静的に辿れない読み書き呼び出しは辺にしない．
    実行も外部接続もしない．
    """
    return gas_links_project(script_id, [source], parent_id=parent_id, parent_kind=parent_kind)
