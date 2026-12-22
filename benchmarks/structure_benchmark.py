"""Standalone synthetic benchmark for the structure extraction pipeline.

Run from the repository root with ``uv run --locked --no-sync python
benchmarks/structure_benchmark.py``. No credentials, network access, or
real spreadsheet data are used.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time

from spsheet_get import structure
from structure_fixture import CHILD_ID, ROOT_ID, SyntheticClient


def vertical_range(column: str, count: int) -> str:
    return f"{column}1" if count == 1 else f"{column}1:{column}{count}"


def run(rows: int, repeats: int) -> dict:
    args = argparse.Namespace(
        spreadsheet_id=ROOT_ID,
        follow_id=[CHILD_ID],
        header=[],
        chunk_rows=None,
        include_setting_values=False,
        mask_ids=False,
        disclosure="full",
    )
    durations = []
    final_text = ""
    final_client = None
    for _ in range(repeats):
        client = SyntheticClient(rows)
        started = time.perf_counter()
        final_text, failed = structure.extract(client, args)
        durations.append(time.perf_counter() - started)
        assert failed == 0
        final_client = client

    doc = json.loads(final_text)
    sheets = {s["name"]: s for s in doc["spreadsheets"][0]["sheets"]}
    summary = sheets["Summary"]
    # Structural correctness is checked against known fixture expectations.
    assert len(doc["spreadsheets"]) == 2
    assert len(summary["formulas"]) == 2
    assert sorted(f["count"] for f in summary["formulas"]) == [rows, rows]
    assert sorted(tuple(f["ranges"]) for f in summary["formulas"]) == [
        (vertical_range("A", rows),),
        (vertical_range("B", rows),),
    ]
    assert summary["errors"] == [{"type": "REF", "count": 1, "ranges": ["C1"]}]
    assert summary["data_validations"][0]["ranges"] == [vertical_range("D", min(20, rows))]
    assert any(CHILD_ID in json.dumps(item) for item in summary["dependencies"])
    assert any(
        isinstance(item.get("reference"), dict)
        and item["reference"].get("spreadsheet_id") == CHILD_ID
        and item.get("ranges") == [vertical_range("B", rows)]
        for item in summary["dependencies"]
    )
    assert all("PRIVATE_CANARY" not in call[1].get("fields", "") for call in final_client.calls)
    assert "PRIVATE_CANARY" not in final_text
    assert "synthetic help" not in final_text
    assert "<masked>" in final_text

    formula_records = [{"cell": f"A{i}", "formula": f"=Data!A{i}*2"} for i in range(1, rows + 1)] + [
        {
            "cell": f"B{i}",
            "formula": f'=IMPORTRANGE("https://docs.google.com/spreadsheets/d/{CHILD_ID}/edit","Source!A1")',
        }
        for i in range(1, rows + 1)
    ]
    raw_formula_bytes = len(json.dumps(formula_records, separators=(",", ":"), ensure_ascii=False).encode())
    compact_formula_bytes = len(json.dumps(summary["formulas"], separators=(",", ":"), ensure_ascii=False).encode())
    med = statistics.median(durations)
    return {
        "rows_per_formula_family": rows,
        "formula_cells": rows * 2,
        "expected_formula_groups": 2,
        "actual_formula_groups": len(summary["formulas"]),
        "formula_entry_compression_ratio": round((rows * 2) / len(summary["formulas"]), 2),
        "raw_formula_record_bytes": raw_formula_bytes,
        "grouped_formula_bytes": compact_formula_bytes,
        "formula_record_byte_reduction": round(1 - compact_formula_bytes / raw_formula_bytes, 4),
        "output_json_bytes": len(final_text.encode()),
        "ordinary_value_canaries_in_output": final_text.count("PRIVATE_CANARY"),
        "metadata_tabs_expected_actual": [
            3,
            len(doc["spreadsheets"][0]["sheets"]) + len(doc["spreadsheets"][1]["sheets"]),
        ],
        "imported_spreadsheets_expected_actual": [2, len(doc["spreadsheets"])],
        "validation_ranges": summary["data_validations"][0]["ranges"],
        "error_groups": summary["errors"],
        "api_requests": len(final_client.calls),
        "median_seconds": round(med, 6),
        "min_seconds": round(min(durations), 6),
        "max_seconds": round(max(durations), 6),
        "formula_cells_per_second_median": round(rows * 2 / med),
        "repeats": repeats,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=1000)
    parser.add_argument("--repeats", type=int, default=5)
    opts = parser.parse_args()
    if opts.rows < 1 or opts.repeats < 1:
        parser.error("--rows and --repeats must be positive")
    print(json.dumps(run(opts.rows, opts.repeats), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
