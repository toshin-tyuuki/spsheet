"""Measure catalog-bound formula grouping with a fixed synthetic workbook."""

from statistics import median
from time import perf_counter

from spsheet_get import formula, structure, syntax


def run(tab_count=200, named_range_count=500, formula_count=5000, repeats=7):
    meta = {
        "sheets": [
            {"properties": {"sheetId": sid, "title": "Data" if sid == 0 else f"Tab{sid}"}} for sid in range(tab_count)
        ],
        "namedRanges": [
            {"name": "TaxRate" if i == 0 else f"Range{i}", "namedRangeId": f"nr-{i}", "range": {"sheetId": 0}}
            for i in range(named_range_count)
        ],
    }
    names = formula.workbook_names(meta)
    catalog = formula.workbook_catalog(meta) if hasattr(formula, "workbook_catalog") else None
    kwargs = {"catalog": catalog, "sheet_id": 0} if catalog is not None else {}
    rows = [(row, 2, "=Data!$A$1+TaxRate") for row in range(1, formula_count + 1)]
    formula.analyze(rows[0][2])
    timings = []
    for _ in range(repeats):
        syntax._short.cache_clear()
        syntax._long.cache_clear()
        result = {}
        started = perf_counter()
        structure.formula_groups(result, rows, names, **kwargs)
        timings.append((perf_counter() - started) * 1000)
        assert sum(item["count"] for item in result["formulas"]) == formula_count
        assert result["formulas"][0]["count"] == formula_count
    print(
        f"{tab_count} tabs, {named_range_count} named ranges, {formula_count} formulas, "
        f"median({repeats}) {median(timings):.3f} ms"
    )


if __name__ == "__main__":
    run()
