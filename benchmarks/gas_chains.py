"""Offline comparison against the audited revision using only generated scripts."""
from dataclasses import asdict
from importlib.util import module_from_spec, spec_from_loader
from random import Random
from statistics import median
import subprocess
import sys
from time import perf_counter

from spsheet_get import gas_redact as current
from spsheet_get.redact import Pseudonyms

BASE = "06887962faebe90ed35f39eb98aae63f17b236af"
PATH = "packages/spsheet-read/src/spsheet_get/gas_redact.py"


def baseline():
    source = subprocess.check_output(["git", "show", BASE + ":" + PATH])
    name = "spsheet_get._audited_gas"
    module = module_from_spec(spec_from_loader(name, loader=None))
    sys.modules[name] = module
    exec(compile(source, PATH, "exec"), module.__dict__)
    return module


def run(module, source, level="limited"):
    context = module.Context(Pseudonyms(b"k" * 32), level)
    return module.process({"sample.gs": source}, context)[0]


def main():
    old = baseline()
    rng = Random(42)
    for i in range(512):
        pieces = [rng.choice(["'a'", "'顧客'", "'xoxb-'", "'1234'", "variable", "('z')", "'😀'"])
                  for _ in range(rng.randrange(1, 18))]
        source = rng.choice(["const token = ", "const name = ", "const value = "]) + "+".join(pieces) + ";"
        mode = ("full", "limited")[i % 2]
        assert asdict(run(old, source, mode)) == asdict(run(current, source, mode)), i
    print("equivalent", 512)
    for label, source in [("ordinary", "log('abc');\n" * 100), ("chain", "const x=" + "+".join(["'abc'"] * 256))]:
        times = {old: [], current: []}
        for i in range(15):
            for module in ((old, current) if i % 2 else (current, old)):
                start = perf_counter()
                result = run(module, source)
                times[module].append(1000 * (perf_counter() - start))
                assert result.text is not None
        print(label, "ms", median(times[old]), median(times[current]))
    tree, data = current.parse(source)
    redactor = current.Redactor(current.Scripts(current.Context(Pseudonyms(b"k" * 32), "limited")), "sample.gs")
    redactor.run(tree, data)
    print("chain nodes", redactor.chain_visits)
    assert 0 < redactor.chain_visits <= 5000


if __name__ == "__main__":
    main()
