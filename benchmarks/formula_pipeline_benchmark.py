"""Synthetic end-to-end benchmark for formula grouping and limited disclosure.

Run from the repository root with ``uv run --locked --no-sync python
benchmarks/formula_pipeline_benchmark.py``. No credentials, network access,
real spreadsheet data, or file reads are used.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import tracemalloc

from spsheet_get import formula, structure
from spsheet_get.redact import limited
from spsheet_get.structure import formula_groups
from structure_fixture import CHILD_ID, ROOT_ID, SyntheticClient


def synthetic_formulas(count: int, profile: str = "normal"):
    """Formula families for ordinary, complex, malformed, and long cases."""
    if profile == "complex":
        for index in range(count):
            row = index + 1
            yield (
                row,
                5,
                (
                    f'=IF(A{row}<>"PRIVATE_CANARY",IF(B{row}>0,'
                    f"SUM(C{row}:C{row + 12})*($D$2+E{row})/MAX(1,F{row}),0),NA())"
                ),
            )
        return
    if profile == "malformed":
        for index in range(count):
            row = index + 1
            yield row, 5, f'=IF(A{row},SUM(B{row}+),"PRIVATE_CANARY")'
        return
    if profile == "long":
        for index in range(count):
            row = index + 1
            source = "=" + "1+" * 4_490 + f"A{row}"
            if len(source) > 10_000:
                raise AssertionError("long-formula fixture exceeded the parser input limit")
            yield row, 5, source
        return
    if profile == "repetitive":
        for index in range(count):
            row = index + 1
            yield row, 5, f"=SUM(A{row}:C{row})"
        return

    # Four repeated formula families with controlled, synthetic references.
    templates = (
        lambda row: f"=SUM(A{row}:C{row})",
        lambda row: f'=IF(A{row}="PRIVATE_CANARY",$B$2+B{row},0)',
        lambda row: f"=Data!A{row}*($C{row}+D$3)",
        lambda row: f'=COUNTIF($A:$A,"分類")+SUM(B{row}:B)',
    )
    for index in range(count):
        row = index + 1
        yield row, 5, templates[index % len(templates)](row)


def run(count: int, repeats: int, profile: str = "normal") -> dict:
    rows = list(synthetic_formulas(count, profile))
    meta = {
        "sheets": [
            {"properties": {"sheetId": 0, "title": "PRIVATE_CANARY"}},
            {"properties": {"sheetId": 1, "title": "Data"}},
        ],
        "namedRanges": [],
    }
    names = formula.workbook_names(meta)
    catalog = formula.workbook_catalog(meta)
    elapsed = []
    grouping_times = []
    disclosure_times = []
    final_text = ""
    for _ in range(repeats):
        sheet: dict = {}
        started = time.perf_counter()
        links, dynamic = formula_groups(sheet, rows, names, catalog=catalog, sheet_id=0)
        grouped = time.perf_counter()
        document = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": "A" * 25,
                    "title": "PRIVATE_CANARY",
                    "named_ranges": [],
                    "sheets": [
                        {
                            "name": "PRIVATE_CANARY",
                            "sheet_id": 1,
                            "rows": count,
                            "cols": 5,
                            "formulas": sheet["formulas"],
                            "formula_analysis_issues": sheet["formula_analysis_issues"],
                            "dependencies": [{"reference": ref, "ranges": []} for ref, _, _ in links],
                            "dynamic_references": dynamic,
                        }
                    ],
                }
            ],
        }
        limited_doc = limited(document)
        finished = time.perf_counter()
        grouping_times.append(grouped - started)
        disclosure_times.append(finished - grouped)
        elapsed.append(finished - started)
        final_text = json.dumps(limited_doc, ensure_ascii=False)

        assert sum(item["count"] for item in sheet["formulas"]) == count
        assert not dynamic
        if profile != "malformed":
            assert not sheet["formula_analysis_issues"]
        else:
            assert len(sheet["formula_analysis_issues"]) == count
        assert "PRIVATE_CANARY" not in final_text
        if profile == "normal":
            assert len(sheet["formulas"]) == 4
            assert len(links) == count // 4
            assert "Data" not in final_text
        elif profile in {"complex", "repetitive"}:
            assert len(sheet["formulas"]) == 1

    tracemalloc.start()
    sheet = {}
    links, dynamic = formula_groups(sheet, rows, names, catalog=catalog, sheet_id=0)
    limited(
        {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": "A" * 25,
                    "title": "PRIVATE_CANARY",
                    "named_ranges": [],
                    "sheets": [
                        {
                            "name": "PRIVATE_CANARY",
                            "sheet_id": 1,
                            "rows": count,
                            "cols": 5,
                            "formulas": sheet["formulas"],
                            "formula_analysis_issues": sheet["formula_analysis_issues"],
                            "dependencies": [{"reference": ref, "ranges": []} for ref, _, _ in links],
                            "dynamic_references": dynamic,
                        }
                    ],
                }
            ],
        }
    )
    _, peak_memory = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    structure_rows = max(1, count // 2)
    extraction_output = ""
    extraction_median = 0.0
    if profile == "normal":
        # Measure actual structure extraction with mocked API responses.
        args = argparse.Namespace(
            spreadsheet_id=ROOT_ID,
            follow_id=[CHILD_ID],
            header=[],
            chunk_rows=None,
            include_setting_values=False,
            mask_ids=False,
            disclosure="limited",
        )
        extraction_times = []
        for _ in range(repeats):
            client = SyntheticClient(structure_rows)
            started = time.perf_counter()
            extraction_output, failed = structure.extract(client, args)
            extraction_times.append(time.perf_counter() - started)
            assert failed == 0
            parsed = json.loads(extraction_output)
            assert len(parsed["spreadsheets"]) == 2
            assert "PRIVATE_CANARY" not in extraction_output
        extraction_median = statistics.median(extraction_times)

    median = statistics.median(elapsed)
    group_median = statistics.median(grouping_times)
    disclosure_median = statistics.median(disclosure_times)
    result = {
        "formula_cells": count,
        "profile": profile,
        "formula_groups": len(sheet["formulas"]),
        "grouping_and_dependency_extraction_median_seconds": round(group_median, 6),
        "limited_disclosure_median_seconds": round(disclosure_median, 6),
        "combined_median_seconds": round(median, 6),
        "formula_cells_per_second": round(count / median),
        "peak_tracemalloc_bytes_single_run": peak_memory,
        "repeats": repeats,
        "masked_output_bytes": len(final_text.encode()),
        "private_canary_count": final_text.count("PRIVATE_CANARY"),
        "formula_analysis_issue_count": len(sheet["formula_analysis_issues"]),
        "dynamic_formula_cells": len(dynamic),
    }
    if profile == "normal":
        result.update(
            {
                "mock_structure_extraction_formula_cells": structure_rows * 2,
                "mock_structure_extraction_median_seconds": round(extraction_median, 6),
                "mock_structure_extraction_output_bytes": len(extraction_output.encode()),
            }
        )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=2_000)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--profile", choices=("normal", "complex", "malformed", "long", "repetitive"), default="normal")
    options = parser.parse_args()
    if options.count < 4 or options.count % 4:
        parser.error("--count must be a positive multiple of 4")
    if options.repeats < 1:
        parser.error("--repeats must be positive")
    if options.profile == "long" and options.count > 8:
        parser.error("--count must be at most 8 for the long profile")
    print(json.dumps(run(options.count, options.repeats, options.profile), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
