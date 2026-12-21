"""Tell whether a saved JSON is a default structure output, without showing its content.

A default output is what ``spsheet-read structure`` writes with none of the
options that widen what is disclosed: no headers, no reviewed cells, no
followed spreadsheets, and no field this tool does not know. The check looks
only at the shape of the file and prints one line. It never prints a value
or a key name taken from the file, so an AI may run it before reading a file.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from spsheet_core import utf8_stdio

from . import review_output


def _has_setting_values(document) -> bool:
    for item in document.get("spreadsheets", []):
        if not isinstance(item, dict):
            continue
        for sheet in item.get("sheets", []):
            if not isinstance(sheet, dict):
                continue
            for dv in sheet.get("data_validations", []):
                if not isinstance(dv, dict):
                    continue
                msg = dv.get("input_message")
                if msg is None and isinstance(dv.get("rule"), dict):
                    msg = dv["rule"].get("inputMessage")
                if isinstance(msg, str) and msg and msg not in ("<masked>", "〈伏せ字〉"):
                    return True
    return False


def reasons_not_default(document) -> list[str]:
    """Why the document is not a default structure output (empty list: it is one)."""
    # Only the unknown findings are read here, so no sheet text is listed
    # and no formula is parsed; every unknown/format check still runs.
    # ValueError if it is not a structure output.
    report = review_output.collect(document, unknown_only=True)
    reasons = []
    if len(document["spreadsheets"]) != 1 or "failed_imports" in document:
        reasons.append("複数の文書を含む（参照先をたどった出力）")
    if any(isinstance(item, dict) and "headers" in item for item in document["spreadsheets"]):
        reasons.append("見出しを含む")
    if "reviewed_cells" in document or "reviewed_cells_meta" in document:
        reasons.append("承認済みセルを含む")
    if _has_setting_values(document):
        reasons.append("入力規則のヘルプテキストを含む")
    if report.unknown:
        reasons.append("このツールが知らない項目を含む")
    return reasons


def main(argv=None, prog=None) -> int:
    utf8_stdio(stderr=False)
    parser = argparse.ArgumentParser(
        prog=prog,
        description="JSONが構造の既定出力かどうかを1行で表示します．ファイルの内容は表示しません．",
    )
    parser.add_argument("path", help="確認する構造JSON")
    args = parser.parse_args(argv)
    try:
        reasons = reasons_not_default(review_output.load(Path(args.path)))
    except ValueError as exc:
        print(f"確認できません: {exc}", file=sys.stderr)
        return 2
    if reasons:
        print("既定出力ではない: " + "，".join(reasons))
        return 1
    print("既定出力: 見出し・承認済みセル・参照先の追加取得はなく，未知の項目もない")
    return 0


if __name__ == "__main__":
    sys.exit(main())
