"""Synthetic CLI and receiver checks for search proposals. No Google or real settings."""

import io
import json
from dataclasses import FrozenInstanceError
from unittest.mock import patch

from offline import OfflineProject
from spsheet_auto import server
from spsheet_core import column as column_label
from spsheet_core import outcome
from spsheet_get import cli, execution, request
from spsheet_get.cell_args import (
    MAX_SEARCH_COLUMNS,
    MAX_SEARCH_ROWS,
    MAX_SEARCH_SUGGESTIONS,
    SearchSuggestion,
    Suggestion,
    build_parser,
    result_columns,
    suggestion_from_args,
)
from spsheet_get.cell_selection import MAX_COLUMN, parse_range

SID = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"


class SearchSuggestionArgsTest(OfflineProject):
    def test_repeatable_search_suggestions_for_cells_and_review_cells(self):
        for kind in (None, "cells"):
            with self.subTest(kind=kind):
                parser = build_parser(kind=kind)
                args = parser.parse_args(
                    [
                        "--project",
                        "demo",
                        "--id",
                        SID,
                        "--search-suggest",
                        "'Tab'!A2:A1000",
                        "部分一致",
                        "太郎",
                        "A,F",
                        "--search-suggest",
                        f"sheet_id:42!B1:B{MAX_SEARCH_ROWS}",
                        "正規表現",
                        "^N[0-9]{7}$",
                        "ZZZ,B",
                    ]
                )
                suggestion = suggestion_from_args(parser, args, share=kind == "cells")
                self.assertEqual(suggestion.ranges, ())
                self.assertEqual(len(suggestion.search_suggestions), 2)
                first, second = suggestion.search_suggestions
                self.assertIsInstance(first, SearchSuggestion)
                self.assertEqual(first.area, parse_range("'Tab'!A2:A1000", max_cells=None))
                self.assertEqual((first.mode, first.query, first.result_columns), ("部分一致", "太郎", (1, 6)))
                self.assertEqual(
                    (second.area.sheet_id, second.mode, second.query, second.result_columns),
                    (42, "正規表現", "^N[0-9]{7}$", (MAX_COLUMN, 2)),
                )
                self.assertIn("検索の提案", suggestion.description())
                self.assertIn("A,F", suggestion.description())
                with self.assertRaises(FrozenInstanceError):
                    first.query = "変更"
        self.assertEqual(Suggestion().search_suggestions, ())

    def test_no_200_cell_limit_and_sheet_maximum_row_boundary(self):
        parser = build_parser(kind="cells")
        for area in ("'Tab'!A1:A201", f"sheet_id:0!C1:C{MAX_SEARCH_ROWS}", "'Tab'!D5"):
            with self.subTest(area=area):
                args = parser.parse_args(
                    ["--project", "demo", "--id", SID, "--search-suggest", area, "完全一致", "語", "A"]
                )
                suggestion = suggestion_from_args(parser, args, share=True)
                self.assertEqual(suggestion.search_suggestions[0].area, parse_range(area, max_cells=None))
        args = parser.parse_args(
            ["--project", "demo", "--id", SID, "--search-suggest", "'Tab'!A1:A200000", "部分一致", "x" * 200, "A"]
        )
        self.assertEqual(suggestion_from_args(parser, args, share=True).search_suggestions[0].query, "x" * 200)

    def test_result_columns_validation(self):
        self.assertEqual(result_columns("A,F,ZZZ"), (1, 6, MAX_COLUMN))
        self.assertEqual(result_columns("F,A"), (6, 1))
        wide = ",".join(column_label(i) for i in range(1, MAX_SEARCH_COLUMNS + 1))
        self.assertEqual(len(result_columns(wide)), MAX_SEARCH_COLUMNS)
        for bad in (
            "",
            "0",
            "A,,F",
            "A,A",
            "A, A",
            "a",
            "AAAA",
            "ZZZZ",
            "A1",
            ",".join(column_label(i) for i in range(1, MAX_SEARCH_COLUMNS + 2)),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                result_columns(bad)

    def test_invalid_arguments_are_rejected_without_echoing_inputs(self):
        canary = "private-canary"
        cases = [
            ("--search-suggest", "Tab!A1:B10", "部分一致", canary, "A", "RANGE"),
            ("--search-suggest", "Tab!A:A", "部分一致", canary, "A", "RANGE"),
            ("--search-suggest", f"Tab!A1:A{MAX_SEARCH_ROWS + 1}", "部分一致", canary, "A", "RANGE"),
            ("--search-suggest", "A1:A10", "部分一致", canary, "A", "RANGE"),
            ("--search-suggest", "Tab!A10:A1", "部分一致", canary, "A", "RANGE"),
            ("--search-suggest", "Tab!A1:A10", canary, "語", "A", "MODE"),
            ("--search-suggest", "Tab!A1:A10", "部分一致", "", "A", "QUERY"),
            ("--search-suggest", "Tab!A1:A10", "部分一致", canary + "x" * 200, "A", "QUERY"),
            ("--search-suggest", "Tab!A1:A10", "部分一致", canary + "\n", "A", "QUERY"),
            ("--search-suggest", "Tab!A1:A10", "正規表現", "(" + canary, "A", "正規表現"),
            ("--search-suggest", "Tab!A1:A10", "部分一致", canary, "", "COLUMNS"),
            ("--search-suggest", "Tab!A1:A10", "部分一致", canary, "A,A", "COLUMNS"),
            ("--search-suggest", "Tab!A1:A10", "部分一致", canary, "A, B", "COLUMNS"),
            ("--search-suggest", "Tab!A1:A10", "部分一致", canary, "AAAA", "COLUMNS"),
            ("--search-suggest", "Tab!A1:A10", "部分一致", canary, "ZZZZ", "COLUMNS"),
            (
                "--search-suggest",
                "Tab!A1:A10",
                "部分一致",
                canary,
                ",".join(column_label(i) for i in range(1, MAX_SEARCH_COLUMNS + 2)),
                "COLUMNS",
            ),
        ]
        for flag, *values, field in cases:
            with self.subTest(values=values):
                self.assertEqual(
                    cli.main(
                        ["request", "cells", "--project", "demo", "--id", SID, flag, *values, "--result-format=json"]
                    ),
                    2,
                )
                data = self.result("invalid", canary)
                self.assertEqual(data["safe_next"], "correct_arguments")
                self.assertIn(field, data["hint"])
        repeated = []
        for _ in range(MAX_SEARCH_SUGGESTIONS + 1):
            repeated += ["--search-suggest", "Tab!A1:A10", "部分一致", canary, "A"]
        self.assertEqual(
            cli.main(["request", "cells", "--project", "demo", "--id", SID, *repeated, "--result-format=json"]), 2
        )
        data = self.result("invalid", canary)
        self.assertIn("--search-suggest", data["hint"])
        self.assertNotIn(canary, data["hint"])

    def test_header_rejects_search_suggestions_and_verify_cannot_combine(self):
        parser = build_parser(kind="header")
        with patch("sys.stderr", new=io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(
                ["--project", "demo", "--id", SID, "--search-suggest", "Tab!A1:A10", "部分一致", "語", "A"]
            )
        canary = "private-canary"
        self.assertEqual(
            cli.main(
                [
                    "request",
                    "header",
                    "--project",
                    "demo",
                    "--id",
                    SID,
                    "--search-suggest",
                    "Tab!A1:A10",
                    "部分一致",
                    canary,
                    "A",
                    "--result-format=json",
                ]
            ),
            2,
        )
        data = self.result("invalid", canary)
        self.assertIn("使えない引数", data["hint"])
        self.assertEqual(
            cli.main(
                [
                    "request",
                    "cells",
                    "--project",
                    "demo",
                    "--id",
                    SID,
                    "--verify",
                    "approved-cells.json",
                    "--search-suggest",
                    "Tab!A1:A10",
                    "部分一致",
                    canary,
                    "A",
                    "--result-format=json",
                ]
            ),
            2,
        )
        data = self.result("invalid", canary)
        self.assertIn("--verify", data["hint"])
        self.assertEqual(
            cli.main(
                [
                    "request",
                    "header",
                    "--project",
                    "demo",
                    "--id",
                    SID,
                    "--search-suggest",
                    "Tab!A1:A10",
                    "部分一致",
                    canary,
                    "A",
                ]
            ),
            2,
        )
        self.assertNotIn(canary, self.err.getvalue())


class SearchSuggestionFlowTest(OfflineProject):
    def search_args(self, *, suggest=None, query="private-canary", columns="A,F"):
        args = ["request", "cells", "--project", "demo", "--id", SID]
        if suggest:
            args += ["--suggest", suggest]
        args += ["--search-suggest", "Tab!A1:A1000000", "部分一致", query, columns]
        return args

    def test_local_search_only_is_accepted_and_counts_only_shared_cells(self):
        payload = {
            "spreadsheet_id": SID,
            "cells": [
                {
                    "sheet": "Tab",
                    "cell": "B2",
                    "source": "input",
                    "value_type": "string",
                    "value": "共有値",
                    "display_value": "共有値",
                }
            ],
        }
        reviewed = {"ok": True, "release": (payload, None), "resolved_ranges": ()}
        with patch.object(execution, "_review_cells", return_value=reviewed) as review:
            self.assertEqual(cli.main(self.search_args() + ["--result-format=json"]), 0)
        suggestion = review.call_args.args[0]
        self.assertEqual(suggestion.ranges, ())
        self.assertEqual(len(suggestion.search_suggestions), 1)
        self.assertEqual(
            (
                suggestion.search_suggestions[0].mode,
                suggestion.search_suggestions[0].query,
                suggestion.search_suggestions[0].result_columns,
            ),
            ("部分一致", "private-canary", (1, 6)),
        )
        data = self.result("artifact_released", "private-canary")
        self.assertEqual((data["selected_count"], data["unselected_count"], data["proposed_count"]), (1, 0, 0))
        shared = list((self.project / "shared").glob("*.json"))
        self.assertEqual(len(shared), 1)
        self.assertNotIn("private-canary", shared[0].read_text(encoding="utf-8"))

    def test_range_proposal_counts_exclude_search_range(self):
        declined = {"ok": False, "declined": True, "status": "見送り"}
        with patch.object(execution, "_review_cells", return_value=declined) as review:
            self.assertEqual(cli.main(self.search_args(suggest="Tab!A1:B1") + ["--result-format=json"]), 1)
        suggestion = review.call_args.args[0]
        self.assertEqual(suggestion.ranges, (parse_range("Tab!A1:B1"),))
        data = self.result("declined", "private-canary")
        self.assertEqual((data["selected_count"], data["unselected_count"], data["proposed_count"]), (0, 2, 2))

    def test_sender_proposals_exclude_search_range_and_receiver_uses_same_entry(self):
        rest = self.search_args(suggest="Tab!A1:B1")[2:]
        seen = []
        with (
            patch.object(request.receiver, "enabled", return_value=True),
            patch.object(request.receiver, "submit", side_effect=lambda payload, **kw: seen.append((payload, kw)) or 0),
        ):
            self.assertEqual(cli.main(["request", "cells", *rest]), 0)
        payload, kwargs = seen[0]
        self.assertEqual(payload, {"read": "cells", "args": rest})
        self.assertEqual(kwargs["proposals"], (parse_range("Tab!A1:B1"),))

        local_sid, local_args = execution.read_request("cells", rest)
        captured = []
        reviewed = {"ok": False, "declined": True, "status": "見送り"}

        def review(suggestion, **_kwargs):
            captured.append(suggestion)
            return reviewed

        with patch.object(execution, "_review_cells", side_effect=review):
            code, raw = server.dispatch(
                {"schema": outcome.SCHEMA, "request_ref": "R-" + "1" * 32, "payload": {"read": "cells", "args": rest}}
            )
        self.assertEqual(code, 1)
        data = json.loads(raw)
        self.assertEqual(data["status"], "declined")
        self.assertEqual((data["proposed_count"], data["unselected_count"]), (2, 2))
        self.assertNotIn("private-canary", raw)
        self.assertEqual(
            (captured[0].spreadsheet_id, captured[0].search_suggestions), (local_sid, local_args.search_suggestions)
        )
        self.assertEqual(captured[0].ranges, (parse_range("Tab!A1:B1"),))


if __name__ == "__main__":
    import unittest

    unittest.main()
