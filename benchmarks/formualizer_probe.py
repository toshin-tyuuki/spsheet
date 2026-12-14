"""Optional formualizer probes. Input is limited to local synthetic test fixtures."""
from importlib.metadata import version
import platform
from statistics import median
from time import perf_counter

import formualizer as f
from formualizer.visitor import collect_references

from formula_benchmark import synthetic_formulas
from gsformula_compare import INVALID, VALID


def accepted(text):
    try:
        f.parse(text)
    except (f.ParserError, f.TokenizerError):
        return False
    return True


def inspect_shapes():
    def ast(text):
        return f.parse(text).to_dict()

    def refs(text):
        return collect_references(f.parse(text))

    def first(text):
        return refs(text)[0]

    def argument(text):
        return ast(text)["args"][0]

    omitted, empty = '=IF(A1,,"x")', '=IF(A1,"","x")'
    error, quoted = '=IFERROR(A1,#N/A)', '=IFERROR(A1,"#N/A")'
    ranges = ["=SUM(A2:A)", "=SUM(A2:B)"]
    mixed = first("=SUM(B2:C$3)")
    table = first("=SUM(Table1[点数])")
    chip = first("=A2.[file name]")
    lam = "=LAMBDA(x,x*2)(A1)"
    let = "=LET(x,A1,x+1)"
    indirect = '=INDIRECT("Data!A"&B1)'
    unicode_text = '=SUM(明細!A2:A,"値")'
    tokens = list(f.tokenize(unicode_text))
    power = ast("=2^3^2")
    return {
        "open_ast": [argument(s)["reference"] for s in ranges],
        "open_refs": [[str(first(s).start), str(first(s).end)] for s in ranges],
        "mixed": [str(mixed.start), str(mixed.end), mixed.end.abs_row, mixed.end.abs_col],
        "table": [type(table).__name__, table.name, table.spec],
        "cell_chip": [type(chip).__name__, getattr(chip, "name", None), getattr(chip, "spec", None)],
        "if_second": [ast(s)["args"][1] for s in (omitted, empty)],
        "distinct_if_fingerprints": f.parse(omitted).fingerprint() != f.parse(empty).fingerprint(),
        "lambda": [ast(lam)["node_type"], ast(lam)["callee"]["name"], list(map(str, refs(lam)))],
        "let": [ast(let)["name"], list(map(str, refs(let)))],
        "array": [[c["reference"] for c in row] for row in ast("={A1:A5,B1:B5}")["rows"]],
        "power": [power["operator"], power["left"]["node_type"], power["right"]["node_type"]],
        "indirect": [ast(indirect)["name"], argument(indirect)["operator"], list(map(str, refs(indirect)))],
        "error_dict_equal": ast(error) == ast(quoted),
        "error_tokens": [list(f.tokenize(s))[-2].to_dict()["subtype"] for s in (error, quoted)],
        "utf8_offsets": all(unicode_text.encode()[t.start:t.end].decode() == t.value for t in tokens),
        "broken_sum_rejected": not accepted("=SUM(A1+)"),
    }


def compare(valid, invalid):
    cases = [text for _, _, text, _ in synthetic_formulas(20_000)]
    times = []
    for _ in range(5):
        start = perf_counter()
        for text in cases:
            f.parse(text)
        times.append(perf_counter() - start)
    return dict(python=platform.python_version(), formualizer=version("formualizer"),
                valid=len(valid), invalid=len(invalid),
                valid_rejected=[text for text in valid if not accepted(text)],
                invalid_accepted=[text for text in invalid if accepted(text)],
                probes=inspect_shapes(), parse_only_20000_median_seconds=round(median(times), 4))


if __name__ == "__main__":
    import json
    print(json.dumps(compare(VALID, INVALID), ensure_ascii=False, indent=2))
