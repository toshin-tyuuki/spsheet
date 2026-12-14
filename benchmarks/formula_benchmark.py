"""Deterministic formula grouping benchmark using synthetic Sheets-style formulas.

Run with: uv run --locked --no-sync python benchmarks/formula_benchmark.py
This measures local parsing/grouping only. It never reads files or contacts Google.
"""

from __future__ import annotations

import argparse
import platform
import json
import time

from spsheet_get.structure import formula_groups


def synthetic_formulas(count: int):
    """Generate four independently verified formula families across rows."""
    templates = (
        lambda row: f"=SUM(A{row}:C{row})",
        lambda row: f'=IF(A{row}="合格",$B$2+B{row},0)',
        lambda row: f"=Data!A{row}*($C{row}+D$3)",
        lambda row: f"=COUNTIF($A:$A,\"分類\")+SUM(B{row}:B)",
    )
    for index in range(count):
        row = index + 1
        family = index % len(templates)
        yield row, 5, templates[family](row), family


def run(count: int, repeats: int) -> dict:
    records = list(synthetic_formulas(count))
    formulas = [(row, col, formula) for row, col, formula, _ in records]
    expected_groups = len({family for _, _, _, family in records})
    expected_dependencies = sum(index % 4 == 2 for index in range(count))
    timings = []
    for _ in range(repeats):
        sheet = {}
        start = time.perf_counter()
        links, dynamic = formula_groups(sheet, formulas)
        timings.append(time.perf_counter() - start)
        groups = sheet["formulas"]
        assert len(groups) == expected_groups, (len(groups), expected_groups)
        assert sum(group["count"] for group in groups) == count
        assert not sheet["formula_analysis_issues"]
        assert not dynamic
        assert all(ref == "Data" for ref, _, _ in links if isinstance(ref, str))
        assert len(links) == expected_dependencies

    median = sorted(timings)[len(timings) // 2]
    result = {
        "python": platform.python_version(),
        "synthetic_formula_cells": count,
        "known_formula_families": expected_groups,
        "output_formula_groups": expected_groups,
        "grouping_ratio": round(count / expected_groups, 2),
        "repeats": repeats,
        "median_cells_per_second": round(count / median),
        "median_elapsed_seconds": round(median, 4),
        "min_elapsed_seconds": round(min(timings), 4),
        "max_elapsed_seconds": round(max(timings), 4),
        "dependency_edges_per_run": expected_dependencies,
        "parse_issues_per_run": 0,
        "dynamic_references_per_run": 0,
    }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=20_000)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.count <= 100_000:
        parser.error("--count は1から100000の範囲です")
    if not 1 <= args.repeats <= 25:
        parser.error("--repeats は1から25の範囲です")
    print(json.dumps(run(args.count, args.repeats), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
