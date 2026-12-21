"""保存した棚卸し結果を人が端末で確認する．

``spsheet-auto inventory-results`` の本体．結果の形式は棚卸しコマンドが
保存したものと変えず，読み取りだけを行う．結果にはファイル一覧がまとまっ
ているため，実行は人だけが行い，実行前フックも拒否する（--helpを除く）．
結果の中身は，人が指定した範囲だけを端末に表示する．
"""
from collections import Counter
from pathlib import Path
import json

from . import inventory


def result_candidates(folder=None):
    """非公開フォルダ内の結果候補を新しい順（名前の降順）に返す．"""
    folder = Path(folder) if folder is not None else inventory.default_inventory_dir()
    if not folder.is_dir():
        return []
    names = {"credentials.json", "token.json"}
    files = [path for path in folder.glob("*.json")
             if path.is_file() and path.name.casefold() not in names]
    return sorted(files, key=lambda path: path.name, reverse=True)


def load_result(path):
    """非公開フォルダ内の結果を読み，形式を確認する．"""
    path = Path(path)
    try:
        inventory._check_private(path)
    except ValueError:
        raise inventory.InventoryError(
            f"結果ファイルは非公開フォルダに配置してください: {inventory.default_inventory_dir()}") from None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise inventory.InventoryError(
            "結果ファイルが見つかりません．一覧を表示して名前を確認してください．") from None
    except (OSError, UnicodeDecodeError, ValueError):
        raise inventory.InventoryError(
            "結果ファイルを読み取れません．ファイルが途中まで書き込まれた可能性があります．"
            "棚卸しを再実行してください．") from None
    if not isinstance(data, dict) or data.get("format_version") != inventory.FORMAT_VERSION:
        raise inventory.InventoryError(
            "結果ファイルの形式が現在の版と異なります．現在のコマンドで棚卸しを再実行してください．")
    return data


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
    drive_text = "，".join(f"{name} {count}件" for name, count in
                            sorted(drives.items(), key=lambda item: (-item[1], item[0])))
    lines.append(f"スプレッドシート　{len(spreadsheets)}件（{drive_text or 'なし'}）")
    lines.append(f"スクリプトファイル　{len(script_files)}件")
    fetched = [project for project in projects if project.get("status") == "ok"]
    kinds = Counter(project.get("parentKind") or "unknown" for project in fetched)
    lines.append(
        f"scriptIdの照合　{len(projects)}件（成功 {len(fetched)}件，失敗 {len(projects) - len(fetched)}件，"
        f"結び付き {kinds.get('bound', 0)}件，独立型 {kinds.get('standalone', 0)}件，"
        f"不明 {kinds.get('unknown', 0)}件）")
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
    dated = [entry for entry in spreadsheets + script_files if entry.get("modifiedTime")]
    if dated:
        lines.append("更新が古い順（最大5件）:")
        for entry in sorted(dated, key=lambda item: item["modifiedTime"])[:5]:
            lines.append(f"- {entry.get('name') or '（名前なし）'}（更新 {entry['modifiedTime']}，ID {entry.get('id')}）")
    return "\n".join(lines)


def search_result(data, query):
    """名前・タイトル・IDに一致する項目だけを返す．大文字小文字は区別しない．"""
    folded = str(query).casefold()

    def hit(*values):
        return any(folded in str(value).casefold()
                   for value in values if isinstance(value, str) and value)

    return {
        "spreadsheets": [entry for entry in _entries(data, "spreadsheets")
                         if hit(entry.get("name"), entry.get("id"))],
        "scriptFiles": [entry for entry in _entries(data, "scriptFiles")
                        if hit(entry.get("name"), entry.get("id"))],
        "scriptProjects": [entry for entry in _entries(data, "scriptProjects")
                           if hit(entry.get("title"), entry.get("scriptId"), entry.get("parentId"))],
    }


def format_search(data, query):
    found = search_result(data, query)
    lines = [f"検索「{query}」: スプレッドシート {len(found['spreadsheets'])}件，"
             f"スクリプトファイル {len(found['scriptFiles'])}件，"
             f"scriptIdの照合 {len(found['scriptProjects'])}件"]
    for entry in found["spreadsheets"]:
        lines.append(f"- スプレッドシート {entry.get('name') or '（名前なし）'}"
                     f"（ID {entry.get('id')}，更新 {entry.get('modifiedTime') or '不明'}）")
    for entry in found["scriptFiles"]:
        lines.append(f"- スクリプトファイル {entry.get('name') or '（名前なし）'}"
                     f"（ID {entry.get('id')}，更新 {entry.get('modifiedTime') or '不明'}）")
    for entry in found["scriptProjects"]:
        lines.append(f"- GAS {entry.get('title') or '（タイトルなし）'}"
                     f"（scriptId {entry.get('scriptId')}，{entry.get('parentKind') or '不明'}）")
    return "\n".join(lines)


def _latest_result():
    candidates = result_candidates()
    if not candidates:
        return None, None
    return candidates[0], load_result(candidates[0])


def add_arguments(parser):
    """結果閲覧のオプションをparserへ加える．"""
    parser.add_argument("file", nargs="?", default=None,
                        help="結果ファイル（非公開フォルダ内）．省略時は一覧を表示します．")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--latest", action="store_true",
                       help="最新の結果の要約を表示します．")
    parser.add_argument("--search", default=None, metavar="文字列",
                        help="名前やIDで検索します（対象は --latest 省略時は最新の結果）．")
    return parser


def build_parser(prog=None):
    import argparse
    parser = argparse.ArgumentParser(
        prog=prog,
        description="保存した棚卸し結果を一覧・要約・検索します．人だけが実行します．")
    return add_arguments(parser)


def run(args):
    import sys
    if args.search is not None and not args.search.strip():
        print("検索する文字列を入力してください．", file=sys.stderr)
        return 1
    try:
        if args.file:
            path, data = Path(args.file), load_result(Path(args.file))
        elif args.latest or args.search is not None:
            path, data = _latest_result()
            if data is None:
                print("結果はまだありません．先に spsheet-auto inventory で棚卸しを実行してください．",
                      file=sys.stderr)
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
                print(f"{candidate.name}　{data.get('generated_at') or '不明'}　"
                      f"スプレッドシート {len(_entries(data, 'spreadsheets'))}件，"
                      f"スクリプトファイル {len(_entries(data, 'scriptFiles'))}件，"
                      f"照合 {len(_entries(data, 'scriptProjects'))}件")
            return 0
    except inventory.InventoryError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.search is not None:
        print(format_search(data, args.search))
    else:
        print(summarize_result(data, path=path))
    return 0


def main(argv=None):
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
