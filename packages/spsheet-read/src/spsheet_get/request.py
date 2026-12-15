"""On-demand reads with local permission checks and human review."""
import sys

from spsheet_core import receiver, outcome
from . import execution
from .cli import command_help


def main(argv, prog):
    argv = list(argv)
    if outcome.json_requested(argv):
        if not argv or argv[0] not in execution.KINDS:
            return outcome.run_json("read", lambda: _submit(argv[0] if argv else "", argv[1:]))
        return outcome.run_json("read", lambda: _submit(argv[0], argv[1:]))
    if not argv or argv[0] not in execution.KINDS:
        asked = argv[:1] in (["-h"], ["--help"])
        command_help(prog, f"{prog} <種類> --project 案件名 [引数]", execution.KINDS,
                     "header と cells の引数は spsheet-read review-cells と同じです．確認が必要な場合だけ画面が開きます．"
                     ).print_help(sys.stdout if asked else sys.stderr)
        return 0 if asked else 2
    kind, rest = argv[0], argv[1:]
    options = rest[:rest.index("--")] if "--" in rest else rest
    if {"-h", "--help"}.intersection(options):
        execution.request_parser(kind, prog).print_help()
        return 0
    return _submit(kind, rest)


def _submit(kind, rest):
    if kind not in execution.KINDS:
        print("依頼の種類は structure，header，cells，gas のいずれかを指定してください．", file=sys.stderr)
        return outcome.finish(outcome.Outcome("invalid"))
    try:
        _sid, args = execution.read_request(kind, rest)
    except execution.Rejected as exc:
        print(exc, file=sys.stderr)
        return outcome.finish(outcome.Outcome("invalid"))
    if receiver.enabled():
        return receiver.submit({"read": kind, "args": rest})
    return execution.run(kind, args)
