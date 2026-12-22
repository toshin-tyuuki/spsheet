"""ファイルどうしの関係を，人もAIも読める相関図（MarkdownとMermaid）にする．

保存も通信もしない．名前は共有相手など他人も付けられるため，図の記法やMarkdownとして働く文字を無効にする．
"""

import re
from collections import Counter, defaultdict
from itertools import count

from .inventory_graph import KIND_LABELS, RELATION_LABELS, data_flow, edge_nodes, entries, is_resolved, relations_of

# Mermaidの既定の上限．超えた図は描画されない．
MAX_EDGES, MAX_TEXT = 500, 50_000
MASKED = "（非表示）"
_SHAPES = {"spreadsheet": ("[", "]"), "form": ("([", "])"), "script": ("{{", "}}")}
_LEGEND = (
    "四角はスプレッドシート，角の丸い枠はフォーム，六角形はスクリプト（GAS），外側の囲みはフォルダを表す．n1などの記号は，下の表と対応する．\n\n"
    "- 矢印はデータの流れる向きである．「候補」はコードから読み取ったもので，実行されたとは限らない．\n"
    "- 矢印のない線は結び付き，先が丸い線は参照を表す．参照では，丸の側が参照先で，データの向きは分からない．\n"
    "- 点線は未解決の関係である．\n"
    "- 同じファイルどうしに向きの分かる関係か結び付きがあれば，参照は省く．"
)


def files_of(data):
    """結果ファイルの一覧から {ID: (種別, 名前, 場所)} を作る．"""
    files = {}
    for key, kind in (("spreadsheets", "spreadsheet"), ("forms", "form"), ("scriptFiles", "script")):
        for entry in entries(data, key):
            files[entry.get("id")] = (kind, entry.get("name"), entry.get("path"))
    for entry in entries(data, "scriptProjects"):
        ident = entry.get("scriptId")
        _, name, path = files.get(ident, (None, None, None))
        parent = files.get(entry.get("parentId"), (None, None, None))
        files[ident] = ("script", entry.get("title") or name, path or parent[2])
    files.pop(None, None)
    return files


def _label(text):
    """引用符の中に置くMermaidの文字列．行頭の番号や記号は，箇条書きと解釈されると表示されない．"""

    def code(found):
        return "".join(f"#{ord(char)};" for char in found[0])

    return re.sub(r'^\s*(?:[-+*]|\d+[.)])|["#<>&%{}\\`]', code, " ".join(str(text).split()))


def _cell(text):
    return re.sub(r"([\\`|<\[&*])", r"\\\1", " ".join(str(text).split()))


def _links(relations):
    """関係を {(元, 先, 線の種類, 解決済みか): 関係名の件数} にまとめる．元と先は (種別, ID, 相手) で表す．"""
    links = defaultdict(Counter)
    for entry in relations:
        source, dest = edge_nodes(entry)
        if source[1] == dest[1]:
            continue  # 同じブックの別タブへの参照と，両端とも分からない関係
        # 分からない側は，相手ごとに別の点にする．まとめると，無関係なファイルがつながって見える．
        ends = [(*node, None if node[1] else other[1]) for node, other in ((source, dest), (dest, source))]
        relation = entry.get("relation") if isinstance(entry.get("relation"), str) else "unknown"
        flow = data_flow(relation)
        if flow == "reverse":
            ends.reverse()
        line = {"none": "tie", "unknown": "reference"}.get(flow, "flow")
        links[(*ends, line, is_resolved(entry))][relation] += 1
    plain = {frozenset(ends) for *ends, line, _ in links if line != "reference"}
    return {
        key: names
        for key, names in sorted(links.items(), key=lambda item: str(item[0]))
        if key[2] != "reference" or frozenset(key[:2]) not in plain
    }


