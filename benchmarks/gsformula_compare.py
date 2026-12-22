"""Check the production Sheets parser against retained offline corpora.

Run from the repository root with:
    uv run --locked --no-sync python benchmarks/gsformula_compare.py

An optional pinned Tree-sitter grammar corpus can be supplied with --corpus.
Only its test input and expected syntax-error annotations are read. No external
parser, network, spreadsheet, or credentials are used.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from spsheet_get import formula

VALID = {
    "=SUM(Table1[点数])": "structured_reference",
    "=Table1[[#HEADERS],[氏名]:[点数]]": "compound_structured_reference",
    "=Table1[資料].[file name]": "table_chip_attribute",
    "=LAMBDA(x,x*2)(A1)": "lambda_invoke",
    "=LET(税率,0.1,A1*税率)": "let_binding",
    "=MAP(A1:A5,LAMBDA(x,x*2))": "lambda_argument",
    '=IF(A1,,"x")': "omitted_argument",
    '=IF(A1,"","x")': "empty_string_argument",
    "={1,2;3,4}": "array_literal",
    '=QUERY(A1:B,"select A",1)': "query_string",
    "=FILTER(明細!A1:A,明細!B1:B>0)": "unicode_sheet_reference",
    "=SUM(A:A,$A:$B,3:3,$3:$4)": "whole_row_column_references",
    "=LOG10(A1)": "function_name_vs_reference",
    "=SUM('O''Brien'!$B2:C$3)": "quoted_sheet_mixed_references",
    '=INDIRECT("Data!A1")': "indirect_string_reference",
    '=IMPORTRANGE("abcdefghijklmnopqrstuv","Data!A1")': "importrange",
    "=OFFSET(A1,1,0)": "offset",
    "=IFERROR(A1,#REF!)": "error_literal",
}
EXTRA_VALID = {"=A2.[file name]": "cell_chip_attribute"}
INVALID = (
    "=SUM(A1+)",
    '=IF(A1,"unfinished)',
    "=SUM(A1:B2",
    "=A1+*B1",
    "=A1 B2",
    "=1.2.3",
    "=External[Book]A1",
    "=A1+",
    "=",
)
NORMALIZATION = {
    "=SUM(B2:C$3)": "=SUM(R[0]C[-1]:R3C[0])",
    "=LOG10(A1)": "=LOG10(R[-1]C[-2])",
    '=IF(A1,,"x")': '=IF(R[-1]C[-2],,"x")',
    '=IF(A1,"","x")': '=IF(R[-1]C[-2],"","x")',
    "=LAMBDA(x,x*2)(A1)": "=LAMBDA(x,x*2)(R[-1]C[-2])",
    "=SUM(A1:B)": "=SUM(R[-1]C[-2]:C[-1])",
    "=SUM(A:A,$A:$B,3:3,$3:$4)": "=SUM(C[-2]:C[-2],C1:C2,R[1]:R[1],R3:R4)",
    "=SUM($B2,C$3,$D$4,D5)": "=SUM(R[0]C2,R3C[0],R4C4,R[3]C[1])",
    "=LET(Tax,B2,SUM(A1:Tax))": "=LET(Tax,R[0]C[-1],SUM(R[-1]C[-2]:Tax))",
}


def accepted(source: str) -> bool:
    return not formula.dependencies(source)["unparsed"]


def parse_upstream_corpus(folder: Path) -> list[dict[str, object]]:
    """Read the pinned corpus format and infer validity from its expected tree."""
    cases: list[dict[str, object]] = []
    for path in sorted(folder.glob("*.txt")):
        sections = re.split(r"(?m)^={5,}\s*$", path.read_text(encoding="utf-8"))
        for title, case in zip(sections[1::2], sections[2::2], strict=True):
            source, expected_tree = re.split(r"(?m)^-{5,}\s*$", case, maxsplit=1)
            invalid = ":error" in title or "(ERROR" in expected_tree or "(MISSING" in expected_tree
            cases.append(
                {
                    "file": path.name,
                    "name": title.strip().splitlines()[0],
                    "source": source.strip(),
                    "expected_valid": not invalid,
                }
            )
    if not cases:
        raise ValueError(f"No corpus cases found in {folder}")
    return cases


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, help="local test/corpus directory at pinned upstream revision")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    common = []
    for source, label in [(text, "valid:" + name) for text, name in VALID.items()]:
        common.append({"name": label, "source": source, "expected_valid": True})
    common.extend({"name": "invalid", "source": text, "expected_valid": False} for text in INVALID)
    common_results = [{**case, "actual_valid": accepted(case["source"])} for case in common]
    extra_results = [
        {"name": name, "source": source, "expected_valid": True, "actual_valid": accepted(source)}
        for source, name in EXTRA_VALID.items()
    ]

    normalizations = {}
    for source, expected in NORMALIZATION.items():
        direct = formula.normalize_formula(source, 2, 3)
        bound = formula.bind(source, 2, 3)
        resolved = bound.resolution is formula.Resolution.RESOLVED
        normalizations[source] = {
            "expected": expected,
            "actual": direct,
            "bind": bound.normal_form,
            "resolution": bound.resolution.value,
            "matches": resolved and direct == expected and bound.normal_form == expected,
        }

    corpus_results = None
    if args.corpus:
        corpus_results = []
        for case in parse_upstream_corpus(args.corpus):
            corpus_results.append({**case, "actual_valid": accepted(case["source"])})

    report = {
        "parser_module": formula.__file__,
        "common_cases": {
            "count": len(common_results),
            "expected_valid": len(VALID),
            "expected_invalid": len(INVALID),
            "mismatches": [case for case in common_results if case["expected_valid"] != case["actual_valid"]],
        },
        "additional_cases": {
            "count": len(extra_results),
            "cases": extra_results,
            "mismatches": [case for case in extra_results if case["expected_valid"] != case["actual_valid"]],
        },
        "normalization": {
            "count": len(normalizations),
            "cases": normalizations,
            "mismatches": [source for source, item in normalizations.items() if not item["matches"]],
        },
        "upstream_corpus": None
        if corpus_results is None
        else {
            "count": len(corpus_results),
            "expected_valid": sum(bool(case["expected_valid"]) for case in corpus_results),
            "expected_invalid": sum(not bool(case["expected_valid"]) for case in corpus_results),
            "mismatches": [case for case in corpus_results if case["expected_valid"] != case["actual_valid"]],
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(any(report[key]["mismatches"] for key in ("common_cases", "additional_cases", "normalization")))


if __name__ == "__main__":
    raise SystemExit(main())
