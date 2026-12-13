"""Single entry point: ``spsheet-get structure | review-cells | review-output | show | check``."""

import sys

USAGE = """使い方　spsheet-get <コマンド> [オプション]

  structure      通常のセル値を除き，数式と構造を取得
  review-cells   人が共有するセルを選んで保存
  review-output  人が共有前にファイルの内容を確認
  show           既定出力の概要やシートごとの内容を表示
  check          値を表示せずに既定出力の形式か判定

各コマンドの説明は spsheet-get <コマンド> --help で確認できます．
"""


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command, rest = (argv[0], argv[1:]) if argv else (None, [])
    if command in (None, "-h", "--help"):
        print(USAGE, end="", file=sys.stdout if command else sys.stderr)
        return 0 if command else 2
    prog = f"spsheet-get {command}"
    if command == "structure":
        from . import structure
        return structure.run(rest, prog)
    if command == "review-cells":
        from . import review_cells
        review_cells.main(rest, prog)
        return 0
    if command == "review-output":
        from . import review_output
        return review_output.main(rest, prog)
    if command == "show":
        from . import show
        return show.main(rest, prog)
    if command == "check":
        from . import check
        return check.main(rest, prog)
    print(f"spsheet-get: 不明なコマンド '{command}'\n\n{USAGE}", end="", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
