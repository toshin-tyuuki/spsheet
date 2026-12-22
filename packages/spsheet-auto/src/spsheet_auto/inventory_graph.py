"""棚卸し結果の関係を読み，起点からたどる．

端末の表示，AI向けの要約，相関図が共通で使う．表示の文章は持たない．
"""


def entries(data, key):
    value = data.get(key) if isinstance(data, dict) else None
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


# 関係（relations）の種別は script／form／spreadsheet を基本とし，複数形も受ける．
# 辺の方向は参照・結び付きの方向であり，実際のデータの流れとは限らない．
# boundTo は結び付き，responsesTo は回答の書き込み先，IMPORTRANGE は参照の方向
# （データは参照先から参照元へ流れる）として扱い，入出力として確定扱いしない．
# readCandidate は実行されれば対象→GAS，writeCandidate はその逆向きの候補であり，
# 実績や転送は確定しない．
KIND_LABELS = {"spreadsheet": "スプレッドシート", "form": "フォーム", "script": "スクリプト", "unknown": "不明"}
_KIND_ALIASES = {"spreadsheets": "spreadsheet", "forms": "form", "scripts": "script", "gas": "script"}
RELATION_LABELS = {
    "boundTo": "結び付き",
    "responsesTo": "回答先",
    "IMPORTRANGE": "参照",
    "readCandidate": "読み込み候補",
    "writeCandidate": "書き込み候補",
}


def has_list(data, key):
    return isinstance(data, dict) and isinstance(data.get(key), list)


def _kind(value):
    if not isinstance(value, str) or not value.strip():
        return None
    folded = value.strip().casefold()
    return _KIND_ALIASES.get(folded, folded)


def _node(kind, ident):
    return (_kind(kind), ident if isinstance(ident, str) and ident else None)


def file_names(data):
    """IDからファイル名やGASのタイトルを引く表．"""
    names = {}
    for key, id_key, name_key in (
        ("spreadsheets", "id", "name"),
        ("forms", "id", "name"),
        ("scriptProjects", "scriptId", "title"),
        ("scriptFiles", "id", "name"),
    ):
        for entry in entries(data, key):
            ident, name = entry.get(id_key), entry.get(name_key)
            if isinstance(ident, str) and isinstance(name, str) and name:
                names.setdefault(ident, name)
    return names


def relations_of(data):
    return entries(data, "relations")


def edge_nodes(entry):
    return (_node(entry.get("fromKind"), entry.get("fromId")), _node(entry.get("toKind"), entry.get("toId")))


def is_resolved(entry):
    return entry.get("resolved") is True and bool(entry.get("toId"))


def _is_same_book_tab_reference(entry):
    """同一ブック内の別タブへの参照か．ブック単位では自己参照に見えるだけである．

    位置でタブが特定できない参照は，生成側が同じブック内の参照として
    出すものだけなので別タブ参照として扱う．両タブが同一と分かる場合だけ除く．
    """
    if entry.get("relation") != "reference":
        return False
    source, dest = edge_nodes(entry)
    if source != dest or source[0] != "spreadsheet" or not source[1]:
        return False
    location = entry.get("location") if isinstance(entry.get("location"), dict) else {}
    sheet_id, target_sheet_id = location.get("sheetId"), location.get("targetSheetId")
    if type(sheet_id) is int and type(target_sheet_id) is int and sheet_id == target_sheet_id:
        return False
    return True


def relation_checks(data):
    """確認記録を {kind, id, status, reason} に正規化する．未知の形式は落とさず保持する．"""
    checks = []
    for entry in entries(data, "relationChecks"):
        kind = entry.get("kind") or entry.get("toKind") or entry.get("targetKind")
        ident = entry.get("id") or entry.get("toId") or entry.get("targetId")
        status = entry.get("status")
        checks.append(
            {
                "kind": _kind(kind),
                "id": ident if isinstance(ident, str) and ident else None,
                "status": status if isinstance(status, str) and status else None,
                "reason": entry.get("reason") if isinstance(entry.get("reason"), str) else None,
            }
        )
    return checks


