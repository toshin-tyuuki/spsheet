"""保存した棚卸し結果を人が端末で確認する．

``spsheet-auto inventory-results`` の本体．結果の形式は棚卸しコマンドが
保存したものと変えず，読み取りだけを行う．結果にはファイル一覧がまとまっ
ているため，実行は人だけが行う．AIからの実行は，実行前フックとこのコマンド
自身が止める（--helpを除く）．
結果の中身は，人が指定した範囲だけを端末に表示する．
"""

import json
import re
from collections import Counter
from pathlib import Path

from spsheet_core import require_person

from . import inventory


def result_candidates(folder=None):
    """非公開フォルダ内の結果候補を新しい順（名前の降順）に返す．"""
    folder = Path(folder) if folder is not None else inventory.default_inventory_dir()
    if not folder.is_dir():
        return []
    names = {"credentials.json", "token.json"}
    files = [path for path in folder.glob("*.json") if path.is_file() and path.name.casefold() not in names]
    return sorted(files, key=lambda path: path.name, reverse=True)


# 端末の表示を操作できる文字．ファイル名は，共有相手など他人も付けられる．
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")


def _printable(value):
    if isinstance(value, str):
        return _UNPRINTABLE.sub("?", value)
    if isinstance(value, list):
        return [_printable(item) for item in value]
    if isinstance(value, dict):
        return {_printable(key): _printable(item) for key, item in value.items()}
    return value


def load_result(path):
    """非公開フォルダ内の結果を読み，形式を確認する．制御文字は「?」に置き換える．"""
    require_person()
    path = Path(path)
    try:
        inventory._check_private(path)
    except ValueError:
        raise inventory.InventoryError(
            f"結果ファイルは非公開フォルダに配置してください: {inventory.default_inventory_dir()}"
        ) from None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise inventory.InventoryError("結果ファイルが見つかりません．一覧を表示して名前を確認してください．") from None
    except OSError, UnicodeDecodeError, ValueError:
        raise inventory.InventoryError(
            "結果ファイルを読み取れません．ファイルが途中まで書き込まれた可能性があります．棚卸しを再実行してください．"
        ) from None
    if not isinstance(data, dict) or data.get("format_version") != inventory.FORMAT_VERSION:
        raise inventory.InventoryError(
            "結果ファイルの形式が現在の版と異なります．現在のコマンドで棚卸しを再実行してください．"
        )
    return _printable(data)


def _entries(data, key):
    value = data.get(key) if isinstance(data, dict) else None
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _failure_text(project):
    parts = []
    error = project.get("error") if isinstance(project.get("error"), dict) else None
    if error:
        parts.append(f"{error.get('endpoint', '?')} HTTP {error.get('httpStatus', '?')}")
    executions = project.get("executions") if isinstance(project.get("executions"), dict) else {}
    for name in ("metrics", "processes"):
        value = executions.get(name)
        if isinstance(value, dict) and isinstance(value.get("error"), dict):
            failure = value["error"]
            parts.append(f"{failure.get('endpoint', name)} HTTP {failure.get('httpStatus', '?')}")
    return "，".join(parts)


