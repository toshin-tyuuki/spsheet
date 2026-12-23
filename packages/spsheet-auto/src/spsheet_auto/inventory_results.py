"""保存した棚卸し結果を人が端末で確認する．

``spsheet-auto inventory-results`` の本体．結果の形式は棚卸しコマンドが
保存したものと変えず，読み取りだけを行う．結果にはファイル一覧がまとまっ
ているため，実行は人だけが行う．AIからの実行は，実行前フックとこのコマンド
自身が止める（--helpを除く）．
結果の中身は，人が指定した範囲だけを端末に表示する．
"""

import json
import re
import sys
from collections import Counter
from pathlib import Path

from spsheet_core import projects, require_person

from . import inventory, inventory_diagram
from .inventory_graph import (
    KIND_LABELS,
    RELATION_LABELS,
    data_flow,
    edge_nodes,
    entries,
    file_names,
    find_targets,
    has_list,
    is_resolved,
    relation_checks,
    relations_of,
    trace_result,
)


def result_candidates(folder=None):
    """非公開フォルダ内の結果候補を新しい順に返す．名前は --output で自由に付けられるので，保存日時で並べる．"""
    folder = Path(folder) if folder is not None else inventory.default_inventory_dir()
    if not folder.is_dir():
        return []
    names = {"credentials.json", "token.json"}
    files = [path for path in folder.glob("*.json") if path.is_file() and path.name.casefold() not in names]
    return sorted(files, key=lambda path: (path.stat().st_mtime, path.name), reverse=True)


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
    "chart": "chart",
    "dynamic": "dynamic",
    "unresolved": "unresolved",
}
# GASの静的参照など，入出力として確定扱いしない関係（候補辺は _flow_note で先に扱う）．
_STATIC_RELATIONS = frozenset(_BRIEF_RELATIONS.values()) - {"boundTo", "responsesTo", "IMPORTRANGE"}
_BRIEF_KINDS = {"script", "form", "spreadsheet"}


def _counted(lines):
    """同じ行を1行にまとめ，件数を添える．数式の多い列では，同じ関係がセルの数だけ並ぶ．"""
    return [line if count == 1 else f"{line}（同じ関係 {count}件）" for line, count in Counter(lines).items()]


def _node_text(node, names):
    kind, ident = node
    label = KIND_LABELS.get(kind, kind or "不明")
    if ident in names:
        label += f"「{names[ident]}」"
    return f"{label} {ident}" if ident else f"{label} （未確定）"


def _relation_text(entry, names):
    source, target = edge_nodes(entry)
    relation = entry.get("relation") if isinstance(entry.get("relation"), str) else ""
    label = RELATION_LABELS.get(relation, relation or "関係不明")
    text = f"{_node_text(source, names)} --{label}({relation or '?'})--> {_node_text(target, names)}"
    return text if is_resolved(entry) else f"{text}（未解決）"


def _unresolved_relations(data):
    return [entry for entry in relations_of(data) if not is_resolved(entry)]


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


def _flow_note(relation):
    """関係の種類から，データ流に関する注記を返す．確定扱いはしない．"""
    if relation == "IMPORTRANGE":
        return "データは参照先から参照元へ，矢印と逆向きに流れます"
    if relation == "boundTo":
        return "GASと親ファイルの結び付きです．データの流れではありません"
    if relation == "responsesTo":
        return "回答の書き込み先です"
    if relation == "readCandidate":
        return "GASが対象から読む候補です．実行されたかは分かりません"
    if relation == "writeCandidate":
        return "GASが対象へ書き込む候補です．実行されたかは分かりません"
    if relation in _STATIC_RELATIONS:
        return "コードや数式にある参照です．データの向きは分かりません"
    return ""


_CHECK_REASONS = {
    "time_limit": "時間の上限を超えた",
    "interrupted": "着手前に中断",
    "interrupted_in_flight": "取得の途中で中断",
    "max_targets": "件数の上限で未着手",
}


def _check_text(check):
    status, reason = check["status"] or "状態不明", check["reason"]
    return f"{status}，{_CHECK_REASONS.get(reason, reason)}" if reason else status


