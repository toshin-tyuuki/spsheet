"""Synthetic dense-write phase benchmark across the audited and current versions.

Run: uv run --locked --no-sync python benchmarks/dense_write_stage4.py
No credentials, Sheets API, or user data are used.
"""
from importlib.util import module_from_spec, spec_from_loader
from statistics import median
from time import perf_counter
import json
import subprocess
import sys

from spsheet_write import changes as current

BASE = "06887962faebe90ed35f39eb98aae63f17b236af"
AUDIT = "5ea19a280f7eaa87b08006c2ef4ebabf20340518"
PATH = "packages/spsheet-write/src/spsheet_write/changes.py"
SID = "a" * 30
META = {"properties": {"title": "synthetic"}, "sheets": [{"properties": {
    "title": "S", "sheetId": 0, "sheetType": "GRID",
    "gridProperties": {"rowCount": 1000, "columnCount": 20},
}}]}


def revision(commit, name):
    source = subprocess.check_output(["git", "show", commit + ":" + PATH])
    module = module_from_spec(spec_from_loader(name, loader=None))
    sys.modules[name] = module
    exec(compile(source, PATH, "exec"), module.__dict__)
    return module


def run(module, rows, repeats=9):
    values = [["v"] * 20 for _ in range(rows)]
    proposal = module.ChangePlan(SID, "synthetic", {"S": 0}, [
        dict(op="write", sheet="S", range=f"A1:T{rows}", values=values),
    ])
    compile_ms, filter_ms, encode_ms, total_ms = [], [], [], []
    for _ in range(repeats):
        start = perf_counter()
        batch = module.compile_changes(proposal, META)
        compiled = perf_counter()
        checker = getattr(module, "check_batch_budget", None)
        if checker is not None:
            module.check_batch_budget = lambda _: b""
        try:
            module.omit_unchanged(proposal, batch, {})
        finally:
            if checker is not None:
                module.check_batch_budget = checker
        filtered = perf_counter()
        # Use the current fixed-byte/budget encoder for all revisions so this
        # phase measures the same required output contract across old shapes.
        body = current.check_batch_budget(batch)
        encoded = perf_counter()
        # Force an independent comparison of the emitted JSON semantics.
        decoded = json.loads(body)
        assert decoded["requests"] == batch.requests
        compile_ms.append((compiled - start) * 1000)
        filter_ms.append((filtered - compiled) * 1000)
        encode_ms.append((encoded - filtered) * 1000)
        total_ms.append((encoded - start) * 1000)
    return {
        "compile_ms": round(median(compile_ms), 3),
        "filter_ms": round(median(filter_ms), 3),
        "encode_budget_ms": round(median(encode_ms), 3),
        "total_ms": round(median(total_ms), 3),
        "request_count": len(batch.requests),
        "payload_bytes": len(body),
    }


def ticket_run(module, rows, repeats=5):
    """Measure the reviewed change rows and ticket digest with a populated old snapshot."""
    from spsheet_write.approval import issue
    from spsheet_write.changes import ChangePlan, Reviewed

    values = [["new"] * 20 for _ in range(rows)]
    proposal = ChangePlan(SID, "synthetic", {"S": 0}, [
        dict(op="write", sheet="S", range=f"A1:T{rows}", values=values),
    ])
    previous = {(0, y, x): {"userEnteredValue": {"stringValue": "old"}}
                for y in range(rows) for x in range(20)}
    ms = []
    for _ in range(repeats):
        batch = module.compile_changes(proposal, META)
        checker = getattr(module, "check_batch_budget", None)
        if checker is not None:
            module.check_batch_budget = lambda _: b""
        try:
            module.omit_unchanged(proposal, batch, previous)
        finally:
            if checker is not None:
                module.check_batch_budget = checker
        if not hasattr(batch, "line_operations"):
            # Stage-4 had already added the explicit row association. Older
            # batches in this probe contain only operation labels.
            batch.line_operations = list(range(len(batch.lines)))
            batch.line_roles = ["operation"] * len(batch.lines)
        batch.payload = current.check_batch_budget(batch)
        reviewed = Reviewed("synthetic", META, previous, batch)
        start = perf_counter()
        ticket = issue(proposal, reviewed)
        ms.append((perf_counter() - start) * 1000)
        assert ticket.payload == batch.payload
        assert len(ticket.render_model) >= rows * 20
    return round(median(ms), 3)


if __name__ == "__main__":
    old = revision(BASE, "spsheet_write._stage4_dense_baseline")
    audited = revision(AUDIT, "spsheet_write._stage4_dense_audited")
    for rows in (100, 500, 1000):
        result_old, result_audited, result_new = run(old, rows), run(audited, rows), run(current, rows)
        # JSON object structure and cell values are equal; byte counts can vary
        # because the serializers differ between revisions.
        assert result_old["request_count"] == result_audited["request_count"] == result_new["request_count"]
        ticket_audited = ticket_run(audited, rows)
        ticket_current = ticket_run(current, rows)
        print(f"{rows}x20 cells baseline={result_old} audited={result_audited} current={result_new} "
              f"ticket_ms audited={ticket_audited} current={ticket_current}")