# 関係（relations）の種別は script／form／spreadsheet を基本とし，複数形も受ける．
# 辺の方向は参照・結び付きの方向であり，実際のデータの流れとは限らない．
# boundTo は結び付き，responsesTo は回答の書き込み先，IMPORTRANGE は参照の方向
# （データは参照先から参照元へ流れる）として扱い，入出力として確定扱いしない．
# readCandidate は実行されれば対象→GAS，writeCandidate はその逆向きの候補であり，
# 実績や転送は確定しない．
_KIND_LABELS = {"spreadsheet": "スプレッドシート", "form": "フォーム", "script": "スクリプト", "unknown": "不明"}
_KIND_ALIASES = {"spreadsheets": "spreadsheet", "forms": "form", "scripts": "script", "gas": "script"}
_RELATION_LABELS = {
    "boundTo": "結び付き",
    "responsesTo": "回答先",
    "IMPORTRANGE": "参照",
    "readCandidate": "読み込み候補",
    "writeCandidate": "書き込み候補",
}
# AI引き渡し用ブリーフで出せる関係はこの許可リストに限る．それ以外は "other" に落とす．
# 許可リストは生産側が固定で出す関係名だけを写し，任意文字列は受け付けない．
_BRIEF_RELATIONS = {
    "boundto": "boundTo",
    "responsesto": "responsesTo",
    "importrange": "IMPORTRANGE",
    "importxml": "IMPORTXML",
    "importhtml": "IMPORTHTML",
    "importdata": "IMPORTDATA",
    "importfeed": "IMPORTFEED",
    "readcandidate": "readCandidate",
    "writecandidate": "writeCandidate",
    "openbyid": "openById",
    "openbyurl": "openByUrl",
    "getactivespreadsheet": "getActiveSpreadsheet",
    "getactivesheet": "getActiveSheet",
    "getactiverange": "getActiveRange",
    "getactive": "getActive",
    "getactiveform": "getActiveForm",
    "event.source": "event.source",
    "event.range": "event.range",
    "library": "library",
    "reference": "reference",
    "named-range": "named-range",
    "pivot": "pivot",
    "dynamic": "dynamic",
    "unresolved": "unresolved",
}
# GASの静的参照など，入出力として確定扱いしない関係（候補辺は _flow_note で先に扱う）．
_STATIC_RELATIONS = frozenset(_BRIEF_RELATIONS.values()) - {"boundTo", "responsesTo", "IMPORTRANGE"}
_BRIEF_KINDS = {"script", "form", "spreadsheet"}


def _has_list(data, key):
    return isinstance(data, dict) and isinstance(data.get(key), list)


def _kind(value):
    if not isinstance(value, str) or not value.strip():
        return None
    folded = value.strip().casefold()
    return _KIND_ALIASES.get(folded, folded)


def _node(kind, ident):
    return (_kind(kind), ident if isinstance(ident, str) and ident else None)


def _names(data):
    """IDからファイル名やGASのタイトルを引く表．"""
    names = {}
    for key, id_key, name_key in (
        ("spreadsheets", "id", "name"),
        ("forms", "id", "name"),
        ("scriptProjects", "scriptId", "title"),
        ("scriptFiles", "id", "name"),
    ):
        for entry in _entries(data, key):
            ident, name = entry.get(id_key), entry.get(name_key)
            if isinstance(ident, str) and isinstance(name, str) and name:
                names.setdefault(ident, name)
    return names


def _counted(lines):
    """同じ行を1行にまとめ，件数を添える．数式の多い列では，同じ関係がセルの数だけ並ぶ．"""
    return [line if count == 1 else f"{line}（同じ関係 {count}件）" for line, count in Counter(lines).items()]


def _node_text(node, names):
    kind, ident = node
    label = _KIND_LABELS.get(kind, kind or "不明")
    if ident in names:
        label += f"「{names[ident]}」"
    return f"{label} {ident}" if ident else f"{label} （未確定）"


def _relations(data):
    return _entries(data, "relations")


def _edge_nodes(entry):
    return (_node(entry.get("fromKind"), entry.get("fromId")), _node(entry.get("toKind"), entry.get("toId")))


def _is_resolved(entry):
    return entry.get("resolved") is True and bool(entry.get("toId"))


def _is_same_book_tab_reference(entry):
    """同一ブック内の別タブへの参照か．ブック単位では自己参照に見えるだけである．

    位置でタブが特定できない参照は，生成側が同じブック内の参照として
    出すものだけなので別タブ参照として扱う．両タブが同一と分かる場合だけ除く．
    """
    if entry.get("relation") != "reference":
        return False
    source, dest = _edge_nodes(entry)
    if source != dest or source[0] != "spreadsheet" or not source[1]:
        return False
    location = entry.get("location") if isinstance(entry.get("location"), dict) else {}
    sheet_id, target_sheet_id = location.get("sheetId"), location.get("targetSheetId")
    if type(sheet_id) is int and type(target_sheet_id) is int and sheet_id == target_sheet_id:
        return False
    return True


def _relation_text(entry, names):
    source, target = _edge_nodes(entry)
    relation = entry.get("relation") if isinstance(entry.get("relation"), str) else ""
    label = _RELATION_LABELS.get(relation, relation or "関係不明")
    text = f"{_node_text(source, names)} --{label}({relation or '?'})--> {_node_text(target, names)}"
    return text if _is_resolved(entry) else f"{text}（未解決）"


def _unresolved_relations(data):
    return [entry for entry in _relations(data) if not _is_resolved(entry)]


