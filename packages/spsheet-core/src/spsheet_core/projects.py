"""Local analysis projects. The caller selects a project for each invocation."""

import argparse
import ntpath
import os
import re
import secrets
import shutil
import sys
from contextlib import suppress
from datetime import date, datetime
from pathlib import Path

FOLDERS = ("notes", "data", "reviewed", "changes")
PROJECT_ID_FILE = ".spsheet-project-id"


def component(name):
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[\w .・（）()「」【】、。-]+", name)
        or name != name.strip()
        or name.startswith((".", "-"))
        or name.endswith(".")
        or ntpath.isreserved(name)
    ):
        raise ValueError(
            "名前には文字・数字・空白と . - _ ・（）()「」【】、。 が使えます．先頭の . と -，末尾の .，前後の空白，予約名は使えません．"
        )
    return name


def project_name(name):
    if not isinstance(name, str) or len(name) > 100:
        raise ValueError("案件名は100文字以内で指定してください．")
    return component(name)


def direct(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("案件のフォルダやファイルにリンクは使えません．")
    return path


def _create(parent, root, name):
    """Build the project under a hidden name, so an interrupted creation never occupies the real one."""
    parent.mkdir(mode=0o700, exist_ok=True)
    if sys.platform == "linux":
        limit = os.pathconf(parent, "PC_NAME_MAX")
        if limit > 0 and len(os.fsencode(name)) > limit:
            raise ValueError(f"案件名が保存先の上限（{limit}バイト）を超えています．短くしてください．")
    if os.path.lexists(root):
        raise FileExistsError(f"同名の案件があります: {name}")
    staged = parent / f".spsheet-new-{secrets.token_hex(16)}"
    staged.mkdir(mode=0o700)
    try:
        for folder in FOLDERS:
            (staged / folder).mkdir(mode=0o700)
        write_new(
            staged / "PROJECT.md",
            f"""# {name}

## 分析の目的

## 対象スプレッドシート

## 確認済みの仕様・前提条件

## 調査メモ

[メモ一覧](notes/)

## 未解決事項・次回の作業

最終調査日　未調査
""".encode("utf-8"),
        )
        staged.rename(root)
    finally:
        shutil.rmtree(staged, ignore_errors=True)  # already gone once renamed


def project(name, *, create=False):
    parent = direct(Path("projects"))
    root = direct(parent / (project_name(name) if create else component(name)))
    if create:
        _create(parent, root, name)
    if not direct(root / "PROJECT.md").is_file() or not all(direct(root / folder).is_dir() for folder in FOLDERS):
        raise ValueError(
            "案件名とフォルダ構成を確認してください．新規作成には spsheet-read project init '案件名' を使います．"
        )
    return root


def _valid_project_id(identity):
    return identity.startswith("project-") and identity[8:].isalnum()


def read_project_id(root):
    """Read the existing marker ID under *root* without creating anything.

    Raises FileNotFoundError when the marker is absent, and ValueError for a
    linked or hardlinked marker or a malformed ID.
    """
    marker = direct(Path(root) / PROJECT_ID_FILE)
    if not marker.exists():
        raise FileNotFoundError(marker)
    if marker.stat().st_nlink != 1:
        raise ValueError("案件IDにハードリンクは使えません．")
    identity = marker.read_text(encoding="ascii").strip()
    if not _valid_project_id(identity):
        raise ValueError("案件IDファイルの形式が正しくありません．")
    return identity


def project_id(project_folder, *, create=True, missing_message="案件IDがありません．"):
    """The stable, non-secret ID kept in the project folder's marker file.

    Renaming or moving the folder keeps the ID, so anything keyed by it outside
    the folder does not change when the folder moves. create=False only reads
    the existing marker; a missing or malformed marker is refused, never made.
    """
    root = project(project_folder.name)
    marker = direct(root / PROJECT_ID_FILE)
    if not create:
        try:
            return read_project_id(root)
        except FileNotFoundError:
            raise ValueError(missing_message) from None
    if marker.exists() and marker.stat().st_nlink != 1:
        raise ValueError("案件IDにハードリンクは使えません．")
    try:
        identity = marker.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        identity = ""
    if not _valid_project_id(identity):
        candidate = "project-" + secrets.token_hex(16)
        try:
            # Published whole: an interrupted creation must not leave an empty marker, which is refused.
            write_new(direct(marker), (candidate + "\n").encode("ascii"))
            identity = candidate
        except FileExistsError:
            identity = direct(marker).read_text(encoding="ascii").strip()
            if not _valid_project_id(identity):
                raise ValueError("案件IDファイルの形式が正しくありません．") from None
    return identity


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
    except ValueError, OSError:
        pass  # A standalone proposal can still be reviewed without a project label.
    return None


def add_project_option(parser, *, required=False):
    def existing(name):
        try:
            return project(name)
        except (ValueError, OSError) as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    parser.add_argument(
        "--project",
        type=existing,
        metavar="NAME",
        required=required,
        help="案件名．指定時は，ファイル名を取る引数にフォルダを含めず，.json で終わる名前だけを指定します",
    )


def json_path(root, folder, name):
    if not name.endswith(".json"):
        raise ValueError("拡張子が .json のファイル名を指定してください．")
    return direct(root / folder / component(name))


def write_synced(stream, data):
    """Write all data, flush and fsync before the caller publishes the file."""
    stream.write(data)
    stream.flush()
    os.fsync(stream.fileno())


def publish_staged(staged, data, publish, *, mode=0o666, nofollow=False, quiet=False):
    """Write data to a fresh staged file, fsync it, then let publish() expose it.

    The staged file is removed afterwards; quiet suppresses cleanup errors so
    they cannot mask a failed write or undo a successful publication."""

    def opener(name, flags):
        return os.open(name, flags | (getattr(os, "O_NOFOLLOW", 0) if nofollow else 0), mode)

    created = False
    try:
        with open(staged, "xb", opener=opener) as stream:
            created = True
            write_synced(stream, data)
        publish()
    finally:
        if created:
            if quiet:
                with suppress(OSError):
                    staged.unlink(missing_ok=True)
            else:
                staged.unlink(missing_ok=True)


def write_new(path, data, *, mode=0o666):
    """Publish a complete file in the same directory without replacing an existing name."""
    staged = path.parent / f".spsheet-save-{secrets.token_hex(16)}.tmp"

    def publish():
        # On Windows rename already refuses to overwrite the target.
        if os.name == "nt":
            staged.rename(path)
        else:
            os.link(staged, path)

    publish_staged(staged, data, publish, mode=mode, quiet=True)


def missing(path):
    """True only when the name is proven absent; a path that cannot be examined raises OSError."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def fresh_path(path, *, exists=os.path.lexists, before_suffix=True):
    """path, or the first -2, -3, ... variant (before the suffix by default) that does not exist."""
    stem = path.stem if before_suffix else path.name
    suffix = path.suffix if before_suffix else ""
    candidate, counter = path, 1
    while exists(candidate):
        counter += 1
        candidate = path.with_name(f"{stem}-{counter}{suffix}")
    return candidate


def last_investigation(index):
    # Inspect the last nonblank line within a bounded footer.
    with index.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 96))
        chunk = stream.read(96)
    lines = chunk.decode("utf-8-sig", errors="replace").splitlines()
    line = next((item.strip() for item in reversed(lines) if item.strip()), "")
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
            except ValueError, OSError:
                continue
            try:
                last = last_investigation(root / "PROJECT.md")
            except OSError:
                last = "不明"
            yield entry.name, last


def timestamp():
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def run(argv, prog):
    parser = argparse.ArgumentParser(
        prog=prog, description="案件を一覧表示したり，新しい案件やメモを作成したりします．"
    )
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="案件名と最終調査日を表示")
    for command, help_text in [("init", "案件を新規作成"), ("note", "調査メモを新規作成")]:
        sub = commands.add_parser(command, help=help_text)
        sub.add_argument("name", metavar="NAME", help="案件名")
    args = parser.parse_args(argv)
    try:
        if args.action == "list":
            entries = list(list_projects())
            print("案件名\t最終調査日" if entries else "案件はまだありません．")
            for name, last in entries:
                print(f"{name}\t{last}")
            return 0
        root = project(args.name, create=args.action == "init")
        path = root / "PROJECT.md"
        if args.action == "note":
            path = root / "notes" / f"{timestamp()}.md"
            text = f"# {args.name}　{datetime.now():%Y-%m-%d}\n\n## 調査内容\n\n## 根拠と結果\n\n## 未解決事項\n"
            write_new(path, text.encode("utf-8"))
    except FileExistsError:
        parser.error("同名の案件またはメモがあります．既存の内容は上書きしません．")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(f"作成しました　{path}")
    return 0
