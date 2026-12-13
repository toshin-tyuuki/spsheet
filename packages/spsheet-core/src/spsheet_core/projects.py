"""Local analysis projects. The caller selects a project for each invocation."""
import argparse
from datetime import date, datetime
import ntpath
from pathlib import Path
import re

FOLDERS = ("notes", "data", "reviewed", "changes")


def component(name):
    if (not re.fullmatch(r"[\w .・（）()「」【】、。-]+", name) or name != name.strip()
            or name.startswith((".", "-")) or name.endswith(".") or ntpath.isreserved(name)):
        raise ValueError("名前には文字・数字・空白と . - _ ・（）()「」【】、。 が使えます．先頭の . と -，末尾の .，前後の空白，予約名は使えません．")
    return name


def project_name(name):
    if not isinstance(name, str) or len(name) > 100:
        raise ValueError("案件名は100文字以内で指定してください．")
    return component(name)


def direct(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("分析プロジェクトのフォルダやファイルにリンクは使えません．")
    return path


def project(name, *, create=False):
    parent = direct(Path("projects"))
    root = direct(parent / (project_name(name) if create else component(name)))
    if create:
        parent.mkdir(mode=0o700, exist_ok=True)
        root.mkdir(mode=0o700)
        for folder in FOLDERS:
            (root / folder).mkdir(mode=0o700)
        with (root / "PROJECT.md").open("x", encoding="utf-8") as out:
            out.write(f"""# {name}

## 分析の目的

## 対象スプレッドシート

## 確認済みの仕様・前提条件

## 分析メモ

[メモ一覧](notes/)

## 未解決事項・次回の作業

最終調査日　未調査
""")
    if not direct(root / "PROJECT.md").is_file() or not all(
            direct(root / folder).is_dir() for folder in FOLDERS):
        raise ValueError("案件名とフォルダ構成を確認してください．新規作成には spsheet-read project init 案件名 を使います．")
    return root


def proposal_project(path):
    """Identify a local proposal only when it belongs to a complete project."""
    try:
        direct(path.parent)
        direct(path.parent.parent)
        folder = direct(path).resolve(strict=True).parent
        if folder.name != "changes" or folder.parent.parent != (Path.cwd() / "projects").resolve():
            return None
        root = project(folder.parent.name)
        if folder.samefile(root / "changes"):
            return root.name
    except (ValueError, OSError):
        pass  # A standalone proposal can still be reviewed without a project label.
    return None


def add_project_option(parser):
    def existing(name):
        try:
            return project(name)
        except (ValueError, OSError) as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    parser.add_argument("--project", type=existing, metavar="NAME",
                        help="分析プロジェクト名．ファイル名にはフォルダ名を含めず，拡張子 .json を付けてください")


def json_path(root, folder, name):
    if not name.endswith(".json"):
        raise ValueError("拡張子が .json のファイル名を指定してください．")
    return direct(root / folder / component(name))


def last_investigation(index):
    # Inspect the last nonblank line within a bounded footer.
    with index.open("rb") as stream:
        pos = stream.seek(0, 2)
        tail = bytearray()
        for _ in range(min(pos, 96)):
            pos -= 1
            stream.seek(pos)
            char = stream.read(1)
            if char in (b"\n", b"\r"):
                if tail[::-1].decode("utf-8-sig", errors="replace").strip():
                    break
                tail.clear()
            else:
                tail.extend(char)
    line = tail[::-1].decode("utf-8-sig", errors="replace").strip()
    match = re.fullmatch(r"最終調査日[\s：:]+(未調査|\d{4}-\d\d-\d\d)", line)
    if not match:
        return "不明"
    if match[1] == "未調査":
        return match[1]
    try:
        return date.fromisoformat(match[1]).isoformat()
    except ValueError:
        return "不明"


def list_projects():
    parent = direct(Path("projects"))
    if parent.exists():
        for entry in sorted(parent.iterdir()):
            try:
                root = project(entry.name)
            except (ValueError, OSError):
                continue
            try:
                last = last_investigation(root / "PROJECT.md")
            except OSError:
                last = "不明"
            yield entry.name, last


def timestamp():
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def run(argv, prog):
    parser = argparse.ArgumentParser(prog=prog, description="案件を一覧表示したり，新しい案件やメモを作成したりします．")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="案件名と最終調査日を表示")
    for command, help_text in [("init", "分析プロジェクトを新規作成"), ("note", "分析メモを新規作成")]:
        sub = commands.add_parser(command, help=help_text)
        sub.add_argument("name", metavar="NAME", help="分析プロジェクト名")
    args = parser.parse_args(argv)
    try:
        if args.action == "list":
            entries = list(list_projects())
            print("案件名\t最終調査日" if entries else "分析プロジェクトはまだありません．")
            for name, last in entries:
                print(f"{name}\t{last}")
            return 0
        root = project(args.name, create=args.action == "init")
        path = root / "PROJECT.md"
        if args.action == "note":
            path = root / "notes" / f"{timestamp()}.md"
            with path.open("x", encoding="utf-8") as out:
                out.write(f"# {args.name}　{datetime.now():%Y-%m-%d}\n\n## 調査内容\n\n## 根拠と結果\n\n## 未解決事項\n")
    except FileExistsError:
        parser.error("同名のプロジェクトまたはファイルがあります．既存の内容は上書きしません．")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(f"作成しました　{path}")
    return 0