def _relation_checks(data):
    """確認記録を {kind, id, status} に正規化する．未知の形式は落とさず保持する．"""
    checks = []
    for entry in _entries(data, "relationChecks"):
        kind = entry.get("kind") or entry.get("toKind") or entry.get("targetKind")
        ident = entry.get("id") or entry.get("toId") or entry.get("targetId")
        status = entry.get("status")
        checks.append(
            {
                "kind": _kind(kind),
                "id": ident if isinstance(ident, str) and ident else None,
                "status": status if isinstance(status, str) and status else None,
            }
        )
    return checks


def _check_is_ok(check):
    return check["status"] is not None and check["status"].casefold() == "ok"


def _script_candidates(data):
    """実行履歴から得た未確認GAS候補を正規化する．無い形式では None を返す。

    候補名は通常の要約・検索でのみ表示し，AI引き渡し用ブリーフには含めない．
    """
    value = data.get("scriptCandidates") if isinstance(data, dict) else None
    if not isinstance(value, dict):
        return None
    candidates = []
    raw = value.get("candidates")
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        count = entry.get("count")
        candidates.append(
            {
                "name": name if isinstance(name, str) and name else "（名前なし）",
                "count": count if isinstance(count, int) and not isinstance(count, bool) else None,
            }
        )
    status = value.get("status")
    return {
        "status": status if status in ("ok", "partial", "failed") else None,
        "truncated": value.get("truncated") is True,
        "candidates": candidates,
    }


def _candidate_summary_lines(data):
    parsed = _script_candidates(data)
    if parsed is None:
        return []
    note = "，一覧は打ち切られています" if parsed["truncated"] else ""
    lines = [
        f"実行履歴の未確認GAS候補　{len(parsed['candidates'])}件（status {parsed['status'] or '不明'}{note}）",
        "未確認のGAS候補:",
    ]
    for candidate in parsed["candidates"]:
        count = f"{candidate['count']}件" if candidate["count"] is not None else "件数不明"
        lines.append(f"- {candidate['name']}（{count}）")
    return lines


def _flow_note(relation, direction):
    """辺の種類と辿った向きから，データ流に関する注記を返す．確定扱いはしない．"""
    if relation == "IMPORTRANGE":
        if direction == "downstream":
            return "参照先であり，データは逆向き（参照先から参照元へ）流れます"
        return "参照元であり，データはこのIDから先方へ流れます"
    if relation == "boundTo":
        return "結び付きであり，入出力ではありません"
    if relation == "responsesTo":
        return "回答の書き込み先です"
    if relation == "readCandidate":
        return "実行されれば対象からGASへ流れる読み込み候補であり，実績や転送は確定しません"
    if relation == "writeCandidate":
        return "実行されればGASから対象へ流れる書き込み候補であり，実績や転送は確定しません"
    if relation in _STATIC_RELATIONS:
        return "静的な参照であり，入出力は確定しません"
    return ""


def _relation_summary_lines(data):
    """フォーム・関係・確認記録の件数と未解決・未処理を要約行にする．旧形式では未収録と明示する．"""
    if not (_has_list(data, "forms") or _has_list(data, "relations") or _has_list(data, "relationChecks")):
        return ["フォーム・関係（未収録）　旧形式の結果には含まれません．"]
    lines = []
    names = _names(data)
    relations = _relations(data)
    unresolved = _unresolved_relations(data)
    if _has_list(data, "relations"):
        lines.append(
            f"関係　{len(relations)}件（解決済み {len(relations) - len(unresolved)}件，未解決 {len(unresolved)}件）"
        )
    if unresolved:
        lines.append("未解決の関係:")
        lines.extend(_counted(f"- {_relation_text(entry, names)}" for entry in unresolved))
    if _has_list(data, "relationChecks"):
        checks = _relation_checks(data)
        not_ok = [check for check in checks if not _check_is_ok(check)]
        lines.append(f"関係の確認　{len(checks)}件（ok {len(checks) - len(not_ok)}件，okでない {len(not_ok)}件）")
        if not_ok:
            lines.append("未処理・失敗の確認:")
            for check in not_ok:
                lines.append(f"- {_node_text((check['kind'], check['id']), names)}（{check['status'] or '状態不明'}）")
        checked = {(check["kind"], check["id"]) for check in checks if check["id"]}
        missing = sorted(
            {
                _edge_nodes(entry)[1]
                for entry in relations
                if _edge_nodes(entry)[1][1] and _edge_nodes(entry)[1] not in checked
            },
            key=lambda node: (node[0] or "", node[1]),
        )
        if missing:
            lines.append("確認記録のない関係先:")
            lines.extend(f"- {_node_text(node, names)}（確認記録なし）" for node in missing)
    elif _has_list(data, "relations"):
        lines.append("関係の確認（未収録）　確認記録は含まれません．")
    return lines


