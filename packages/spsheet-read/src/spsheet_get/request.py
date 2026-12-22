"""On-demand reads with local permission checks and human review."""

import sys

from spsheet_core import outcome, receiver

from . import cell_args, execution
from .cli import command_help


def main(argv, prog):
    argv = list(argv)
    if outcome.json_requested(argv):
        return outcome.run_json("read", lambda: _submit(argv[0] if argv else "", argv[1:]))
    if not argv or argv[0] not in execution.KINDS:
        asked = argv[:1] in (["-h"], ["--help"])
        command_help(
            prog,
            f"{prog} <種類> --project 案件名 [引数]",
            execution.KINDS,
            "全種類で --project が必須です．header は --id と --suggest，"
            "cells は --id と --suggest または --search-suggest も必須です．",
        ).print_help(sys.stdout if asked else sys.stderr)
        return 0 if asked else 2
    kind, rest = argv[0], argv[1:]
    options = rest[: rest.index("--")] if "--" in rest else rest
    if {"-h", "--help"}.intersection(options):
        execution.request_parser(kind, prog).print_help()
        return 0
    result = _submit(kind, rest)
    return result.code if isinstance(result, outcome.Outcome) else result


def _read_hint(kind, message):
    """Map pre-effect read argument errors to a safe fixed hint without echoing raw inputs."""
    if kind == "structure" and "--format-range" in message:
        if "同時に指定できません" in message:
            return "--no-formats と --format-range は同時に指定できません．"
        return "--format-range はタブ名か sheet_id:番号を指定し，範囲を絞る場合は !A1:B2 の形式にしてください．"
    for token, text in (
        ("--save-as", "--save-as に共有JSONファイル名を指定してください．"),
        (
            "--project",
            "--project に既存の案件名を指定してください．新しい案件は spsheet-read project init で作成します．",
        ),
        ("案件", "--project に既存の案件名を指定してください．新しい案件は spsheet-read project init で作成します．"),
        ("1行", "header の --suggest は1行の範囲にしてください．複数行は cells を使います．"),
        (
            "--suggest",
            "header と cells には --project，--id，--suggest が必要です．範囲と理由の形式も確認してください．",
        ),
        (
            "--search-suggest",
            "--search-suggest は範囲・MODE・検索語・列を指定してください．範囲と列の形式も確認してください．",
        ),
        ("範囲", "header と cells には --project，--id，--suggest が必要です．範囲と理由の形式も確認してください．"),
        ("--standalone", "gas には --project と，--id または --standalone の一方が必要です．"),
        ("--request-detail", "--request-detail には --reason で理由を指定してください．"),
        ("--reason", "--reason は改行のない1～600文字で指定してください．"),
        ("--reviewed-cells", "--reviewed-cells には案件の shared/ 内のファイル名を指定してください．"),
        ("共有ファイル", "--reviewed-cells には案件の shared/ 内のファイル名を指定してください．"),
        ("unrecognized arguments", f"{kind} で使えない引数が指定されています．--help で引数を確認してください．"),
        ("spreadsheet_id", "structure には位置引数のスプレッドシートID（URLは不可）と --project が必要です．"),
        ("--id", "--id に有効なスプレッドシートIDまたはURLを指定してください．"),
        (
            "ID",
            "structure には位置引数のスプレッドシートID（URLは不可）と --project が必要です．"
            if kind == "structure"
            else "--id に有効なスプレッドシートIDまたはURLを指定してください．",
        ),
    ):
        if token in message:
            return text
    return f"{kind} の必須引数と指定形式を確認してください．"


def _submit(kind, rest):
    if kind not in execution.KINDS:
        hint = "依頼の種類は structure，header，cells，gas のいずれかを指定してください．"
        print(hint, file=sys.stderr)
        return outcome.Outcome("invalid", reason="read_arguments_invalid", stage="prepare", hint=hint)
    try:
        _sid, args = execution.read_request(kind, rest)
    except execution.Rejected as exc:
        print(exc, file=sys.stderr)
        if exc.reason == "local_io":
            return outcome.Outcome("invalid", reason="local_io", stage="prepare")
        return outcome.Outcome(
            "invalid",
            reason="read_arguments_invalid",
            stage="prepare",
            hint=(str(exc) if isinstance(exc.__cause__, cell_args.SuggestionError) else _read_hint(kind, str(exc))),
        )
    if receiver.enabled():
        return receiver.submit({"read": kind, "args": rest}, proposals=getattr(args, "ranges", ()))
    return execution.run(kind, args)