def _relation_summary_lines(data):
    """フォーム・関係・確認記録の件数と未解決・未処理を要約行にする．旧形式では未収録と明示する．"""
    if not (has_list(data, "forms") or has_list(data, "relations") or has_list(data, "relationChecks")):
        return ["フォーム・関係（未収録）　旧形式の結果には含まれません．"]
    lines = []
    names = file_names(data)
    relations = relations_of(data)
    unresolved = _unresolved_relations(data)
    if has_list(data, "relations"):
        lines.append(
            f"関係　{len(relations)}件（解決済み {len(relations) - len(unresolved)}件，未解決 {len(unresolved)}件）"
        )
    if unresolved:
        lines.append("未解決の関係:")
        lines.extend(_counted(f"- {_relation_text(entry, names)}" for entry in unresolved))
    if has_list(data, "relationChecks"):
        checks = relation_checks(data)
        not_ok = [check for check in checks if not _check_is_ok(check)]
        lines.append(f"関係の確認　{len(checks)}件（ok {len(checks) - len(not_ok)}件，okでない {len(not_ok)}件）")
        if not_ok:
            lines.append("未処理・失敗の確認:")
            for check in not_ok:
                lines.append(f"- {_node_text((check['kind'], check['id']), names)}（{_check_text(check)}）")
        checked = {(check["kind"], check["id"]) for check in checks if check["id"]}
        missing = sorted(
            {
                edge_nodes(entry)[1]
                for entry in relations
                if edge_nodes(entry)[1][1] and edge_nodes(entry)[1] not in checked
            },
            key=lambda node: (node[0] or "", node[1]),
        )
        if missing:
            lines.append("確認記録のない関係先:")
            lines.extend(f"- {_node_text(node, names)}（確認記録なし）" for node in missing)
    elif has_list(data, "relations"):
        lines.append("関係の確認（未収録）　確認記録は含まれません．")
    return lines


def summarize_result(data, *, path=None):
    """結果の件数・内訳を端末表示用の文字列にまとめる．"""
    spreadsheets = entries(data, "spreadsheets")
    script_files = entries(data, "scriptFiles")
    projects = entries(data, "scriptProjects")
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
    forms = entries(data, "forms")
    if has_list(data, "forms"):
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
        source, target = edge_nodes(entry)
        return hit(source[1], target[1], source[0], target[0], entry.get("relation"))

    return {
        "spreadsheets": [entry for entry in entries(data, "spreadsheets") if hit(entry.get("name"), entry.get("id"))],
        "scriptFiles": [entry for entry in entries(data, "scriptFiles") if hit(entry.get("name"), entry.get("id"))],
        "scriptProjects": [
            entry
            for entry in entries(data, "scriptProjects")
            if hit(entry.get("title"), entry.get("scriptId"), entry.get("parentId"))
        ],
        "forms": [entry for entry in entries(data, "forms") if hit(entry.get("name"), entry.get("id"))],
        "relations": [entry for entry in relations_of(data) if relation_hit(entry)],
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
    names = file_names(data)
    lines.extend(_counted(f"- 関係 {_relation_text(entry, names)}" for entry in found["relations"]))
    for candidate in found["scriptCandidates"]:
        count = f"{candidate['count']}件" if candidate["count"] is not None else "件数不明"
        lines.append(f"- GAS候補 {candidate['name']}（{count}）")
    return "\n".join(lines)


def format_trace(data, target_id, *, max_depth=None):
    """追跡結果を端末表示用にまとめる．辺の方向とデータ流を混同しない注記を付ける．"""
    result = trace_result(data, target_id, max_depth=max_depth)
    names = file_names(data)
    if not result["found"]:
        return f"追跡「{target_id}」: 結果の中に見つかりませんでした．IDまたは名前を確認してください．"
    if result["roots"]:
        head = "，".join(_node_text(node, names) for node in result["roots"])
    else:
        head = _node_text(result["known"].get(result["target"], (None, result["target"])), names)
    lines = [
        f"追跡「{target_id}」: {head}",
        "注記　矢印は参照や結び付きの向きです．データの流れる向きは，各行の括弧内に示します．",
    ]
    root_set = set(result["roots"])
    root_checks, seen_checks = [], set()
    for check in relation_checks(data):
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
        entry = hop["edge"]
        relation = entry.get("relation") if isinstance(entry.get("relation"), str) else ""
        text = "  " * hop["depth"] + f"- {_relation_text(entry, names)}"
        repeat_note = ""
        if hop["repeated"]:
            repeat_note = "循環のため展開しません" if hop.get("cycle") else "到達済みのため展開しません"
        flow_note = _flow_note(relation)
        plain = text + (f"（{flow_note}）" if flow_note else "")
        # 同じ関係の2件目以降は，到達済みでも別の行にせず1件目に数える．
        if not repeat_note or (plain in shown and not hop["cycle"]):
            shown.add(plain)
            return plain
        return text + f"（{'，'.join(part for part in (flow_note, repeat_note) if part)}）"

    for direction, title in (
        ("upstream", "上流（起点を参照する側）:"),
        ("downstream", "下流（起点が参照する側）:"),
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
            source, dest = edge_nodes(entry)
            if source[1] is None and dest[1] is not None:
                relation = entry.get("relation") if isinstance(entry.get("relation"), str) else ""
                label = RELATION_LABELS.get(relation, relation or "関係不明")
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
        source, dest = edge_nodes(entry)
        relation = _brief_relation(entry.get("relation"))
        key = (source, dest, relation, is_resolved(entry))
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
                "resolved": is_resolved(entry),
                "dataFlow": data_flow(relation),
            }
        )

    for hop in result["hops"]:
        add_edge(hop["edge"], hop["depth"], hop["direction"])
    for entry in result["unresolved"]:
        source, dest = edge_nodes(entry)
        # 参照元不明の辺は参照先の段数から数える．from は None のまま残し，
        # 架空のノードは作らない（ref_for はIDが無いノードへ仮名を割り当てない）．
        base = dest if source[1] is None and dest[1] is not None else source
        add_edge(entry, result["depth_of"].get(base, 0) + 1, "unresolved")
    counts = {
        "nodes": len(nodes),
        "edges": len(edges),
        "unresolvedEdges": sum(1 for edge in edges if not edge["resolved"]),
    }
    if has_list(data, "relationChecks"):
        visited = result["visited"]
        scoped = [check for check in relation_checks(data) if (check["kind"], check["id"]) in visited]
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