def summarize_result(data, *, path=None):
    """結果の件数・内訳を端末表示用の文字列にまとめる．"""
    spreadsheets = _entries(data, "spreadsheets")
    script_files = _entries(data, "scriptFiles")
    projects = _entries(data, "scriptProjects")
    lines = []
    if path is not None:
        lines.append(f"ファイル　{Path(path).name}")
    lines.append(f"生成日時　{data.get('generated_at') or '不明'}")
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    if source.get("incompleteSearch") is True:
        lines.append("警告　Driveの検索が未完了のため，一覧は部分的な可能性があります．")
    drives = Counter(entry.get("driveId") or "（共有ドライブなし）" for entry in spreadsheets)
    drive_text = "，".join(
        f"{name} {count}件" for name, count in sorted(drives.items(), key=lambda item: (-item[1], item[0]))
    )
    lines.append(f"スプレッドシート　{len(spreadsheets)}件（{drive_text or 'なし'}）")
    lines.append(f"スクリプトファイル　{len(script_files)}件")
    forms = _entries(data, "forms")
    if _has_list(data, "forms"):
        lines.append(f"フォーム　{len(forms)}件")
    fetched = [project for project in projects if project.get("status") == "ok"]
    kinds = Counter(project.get("parentKind") or "unknown" for project in fetched)
    lines.append(
        f"scriptIdの照合　{len(projects)}件（成功 {len(fetched)}件，失敗 {len(projects) - len(fetched)}件，"
        f"結び付き {kinds.get('bound', 0)}件，独立型 {kinds.get('standalone', 0)}件，"
        f"不明 {kinds.get('unknown', 0)}件）"
    )
    lines.extend(_relation_summary_lines(data))
    failed_executions = [project for project in projects if _failure_text(project)]
    if failed_executions:
        lines.append("実行状況の取得に失敗したGAS:")
        for project in failed_executions:
            title = project.get("title") or "（タイトルなし）"
            lines.append(f"- {title}（{project.get('scriptId')}）{_failure_text(project)}")
    failed_projects = [project for project in projects if project.get("status") != "ok"]
    if failed_projects:
        lines.append("照合に失敗したscriptId:")
        for project in failed_projects:
            lines.append(f"- {project.get('scriptId')}（{_failure_text(project) or '不明'}）")
    lines.extend(_candidate_summary_lines(data))
    dated = [entry for entry in spreadsheets + script_files + forms if entry.get("modifiedTime")]
    if dated:
        lines.append("更新が古い順（最大5件）:")
        for entry in sorted(dated, key=lambda item: item["modifiedTime"])[:5]:
            lines.append(
                f"- {entry.get('name') or '（名前なし）'}（更新 {entry['modifiedTime']}，ID {entry.get('id')}）"
            )
    return "\n".join(lines)


def search_result(data, query):
    """名前・タイトル・IDに一致する項目だけを返す．大文字小文字は区別しない．"""
    folded = str(query).casefold()

    def hit(*values):
        return any(folded in str(value).casefold() for value in values if isinstance(value, str) and value)

    def relation_hit(entry):
        source, target = _edge_nodes(entry)
        return hit(source[1], target[1], source[0], target[0], entry.get("relation"))

    return {
        "spreadsheets": [entry for entry in _entries(data, "spreadsheets") if hit(entry.get("name"), entry.get("id"))],
        "scriptFiles": [entry for entry in _entries(data, "scriptFiles") if hit(entry.get("name"), entry.get("id"))],
        "scriptProjects": [
            entry
            for entry in _entries(data, "scriptProjects")
            if hit(entry.get("title"), entry.get("scriptId"), entry.get("parentId"))
        ],
        "forms": [entry for entry in _entries(data, "forms") if hit(entry.get("name"), entry.get("id"))],
        "relations": [entry for entry in _relations(data) if relation_hit(entry)],
        "scriptCandidates": [
            candidate for candidate in (_script_candidates(data) or {}).get("candidates", []) if hit(candidate["name"])
        ],
    }


