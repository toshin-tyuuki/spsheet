"""Synthetic benchmark comparing full-area selection loading with progressive search.

No credentials, network access, or real spreadsheet data are used. API latency is
a fixed virtual delay per simulated request; results are not Google API or UI
measurements.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time

from spsheet_core import cell as cell_label
from spsheet_get import cell_search
from spsheet_get.cell_fetch import fetch_candidates
from spsheet_get.cell_selection import CellRange, SelectionStore, parse_range

SPREADSHEET_ID = "C" * 25
SHEET = "SyntheticData"
SHEET_ID = 0
EPOCH = "synthetic-benchmark-1"
COLUMN_A = 1
QUERIES = (
    ("head", "needle-head"),
    ("middle", "needle-mid"),
    ("tail", "needle-tail"),
)


def synthetic_column(rows: int) -> dict[int, str]:
    """One column with exactly one match for each query at head, middle, and tail."""
    values = {row: f"value-{row}" for row in range(1, rows + 1)}
    values[1] = QUERIES[0][1]
    values[(rows + 1) // 2] = QUERIES[1][1]
    values[rows] = QUERIES[2][1]
    return values


def _cell_data(value: str | None) -> dict:
    if value is None:
        return {}
    return {
        "userEnteredValue": {"stringValue": value},
        "effectiveValue": {"stringValue": value},
        "formattedValue": value,
    }


class SyntheticClient:
    """Serve grid data for any requested A1 rectangle and count API requests."""

    def __init__(self, values: dict[int, str]):
        self.values = values
        self.calls = 0
        self.http_client = self

    def fetch_sheet_metadata(self, spreadsheet_id: str, params: dict):
        if spreadsheet_id != SPREADSHEET_ID or "ranges" not in params:
            raise AssertionError(f"unexpected synthetic grid request: {spreadsheet_id}, {params}")
        self.calls += 1
        box = parse_range(params["ranges"], max_cells=None)
        row_data = [
            {
                "values": [
                    _cell_data(self.values.get(row) if box.sheet == SHEET and col == COLUMN_A else None)
                    for col in range(box.first_col, box.last_col + 1)
                ]
            }
            for row in range(box.first_row, box.last_row + 1)
        ]
        return {
            "spreadsheetId": spreadsheet_id,
            "sheets": [
                {
                    "properties": {"sheetId": SHEET_ID, "title": SHEET, "sheetType": "GRID"},
                    "data": [
                        {
                            "startRow": box.first_row - 1,
                            "startColumn": box.first_col - 1,
                            "rowData": row_data,
                        }
                    ],
                }
            ],
        }


def _fetch(client: SyntheticClient, box: CellRange, area: CellRange) -> tuple[list, int]:
    candidates = fetch_candidates(client, SPREADSHEET_ID, box, expected_gid=SHEET_ID, epoch=EPOCH)
    if box.sheet != area.sheet:
        return candidates, box.size
    rows = max(0, min(box.last_row, area.last_row) - max(box.first_row, area.first_row) + 1)
    cols = max(0, min(box.last_col, area.last_col) - max(box.first_col, area.first_col) + 1)
    return candidates, box.size - rows * cols


def _first_cell(hits: dict) -> str | None:
    if not hits:
        return None
    _, row, col = next(iter(hits))
    return cell_label(row, col)


def _old_once(values, area, sheet_rows, sheet_cols, query, mode):
    client = SyntheticClient(values)
    store = SelectionStore()
    store.reset(SPREADSHEET_ID, [SHEET], epoch=EPOCH, sheet_ids={SHEET: SHEET_ID})
    started = time.perf_counter()
    calls = cells = outside = 0
    while (box := store.plan(area, sheet_rows, sheet_cols)) is not None:
        candidates, outside_here = _fetch(client, box, area)
        store.update(box, candidates)
        store.mark_loaded(box)
        calls += 1
        cells += box.size
        outside += outside_here
    hits = store.search_matches(query, mode, areas=[area])
    elapsed = time.perf_counter() - started
    point = {"api_calls": calls, "fetched_cells": cells, "elapsed": elapsed}
    return {
        "first": {**point, "cell": _first_cell(hits)},
        "total": point,
        "matches": len(hits),
        "outside": outside,
    }


def _new_once(values, area, query, mode):
    client = SyntheticClient(values)
    started = time.perf_counter()
    calls = cells = outside = matches = 0
    first = None
    # Match the UI's full traversal while recording first-match progress in the same pass.
    for box in cell_search.search_batches(area):
        candidates, outside_here = _fetch(client, box, area)
        calls += 1
        cells += box.size
        outside += outside_here
        hits = cell_search.match_candidates(candidates, query, mode)
        if first is None and hits:
            first = {
                "cell": _first_cell(hits),
                "api_calls": calls,
                "fetched_cells": cells,
                "elapsed": time.perf_counter() - started,
            }
        matches += len(hits)
    elapsed = time.perf_counter() - started
    total = {"api_calls": calls, "fetched_cells": cells, "elapsed": elapsed}
    if first is None:
        first = {**total, "cell": None}
    return {"first": first, "total": total, "matches": matches, "outside": outside}


def _measure(once, repeats: int, latency_ms: float) -> dict:
    first_seconds, total_seconds, last = [], [], None
    for _ in range(repeats):
        last = once()
        first_seconds.append(last["first"]["elapsed"])
        total_seconds.append(last["total"]["elapsed"])

    def point(data: dict, seconds: list[float]) -> dict:
        calls = data["api_calls"]
        wait = calls * latency_ms
        measured = statistics.median(seconds)
        return {
            "api_calls": calls,
            "fetched_cells": data["fetched_cells"],
            "virtual_api_wait_ms": round(wait, 3),
            "measured_seconds": round(measured, 6),
            "estimated_ms": round(wait + measured * 1000, 3),
        }

    return {
        "first_match_cell": last["first"]["cell"],
        "match_count": last["matches"],
        "fetched_outside_area_cells": last["outside"],
        "first_match": point(last["first"], first_seconds),
        "full_scan": point(last["total"], total_seconds),
    }


def run(rows: int, sheet_cols: int, repeats: int, latency_ms: float, mode: str) -> dict:
    values = synthetic_column(rows)
    area = CellRange(SHEET, 1, COLUMN_A, rows, COLUMN_A)
    expected = {
        "head": "A1",
        "middle": f"A{(rows + 1) // 2}",
        "tail": f"A{rows}",
    }
    scenarios = {}
    for label, query in QUERIES:
        old = _measure(lambda q=query: _old_once(values, area, rows, sheet_cols, q, mode), repeats, latency_ms)
        new = _measure(lambda q=query: _new_once(values, area, q, mode), repeats, latency_ms)
        assert old["first_match_cell"] == expected[label], (label, old)
        assert new["first_match_cell"] == expected[label], (label, new)
        scenarios[label] = {
            "expected_cell": expected[label],
            "query": query,
            "old": old,
            "new": new,
        }

    comparison = {}
    for label, item in scenarios.items():
        old, new = item["old"], item["new"]
        summary = {}
        for part in ("first_match", "full_scan"):
            summary[f"{part}_estimated_ms_reduction"] = round(old[part]["estimated_ms"] - new[part]["estimated_ms"], 3)
            summary[f"{part}_api_call_reduction"] = old[part]["api_calls"] - new[part]["api_calls"]
            summary[f"{part}_fetched_cell_reduction"] = old[part]["fetched_cells"] - new[part]["fetched_cells"]
        comparison[label] = summary

    return {
        "kind": "synthetic-benchmark",
        "note": "Fixed virtual API latency per request; not a Google API or UI measurement.",
        "synthetic_data": {
            "spreadsheet_id": SPREADSHEET_ID,
            "sheet": SHEET,
            "area": area.a1,
            "rows": rows,
            "sheet_columns": sheet_cols,
            "search_mode": mode,
            "virtual_api_latency_ms": latency_ms,
            "repeats": repeats,
        },
        "scenarios": scenarios,
        "comparison": comparison,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=2000)
    parser.add_argument("--sheet-cols", type=int, default=26)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--latency-ms", type=float, default=120.0)
    parser.add_argument("--mode", default="部分一致", choices=("部分一致", "完全一致", "正規表現"))
    opts = parser.parse_args()
    if opts.rows < 3 or opts.sheet_cols < 1 or opts.repeats < 1 or opts.latency_ms < 0:
        parser.error(
            "--rows must be at least 3; --sheet-cols and --repeats must be positive; --latency-ms cannot be negative"
        )
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(
        json.dumps(
            run(opts.rows, opts.sheet_cols, opts.repeats, opts.latency_ms, opts.mode), ensure_ascii=False, indent=2
        )
    )


if __name__ == "__main__":
    main()