def _write_diagram(data, target_id, depth, path, *, mask_names=False, mask_ids=False):
    """図を新しいファイルに保存する．起点を指定した場合は，追跡した範囲だけを描く．"""
    files, relations = inventory_diagram.files_of(data), relations_of(data)
    if target_id is not None:
        result = trace_result(data, target_id, max_depth=depth)
        if not result["found"]:
            print("起点が結果の中に見つかりません．IDまたは名前を確認してください．", file=sys.stderr)
            return 1
        relations = [hop["edge"] for hop in result["hops"]] + result["unresolved"]
        files = {ident: files[ident] for _, ident in result["visited"] if ident in files}
    text = inventory_diagram.markdown(
        files, relations, scanned_at=data.get("generated_at"), mask_names=mask_names, mask_ids=mask_ids
    )
    try:
        projects.write_new(path, text.encode("utf-8"), mode=0o600)
    except FileExistsError:
        print(f"同名のファイルがあります．別の名前を指定してください: {path}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(
            f"保存できませんでした（{type(exc).__name__}）．フォルダと権限を確認してください: {path}", file=sys.stderr
        )
        return 1
    print(f"相関図を保存しました　{path}")
    if kept := "と".join(["ファイル名"] * (not mask_names) + ["ID"] * (not mask_ids)):
        print(f"{kept}を含みます．")
    return 0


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
    parser.add_argument(
        "--diagram",
        type=Path,
        default=None,
        metavar="保存先",
        help="関係の図をMarkdown（Mermaid）で新しいファイルに保存します．--traceと併用すると，追跡した範囲だけを描きます．",
    )
    parser.add_argument(
        "--mask-names",
        action="store_true",
        help="--diagramの図で，ファイル名とフォルダ名を伏せます．元には戻せません．",
    )
    parser.add_argument("--mask-ids", action="store_true", help="--diagramの図で，IDを伏せます．元には戻せません．")
    return parser


def build_parser(prog=None):
    import argparse

    parser = argparse.ArgumentParser(
        prog=prog, description="保存した棚卸し結果を一覧・要約・検索・追跡します．人だけが実行します．"
    )
    return add_arguments(parser)


def run(args):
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
    diagram = getattr(args, "diagram", None)
    if diagram is not None and (args.search is not None or ai_brief):
        print("--diagramは--searchや--ai-briefと同時に指定できません．", file=sys.stderr)
        return 1
    masks = {name: getattr(args, name, False) for name in ("mask_names", "mask_ids")}
    if any(masks.values()) and diagram is None:
        print("--mask-namesと--mask-idsは--diagramと一緒に指定してください．", file=sys.stderr)
        return 1
    try:
        if args.file:
            path, data = Path(args.file), load_result(Path(args.file))
        elif args.latest or args.search is not None or trace_id is not None or diagram is not None:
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
                if has_list(data, "forms"):
                    extra += f"，フォーム {len(entries(data, 'forms'))}件"
                if has_list(data, "relations"):
                    extra += f"，関係 {len(relations_of(data))}件（未解決 {len(_unresolved_relations(data))}件）"
                print(
                    f"{candidate.name}　{data.get('generated_at') or '不明'}　"
                    f"スプレッドシート {len(entries(data, 'spreadsheets'))}件，"
                    f"スクリプトファイル {len(entries(data, 'scriptFiles'))}件，"
                    f"照合 {len(entries(data, 'scriptProjects'))}件{extra}"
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
                names = file_names(data)
                for ident in targets:
                    print(f"- {names[ident]}（ID {ident}）", file=sys.stderr)
            return 1
        trace_id = targets[0]
    if diagram is not None:
        return _write_diagram(data, trace_id, depth, diagram, **masks)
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