def format_search(data, query):
    found = search_result(data, query)
    lines = [
        f"検索「{query}」: スプレッドシート {len(found['spreadsheets'])}件，"
        f"スクリプトファイル {len(found['scriptFiles'])}件，"
        f"scriptIdの照合 {len(found['scriptProjects'])}件，"
        f"フォーム {len(found['forms'])}件，関係 {len(found['relations'])}件"
    ]
    if isinstance(data, dict) and isinstance(data.get("scriptCandidates"), dict):
        lines[0] += f"，GAS候補 {len(found['scriptCandidates'])}件"
    for entry in found["spreadsheets"]:
        lines.append(
            f"- スプレッドシート {entry.get('name') or '（名前なし）'}"
            f"（ID {entry.get('id')}，更新 {entry.get('modifiedTime') or '不明'}）"
        )
    for entry in found["scriptFiles"]:
        lines.append(
            f"- スクリプトファイル {entry.get('name') or '（名前なし）'}"
            f"（ID {entry.get('id')}，更新 {entry.get('modifiedTime') or '不明'}）"
        )
    for entry in found["scriptProjects"]:
        lines.append(
            f"- GAS {entry.get('title') or '（タイトルなし）'}"
            f"（scriptId {entry.get('scriptId')}，{entry.get('parentKind') or '不明'}）"
        )
    for entry in found["forms"]:
        lines.append(
            f"- フォーム {entry.get('name') or '（名前なし）'}"
            f"（ID {entry.get('id')}，更新 {entry.get('modifiedTime') or '不明'}）"
        )
    names = _names(data)
    lines.extend(_counted(f"- 関係 {_relation_text(entry, names)}" for entry in found["relations"]))
    for candidate in found["scriptCandidates"]:
        count = f"{candidate['count']}件" if candidate["count"] is not None else "件数不明"
        lines.append(f"- GAS候補 {candidate['name']}（{count}）")
    return "\n".join(lines)


