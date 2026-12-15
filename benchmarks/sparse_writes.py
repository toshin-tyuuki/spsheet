"""Compare the original and current sparse packers without a network or credentials."""
from importlib.util import module_from_spec, spec_from_loader
from statistics import median
from time import perf_counter
from unittest.mock import Mock
import json
import subprocess
import sys
import tracemalloc

from spsheet_write import changes as current

BASE = "06887962faebe90ed35f39eb98aae63f17b236af"
PATH = "packages/spsheet-write/src/spsheet_write/changes.py"
SID = "a" * 30
META = {"properties": {"title": "synthetic"}, "sheets": [{"properties": {
    "title": "S", "sheetId": 0, "sheetType": "GRID", "gridProperties": {"rowCount": 200000, "columnCount": 20}
}}]}


def baseline():
    source = subprocess.check_output(["git", "show", BASE + ":" + PATH])
    name = "spsheet_write._audited_changes"
    module = module_from_spec(spec_from_loader(name, loader=None))
    sys.modules[name] = module
    exec(compile(source, PATH, "exec"), module.__dict__)
    return module


def trial(module, data):
    proposal = module.ChangePlan(SID, "synthetic", {"S": 0}, [
        dict(op="write", sheet="S", range="A1:T" + str(len(data)), values=data)])
    times = []
    for i in range(8):
        batch = module.compile_changes(proposal, META)
        if i == 7:
            tracemalloc.start()
        start = perf_counter()
        try:
            module.omit_unchanged(proposal, batch, {})
        except module.ReviewError:
            if i == 7:
                tracemalloc.stop()
            return "rejected"
        body = getattr(batch, "payload", None) or json.dumps(
            {"requests": batch.requests}, separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode()
        times.append((perf_counter() - start) * 1000)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return len(batch.requests), len(body), round(median(times[:7]), 3), peak


def deletion():
    def fetch(book, params):
        assert params["commentsViewMode"] == "COMMENTS_VIEW_MODE_INCLUDED"
        assert "commentsViewMode" in params["fields"]
        if "ranges" not in params:
            return dict(META, commentsViewMode=params["commentsViewMode"])
        return {"commentsViewMode": params["commentsViewMode"], "sheets": [{"properties": {"title": "S", "sheetId": 0}, "data": [
            {"startRow": int(a1.split("!A")[1].split(":")[0]) - 1} for a1 in params["ranges"]]}]}
    http = Mock()
    http.fetch_sheet_metadata.side_effect = fetch
    plan = current.ChangePlan(SID, "delete", {"S": 0}, [
        dict(op="add", sheet="New", rows=1, cols=1), dict(op="delete", sheet="S")])
    for _ in range(2):
        current.snapshot(http, plan, "properties(title),commentsViewMode")
    print("deletion GETs", http.fetch_sheet_metadata.call_count)
    assert http.fetch_sheet_metadata.call_count == 42


if __name__ == "__main__":
    old = baseline()
    print("requests, bytes, median ms including encoding, peak allocated bytes")
    for name, data in [("small", [[1] * 20] * 3), ("stripes", [[1, None] * 10] * 1000),
                       ("checkerboard", [[1, None] * 10, [None, 1] * 10] * 500)]:
        print(name, trial(old, data), trial(current, data))
    deletion()
