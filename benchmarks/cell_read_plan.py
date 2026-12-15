"""Compare audited and current synthetic cell-read planning work."""
import argparse
import subprocess
import statistics
import sys
import time
import types

from spsheet_get import cell_selection as current


BASE = "5ea19a280f7eaa87b08006c2ef4ebabf20340518"
PATH = "packages/spsheet-read/src/spsheet_get/cell_selection.py"


class CountedSet(set):
    lookups = 0

    def __contains__(self, item):
        self.lookups += 1
        return super().__contains__(item)


def audited_selection():
    source = subprocess.check_output(["git", "show", f"{BASE}:{PATH}"], encoding="utf-8")
    module = types.ModuleType("spsheet_get._audited_cell_selection")
    module.__package__ = "spsheet_get"
    sys.modules[module.__name__] = module
    exec(compile(source, PATH, "exec"), module.__dict__)
    return module


def trial(selection, rows):
    store = selection.SelectionStore()
    store.reset("A" * 24, ["S"])
    store._tiles = CountedSet()
    area = selection.CellRange("S", 1, 1, rows, 10)
    started = time.process_time_ns()
    boxes = rejected = 0
    while (box := store.plan(area, rows, 10)) is not None:
        boxes += 1
        rejected += box.size > selection.MAX_FETCH_CELLS
        store.mark_loaded(box)
    return boxes, rejected, store._tiles.lookups, (time.process_time_ns() - started) / 1e6


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, nargs="+", default=(100_000, 200_000))
    args = parser.parse_args()
    old = audited_selection()
    for rows in args.rows:
        for name, selection in (("audited", old), ("current", current)):
            runs = [trial(selection, rows) for _ in range(3)]
            result = tuple(round(statistics.median(run[i] for run in runs), 2) for i in range(4))
            print(f"{name} rows={rows} boxes={result[0]} over_budget={result[1]} "
                  f"set_lookups={result[2]} cpu_ms={result[3]}")
            if name == "current":
                assert result[1] == 0
                assert result[2] <= 2 * ((rows + selection.TILE_ROWS - 1) // selection.TILE_ROWS)


if __name__ == "__main__":
    main()
