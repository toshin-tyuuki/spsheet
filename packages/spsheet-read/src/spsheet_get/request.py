"""On-demand reads with local permission checks and human review."""
import sys

from spsheet_core import receiver
from . import execution
from .cli import command_help

KINDS = {
    "structure": "構造と数式を取得し，案件の data/ に保存．引数は ID [--reviewed-cells ファイル名]",
    "header": "許可範囲の見出し値を取得し，案件の shared/ に保存．引数は --id ID --suggest 範囲 [...]",
    "cells": "人が共有を確定したセル値を shared/ に保存．引数は --id ID --suggest 範囲 [--reason 理由 ...]",
    "gas": "人が配置したGASソースを隠蔽し，共有を確定した内容を sources/ に保存．引数は --id ID または --standalone",
}


def main(argv, prog):
    argv = list(argv)
    if not argv or argv[0] not in KINDS:
        asked = argv[:1] in (["-h"], ["--help"])
        command_help(prog, f"{prog} <種類> --project 案件名 [引数]", KINDS,
                     "header と cells の引数は spsheet-read review-cells と同じです．確認が必要な場合だけ画面が開きます．"
                     ).print_help(sys.stdout if asked else sys.stderr)
        return 0 if asked else 2
    kind, rest = argv[0], argv[1:]
    try:
        _sid, args = execution.read_request(kind, rest)
    except execution.Rejected as exc:
        print(exc, file=sys.stderr)
        return 2
    if receiver.enabled():
        return receiver.submit({"read": kind, "args": rest})
    return execution.run(kind, args)