def _known_nodes(data):
    """IDから種別を引くための既知ノード一覧（追跡対象が関係外でも見つけるため）．"""
    known = {}

    def add(kind, ident):
        if known.get(ident, (None,))[0] is None:  # 種別が分からない記録は，後から分かった種別で補う．
            known[ident] = (kind, ident)

    for key, kind in (("spreadsheets", "spreadsheet"), ("scriptFiles", "script"), ("forms", "form")):
        for entry in entries(data, key):
            if isinstance(entry.get("id"), str) and entry["id"]:
                add(kind, entry["id"])
    for entry in entries(data, "scriptProjects"):
        for field in ("scriptId", "parentId"):
            if isinstance(entry.get(field), str) and entry[field]:
                add("script" if field == "scriptId" else None, entry[field])
    for entry in relations_of(data):
        for node in edge_nodes(entry):
            if node[1]:
                add(*node)
    for check in relation_checks(data):
        if check["id"]:
            add(check["kind"], check["id"])
    return known


def _cycle_groups(directed):
    """各ノードに，辺の向きに沿って互いに行き来できる集まりの番号を付ける（Kosaraju法）．"""
    order, seen = [], set()
    for start in directed:
        if start in seen:
            continue
        seen.add(start)
        stack = [(start, iter(directed[start]))]
        while stack:
            node, following = stack[-1]
            for nxt in following:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append((nxt, iter(directed.get(nxt, ()))))
                    break
            else:
                order.append(node)
                stack.pop()
    reverse = {}
    for source, dests in directed.items():
        for dest in dests:
            reverse.setdefault(dest, []).append(source)
    group = {}
    for number, start in enumerate(reversed(order)):
        pending = [start]
        while pending:
            node = pending.pop()
            if node not in group:
                group[node] = number
                pending += reverse.get(node, ())
    return group


