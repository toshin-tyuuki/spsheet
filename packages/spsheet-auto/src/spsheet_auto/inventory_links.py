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
from spsheet_get import gas_redact, gas_scope
from spsheet_get.dependencies import load_structure

from .inventory_fetch import _link

# 辺にする末端の呼び出し．getSheetByName / getRange は，受け手のブックを辿るためだけに使う．
_CANDIDATES = {
    **dict.fromkeys(("getValues", "getValue", "getResponses", "getItemResponses"), "readCandidate"),
    **dict.fromkeys(("setValues", "setValue", "appendRow"), "writeCandidate"),
}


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
    if category in ("pivot", "chart", "dynamic"):
        return category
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


def _gas_links_in_tree(script_id, root, project, parent, effective_kind):
    """1ファイルの構文木から参照リンクを出す（行番号はこのファイルのもの）．"""
    links = []

    def ask(question, node, unknown):
        """式が深すぎる，または辿る手数が上限を超えた問いは，未確定とする．"""
        try:
            return question(node)
        except RecursionError, gas_scope.Exhausted:
            return unknown

    def add(node, relation, to_kind, to_id):
        resolved = to_kind != "unknown" and to_id is not None
        links.append(_link("script", script_id, relation, to_kind, to_id, resolved, line=node.start_point[0] + 1))

    def target(origin):
        """値の出所（gas_scope.Project.origins）を（種別，ID）の組にする．"""
        source, app, method, value = origin
        if source == "event":
            if parent is None:
                return "spreadsheet", None
            return (effective_kind if effective_kind in ("spreadsheet", "form") else "unknown"), parent
        kind = "spreadsheet" if app == "SpreadsheetApp" else "form"
        if source == "active":
            return kind, parent if effective_kind == kind else None
        if method == "openById":
            return kind, value if _is_book_id(value) else None
        if value is not None and "/forms/" in value:
            kind = "form"
        elif value is not None and "/spreadsheets/" in value:
            kind = "spreadsheet"
        return kind, gas_redact.file_id(value, True) if value is not None else None

    def book(node):
        """式が属するブックを（種別，ID）の組で返す．辿れない受け手は None．"""
        origins = ask(project.origins, node, {None})
        if not origins or None in origins:
            return None
        books = {target(origin) for origin in origins}
        if len(books) == 1:
            return books.pop()
        # 候補が割れても種別がそろえば，受け手の種別だけは分かる．
        # IDは一意でないため相手不明として残し，種別まで割れる場合は辿れない．
        kinds = {kind for kind, _ident in books}
        return (kinds.pop(), None) if len(kinds) == 1 else None

    for node in gas_scope.walk(root):
        if node.type == "call_expression":
            method, receiver, args = gas_scope.call_parts(node)
            opens = method in gas_scope.OPEN_METHODS
            if opens or any(method in methods for methods in gas_scope.ACTIVE_METHODS.values()):
                app = ask(project.app, receiver, None)
                if app is not None and opens:
                    value = ask(project.string, args[0], None) if args else None
                    add(node, method, *target(("open", app, method, value)))
                elif app is not None and method in gas_scope.ACTIVE_METHODS[app]:
                    add(node, method, *target(("active", app, method, None)))
            elif method in _CANDIDATES and receiver is not None and (found := book(receiver)) is not None:
                add(node, _CANDIDATES[method], *found)
        elif node.type == "member_expression" and gas_scope.property_name(node) in ("source", "range"):
            for origin in ask(project.origins, node, set()):
                if origin is not None and origin[0] == "event":
                    add(node, f"event.{origin[2]}", *target(origin))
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
    trees = [gas_scope.parser().parse(_source_text(source).encode("utf-8")) for source in sources]
    project = gas_scope.Project(trees)
    return [
        link
        for tree in trees
        for link in _gas_links_in_tree(script_id, tree.root_node, project, parent, effective_kind)
    ]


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
