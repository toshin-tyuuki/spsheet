"""Run the whole test suite in parallel processes: uv run --locked --no-sync python scripts/run_tests.py

Each batch is part of one TestCase class, so class fixtures and module state stay
inside one process. The tests and their results are those of
``python -m unittest discover -s tests``.
"""

import argparse
import io
import os
import sys
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BATCH = 12


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def prepare():
    os.chdir(ROOT)
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]


def run(names):
    output = io.StringIO()
    result = unittest.TextTestRunner(output, buffer=True).run(unittest.defaultTestLoader.loadTestsFromNames(names))
    subskips = sum(hasattr(test, "test_case") for test, _ in result.skipped)
    skipped = len(result.skipped) - subskips
    if any(not isinstance(test, unittest.TestCase) for test, _reason in result.skipped):
        skipped = len(names)  # setUpClass skipped the batch before any test was counted
    return result.testsRun, skipped, subskips, result.wasSuccessful(), output.getvalue(), result.collectedDurations


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-p", "--pattern", default="test_*.py", help="対象のファイル名")
    # Real windows compete for the keyboard focus, so GUI runs stay almost serial.
    gui = os.environ.get("SPSHEET_RUN_GUI_TESTS") == "1"
    parser.add_argument("-j", "--jobs", type=int, default=2 if gui else min(8, os.cpu_count() or 1), help="並列数")
    args = parser.parse_args()
    prepare()
    started = time.monotonic()
    classes = {}
    for test in flatten(unittest.defaultTestLoader.discover("tests", args.pattern)):
        classes.setdefault(type(test), []).append(test.id())
    batches = [names[i : i + BATCH] for names in classes.values() for i in range(0, len(names), BATCH)]
    expected = sum(map(len, batches))
    ran = skipped = subskipped = 0
    failed, durations = False, []
    with ProcessPoolExecutor(args.jobs, initializer=prepare) as pool:
        for done in as_completed([pool.submit(run, names) for names in batches]):
            count, skips, subskips, successful, output, times = done.result()
            subskipped += subskips
            ran, skipped = ran + max(count, skips), skipped + skips
            durations += times
            if not successful:
                failed = True
                print(output)
    for name, seconds in sorted(durations, key=lambda item: -item[1])[:10]:
        print(f"{seconds:6.2f}s  {name}")
    extra = f", {subskipped} subtests skipped" if subskipped else ""
    print(
        f"{ran}/{expected} tests, {skipped} skipped{extra}, {time.monotonic() - started:.1f}s: "
        f"{'FAILED' if failed or ran != expected or not ran else 'OK'}"
    )
    return 1 if failed or ran != expected or not ran else 0


if __name__ == "__main__":
    sys.exit(main())
