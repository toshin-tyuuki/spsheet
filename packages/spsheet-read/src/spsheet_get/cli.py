"""Single entry point: ``spsheet-read project | request | structure | review-cells | review-output | show | check``."""

import argparse
import os
import sys

COMMANDS = {
    "project": "案件の一覧表示，新規作成，メモの作成",
    "request": "許可設定に従って取得（AIはこちらを使う）",
    "structure": "通常のセル値を除き，数式と構造を取得（人が実行）",
    "review-cells": "人が共有するセルを選んで保存（人が実行）",
    "review-output": "人が共有前にファイルの内容を確認",
    "show": "既定出力の概要やシートごとの内容を表示",
    "check": "値を表示せずに既定出力の形式か判定",
    "dependencies": "Python・構造JSON・GAS manifestを統合した依存関係の一覧を作成（Googleに接続しない）",
}


def command_help(prog, usage, commands, epilog):
    """argparse help for commands dispatched by hand, laid out and colored like the other CLIs."""
    parser = argparse.ArgumentParser(prog=prog, usage=usage, epilog=epilog,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(title="コマンド", metavar="<コマンド>")
    for command, text in commands.items():
        sub.add_parser(command, help=text)
    return parser


def read_main(argv=None) -> int:
    return main(argv, name="spsheet-read")


def main(argv=None, *, name="spsheet-get") -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    help_parser = command_help(name, f"{name} <コマンド> [オプション]", COMMANDS,
                               f"各コマンドの説明は {name} <コマンド> --help で確認できます．")
    argv = list(sys.argv[1:] if argv is None else argv)
    command, rest = (argv[0], argv[1:]) if argv else (None, [])
    if command in (None, "-h", "--help"):
        help_parser.print_help(sys.stdout if command else sys.stderr)
        return 0 if command else 2
    prog = f"{name} {command}"
    if command == "project":
        from spsheet_core import projects
        return projects.run(rest, prog)
    if command == "request":
        from . import request
        return request.main(rest, prog)
    if command in ("structure", "review-cells") and rest in (["--help"], ["-h"]):
        from . import cell_args, structure
        (structure if command == "structure" else cell_args).build_parser(prog).print_help()
        return 0
    if command in ("structure", "review-cells") and "SPSHEET_RECEIVER" in os.environ:
        print("この端末では直接取得できません．spsheet-read request を使ってください．", file=sys.stderr)
        return 1
    if command == "structure":
        from . import structure
        return structure.run(rest, prog)
    if command == "review-cells":
        from . import review_cells
        return review_cells.main(rest, prog) or 0
    if command == "review-output":
        from . import review_output
        return review_output.main(rest, prog)
    if command == "show":
        from . import show
        return show.main(rest, prog)
    if command == "check":
        from . import check
        return check.main(rest, prog)
    if command == "dependencies":
        from . import dependencies
        return dependencies.main(rest, prog)
    print(f"{name}: 不明なコマンド '{command}'\n", file=sys.stderr)
    help_parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