def trace_result(data, target_id, *, max_depth=None):
    """IDを起点に，辺の方向を保持したまま両方向へ幅優先で追跡する．

    下流だけ・上流だけを別に歩かず，1つの幅優先走査で両方向の隣接辺を
    辿るため，途中で向きが切り替わる経路も追える．表示用 hops と匿名
    ブリーフは同じ走査結果を使う．各関係は1回だけ記録する．確定した
    辺が無くても，未解決の関係の起点，一覧にだけある孤立ノード，関係の
    確認記録にだけあるIDを roots と visited に残すため，段数0でも起点
    は消えない．参照元が確定しない（fromId が None の）未解決の辺は，
    隣接辺には入れず，参照先が追跡範囲に入ったものだけを「参照元不明・
    未解決」として unresolved に残すため，循環判定や向きには影響しない．
    木を辿った先から戻る逆辺は記録済みとして跳ばす．到達
    済みノードへ向かう未記録の辺を ``repeated`` とする．そのうち辺の
    向きに沿って戻れる場合だけ ``cycle`` とし，同一方向の並行辺や合流，
    同一ブック内の別タブへの参照は循環ではなく到達済みとして扱う．
    辺は参照・結び付きの方向であり，
    データ流とは限らない．max_depth は辺の段数で，None は到達できる
    限り（循環で止まるまで）辿る．上限に達しても実際に未探索の辺が
    無い限り truncated は False とし，上限の外にある未解決の関係は
    unresolved へ入れない．結果は {found, roots, hops, unresolved,
    truncated, depth_of} を返す．
    """
    if max_depth is not None and max_depth < 0:
        raise ValueError("段数は0以上で指定してください．")
    target = str(target_id)
    relations = relations_of(data)
    adjacency = {}
    directed = {}
    unresolved_sources = set()
    unknown_from = []
    for index, entry in enumerate(relations):
        source, dest = edge_nodes(entry)
        if source[1] is None:
            # 参照元不明の未解決辺は隣接辺・循環判定に入れない．参照先が
            # 追跡範囲に入った場合だけ unresolved として後で残す．
            if dest[1] is not None and not is_resolved(entry):
                unknown_from.append((entry, dest))
            continue
        if dest[1] is None:
            unresolved_sources.add(source)
            continue
        adjacency.setdefault(source, []).append((index, entry, dest, "downstream"))
        adjacency.setdefault(dest, []).append((index, entry, source, "upstream"))
        if is_resolved(entry):
            directed.setdefault(source, []).append(dest)

    def edge_key(item):
        index, entry, other, direction = item
        relation = entry.get("relation") if isinstance(entry.get("relation"), str) else ""
        return (relation, other[0] or "", other[1] or "", direction, index)

    for edges in adjacency.values():
        edges.sort(key=edge_key)
    known = _known_nodes(data)
    root_nodes = {node for node in adjacency if node[1] == target}
    root_nodes.update(node for node in unresolved_sources if node[1] == target)
    if not root_nodes and target in known:
        root_nodes.add(known[target])
    roots = sorted(root_nodes, key=lambda node: (node[0] or "", node[1]))

    groups = _cycle_groups(directed)

    def has_directed_return(entry):
        """辺の向きに沿って先から元へ戻れる場合だけ，真の循環とする．"""
        if not is_resolved(entry):
            return False
        source, dest = edge_nodes(entry)
        if source == dest:
            # 同一ブック内の別タブへの参照は，ブック単位の循環ではない．
            return not _is_same_book_tab_reference(entry)
        return groups[source] == groups[dest]

    hops = []
    visited = set(roots)
    depth_of = {node: 0 for node in roots}
    frontier = list(roots)
    recorded = set()
    truncated = False
    depth = 0
    while frontier:
        if max_depth is not None and depth >= max_depth:
            truncated = any(
                node in unresolved_sources or any(index not in recorded for index, *_ in adjacency.get(node, []))
                for node in frontier
            )
            break
        depth += 1
        following = []
        for node in sorted(frontier, key=lambda item: (item[0] or "", item[1])):
            for index, entry, other, direction in adjacency.get(node, []):
                if index in recorded:
                    continue
                recorded.add(index)
                if direction == "upstream" and depth_of.get(other) == depth - 1:
                    # 同じ段数どうしの辺は，IDの順によらず，辺の向きのまま下流として示す．
                    direction, other = "downstream", node
                repeated = other in visited
                hops.append(
                    {
                        "direction": direction,
                        "depth": depth,
                        "edge": entry,
                        "fromNode": edge_nodes(entry)[0],
                        "toNode": edge_nodes(entry)[1],
                        "node": other,
                        "repeated": repeated,
                        "cycle": repeated and has_directed_return(entry),
                    }
                )
                if other not in visited:
                    visited.add(other)
                    depth_of[other] = depth
                    following.append(other)
        frontier = following

    if max_depth is not None and any(
        dest in visited and depth_of.get(dest, 0) + 1 > max_depth for _entry, dest in unknown_from
    ):
        truncated = True
    unresolved = []
    for entry in relations:
        source, dest = edge_nodes(entry)
        if source[1] is None:
            if (
                dest[1] is not None
                and not is_resolved(entry)
                and dest in visited
                and (max_depth is None or depth_of.get(dest, 0) + 1 <= max_depth)
            ):
                unresolved.append(entry)
            continue
        if dest[1] is not None or source not in visited:
            continue
        if max_depth is not None and depth_of.get(source, 0) + 1 > max_depth:
            continue
        unresolved.append(entry)
    return {
        "target": target,
        "found": bool(roots) or target in known,
        "known": known,
        "roots": roots,
        "hops": hops,
        "unresolved": unresolved,
        "truncated": truncated,
        "visited": visited,
        "depth_of": depth_of,
        "max_depth": max_depth,
    }


def find_targets(data, text):
    """IDまたは名前から追跡の起点を探し，候補のIDを返す．ID，名前の完全一致，部分一致の順に優先する．"""
    text = str(text).strip()
    if text in _known_nodes(data):
        return [text]
    folded = text.casefold()
    names = {ident: name.casefold() for ident, name in file_names(data).items()}
    exact = [ident for ident, name in names.items() if name == folded]
    return exact or [ident for ident, name in names.items() if folded in name] or [text]


def data_flow(relation):
    """辺の向きに対するデータの流れ．unknown は静的な参照で，入出力が確定しない．"""
    # readCandidate は辺（GAS→対象）と逆向きに，writeCandidate は同じ向きに流れる候補．
    return {
        "IMPORTRANGE": "reverse",
        "responsesTo": "forward",
        "boundTo": "none",
        "readCandidate": "reverse",
        "writeCandidate": "forward",
    }.get(relation, "unknown")