def _known_nodes(data):
    """IDから種別を引くための既知ノード一覧（追跡対象が関係外でも見つけるため）．"""
    known = {}
    for key, kind in (("spreadsheets", "spreadsheet"), ("scriptFiles", "script"), ("forms", "form")):
        for entry in _entries(data, key):
            if isinstance(entry.get("id"), str) and entry["id"]:
                known.setdefault(entry["id"], (kind, entry["id"]))
    for entry in _entries(data, "scriptProjects"):
        for field in ("scriptId", "parentId"):
            if isinstance(entry.get(field), str) and entry[field]:
                known.setdefault(entry[field], ("script" if field == "scriptId" else None, entry[field]))
    for entry in _relations(data):
        for node in _edge_nodes(entry):
            if node[1]:
                known.setdefault(node[1], node)
    for check in _relation_checks(data):
        if check["id"]:
            known.setdefault(check["id"], (check["kind"], check["id"]))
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
    relations = _relations(data)
    adjacency = {}
    directed = {}
    unresolved_sources = set()
    unknown_from = []
    for index, entry in enumerate(relations):
        source, dest = _edge_nodes(entry)
        if source[1] is None:
            # 参照元不明の未解決辺は隣接辺・循環判定に入れない．参照先が
            # 追跡範囲に入った場合だけ unresolved として後で残す．
            if dest[1] is not None and not _is_resolved(entry):
                unknown_from.append((entry, dest))
            continue
        if dest[1] is None:
            unresolved_sources.add(source)
            continue
        adjacency.setdefault(source, []).append((index, entry, dest, "downstream"))
        adjacency.setdefault(dest, []).append((index, entry, source, "upstream"))
        if _is_resolved(entry):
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
        if not _is_resolved(entry):
            return False
        source, dest = _edge_nodes(entry)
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
                repeated = other in visited
                hops.append(
                    {
                        "direction": direction,
                        "depth": depth,
                        "edge": entry,
                        "fromNode": _edge_nodes(entry)[0],
                        "toNode": _edge_nodes(entry)[1],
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
        source, dest = _edge_nodes(entry)
        if source[1] is None:
            if (
                dest[1] is not None
                and not _is_resolved(entry)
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
    names = {ident: name.casefold() for ident, name in _names(data).items()}
    exact = [ident for ident, name in names.items() if name == folded]
    return exact or [ident for ident, name in names.items() if folded in name] or [text]


def format_trace(data, target_id, *, max_depth=None):
    """追跡結果を端末表示用にまとめる．辺の方向とデータ流を混同しない注記を付ける．"""
    result = trace_result(data, target_id, max_depth=max_depth)
    names = _names(data)
    if not result["found"]:
        return f"追跡「{target_id}」: 結果の中に見つかりませんでした．IDまたは名前を確認してください．"
    if result["roots"]:
        head = "，".join(_node_text(node, names) for node in result["roots"])
    else:
        head = _node_text(result["known"].get(result["target"], (None, result["target"])), names)
    lines = [
        f"追跡「{target_id}」: {head}",
        "注記　辺は参照・結び付きの方向です．IMPORTRANGEのデータは参照先から参照元へ流れ，"
        "boundToは入出力ではありません．",
    ]
    root_set = set(result["roots"])
    root_checks, seen_checks = [], set()
    for check in _relation_checks(data):
        key = (check["kind"], check["id"], check["status"])
        if (check["kind"], check["id"]) in root_set and key not in seen_checks:
            seen_checks.add(key)
            root_checks.append(check)
    if root_checks:
        lines.append("起点の確認:")
        lines.extend(
            f"- {_node_text((check['kind'], check['id']), names)}（{check['status'] or '状態不明'}）"
            for check in root_checks
        )
    if max_depth == 0:
        lines.append("段数0のため辿りませんでした．")
        return "\n".join(lines)

    def hop_text(hop):
        entry, direction = hop["edge"], hop["direction"]
        relation = entry.get("relation") if isinstance(entry.get("relation"), str) else ""
        text = "  " * hop["depth"] + f"- {_relation_text(entry, names)}"
        repeat_note = ""
        if hop["repeated"]:
            repeat_note = "循環のため展開しません" if hop.get("cycle") else "到達済みのため展開しません"
        flow_note = _flow_note(relation, direction)
        plain = text + (f"（{flow_note}）" if flow_note else "")
        # 同じ関係の2件目以降は，到達済みでも別の行にせず1件目に数える．
        if not repeat_note or (plain in shown and not hop["cycle"]):
            shown.add(plain)
            return plain
        return text + f"（{'，'.join(part for part in (flow_note, repeat_note) if part)}）"

    for direction, title in (
        ("upstream", "上流（このIDを指す辺の元）:"),
        ("downstream", "下流（このIDが指す辺の先）:"),
    ):
        selected = [hop for hop in result["hops"] if hop["direction"] == direction]
        lines.append(title)
        shown = set()
        if not selected:
            lines.append("- なし")
        lines.extend(_counted(hop_text(hop) for hop in selected))
    if result["unresolved"]:
        lines.append("未確定の関係（辿れません）:")

        def unresolved_text(entry):
            source, dest = _edge_nodes(entry)
            if source[1] is None and dest[1] is not None:
                relation = entry.get("relation") if isinstance(entry.get("relation"), str) else ""
                label = _RELATION_LABELS.get(relation, relation or "関係不明")
                return f"参照元不明・未解決 --{label}({relation or '?'})--> {_node_text(dest, names)}（未解決）"
            return _relation_text(entry, names)

        lines.extend(_counted(f"- {unresolved_text(entry)}" for entry in result["unresolved"]))
    if result["truncated"]:
        lines.append("段数の上限で打ち切られています．--depthを大きくすると続きを辿れます．")
    return "\n".join(lines)


def _brief_kind(kind):
    return kind if kind in _BRIEF_KINDS else "unknown"


def _brief_relation(value):
    if isinstance(value, str):
        return _BRIEF_RELATIONS.get(value.strip().casefold(), "other")
    return "other"


def _brief_data_flow(relation):
    # readCandidate は辺（GAS→対象）と逆向きに，writeCandidate は同じ向きに流れる候補．
    return {
        "IMPORTRANGE": "reverse",
        "responsesTo": "forward",
        "boundTo": "none",
        "readCandidate": "reverse",
        "writeCandidate": "forward",
    }.get(relation, "unknown")


def build_ai_brief(data, target_id, *, max_depth=None):
    """追跡範囲だけを匿名化した構造にする．

    出力してよいのは許可リストの種別・関係・辿った方向・解決済みかどうかの
    真偽値・ローカル連番の仮名・件数だけである．名前，ID，パス，検索語，式，
    エラー詳細，候補名，その他の任意文字列は結果から一切写さない．種別や
    関係が許可リスト外の場合は "unknown" / "other" に落とす．
    """
    result = trace_result(data, target_id, max_depth=max_depth)
    refs, nodes = {}, []

    def ref_for(node):
        if node[1] is None:
            return None
        if node not in refs:
            refs[node] = f"n{len(refs) + 1}"
            nodes.append({"ref": refs[node], "kind": _brief_kind(node[0])})
        return refs[node]

    for root in result["roots"]:
        ref_for(root)
    edges, seen = [], set()

    def add_edge(entry, depth, traversal):
        source, dest = _edge_nodes(entry)
        relation = _brief_relation(entry.get("relation"))
        key = (source, dest, relation, _is_resolved(entry))
        if key in seen:
            return
        seen.add(key)
        edges.append(
            {
                "from": ref_for(source),
                "to": ref_for(dest),
                "relation": relation,
                "traversal": traversal,
                "depth": depth,
                "resolved": _is_resolved(entry),
                "dataFlow": _brief_data_flow(relation),
            }
        )

    for hop in result["hops"]:
        add_edge(hop["edge"], hop["depth"], hop["direction"])
    for entry in result["unresolved"]:
        source, dest = _edge_nodes(entry)
        # 参照元不明の辺は参照先の段数から数える．from は None のまま残し，
        # 架空のノードは作らない（ref_for はIDが無いノードへ仮名を割り当てない）．
        base = dest if source[1] is None and dest[1] is not None else source
        add_edge(entry, result["depth_of"].get(base, 0) + 1, "unresolved")
    counts = {
        "nodes": len(nodes),
        "edges": len(edges),
        "unresolvedEdges": sum(1 for edge in edges if not edge["resolved"]),
    }
    if _has_list(data, "relationChecks"):
        visited = result["visited"]
        scoped = [check for check in _relation_checks(data) if (check["kind"], check["id"]) in visited]
        checked = {(check["kind"], check["id"]) for check in scoped}
        counts["checks"] = len(scoped)
        counts["checksOk"] = sum(1 for check in scoped if _check_is_ok(check))
        counts["checksNotOk"] = sum(1 for check in scoped if not _check_is_ok(check))
        counts["checksMissingNodes"] = sum(1 for node in visited if node not in checked)
    else:
        counts["checks"] = None
    notes = []
    if any(edge["relation"] == "IMPORTRANGE" for edge in edges):
        notes.append("importrange-data-flows-reverse")
    if any(edge["relation"] == "boundTo" for edge in edges):
        notes.append("boundto-is-not-io")
    if any(edge["relation"] == "readCandidate" for edge in edges):
        notes.append("readcandidate-target-to-gas-if-run")
    if any(edge["relation"] == "writeCandidate" for edge in edges):
        notes.append("writecandidate-gas-to-target-if-run")
    if counts["unresolvedEdges"]:
        notes.append("unresolved-edges-present")
    return {
        "format": "spsheet-inventory-ai-brief-v1",
        "found": result["found"],
        "depthLimit": max_depth,
        "truncated": result["truncated"],
        "nodes": nodes,
        "edges": edges,
        "counts": counts,
        "notes": notes,
    }


def format_ai_brief(data, target_id, *, max_depth=None):
    """AIへ引き渡す匿名JSONだけを文字列にする．他形式の表示は混ぜない．"""
    return json.dumps(build_ai_brief(data, target_id, max_depth=max_depth), ensure_ascii=True, indent=2)


def _latest_result():
    candidates = result_candidates()
    if not candidates:
        return None, None
    return candidates[0], load_result(candidates[0])


def add_arguments(parser):
    """結果閲覧のオプションをparserへ加える．"""
    parser.add_argument(
        "file", nargs="?", default=None, help="結果ファイル（非公開フォルダ内）．省略時は一覧を表示します．"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--latest", action="store_true", help="最新の結果の要約を表示します．")
    parser.add_argument(
        "--search", default=None, metavar="文字列", help="名前やIDで検索します（対象は --latest 省略時は最新の結果）．"
    )
    group.add_argument(
        "--trace",
        default=None,
        metavar="IDまたは名前",
        help="指定したファイルやGASを起点に上流・下流の関係を辿ります．",
    )
    parser.add_argument(
        "--depth",
        "--trace-depth",
        dest="depth",
        type=int,
        default=None,
        metavar="段数",
        help="追跡する段数．省略時は循環しない範囲で辿ります．",
    )
    parser.add_argument(
        "--ai-brief",
        action="store_true",
        help="追跡結果だけを匿名の構造化JSONで表示します（--traceと併用）．人が確認し，必要な部分だけをAIへ渡せます．",
    )
    return parser


def build_parser(prog=None):
    import argparse

    parser = argparse.ArgumentParser(
        prog=prog, description="保存した棚卸し結果を一覧・要約・検索・追跡します．人だけが実行します．"
    )
    return add_arguments(parser)


def run(args):
    import sys

    require_person()
    if args.search is not None and not args.search.strip():
        print("検索する文字列を入力してください．", file=sys.stderr)
        return 1
    trace_id = getattr(args, "trace", None)
    depth = getattr(args, "depth", None)
    ai_brief = getattr(args, "ai_brief", False)
    if trace_id is not None and not str(trace_id).strip():
        print("追跡するIDを入力してください．", file=sys.stderr)
        return 1
    if depth is not None and depth < 0:
        print("段数は0以上で指定してください．", file=sys.stderr)
        return 1
    if ai_brief and trace_id is None:
        print("--ai-briefは--traceと併用してください．", file=sys.stderr)
        return 1
    if depth is not None and trace_id is None:
        print("--depthは--traceと併用してください．", file=sys.stderr)
        return 1
    if trace_id is not None and args.search is not None:
        print("--traceと--searchは同時に指定できません．", file=sys.stderr)
        return 1
    try:
        if args.file:
            path, data = Path(args.file), load_result(Path(args.file))
        elif args.latest or args.search is not None or trace_id is not None:
            path, data = _latest_result()
            if data is None:
                print("結果はまだありません．先に spsheet-auto inventory で棚卸しを実行してください．", file=sys.stderr)
                return 1
        else:
            candidates = result_candidates()
            if not candidates:
                print("結果はまだありません．先に spsheet-auto inventory で棚卸しを実行してください．")
                return 1
            for candidate in candidates:
                try:
                    data = load_result(candidate)
                except inventory.InventoryError as exc:
                    print(f"{candidate.name}　（読み取れません: {exc}）")
                    continue
                extra = ""
                if _has_list(data, "forms"):
                    extra += f"，フォーム {len(_entries(data, 'forms'))}件"
                if _has_list(data, "relations"):
                    extra += f"，関係 {len(_relations(data))}件（未解決 {len(_unresolved_relations(data))}件）"
                print(
                    f"{candidate.name}　{data.get('generated_at') or '不明'}　"
                    f"スプレッドシート {len(_entries(data, 'spreadsheets'))}件，"
                    f"スクリプトファイル {len(_entries(data, 'scriptFiles'))}件，"
                    f"照合 {len(_entries(data, 'scriptProjects'))}件{extra}"
                )
            return 0
    except inventory.InventoryError as exc:
        # ブリーフ時はパス等を含む例外文を出さず，固定文だけにする．
        if ai_brief:
            print("結果ファイルを読み取れませんでした．", file=sys.stderr)
        else:
            print(str(exc), file=sys.stderr)
        return 1
    if trace_id is not None:
        targets = find_targets(data, trace_id)
        if len(targets) > 1:
            print("名前に一致する対象が複数あります．IDを指定してください．", file=sys.stderr)
            if not ai_brief:
                names = _names(data)
                for ident in targets:
                    print(f"- {names[ident]}（ID {ident}）", file=sys.stderr)
            return 1
        trace_id = targets[0]
    if ai_brief:
        brief = build_ai_brief(data, trace_id, max_depth=depth)
        print(json.dumps(brief, ensure_ascii=True, indent=2))
        return 0 if brief["found"] else 1
    if trace_id is not None:
        found = trace_result(data, trace_id, max_depth=depth)["found"]
        print(format_trace(data, trace_id, max_depth=depth))
        return 0 if found else 1
    if args.search is not None:
        print(format_search(data, args.search))
    else:
        print(summarize_result(data, path=path))
    return 0


def main(argv=None):
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