def _components(links):
    """つながっている点の集まりを，大きい順に返す．"""
    near = defaultdict(list)
    for source, dest, *_ in links:
        near[source].append(dest)
        near[dest].append(source)
    groups, seen = [], set()
    for start in near:
        if start in seen:
            continue
        seen.add(start)
        group, pending = [], [start]
        while pending:
            node = pending.pop()
            group.append(node)
            for other in near[node]:
                if other not in seen:
                    seen.add(other)
                    pending.append(other)
        groups.append(group)
    return sorted(groups, key=len, reverse=True)


def _chart(group, links, files, number, mask_ids):
    """1つの集まりの図と，図の記号をファイルに対応付ける表を返す．numberは文書全体の通し番号．"""
    rows, folders, refs = [], defaultdict(list), {}
    for node in sorted(group, key=lambda node: (files.get(node[1], ("", "", ""))[2] or "", str(node))):
        kind, ident, _ = node
        known, name, path = files.get(ident, (kind, None, None))
        kind = known if known in _SHAPES else kind
        label = KIND_LABELS.get(kind, "不明")
        if ident is None:
            name = f"特定できない{label if kind in _SHAPES else 'ファイル'}"
        elif not name:
            name = f"一覧にない{label if kind in _SHAPES else 'ファイル'}"
        refs[node] = ref = f"n{next(number)}"
        left, right = _SHAPES.get(kind, ("[", "]"))
        folders[path].append(f'{ref}{left}"{ref} {_label(name)}"{right}')
        if ident is not None:
            rows.append(
                f"| {ref} | {label} | {_cell(name)} | {_cell(path or '')} | {MASKED if mask_ids else f'`{_cell(ident)}`'} |"
            )
    lines = ["flowchart LR"]
    for index, (path, shapes) in enumerate(folders.items()):
        if path:
            lines += [
                f'  subgraph {next(iter(refs.values()))}_{index}["{_label(path)}"]',
                *(f"    {s}" for s in shapes),
                "  end",
            ]
        else:
            lines += [f"  {shape}" for shape in shapes]
    drawn = 0
    for (source, dest, line, resolved), names in links.items():
        if source not in refs:
            continue
        drawn += 1
        label = "・".join(RELATION_LABELS.get(name, name) for name in names)
        solid, dotted = {"flow": ("-->", "-.->"), "tie": ("---", "-.-"), "reference": ("--o", "-.-o")}[line]
        lines.append(f'  {refs[source]} {solid if resolved else dotted}|"{_label(label)}"| {refs[dest]}')
    chart = "\n".join(lines)
    note = ""
    if drawn > MAX_EDGES or len(chart) > MAX_TEXT:
        note = "この図は大きいため，表示できないことがある．起点を選んで範囲を絞る．\n\n"
    table = "\n".join(["| 記号 | 種類 | 名前 | 場所 | ID |", "| --- | --- | --- | --- | --- |", *rows])
    return f"{note}```mermaid\n{chart}\n```\n\n{table}"


def markdown(files, relations, *, scanned_at=None, mask_names=False, mask_ids=False):
    """相関図の文書を返す．files は {ID: (種別, 名前, 場所)}，relations は結果の関係の形式．

    mask_names はファイル名とフォルダ名を，mask_ids はIDを，元に戻せない形で伏せる．
    """
    if mask_names:
        paths = sorted({path for _, _, path in files.values() if path})
        folders = {path: f"フォルダ{index}" for index, path in enumerate(paths, 1)}
        files = {ident: (kind, MASKED, folders.get(path)) for ident, (kind, _, path) in files.items()}
    links, number = _links(relations_of({"relations": relations})), count(1)
    groups = _components(links)
    drawn = {ident for group in groups for _, ident, _ in group}
    parts = ["# 相関図", f"調査日時　{scanned_at or '不明'}", _LEGEND]
    if alone := sum(ident not in drawn for ident in files):
        parts.append(f"関係が見つからなかったファイル {alone}件は図に含めていない．関係がないことを示すものではない．")
    if not groups:
        parts.append("図にできる関係はない．")
    for index, group in enumerate(groups, 1):
        parts += [f"## 図{index}", _chart(group, links, files, number, mask_ids)]
    return "\n\n".join(parts) + "\n"
