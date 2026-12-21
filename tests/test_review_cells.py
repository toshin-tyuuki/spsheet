import contextlib
import io
import json
import math
import os
import re
import tempfile
import tkinter as tk
from tkinter import filedialog, messagebox
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from spsheet_core import projects
from spsheet_get import cell_exports, review_cells, review_cells_logic as rcl
from spsheet_get.cell_args import (MAX_REASON, MAX_SUGGESTIONS, SearchSuggestion, Suggestion,
                                   build_parser, extract_spreadsheet_id, suggestion_from_args)
from spsheet_get.cell_fetch import candidates_from_response, fetch_book_sheets, fetch_candidates, typed_value
from spsheet_get.cell_grid import GridView
from spsheet_get.cell_selection import (MAX_FETCH_CELLS, TILE_COLS, TILE_ROWS, Candidate, CellRange,
                                        SelectionStore, SheetInfo, approved_payload, column_label,
                                        parse_range, proposal_keys, ranges_union_size, split_cell)
from spsheet_get.review_cells import CellReview, CommandDialog, ConfirmDialog, main
from spsheet_get.review_cells_logic import follow_up_command, write_payload
from spsheet_get.structure import describe_error
from spsheet_get.redact import Pseudonyms
from tk_support import ImmediateWorker, find_button, pump, tk_root, tree_row, wait_until

SID = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"


def clipped_full_grid_rows(app) -> int:
    """Fully visible grid rows from the ancestor-clipped body height, less
    its 2px frame, floored by cell height (grid.window() counts partials)."""
    body = app.grid.body
    top, bottom = body.winfo_rooty(), body.winfo_rooty() + body.winfo_height()
    ancestor = body.master
    while ancestor is not None:
        if ancestor.winfo_height() > 1:
            top = max(top, ancestor.winfo_rooty())
            bottom = min(bottom, ancestor.winfo_rooty() + ancestor.winfo_height())
        ancestor = getattr(ancestor, "master", None)
    return max(0, (max(0, bottom - top) - 2) // app.grid.cell_h)


class CellReviewTest(unittest.TestCase):
    def test_parse_explicit_range_and_quote_sheet(self):
        parsed = parse_range("'A!B O''Brien'!$B$2:D4")
        self.assertEqual(parsed, CellRange("A!B O'Brien", 2, 2, 4, 4))
        self.assertEqual(parsed.a1, "'A!B O''Brien'!B2:D4")
        self.assertEqual(parsed.cells_a1, "B2:D4")

    def test_reject_unbounded_oversized_and_reversed_ranges(self):
        for value in ("Sheet1!A:A", "Sheet1!1:2", "Sheet1!A1:B201", "Sheet1!B2:A1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_range(value)

    def test_preserve_scalar_types_and_show_source_without_formula_text(self):
        requested = parse_range("'明細'!A1:C2")
        response = {
            "sheets": [{
                "properties": {"title": "明細"},
                "data": [{
                    "startRow": 0,
                    "startColumn": 0,
                    "rowData": [
                        {"values": [
                            {"userEnteredValue": {"formulaValue": "=秘密文字列"},
                             "effectiveValue": {"numberValue": 12.345}, "formattedValue": "12.35"},
                            {"userEnteredValue": {"numberValue": 12},
                             "effectiveValue": {"numberValue": 12}, "formattedValue": "12.0"},
                            {"userEnteredValue": {"boolValue": True},
                             "effectiveValue": {"boolValue": True}, "formattedValue": "TRUE"},
                        ]},
                        {"values": [
                            {"effectiveValue": {"errorValue": {"type": "REF", "message": "sensitive"}},
                             "formattedValue": "#REF!"},
                            {},
                        ]},
                    ],
                }],
            }]
        }
        candidates = candidates_from_response(response, requested)
        self.assertEqual([(item.value_type, item.value, item.source) for item in candidates[:3]], [
            ("number", 12.345, "formula"),
            ("number", 12, "input"),
            ("boolean", True, "input"),
        ])
        self.assertEqual(candidates[3].value_type, "error")
        self.assertFalse(candidates[3].selectable)
        self.assertEqual(candidates[0].display_value, "12.35")
        self.assertEqual(candidates[4].value_type, "blank")
        self.assertNotIn("秘密文字列", str(candidates))
        self.assertNotIn("sensitive", str(candidates))

    def test_candidates_can_be_bound_to_the_approved_tab_id(self):
        requested = parse_range("'名簿'!A1")
        response = {"sheets": [{"properties": {"sheetId": 12, "title": "名簿"},
                                "data": [{"rowData": [{"values": [{
                                    "effectiveValue": {"stringValue": "合成値"}
                                }]}]}]}]}
        self.assertEqual(candidates_from_response(response, requested, expected_gid=12)[0].value, "合成値")
        with self.assertRaisesRegex(ValueError, "タブが変わりました"):
            candidates_from_response(response, requested, expected_gid=13)

    def test_cell_fetch_validates_grid_identity_bounds_and_epoch_request(self):
        requested = parse_range("'名簿'!A1")
        payload = {"spreadsheetId": SID,
                   "sheets": [{"properties": {"sheetId": 12, "title": "名簿", "sheetType": "GRID"},
                              "data": [{"startRow": 0, "startColumn": 0, "rowData": [{"values": [
                                  {"effectiveValue": {"stringValue": "合成値"}}
                              ]}]}]}]}
        http = SimpleNamespace(fetch_sheet_metadata=mock.Mock(return_value=payload))
        client = SimpleNamespace(http_client=http)
        self.assertEqual(fetch_candidates(client, SID, requested, expected_gid=12, epoch="epoch-1")[0].value,
                         "合成値")
        http.fetch_sheet_metadata.assert_called_once()
        self.assertIn("sheetType", http.fetch_sheet_metadata.call_args.kwargs["params"]["fields"])
        for invalid in (
            {"spreadsheetId": SID, "sheets": [{"properties": {"sheetId": 12, "title": "名簿", "sheetType": "OBJECT"}}]},
            {"spreadsheetId": SID, "sheets": [{"properties": {"sheetId": 13, "title": "名簿", "sheetType": "GRID"}}]},
            {"spreadsheetId": SID, "sheets": [{"properties": {"sheetId": 12, "title": "名簿", "sheetType": "GRID"},
                          "data": [{"startRow": 0, "startColumn": 1, "rowData": [{"values": [{}]}]}]}]},
        ):
            http.fetch_sheet_metadata.return_value = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                fetch_candidates(client, SID, requested, expected_gid=12, epoch="epoch-1")
        http.fetch_sheet_metadata.reset_mock()
        with self.assertRaises(ValueError):
            fetch_candidates(client, SID, CellRange("名簿", 1, 1, 21, 200), expected_gid=12, epoch="epoch-1")
        with self.assertRaises(ValueError):
            fetch_candidates(client, SID, requested, expected_gid=None, epoch="epoch-1")
        http.fetch_sheet_metadata.assert_not_called()

    def test_late_cell_response_cannot_replace_current_epoch_or_clear_its_loading_state(self):
        app = object.__new__(CellReview)
        box = CellRange("名簿", 1, 1, 20, 10)
        app.read_epoch, app.loading_epoch = "new-epoch", "new-epoch"
        app.fetching, app.loading_box = True, box
        app.store = mock.Mock(spreadsheet_id=SID)
        app._fetch_view = mock.Mock()
        app._box_loaded(SID, box, [], None, epoch="old-epoch")
        self.assertTrue(app.fetching)
        self.assertEqual(app.loading_box, box)
        app.store.update.assert_not_called()
        app._fetch_view.assert_not_called()

    def test_payload_keeps_approved_types_and_excludes_error_cells(self):
        candidates = [
            Candidate("明細", "A1", "formula", "string", "承認", "承認"),
            Candidate("明細", "B1", "formula", "error", None, "#REF!"),
            Candidate("明細", "C1", "input", "boolean", True, "TRUE"),
        ]
        payload = approved_payload("sheet-id", candidates)
        self.assertEqual(payload, {
            "spreadsheet_id": "sheet-id",
            "cells": [
                {"sheet": "明細", "cell": "A1", "source": "formula",
                 "value_type": "string", "value": "承認", "display_value": "承認"},
                {"sheet": "明細", "cell": "C1", "source": "input",
                 "value_type": "boolean", "value": True, "display_value": "TRUE"},
            ],
        })
        self.assertIs(type(payload["cells"][1]["value"]), bool)

    def test_non_finite_number_and_unsupported_scalars_are_not_selectable(self):
        for value in ({"numberValue": math.inf}, {"numberValue": False}, {"stringValue": None},
                      {"boolValue": 1}, {"futureType": 1}):
            self.assertEqual(typed_value(value), ("unsupported", None))


class SheetListTest(unittest.TestCase):
    def test_fetch_book_sheets_reads_grid_size_hidden_and_non_grid_sheets(self):
        response = {"spreadsheetId": "sheet-id", "sheets": [
            {"properties": {"title": "名簿", "sheetType": "GRID", "gridProperties": {"rowCount": 1000, "columnCount": 26}}},
            {"properties": {"sheetId": 5, "title": "旧", "sheetType": "GRID", "hidden": True, "gridProperties": {"rowCount": 5, "columnCount": 3}}},
            {"properties": {"sheetId": 7, "title": "グラフ", "sheetType": "OBJECT"}},
        ]}
        client = SimpleNamespace(http_client=SimpleNamespace(fetch_sheet_metadata=mock.Mock(return_value=response)))
        self.assertEqual(fetch_book_sheets(client, "sheet-id")[1], [
            SheetInfo("名簿", 1000, 26, False, True, 0),
            SheetInfo("旧", 5, 3, True, True, 5),
            SheetInfo("グラフ", 0, 0, False, False, 7),
        ])
        params = client.http_client.fetch_sheet_metadata.call_args.kwargs["params"]
        self.assertNotIn("data", params["fields"])
        self.assertIn("spreadsheetId", params["fields"])
        with self.assertRaises(ValueError):
            fetch_book_sheets(client, "another-sheet")


class PureHelperTest(unittest.TestCase):
    def test_spreadsheet_id_accepts_bare_id_and_url_only(self):
        self.assertEqual(extract_spreadsheet_id(f"  {SID}\n"), SID)
        self.assertEqual(extract_spreadsheet_id(f"https://docs.google.com/spreadsheets/d/{SID}/edit#gid=0"), SID)
        for text in ("", "short", "https://example.com/", "https://docs.google.com/spreadsheets/u/0/"):
            with self.subTest(text=text):
                self.assertIsNone(extract_spreadsheet_id(text))

    def test_launch_arguments_become_a_suggestion_and_bad_ones_are_refused(self):
        parser = build_parser("x")
        args = parser.parse_args(["--id", f"https://docs.google.com/spreadsheets/d/{SID}/edit", "--suggest", "'名簿'!A1:D1",
                                  "--suggest", "'評価'!B2:C3", "--reason", "列の意味を\n確認する", "--save-as", "output/r.json"])
        suggestion = suggestion_from_args(parser, args)
        self.assertEqual(suggestion.spreadsheet_id, SID)
        self.assertEqual([r.cells_a1 for r in suggestion.ranges], ["A1:D1", "B2:C3"])
        self.assertEqual(suggestion.reason, "列の意味を 確認する")
        self.assertEqual(suggestion.save_as, Path("output/r.json"))
        self.assertEqual(suggestion_from_args(parser, parser.parse_args([])), Suggestion())
        for bad in (["--id", "nope"], ["--suggest", "A1:B2"], ["--suggest", "S!A1:Z999"],
                    ["--reason", "あ" * (MAX_REASON + 1)], ["--suggest", "S!A1"] * (MAX_SUGGESTIONS + 1)):
            with self.subTest(bad=bad), mock.patch("sys.stderr"), self.assertRaises(SystemExit):
                suggestion_from_args(parser, parser.parse_args(bad))

    def test_structured_proposal_limits_and_conflicts(self):
        parser = build_parser()
        args = ["--suggest", "S!A1:C3", "--purpose", "照合", "--range-note", "S!A1:C3", "氏名と点数",
                "--mask-group", "生徒", "S!A1:A3"]
        suggestion = suggestion_from_args(parser, parser.parse_args(args))
        for part in ("照合", "氏名と点数", "生徒", "A1:A3"):
            self.assertIn(part, suggestion.description())
        for extra in (["--mask-group", "別", "S!A2"], ["--mask-group", "別", "S!B4"],
                      ["--range-note", "X!A1", "例"], ["--purpose", "長" * 101]):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                suggestion_from_args(parser, parser.parse_args(args + extra))

    def test_main_opens_the_screen_and_prints_the_outcome_only_for_a_suggestion(self):
        for argv, prints in (([], False), (["--reason", "確認"], True)):
            with self.subTest(argv=argv), mock.patch.object(tk, "Tk"), \
                 mock.patch.object(review_cells, "CellReview", return_value=SimpleNamespace(saves=[], unsaved_at_close=0)), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                main(argv, "x")
            self.assertEqual("保存: なし" in out.getvalue(), prints)

    def test_the_report_to_the_ai_has_counts_only_and_says_when_nothing_was_saved(self):
        suggestion = Suggestion(SID, (parse_range("'名簿'!A1:B2"), parse_range("'評価'!A1:A3")), "確認")
        report = rcl.outcome_report(suggestion, [], 0)
        self.assertIn("保存: なし", report)
        self.assertIn("'名簿'!A1:B2: 保存なし", report)
        saves = [(SID, frozenset({("名簿", 1, 1), ("名簿", 2, 2), ("名簿", 9, 9)})), ("other" * 6, frozenset({("評価", 1, 1)}))]
        report = rcl.outcome_report(suggestion, saves, 2)
        self.assertIn("保存: 1 回，計 3 セル", report)                  # the other spreadsheet's save is not counted
        self.assertIn("'名簿'!A1:B2: 2/4 セルを保存", report)
        self.assertIn("'評価'!A1:A3: 保存なし", report)
        self.assertIn("提案範囲の外で保存: 1 セル", report)
        self.assertIn("保存されないまま閉じた選択: 2 件", report)
        self.assertNotIn("json", report.lower())          # no file path, and no cell values

    def test_error_messages_are_actionable_and_do_not_echo_response_bodies(self):
        def api_error(status, body="秘密の本文 https://sheets.example/secret"):
            exc = RuntimeError(body)
            exc.response = SimpleNamespace(status_code=status, text=body)
            return exc

        for error, hint in ((api_error(403), "共有"), (api_error(404), "見つかりません"),
                            (api_error(429), "待って"), (api_error(503), "HTTP 503"),
                            (FileNotFoundError("C:/secret/key.json"), "鍵"), (TimeoutError("secret"), "タイムアウト")):
            message = describe_error(error)
            self.assertIn(hint, message)
            for private in ("秘密", "secret", "key.json"):
                self.assertNotIn(private, message)

    def test_write_payload_never_overwrites_and_command_quotes_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "reviewed.json"
            write_payload(destination, {"spreadsheet_id": SID, "cells": []})
            with self.assertRaises(FileExistsError):
                write_payload(destination, {"spreadsheet_id": SID, "cells": [1]})
            self.assertEqual(json.loads(destination.read_text(encoding="utf-8"))["cells"], [])
            command = follow_up_command(SID, destination)
            self.assertIn("spsheet-read structure", command)
            self.assertIn(f"--reviewed-cells '{destination}'", command)
            self.assertIn(f"-o '{destination.with_name('structure-reviewed.json')}'", command)
            self.assertIn("'$(calc) `x.json'", follow_up_command(SID, Path("$(calc) `x.json")))  # nothing expands inside single quotes

    def test_quoted_always_uses_literal_single_quotes(self):
        # PowerShell also ends a literal at ‘ ’ ‚ ‛, so those are doubled too.
        if os.name == "nt":
            cases = {
                "plain.json": "'plain.json'",
                "a'b.json": "'a''b.json'",
                "x'y$(calc)`z;.json": "'x''y$(calc)`z;.json'",
                "’;calc;‘.json": "'’’;calc;‘‘.json'",
                "a‚b‛.json": "'a‚‚b‛‛.json'",
                "$(calc) `x.json": "'$(calc) `x.json'",
                'a";calc;".json': "'a\";calc;\".json'",
            }
        else:
            cases = {
                "plain.json": "'plain.json'",
                "a'b.json": "'a'\\''b.json'",
                "x'y$(calc)`z;.json": "'x'\\''y$(calc)`z;.json'",
                "’;calc;‘.json": "'’;calc;‘.json'",
                "$(calc) `x.json": "'$(calc) `x.json'",
                'a";calc;".json': "'a\";calc;\".json'",
            }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(rcl.quoted(raw), expected)
                self.assertTrue(rcl.quoted(raw).startswith("'"))
                self.assertFalse(rcl.quoted(raw).endswith('"'))

    def test_save_as_from_the_ai_refuses_characters_a_shell_would_act_on(self):
        parser = build_parser()
        for good in ("output/reviewed-cells.json", r"C:\work\確認 1.json", "~/out/a_b-c.json"):
            self.assertEqual(suggestion_from_args(parser, parser.parse_args(["--save-as", good])).save_as, Path(good))
        for bad in ("x$(calc).json", "a`b.json", 'a";calc;".json', "a'b.json", "a;b.json", "a\nb.json"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                suggestion_from_args(parser, parser.parse_args(["--save-as", bad]))


def string(sheet, a1, value):
    return Candidate(sheet, a1, "input", "string", value, value)


def number(sheet, a1, value):
    return Candidate(sheet, a1, "input", "number", value, str(value))


class SelectionStoreTest(unittest.TestCase):
    def make(self):
        store = SelectionStore()
        store.reset(SID, ["名簿", "評価"])
        store.update(CellRange("評価", 1, 1, 2, 2), [number("評価", "A1", 80), string("評価", "B1", "山田")])
        store.update(CellRange("名簿", 1, 1, 2, 2), [string("名簿", "B2", "山田"), string("名簿", "A1", "氏名"),
                                                   Candidate("名簿", "A2", "blank", "blank", None, "")])
        return store

    def test_proposal_uses_the_union_and_distinguishes_reasons_for_absence(self):
        store = self.make()
        row = CellRange("名簿", 1, 1, 1, 5)
        store.mark_loaded(row)
        store.update(row, [string("名簿", "A1", "private-canary"), number("名簿", "B1", 1),
                           Candidate("名簿", "C1", "formula", "error", None, "#N/A"),
                           Candidate("名簿", "D1", "input", "unsupported", None, "")])
        store.set_selected([("評価", 1, 1), ("名簿", 1, 2)], True)
        issues = " ".join(rcl.proposal_issues(store, [row, row, CellRange("名簿", 21, 1, 21, 1)]))
        for item in ("提案範囲外", "提案内 1/6", "未取得 1", "空欄 1", "未選択 1", "エラー 1", "非対応 1"):
            self.assertIn(item, issues)
        self.assertNotIn("private-canary", issues)
        store.set_selected([("評価", 1, 1)], False)
        self.assertEqual(rcl.proposal_issues(store, [parse_range("'名簿'!B1")]), [])
        self.assertEqual(rcl.proposal_issues(store, []), [])

    def test_search_masks_only_matching_selected_originals(self):
        store = SelectionStore()
        store.reset(SID, ["S", "T"])
        values = ["team123456", "N0123456", "担当：N0123456", "N0123456", "N9999999"]
        store.update(CellRange("S", 1, 1, 5, 1), [string("S", f"A{i}", v) for i, v in enumerate(values, 1)])
        store.update(CellRange("T", 1, 1, 1, 1), [string("T", "A1", "N0765432")])
        store.set_selected([("S", i, 1) for i in range(1, 5)] + [("T", 1, 1)], True)
        found = list(store.search_matches("^N[0-9]{7}$", "正規表現"))
        self.assertEqual(found, [("S", 2, 1), ("S", 4, 1), ("T", 1, 1)])
        self.assertEqual(list(store.search_matches("N9999999", "完全一致", areas=[CellRange("S", 1, 1, 5, 1)])),
                         [("S", 5, 1)])
        store.apply_groups(dict.fromkeys(found, "ID"))
        self.assertEqual(list(store.search_matches("N0123456", "完全一致")), found[:2])
        self.assertEqual(list(store.search_matches("N", "部分一致", sheet="T")), found[-1:])
        self.assertEqual(list(store.search_matches("N", "部分一致", areas=[CellRange("S", 3, 1, 3, 1)])),
                         [("S", 3, 1)])
        shared = [c.value for c in store.selected_candidates()]
        self.assertEqual(shared, ["team123456", "〈仮名1〉", "担当：N0123456", "〈仮名1〉", "〈仮名2〉"])

    def test_bulk_mask_is_retroactive_typed_and_reversible(self):
        store = self.make()
        num, name = ("評価", 1, 1), ("名簿", 2, 2)
        store.set_selected([num, name], True)
        store.apply_groups({name: "標準"})
        self.assertFalse(store.is_masked(num))
        self.assertTrue(store.is_masked(name))
        store.apply_groups({num: "標準"})
        store.set_selected([("名簿", 1, 1)], True)
        self.assertEqual([(c.value_type, c.value) for c in store.selected_candidates()],
                         [("string", "氏名"), ("string", "〈仮名1〉"), ("string", "〈仮名2〉")])
        store.apply_groups({num: None, name: None})
        self.assertEqual([c.value for c in store.selected_candidates()], ["氏名", "山田", 80])

    def test_masked_originals_are_reserved_across_groups(self):
        store = SelectionStore()
        store.reset(SID, ["A", "B"])
        for tab in store.sheet_order:
            store.update(CellRange(tab, 1, 1, 1, 1), [string(tab, "A1", "〈仮名1〉")])
            store.set_selected([(tab, 1, 1)], True)
            store.apply_groups({(tab, 1, 1): "生徒"})
        self.assertEqual([c.value for c in store.selected_candidates()], ["〈仮名2〉"] * 2)

    def test_groups_keep_types_and_domains_distinct_and_skip_literal_aliases(self):
        store = SelectionStore()
        store.reset(SID, ["A", "B"])
        for tab in store.sheet_order:
            store.update(CellRange(tab, 1, 1, 1, 4), [
                number(tab, "A1", 123), string(tab, "B1", "123"),
                number(tab, "C1", 123), string(tab, "D1", "〈仮名1〉")])
            store.set_selected([(tab, 1, i) for i in range(1, 5)], True)
        before = store.count
        areas = [(parse_range(f"{tab}!A1:B1"), "生徒") for tab in store.sheet_order]
        areas += [(parse_range("A!C1"), "担当")]
        targets = store.mask_targets(areas)
        self.assertIn("混在", store.warnings(targets)[0])
        store.apply_groups(targets)
        self.assertEqual(store.count, before)
        saved = store.selected_candidates()
        self.assertEqual([c.value for c in saved], ["〈仮名2〉", "〈仮名3〉", "〈仮名4〉", "〈仮名1〉",
                                                     "〈仮名2〉", "〈仮名3〉", 123, "〈仮名1〉"])
        self.assertTrue(all(c.value_type == "string" and c.display_value == c.value
                            for c in saved if store.is_masked(store.key(c))))
        keys = store.selected_keys()
        store.apply_groups({("A", 1, 1): "別"})
        self.assertNotEqual(keys, store.selected_keys())
        store.apply_groups({("A", 1, 1): "生徒"})
        self.assertEqual(keys, store.selected_keys())

    def test_blank_selection_requires_exact_read_coverage_and_no_formula(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        loaded = CellRange("S", 1, 1, 1, 3)
        store.update(loaded, [Candidate("S", "A1", "formula", "blank", None, ""),
                              Candidate("S", "B1", "formula", "string", "", "")])
        store.mark_loaded(loaded)
        area = CellRange("S", 1, 1, 1, 4)
        store.include_loaded_blanks(area)
        store.set_selected(store.selectable_keys_in(area), True)
        self.assertEqual([(x["cell"], x["value"]) for x in store.payload()["cells"]], [("B1", ""), ("C1", None)])
        self.assertFalse(store.is_loaded("S", 1, 4))

    def test_only_cells_that_were_shown_and_can_be_taken_are_selectable(self):
        store = self.make()
        changed = store.set_selected([("名簿", 1, 1), ("名簿", 2, 1), ("名簿", 9, 9), ("評価", 1, 1)], True)
        self.assertEqual(changed, 2)  # blank and never-shown cells are ignored
        self.assertEqual(store.count, 2)
        self.assertEqual(len(store.counts_by_sheet()), 2)
        self.assertEqual(store.counts_by_sheet().get("名簿", 0), 1)

    def test_payload_orders_by_sheet_tab_then_row_then_column_and_uses_the_loaded_id(self):
        store = self.make()
        store.set_selected([("評価", 1, 1), ("名簿", 2, 2), ("名簿", 1, 1)], True)
        payload = store.payload()
        self.assertEqual(payload["spreadsheet_id"], SID)
        self.assertEqual([(c["sheet"], c["cell"]) for c in payload["cells"]],
                         [("名簿", "A1"), ("名簿", "B2"), ("評価", "A1")])

    def test_read_plan_splits_around_loaded_tiles_and_caps_each_request(self):
        store = SelectionStore()
        store.reset(SID, ["大表"])
        area = CellRange("大表", 1, 1, 1000, 1000)
        box = store.plan(area, 1000, 1000)
        self.assertEqual(box.size, 4000)
        self.assertLessEqual(box.size, MAX_FETCH_CELLS)
        store.mark_loaded(box)
        next_box = store.plan(area, 1000, 1000)
        self.assertIsNotNone(next_box)
        self.assertLessEqual(next_box.size, MAX_FETCH_CELLS)
        self.assertFalse(any(store.is_loaded("大表", row, col)
                             for row in range(next_box.first_row, next_box.last_row + 1, 20)
                             for col in range(next_box.first_col, next_box.last_col + 1, 10)))
        self.assertIsNone(store.plan(CellRange("大表", 1001, 1, 1100, 10), 1000, 1000))

    def test_reloading_a_range_drops_choices_whose_value_changed(self):
        store = self.make()
        store.set_selected([("名簿", 1, 1), ("名簿", 2, 2)], True)
        dropped = store.update(CellRange("名簿", 1, 1, 2, 2),
                               [string("名簿", "A1", "氏名"), string("名簿", "B2", "別人")])
        self.assertEqual(dropped, 1)
        self.assertTrue(store.is_selected(("名簿", 1, 1)))
        self.assertFalse(store.is_selected(("名簿", 2, 2)))

    def test_masked_strings_get_stable_pseudonyms_and_numbers_stay_readable(self):
        store = self.make()
        store.set_selected([("名簿", 1, 1)], True)                                   # header, kept as is
        store.set_selected([("名簿", 2, 2), ("評価", 1, 2), ("評価", 1, 1)], True)
        store.apply_groups({("名簿", 2, 2): "生徒", ("評価", 1, 2): "生徒"})
        cells = {(c["sheet"], c["cell"]): c for c in store.payload()["cells"]}
        self.assertEqual(cells[("名簿", "A1")]["value"], "氏名")
        self.assertEqual(cells[("名簿", "B2")]["value"], "〈仮名1〉")
        self.assertEqual(cells[("評価", "B1")]["value"], "〈仮名1〉")
        self.assertEqual(cells[("名簿", "B2")]["display_value"], "〈仮名1〉")
        self.assertEqual(cells[("評価", "A1")]["value"], 80)
        self.assertNotIn("山田", json.dumps(store.payload(), ensure_ascii=False))
        self.assertEqual(store.masked_count, 2)

    def test_pseudonyms_differ_per_string_and_never_leak_through_the_shown_list(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        store.update(CellRange("S", 1, 1, 3, 1), [string("S", "A1", "甲"), string("S", "A2", "乙"), string("S", "A3", "甲")])
        store.set_selected([("S", 1, 1), ("S", 2, 1), ("S", 3, 1)], True)
        store.apply_groups(store.mask_targets([(None, "共通")]))
        self.assertEqual([c.value for c in store.selected_candidates()], ["〈仮名1〉", "〈仮名2〉", "〈仮名1〉"])
        # the cached snapshot (what is on screen for the person) is untouched
        self.assertEqual(store.get("S", 1, 1).value, "甲")

    def test_project_pseudonyms_keep_masked_values_stable_across_selection_order(self):
        class ProjectAliases:
            def cell_value(self, group, value_type, value):
                return f"{group}-{value_type}-{value}"

        store = SelectionStore(ProjectAliases())
        store.reset(SID, ["S"])
        store.update(CellRange("S", 1, 1, 2, 1), [string("S", "A1", "甲"), string("S", "A2", "乙")])
        store.set_selected([("S", 1, 1), ("S", 2, 1)], True)
        store.apply_groups({("S", 1, 1): "生徒", ("S", 2, 1): "生徒"})
        first = {c.cell: c.value for c in store.selected_candidates()}
        another = SelectionStore(ProjectAliases())
        another.reset(SID, ["S"])
        another.update(CellRange("S", 1, 1, 1, 1), [string("S", "A1", "甲")])
        another.set_selected([("S", 1, 1)], True)
        another.apply_groups({("S", 1, 1): "生徒"})
        self.assertEqual(first["A1"], another.selected_candidates()[0].value)
        self.assertNotEqual(first["A1"], first["A2"])

    def test_unselected_masks_never_enter_exports_or_survive_a_changed_value(self):
        store = self.make()
        key = ("名簿", 2, 2)
        area = parse_range("'名簿'!B2")
        matches = store.search_matches("山田", "完全一致", areas=[area])
        store.apply_groups(dict.fromkeys(matches, "非公開グループ"))
        store.set_selected([("評価", 1, 1)], True)
        self.assertEqual(store.masked_metadata(), {})
        self.assertEqual(store.masked_count, 0)
        self.assertNotIn("非公開グループ", str(store.payload()))
        store.set_selected([key], True)
        self.assertEqual(store.deselect_sheet("名簿"), 1)
        self.assertTrue(store.is_masked(key))
        store.update(area, [string("名簿", "B2", "変更後")])
        self.assertNotEqual(matches[key], store.get(*key))
        self.assertFalse(store.is_masked(key))

    def test_removal_undo_and_refresh_include_the_exported_display_and_source(self):
        store = self.make()
        area, key = parse_range("'名簿'!B2"), ("名簿", 2, 2)
        store.set_selected([key], True)
        store.apply_groups({key: "生徒"})
        store.begin_change()
        store.set_selected([key], False)
        delta = store.end_change()
        self.assertTrue(store.is_masked(key))
        store.apply_delta(delta)
        self.assertEqual(store.group_for(key), "生徒")
        for item in (Candidate("名簿", "B2", "input", "string", "山田", "別表示"),
                     Candidate("名簿", "B2", "formula", "string", "山田", "山田")):
            self.assertEqual(store.update(area, [item]), 1)
            store.apply_delta(delta)
            self.assertFalse(store.is_selected(key))
            store.set_selected([key], True)
            self.assertFalse(store.is_masked(key))
        store.apply_groups({key: "生徒"})
        store.reset("z" * 30, ["他"])
        self.assertEqual((store.count, store.masked_count), (0, 0))
        self.assertIsNone(store.get(*key))

    def test_unread_blocks_are_planned_as_one_aligned_request_and_not_asked_twice(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        window = CellRange("S", 1, 1, 15, 9)
        box = store.plan(window, 100, 26)
        self.assertEqual(box, CellRange("S", 1, 1, 20, 10))
        store.mark_loaded(box)
        self.assertIsNone(store.plan(window, 100, 26))
        self.assertTrue(store.is_loaded("S", 20, 10))
        self.assertFalse(store.is_loaded("S", 21, 1))
        self.assertEqual(store.plan(CellRange("S", 15, 1, 35, 9), 100, 26), CellRange("S", 21, 1, 40, 10))
        self.assertEqual(store.plan(CellRange("S", 90, 1, 100, 3), 100, 26), CellRange("S", 81, 1, 100, 10))
        self.assertEqual(store.plan(CellRange("S", 21, 1, 25, 3), 25, 5), CellRange("S", 21, 1, 25, 5))
        huge = store.plan(CellRange("S", 1, 1, 5000, 26), 5000, 26)
        self.assertLessEqual(huge.size, MAX_FETCH_CELLS)
        store.reset(SID, ["S"])
        self.assertFalse(store.is_loaded("S", 1, 1))

    def test_read_plan_budget_covers_irregular_widths_and_edge_tiles(self):
        for rows, cols in ((200, 20), (200, 29), (200, 30), (200, 190), (200, 200), (21, 29)):
            with self.subTest(rows=rows, cols=cols):
                store = SelectionStore()
                store.reset(SID, ["S"])
                area = CellRange("S", 1, 1, rows, cols)
                boxes, covered = [], set()
                while (box := store.plan(area, rows, cols)) is not None:
                    self.assertLessEqual(box.size, MAX_FETCH_CELLS)
                    tile_rows = range((box.first_row - 1) // TILE_ROWS,
                                      (box.last_row - 1) // TILE_ROWS + 1)
                    tile_cols = range((box.first_col - 1) // TILE_COLS,
                                      (box.last_col - 1) // TILE_COLS + 1)
                    tiles = {(row, col) for row in tile_rows for col in tile_cols}
                    self.assertFalse(covered & tiles)
                    covered |= tiles
                    boxes.append(box)
                    store.mark_loaded(box)
                expected = ((rows + TILE_ROWS - 1) // TILE_ROWS
                            * ((cols + TILE_COLS - 1) // TILE_COLS))
                self.assertEqual(len(covered), expected)
                self.assertTrue(boxes)

    def test_pending_cursor_is_sheet_local_and_survives_partial_overlap(self):
        store = SelectionStore()
        store.reset(SID, ["A", "B"])
        a, b = (CellRange(name, 1, 1, 200, 20) for name in ("A", "B"))
        self.assertEqual(store.plan(a, 200, 20).sheet, "A")
        self.assertEqual(store.plan(b, 200, 20).sheet, "B")
        store.mark_loaded(CellRange("B", 101, 1, 200, 20))
        self.assertEqual(store.plan(b, 200, 20).first_row, 1)
        self.assertFalse(store.is_loaded("A", 150, 1))

    def test_read_plan_retry_reuses_failed_box_then_advances_once(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        area = CellRange("S", 1, 1, 100_000, 10)
        first = store.plan(area, 100_000, 10)
        self.assertEqual(store.plan(area, 100_000, 10), first)
        store.mark_loaded(first)
        second = store.plan(area, 100_000, 10)
        self.assertGreater(second.first_row, first.first_row)
        self.assertNotEqual(second, first)

    def test_selected_only_targets_dedupe_overlapping_ranges_and_keep_unselected_masks(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        box = CellRange("S", 2, 1, 5, 2)
        store.update(box, [string("S", "A5", "a5"), string("S", "B2", "b2"), string("S", "B3", "b3"),
                           string("S", "B4", "b4"), string("S", "B5", "b5")])
        store.mark_loaded(box)
        store.apply_groups({("S", 3, 2): "先行", ("S", 5, 2): "先行"})
        selected = [("S", 2, 2), ("S", 4, 2), ("S", 5, 1)]
        store.set_selected(selected, True)
        areas = [CellRange("S", 2, 2, 5, 2), CellRange("S", 3, 2, 4, 2), CellRange("S", 2, 2, 2, 2)]
        self.assertEqual(store.selected_keys_in_areas(areas),
                         [("S", 2, 2), ("S", 4, 2)])
        self.assertEqual(ranges_union_size(areas), 4)
        self.assertEqual(store.mask_targets([(area, "後") for area in areas], selected_only=True),
                         {("S", 2, 2): "後", ("S", 4, 2): "後"})
        self.assertEqual(set(store.mask_targets([(area, "全体") for area in areas])),
                         {("S", 2, 2), ("S", 3, 2), ("S", 4, 2), ("S", 5, 2)})
        store.apply_groups(store.mask_targets([(area, "後") for area in areas], selected_only=True))
        self.assertEqual([store.group_for(key) for key in selected], ["後", "後", None])
        self.assertEqual((store.group_for(("S", 3, 2)), store.group_for(("S", 5, 2))), ("先行", "先行"))
        cleared = store.mask_targets([(area, None) for area in areas], selected_only=True)
        self.assertEqual(set(cleared), {("S", 2, 2), ("S", 4, 2)})
        store.apply_groups(cleared)
        self.assertFalse(store.is_masked(("S", 2, 2)))
        self.assertEqual((store.group_for(("S", 3, 2)), store.group_for(("S", 5, 2))), ("先行", "先行"))

    def test_mask_report_distinguishes_blanks_booleans_unchanged_and_unadded(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        box = CellRange("S", 2, 2, 6, 2)
        store.update(box, [string("S", "B2", "a"), number("S", "B3", 1),
                           Candidate("S", "B5", "input", "boolean", True, "TRUE"),
                           string("S", "B6", "late")])
        store.mark_loaded(box)
        store.include_loaded_blanks(box)
        store.set_selected([("S", 2, 2), ("S", 3, 2), ("S", 4, 2), ("S", 5, 2)], True)
        areas = (CellRange("S", 2, 2, 5, 2), CellRange("S", 3, 2, 4, 2))
        targets = store.mask_targets([(area, "g") for area in areas], selected_only=True)
        self.assertEqual(set(targets), {("S", 2, 2), ("S", 3, 2)})
        report = rcl.mask_change_report(store, areas, targets, targets, selected_only=True)
        self.assertEqual((report.added_changed, report.unadded_changed, report.unchanged,
                          report.blank_excluded, report.boolean_excluded, report.added_total,
                          report.unadded_total), (2, 0, 0, 1, 1, 4, 0))
        store.apply_groups({("S", 2, 2): "g"})
        changed = {key: value for key, value in targets.items()
                   if store.group_for(key) != value or store.is_proposed_mask(key)}
        report = rcl.mask_change_report(store, areas, targets, changed, selected_only=True)
        self.assertEqual((report.added_changed, report.unchanged), (1, 1))

        whole_targets = store.mask_targets([(box, "g")])
        whole_changed = {key: value for key, value in whole_targets.items()
                         if store.group_for(key) != value or store.is_proposed_mask(key)}
        report = rcl.mask_change_report(store, [box], whole_targets, whole_changed, fully_loaded=True)
        self.assertEqual((report.added_changed, report.unadded_changed, report.unchanged,
                          report.blank_excluded, report.boolean_excluded, report.added_total,
                          report.unadded_total), (1, 1, 1, 1, 1, 4, 1))

    def test_mask_report_never_infers_unread_cells_as_blank_for_clear(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        box = CellRange("S", 1, 1, 20, 1)
        store.update(box, [string("S", "A1", "a"), string("S", "A2", "b")])
        store.set_selected([("S", 1, 1), ("S", 2, 1)], True)
        store.apply_groups({("S", 1, 1): "g"})
        targets = store.mask_targets([(box, None)])
        report = rcl.mask_change_report(store, [box], targets, targets, fully_loaded=False, clear=True)
        self.assertEqual((report.added_changed, report.unadded_changed, report.blank_excluded), (1, 0, 0))
        self.assertEqual(store.group_for(("S", 2, 1)), None)


def fake_client(sheets, log):
    """A Sheets client double: sheet list for metadata calls, synthetic cells for range calls."""

    def sheet_id(title):
        sheet = next(s for s in sheets if s.title == title)
        return sheet.id if sheet.id >= 0 else sheets.index(sheet) + 1

    def fetch(spreadsheet_id, params):
        log.append((spreadsheet_id, params))
        if "ranges" not in params:
            return {"spreadsheetId": spreadsheet_id,
                    "sheets": [{"properties": {"sheetId": sheet_id(s.title), "title": s.title, "sheetType": "GRID",
                                               "gridProperties": {"rowCount": s.rows, "columnCount": s.cols}}}
                               for s in sheets]}
        sheet_part, cells_part = params["ranges"].rsplit("!", 1)
        first, last = (split_cell(part) for part in cells_part.split(":"))
        requested = CellRange(sheet_part.strip("'").replace("''", "'"), first[0], first[1], last[0], last[1])
        rows = []
        for r in range(requested.first_row, requested.last_row + 1):
            values = []
            for c in range(requested.first_col, requested.last_col + 1):
                if r > 1 and c > 2:
                    values.append({})
                    continue
                value = f"見出し{c}" if r == 1 else f"サンプル{r}" if c == 1 else 10 * r
                typed = {"stringValue" if isinstance(value, str) else "numberValue": value}
                values.append({"userEnteredValue": typed, "effectiveValue": typed.copy(), "formattedValue": str(value)})
            rows.append({"values": values})
        return {"spreadsheetId": spreadsheet_id,
                "sheets": [{"properties": {"sheetId": sheet_id(requested.sheet), "title": requested.sheet,
                                              "sheetType": "GRID"},
                            "data": [{"startRow": requested.first_row - 1, "startColumn": requested.first_col - 1,
                                      "rowData": rows}]}]}

    return SimpleNamespace(http_client=SimpleNamespace(fetch_sheet_metadata=fetch))


class MaskScopeActionTest(unittest.TestCase):
    """Headless action contract for whole-range and added-only masking/unmasking."""

    def make_app(self, scope="added"):
        app = object.__new__(CellReview)
        tcl = tk.Tcl()
        app.root = mock.Mock()
        app.store = SelectionStore()
        app.store.reset(SID, ["S"], epoch="epoch", sheet_ids={"S": 1})
        app.current = SheetInfo("S", 100, 4, id=1)
        app.sheets = [app.current]
        app.range_text = tk.StringVar(tcl, "B2:B5")
        app.status = tk.StringVar(tcl, "")
        app.group = tk.StringVar(tcl, "受講者")
        if scope is not None:
            app.mask_scope = tk.StringVar(tcl, scope)
        app._batch_job = None
        app._selection_job = None
        app._screen_closing = False
        app._undo_stack, app._redo_stack = [], []
        app.target_label = "共有対象"
        app.refresh_selection = mock.Mock()
        app._load_calls = []
        app._load_ranges_then = lambda areas, on_complete, **kw: (
            app._load_calls.append((tuple(areas), kw)), on_complete())
        return app

    def load(self, app, cells, *, loaded=True):
        for row, col, candidate in cells:
            area = CellRange("S", row, col, row, col)
            app.store.update(area, [candidate])
            if loaded:
                app.store.mark_loaded(area)

    def test_added_only_scope_never_loads_unread_tiles_and_preserves_other_masks(self):
        app = self.make_app("added")
        self.load(app, [(2, 2, string("S", "B2", "b2")), (3, 2, string("S", "B3", "b3")),
                        (4, 2, string("S", "B4", "b4")),
                        (5, 2, string("S", "B5", "b5")), (5, 1, string("S", "A5", "a5"))], loaded=False)
        app.store.mark_loaded(CellRange("S", 2, 2, 2, 2))
        app.store.mark_loaded(CellRange("S", 4, 2, 4, 2))
        app.store.mark_loaded(CellRange("S", 5, 1, 5, 1))
        app.store.apply_groups({("S", 5, 2): "先行"})
        app.store.set_selected([("S", 2, 2), ("S", 4, 2), ("S", 5, 1)], True)
        app.range_text.set("B2:B5, B3:B4, B2")
        self.assertEqual(len(app.store.selected_keys_in_areas(app._parse_range_entry(quiet=True))), 2)
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app.change_mask()
        self.assertEqual(app._load_calls, [])
        self.assertTrue(app.store.is_masked(("S", 2, 2)))
        self.assertTrue(app.store.is_masked(("S", 4, 2)))
        self.assertFalse(app.store.is_masked(("S", 3, 2)))
        self.assertEqual(app.store.group_for(("S", 5, 2)), "先行")
        self.assertFalse(app.store.is_masked(("S", 5, 1)))
        self.assertEqual(len(app._undo_stack), 1)
        app.undo()
        self.assertFalse(app.store.is_masked(("S", 2, 2)))
        self.assertFalse(app.store.is_masked(("S", 4, 2)))
        self.assertEqual(app.store.group_for(("S", 5, 2)), "先行")
        self.assertEqual(len(app._redo_stack), 1)
        app.redo()
        self.assertTrue(app.store.is_masked(("S", 2, 2)))
        self.assertTrue(app.store.is_masked(("S", 4, 2)))
        self.assertEqual(len(app._undo_stack), 1)
        app.store.set_selected([("S", 3, 2)], True)
        self.assertFalse(app.store.is_masked(("S", 3, 2)))
        self.assertEqual(app.store.get("S", 3, 2).value, "b3")
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app.change_mask(clear=True)
        self.assertFalse(app.store.is_masked(("S", 2, 2)))
        self.assertFalse(app.store.is_masked(("S", 4, 2)))
        self.assertEqual(app.store.group_for(("S", 5, 2)), "先行")
        self.assertEqual(app._load_calls, [])
        app.undo()
        self.assertTrue(app.store.is_masked(("S", 2, 2)))
        self.assertTrue(app.store.is_masked(("S", 4, 2)))
        self.assertEqual(app.store.group_for(("S", 5, 2)), "先行")
        app.redo()
        self.assertFalse(app.store.is_masked(("S", 2, 2)))
        self.assertEqual(app.store.group_for(("S", 5, 2)), "先行")

    def test_added_only_scope_with_empty_intersection_does_nothing(self):
        app = self.make_app("added")
        self.load(app, [(5, 1, string("S", "A5", "a5"))])
        app.store.set_selected([("S", 5, 1)], True)
        app.range_text.set("B2:B5, B3:B4")
        before = (app.store.count, app.store.masked_count, app.store.selected_keys())
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app.change_mask()
            app.change_mask(clear=True)
        self.assertEqual(app._load_calls, [])
        self.assertEqual((app.store.count, app.store.masked_count, app.store.selected_keys()), before)
        self.assertEqual((app._undo_stack, app._redo_stack), ([], []))

    def test_added_only_is_default_and_never_switches_to_whole_or_loads(self):
        app = self.make_app(None)
        self.load(app, [(2, 2, string("S", "B2", "b2")), (3, 2, string("S", "B3", "b3")),
                        (4, 2, string("S", "B4", "b4")), (5, 2, string("S", "B5", "b5"))], loaded=False)
        app.store.mark_loaded(CellRange("S", 2, 2, 2, 2))
        app.store.mark_loaded(CellRange("S", 4, 2, 4, 2))
        app.range_text.set("B2:B5")
        self.assertEqual(app._current_mask_scope(), "added")
        # With zero selected cells in range, the default must do nothing and never load or widen.
        app.change_mask()
        self.assertEqual(app._load_calls, [])
        self.assertFalse(any(app.store.is_masked(("S", row, 2)) for row in range(2, 6)))
        # With B2 and B4 added, only those two change; unadded B3 and unread B5 stay untouched.
        app.store.set_selected([("S", 2, 2), ("S", 4, 2)], True)
        app.change_mask()
        self.assertEqual(app._load_calls, [])
        self.assertTrue(app.store.is_masked(("S", 2, 2)))
        self.assertTrue(app.store.is_masked(("S", 4, 2)))
        self.assertFalse(app.store.is_masked(("S", 3, 2)))
        self.assertFalse(app.store.is_masked(("S", 5, 2)))
        app.undo()
        self.assertFalse(any(app.store.is_masked(("S", row, 2)) for row in range(2, 6)))

    def test_whole_range_includes_unselected_with_one_undo_redo(self):
        app = self.make_app("whole")
        self.load(app, [(2, 2, string("S", "B2", "b2")), (3, 2, string("S", "B3", "b3")),
                        (4, 2, string("S", "B4", "b4")), (5, 2, string("S", "B5", "b5")),
                        (5, 1, string("S", "A5", "a5"))])
        app.store.set_selected([("S", 2, 2), ("S", 4, 2), ("S", 5, 1)], True)
        app.range_text.set("B2:B5, B3:B4")
        app.change_mask()
        self.assertEqual(len(app._load_calls), 1)
        self.assertTrue(all(app.store.is_masked(("S", row, 2)) for row in range(2, 6)))
        self.assertFalse(app.store.is_masked(("S", 5, 1)))
        self.assertEqual(len(app._undo_stack), 1)
        app.undo()
        self.assertFalse(any(app.store.is_masked(("S", row, 2)) for row in range(2, 6)))
        self.assertEqual(len(app._redo_stack), 1)
        app.redo()
        self.assertTrue(all(app.store.is_masked(("S", row, 2)) for row in range(2, 6)))
        self.assertEqual(len(app._undo_stack), 1)
        app.change_mask(clear=True)
        self.assertFalse(any(app.store.is_masked(("S", row, 2)) for row in range(2, 6)))
        self.assertEqual(len(app._load_calls), 1)
        app.undo()
        self.assertTrue(all(app.store.is_masked(("S", row, 2)) for row in range(2, 6)))
        app.redo()
        self.assertFalse(any(app.store.is_masked(("S", row, 2)) for row in range(2, 6)))

    def test_mask_scope_counts_report_targets_without_reading_unread(self):
        store = SelectionStore()
        store.reset(SID, ["S"], epoch="e1", sheet_ids={"S": 1})
        loaded = CellRange("S", 2, 1, 3, 1)
        store.update(loaded, [string("S", "A2", "a2"), Candidate("S", "A3", "input", "boolean", True, "TRUE")])
        store.mark_loaded(loaded)
        area = (CellRange("S", 2, 1, 5, 1),)
        # Empty intersection in added-only mode.
        empty = rcl.mask_scope_counts(store, area, scope="added", sheet_bounds={"S": (10, 4)})
        self.assertEqual((empty.added_total, empty.added_maskable, empty.added_masked), (0, 0, 0))
        self.assertIn("全体には切り替えません", rcl.mask_scope_tooltip(empty, has_areas=True))
        # Added A2 (string) and A3 (boolean): only A2 is maskable.
        store.set_selected([("S", 2, 1), ("S", 3, 1)], True)
        added = rcl.mask_scope_counts(store, area, scope="added")
        self.assertEqual((added.added_total, added.added_maskable, added.added_masked), (2, 1, 0))
        self.assertIn("1 件", rcl.mask_scope_tooltip(added, has_areas=True))
        store.apply_groups({("S", 2, 1): "共通"})
        added_masked = rcl.mask_scope_counts(store, area, scope="added")
        self.assertEqual(added_masked.added_masked, 1)
        self.assertIn("1 件", rcl.mask_scope_tooltip(added_masked, has_areas=True, clear=True))
        # Whole scope flags unread rows without fetching them.
        whole = rcl.mask_scope_counts(store, area, scope="whole", sheet_bounds={"S": (10, 4)})
        self.assertEqual((whole.known_maskable, whole.known_masked, whole.has_unread), (1, 1, True))
        self.assertIn("未読", rcl.mask_scope_tooltip(whole, has_areas=True))
        self.assertFalse(store.is_loaded("S", 4, 1))

    def test_added_only_mask_skips_blank_and_boolean_and_undoes_once(self):
        app = self.make_app("added")
        box = CellRange("S", 2, 2, 5, 2)
        app.store.update(box, [string("S", "B2", "b2"),
                               Candidate("S", "B3", "input", "boolean", True, "TRUE"),
                               number("S", "B5", 5)])
        app.store.mark_loaded(box)
        app.store.include_loaded_blanks(box)
        app.store.set_selected([("S", row, 2) for row in range(2, 6)], True)
        app.range_text.set("B2:B5")
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app.change_mask()
        self.assertTrue(app.store.is_masked(("S", 2, 2)))
        self.assertTrue(app.store.is_masked(("S", 5, 2)))
        self.assertFalse(app.store.is_masked(("S", 3, 2)))
        self.assertFalse(app.store.is_masked(("S", 4, 2)))
        self.assertEqual(len(app._undo_stack), 1)
        app.undo()
        self.assertFalse(any(app.store.is_masked(("S", row, 2)) for row in range(2, 6)))

    def test_added_only_keeps_proposed_vs_manual_and_unselected_proposed_mask(self):
        app = self.make_app("added")
        self.load(app, [(2, 2, string("S", "B2", "b2")), (4, 2, string("S", "B4", "b4")),
                        (5, 2, string("S", "B5", "b5"))])
        app.store.set_selected([("S", 2, 2), ("S", 4, 2)], True)
        app.store.apply_groups({("S", 2, 2): "受講者", ("S", 4, 2): "受講者", ("S", 5, 2): "受講者"},
                               proposed=True)
        app.store.apply_groups({("S", 4, 2): "受講者"})
        app.range_text.set("B2:B5")
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app.change_mask()
        self.assertFalse(app.store.is_proposed_mask(("S", 2, 2)))
        self.assertFalse(app.store.is_proposed_mask(("S", 4, 2)))
        self.assertTrue(app.store.is_proposed_mask(("S", 5, 2)))
        self.assertEqual(len(app._undo_stack), 1)
        app.undo()
        self.assertTrue(app.store.is_proposed_mask(("S", 2, 2)))
        self.assertFalse(app.store.is_proposed_mask(("S", 4, 2)))
        self.assertTrue(app.store.is_proposed_mask(("S", 5, 2)))
        app.redo()
        self.assertFalse(app.store.is_proposed_mask(("S", 2, 2)))
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app.change_mask(clear=True)
        self.assertFalse(app.store.is_masked(("S", 2, 2)))
        self.assertFalse(app.store.is_masked(("S", 4, 2)))
        self.assertTrue(app.store.is_proposed_mask(("S", 5, 2)))
        app.undo()
        self.assertTrue(app.store.is_masked(("S", 2, 2)))
        self.assertTrue(app.store.is_masked(("S", 4, 2)))
        self.assertTrue(app.store.is_proposed_mask(("S", 5, 2)))
        app.redo()
        self.assertFalse(app.store.is_masked(("S", 2, 2)))
        self.assertTrue(app.store.is_proposed_mask(("S", 5, 2)))

    def test_right_click_quick_mask_uses_current_scope_without_loading(self):
        app = self.make_app("added")
        self.load(app, [(2, 2, string("S", "B2", "b2")), (4, 2, string("S", "B4", "b4")),
                        (5, 2, string("S", "B5", "b5"))], loaded=False)
        app.store.mark_loaded(CellRange("S", 2, 2, 2, 2))
        app.store.mark_loaded(CellRange("S", 4, 2, 4, 2))
        app.store.apply_groups({("S", 5, 2): "先行"})
        app.store.set_selected([("S", 2, 2), ("S", 4, 2)], True)
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app._quick_mask("B")
        self.assertEqual(app._load_calls, [])
        self.assertTrue(app.store.is_masked(("S", 2, 2)))
        self.assertTrue(app.store.is_masked(("S", 4, 2)))
        self.assertFalse(app.store.is_masked(("S", 3, 2)))
        self.assertEqual(app.store.group_for(("S", 5, 2)), "先行")
        app.range_text.set("B2")
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app.change_mask(clear=True)
        self.assertFalse(app.store.is_masked(("S", 2, 2)))
        self.assertTrue(app.store.is_masked(("S", 4, 2)))
        self.assertEqual(app.store.group_for(("S", 5, 2)), "先行")

    def test_right_click_unmask_clears_only_the_clicked_cell(self):
        # The orange outline is B2:B5, but right-clicking B2 names B2 alone:
        # the range entry, the other cells' groups and the undo unit stay single-cell.
        for scope in ("whole", "added"):
            with self.subTest(scope=scope):
                app = self.make_app(scope)
                self.load(app, [(row, 2, string("S", f"B{row}", f"b{row}")) for row in range(2, 6)])
                app.store.apply_groups({("S", row, 2): "受講者" for row in range(2, 6)})
                app.store.set_selected([("S", 2, 2), ("S", 4, 2)], True)
                app.range_text.set("B2:B5")
                with mock.patch.object(messagebox, "askokcancel", return_value=True):
                    app._unmask_cell(2, 2)
                self.assertEqual(app.range_text.get(), "B2:B5")
                self.assertEqual(app._load_calls, [])
                self.assertFalse(app.store.is_masked(("S", 2, 2)))
                for row in (3, 4, 5):
                    self.assertEqual(app.store.group_for(("S", row, 2)), "受講者")
                self.assertEqual(len(app._undo_stack), 1)
                app.undo()
                self.assertEqual(app.store.group_for(("S", 2, 2)), "受講者")
                app.redo()
                self.assertFalse(app.store.is_masked(("S", 2, 2)))
                self.assertEqual(app.store.group_for(("S", 3, 2)), "受講者")

    def test_right_click_unmask_added_only_scope_skips_unadded_clicked_cell(self):
        app = self.make_app("added")
        self.load(app, [(row, 2, string("S", f"B{row}", f"b{row}")) for row in range(2, 6)])
        app.store.apply_groups({("S", row, 2): "受講者" for row in range(2, 6)})
        app.store.set_selected([("S", 2, 2), ("S", 4, 2)], True)
        app.range_text.set("B2:B5")
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app._unmask_cell(3, 2)  # B3 is masked but not added: added-only must not touch it
        self.assertEqual(app.store.group_for(("S", 3, 2)), "受講者")
        self.assertEqual((app._undo_stack, app._redo_stack), ([], []))
        self.assertIn("追加済みではありません", app.status.get())
        # In whole scope the same explicit cell is cleared even though it was never added.
        app.mask_scope.set("whole")
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app._unmask_cell(3, 2)
        self.assertFalse(app.store.is_masked(("S", 3, 2)))
        self.assertEqual(app.store.group_for(("S", 2, 2)), "受講者")
        self.assertEqual(app.range_text.get(), "B2:B5")
        self.assertEqual(len(app._undo_stack), 1)

class SearchResultsUsableTest(unittest.TestCase):
    def test_stale_generation_changed_values_or_empty_hits_are_not_actionable(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        box = CellRange("S", 1, 1, 2, 1)
        store.update(box, [string("S", "A1", "one"), string("S", "A2", "two")])
        store.mark_loaded(box)
        hits = [("S", 1, 1), ("S", 2, 1)]
        originals = {key: store.get(*key) for key in hits}
        self.assertTrue(rcl.search_results_usable(hits, originals, store,
                                                 results_generation=3, search_generation=3))
        self.assertFalse(rcl.search_results_usable(hits, originals, store,
                                                  results_generation=2, search_generation=3))
        self.assertFalse(rcl.search_results_usable([], {}, store,
                                                  results_generation=3, search_generation=3))
        store.update(CellRange("S", 1, 1, 1, 1), [string("S", "A1", "changed")])
        self.assertFalse(rcl.search_results_usable(hits, originals, store,
                                                  results_generation=3, search_generation=3))


class StaleRevalidationTest(unittest.TestCase):
    def test_still_matching_search_keys_rechecks_loaded_values_only(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        store.update(CellRange("S", 1, 1, 3, 1), [
            string("S", "A1", "対象"), string("S", "A2", "対象y"), string("S", "A3", "別物")])
        store.mark_loaded(CellRange("S", 1, 1, 4, 1))  # A4 is loaded and blank; A9 was never loaded
        matches = {("S", 1, 1): string("S", "A1", "対象"),
                   ("S", 2, 1): string("S", "A2", "対象x"),
                   ("S", 3, 1): string("S", "A3", "対象"),
                   ("S", 4, 1): string("S", "A4", "対象"),
                   ("S", 9, 1): string("S", "A9", "対象")}
        kept, excluded = rcl.still_matching_search_keys(list(matches), matches, "対象", "部分一致", store)
        self.assertEqual(set(kept), {("S", 1, 1), ("S", 2, 1), ("S", 9, 1)})
        self.assertEqual(excluded, 2)

    def test_still_matching_search_keys_rechecks_regex_changes(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        store.update(CellRange("S", 1, 1, 2, 1), [
            string("S", "A1", "N7654321"), string("S", "A2", "別物")])
        matches = {("S", 1, 1): string("S", "A1", "N1234567"),
                   ("S", 2, 1): string("S", "A2", "N1234567")}
        kept, excluded = rcl.still_matching_search_keys(list(matches), matches, r"^N[0-9]{7}$", "正規表現", store)
        self.assertEqual(set(kept), {("S", 1, 1)})
        self.assertEqual(excluded, 1)

    def test_regex_mask_revalidation_skips_stale_and_flags_changed_unmatched(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        store.update(CellRange("S", 1, 1, 3, 1), [
            string("S", "A1", "one"), string("S", "A2", "two"), string("S", "A3", "three")])
        keys = [("S", 1, 1), ("S", 2, 1), ("S", 3, 1)]
        captured = [store.get(*key) for key in keys]
        store.update(CellRange("S", 1, 1, 1, 1), [string("S", "A1", "changed")])
        store.update(CellRange("S", 3, 1, 3, 1), [string("S", "A3", "changed")])
        apply_keys, stale_keys = rcl.regex_mask_revalidation(keys, captured, [0, 1], store)
        self.assertEqual(apply_keys, [("S", 2, 1)])
        self.assertEqual(stale_keys, [("S", 1, 1), ("S", 3, 1)])

    def test_selection_snapshot_detects_only_target_changes(self):
        store = SelectionStore()
        store.reset(SID, ["S"])
        store.update(CellRange("S", 1, 1, 2, 2), [
            string("S", "A1", "one"), string("S", "A2", "two"), string("S", "B1", "other")])
        store.set_selected([("S", 1, 1), ("S", 2, 1)], True)
        snapshot = rcl.selection_snapshot(store)
        self.assertFalse(rcl.selection_snapshot_changed(store, snapshot))
        store.update(CellRange("S", 1, 2, 1, 2), [string("S", "B1", "changed-elsewhere")])
        self.assertFalse(rcl.selection_snapshot_changed(store, snapshot))
        store.update(CellRange("S", 1, 1, 1, 1), [string("S", "A1", "one")])
        self.assertFalse(rcl.selection_snapshot_changed(store, snapshot))
        grouped = rcl.selection_snapshot(store)
        store.apply_groups({("S", 1, 1): "受講者"})
        self.assertTrue(rcl.selection_snapshot_changed(store, grouped))
        store.update(CellRange("S", 1, 1, 1, 1), [string("S", "A1", "changed")])
        self.assertTrue(rcl.selection_snapshot_changed(store, snapshot))


class SheetSwitchTest(unittest.TestCase):
    def setUp(self):
        self.app = object.__new__(CellReview)
        self.app.share = False
        self.app.project = None
        self.app.request_id = 0
        self.app.submit_timer = None
        self.app.store = SimpleNamespace(spreadsheet_id=SID, count=0, reset=mock.Mock())
        self.app.sheets = [object()]
        self.app.id_text = mock.Mock()
        self.app.id_text.get.return_value = "z" * 30
        self.app.worker = mock.Mock()
        self.app.retry_button = mock.Mock()
        self.app.notice_label = mock.Mock()
        self.app.show_source = mock.Mock()
        self.app.failed_box = None
        self.app.loading_box = None
        self.app.retry_id = None
        self.app.detail_key = None
        self.app.detail_text = mock.Mock()
        self.app._busy = mock.Mock()
        self.app._idle = mock.Mock()

    def test_proposal_does_not_follow_a_different_document(self):
        proposal = Suggestion(SID, (parse_range("'名簿'!A1:B2"),), "確認", Path("output/test.json"))
        self.app.suggestion = proposal
        self.assertEqual(self.app.active_suggestion(), proposal)
        self.app.store.spreadsheet_id = "z" * 30
        self.assertEqual(self.app.active_suggestion(), Suggestion())
        self.app.suggestion = Suggestion(None, proposal.ranges)
        self.assertEqual(self.app.active_suggestion().ranges, proposal.ranges)

    def test_failed_box_is_retried_only_on_request(self):
        box = CellRange("名簿", 1, 1, 20, 10)
        self.app.grid = mock.Mock()
        self.app.grid.visible_range.return_value = box
        self.app.store = SelectionStore()
        self.app.store.reset(SID, ["名簿"])
        self.app.on_focus_cell("名簿", 1, 1, None)
        self.assertIn("未取得", self.app.detail_text.set.call_args.args[0])
        self.app._box_loaded(SID, box, None, TimeoutError("private-canary"))
        self.assertEqual(self.app.load_failure_reason, "connection")
        self.assertIn("読み込み失敗", self.app.detail_text.set.call_args.args[0])
        self.app.worker.submit.assert_not_called()
        self.app.retry()
        self.assertEqual(self.app.load_failure_reason, "connection")
        self.assertEqual(self.app.loading_box, box)
        self.assertIn("読み込み中", self.app.detail_text.set.call_args.args[0])
        self.app.refresh_selection = self.app.refresh_detail
        self.app._fetch_view = mock.Mock()
        self.app.worker.submit.call_args.args[1]([], None)
        self.assertIn("空欄", self.app.detail_text.set.call_args.args[0])
        self.assertIsNone(self.app.failed_box)
        self.assertIsNone(self.app.load_failure_reason)

    def test_detail_follows_selection_and_mask(self):
        self.app.store = SelectionStore()
        self.app.store.reset(SID, ["名簿"])
        item = string("名簿", "A1", "例")
        self.app.store.update(CellRange("名簿", 1, 1, 1, 1), [item])
        self.app.on_focus_cell("名簿", 1, 1, item)
        self.app.store.set_selected([("名簿", 1, 1)], True)
        self.app.refresh_detail()
        self.assertIn("元の値で保存", self.app.detail_text.set.call_args.args[0])
        self.app.store.apply_groups({("名簿", 1, 1): "標準"})
        self.app.refresh_detail()
        self.assertIn("仮名で保存", self.app.detail_text.set.call_args.args[0])
        self.assertNotIn("保存値:", self.app.detail_text.set.call_args.args[0])

    def test_return_to_loaded_id_invalidates_pending_list(self):
        self.app.on_id_submit()
        callback = self.app.worker.submit.call_args.args[1]
        self.app.id_text.get.return_value = SID
        self.app.on_id_submit()
        self.app.id_text.get.reset_mock()
        callback([], None)
        self.app.id_text.get.assert_not_called()
        self.app.store.reset.assert_not_called()
        self.app.worker.submit.assert_called_once()

    def test_failed_switch_restores_loaded_id(self):
        self.app.on_id_submit()
        self.app.worker.submit.call_args.args[1](None, RuntimeError())
        self.assertEqual(self.app.load_failure_reason, "internal")
        self.app.id_text.set.assert_called_with(SID)
        self.app.store.reset.assert_not_called()

    def test_mismatched_id_prevents_save(self):
        self.app.store.count = 1
        self.app.status = mock.Mock()
        self.app.save()
        self.app.status.set.assert_called_once()

    def test_limited_share_fails_closed_without_pseudonyms(self):
        app = CellReview.__new__(CellReview)
        app.store = SelectionStore()
        app.store.reset(SID, ["名簿"])
        app.store.update(CellRange("名簿", 1, 1, 1, 1), [string("名簿", "A1", "値")])
        app.store.set_selected([("名簿", 1, 1)], True)
        app.id_text = mock.Mock()
        app.id_text.get.return_value = SID
        app.status = mock.Mock()
        app.share = True
        app.mask_sheet_names = True
        app.pseudonyms = None
        app.pseudonyms_factory = None
        app.sheets = [SheetInfo("名簿", 10, 5, id=1)]
        app.release = None
        app.confirm_values = mock.Mock()
        app.confirm_release = mock.Mock()
        app.save()
        app.confirm_values.assert_not_called()
        app.confirm_release.assert_not_called()
        self.assertIsNone(app.release)
        self.assertIn("仮名設定", app.status.set.call_args.args[0])

    def _sheet_name_choice_app(self, *, mask_sheet_names):
        app = CellReview.__new__(CellReview)
        app.store = SelectionStore()
        app.store.reset(SID, ["名簿"], sheet_ids={"名簿": 7})
        app.store.update(CellRange("名簿", 1, 1, 1, 1), [string("名簿", "A1", "合成値")])
        app.store.set_selected([("名簿", 1, 1)], True)
        app.store.apply_groups({("名簿", 1, 1): "共通"})
        app.id_text = mock.Mock()
        app.id_text.get.return_value = SID
        app.status = mock.Mock()
        app.root = mock.Mock()
        app._cancel_timers = mock.Mock()
        app.share = True
        app.sheet_name_choice = True
        app.mask_sheet_names = mask_sheet_names
        app.pseudonyms = Pseudonyms(b"synthetic-sheet-name-key")
        app.pseudonyms_factory = None
        app.sheets = [SheetInfo("名簿", 10, 5, id=7)]
        app.release = None
        app.saves, app.saved_keys = [], frozenset()
        app.confirm_release = mock.Mock()
        return app

    def _decide(self, app, action, *, include=False):
        def confirm(_candidates):
            app._include_sheet_names = include
            return action
        return confirm

    def test_sheet_name_choice_is_one_time_and_independent_of_value_masking(self):
        for mask_sheet_names in (False, True):
            with self.subTest(mask_sheet_names=mask_sheet_names):
                app = self._sheet_name_choice_app(mask_sheet_names=mask_sheet_names)
                # Including the tab name this time shares the real name, with the tab ID,
                # while the cell value stays pseudonymized.
                app.confirm_values = self._decide(app, "share", include=True)
                app.save()
                payload = app.confirm_release.call_args.args[0]
                self.assertEqual(payload["cells"][0]["sheet"], "名簿")
                self.assertEqual(payload["cells"][0]["sheet_id"], 7)
                self.assertTrue(payload["cells"][0]["masked"])
                self.assertNotEqual(payload["cells"][0]["value"], "合成値")
                # Not persisted: the next save defaults back to pseudonym plus tab ID,
                # and the real name appears nowhere in the shared payload.
                app.confirm_release.reset_mock()
                app.confirm_values = self._decide(app, "share")
                app.save()
                payload = app.confirm_release.call_args.args[0]
                self.assertNotEqual(payload["cells"][0]["sheet"], "名簿")
                self.assertEqual(payload["cells"][0]["sheet_id"], 7)
                self.assertTrue(payload["cells"][0]["masked"])
                self.assertNotIn("名簿", json.dumps(payload, ensure_ascii=False))
                # Declining (見送り) releases nothing, even with the choice switched on.
                app.confirm_release.reset_mock()
                app.confirm_values = self._decide(app, False, include=True)
                app.save()
                app.confirm_release.assert_not_called()
                self.assertIsNone(app.release)
                # The private save keeps the legacy payload, unaffected by the choice.
                app.confirm_values = self._decide(app, "private", include=True)
                with mock.patch.object(cell_exports, "save_private",
                                        return_value=Path("synthetic-private.json")) as save_private, \
                        mock.patch.object(messagebox, "showinfo"):
                    app.save()
                private_payload = save_private.call_args.args[0]
                if mask_sheet_names:
                    self.assertNotIn("名簿", json.dumps(private_payload, ensure_ascii=False))
                else:
                    self.assertEqual(private_payload["cells"][0]["sheet"], "名簿")
                    self.assertEqual(private_payload["cells"][0]["sheet_id"], 7)

    def test_confirm_release_uses_confirmed_selected_keys_snapshot(self):
        app = CellReview.__new__(CellReview)
        app.store = SelectionStore()
        app.store.reset(SID, ["名簿"])
        app.sheets = [SheetInfo("名簿", 10, 5, id=1)]
        app.share = True
        app.project = SimpleNamespace(name="synthetic-project")
        app.suggestion = Suggestion(spreadsheet_id=SID, project=app.project)
        app.status = mock.Mock()
        app.root = mock.Mock()
        app.commit_feedback = mock.Mock(return_value=True)
        app.confirm_denials = mock.Mock(return_value=True)
        app._cancel_timers = mock.Mock()
        key = ("名簿", 1, 1)
        app.pending_denials = {key}
        payload = {"spreadsheet_id": SID, "cells": [
            {"sheet": "名簿", "cell": "A1", "source": "input", "value_type": "string",
             "value": "ok", "display_value": "ok"},
        ]}
        # Even if store selection shrinks after confirmation, the confirmed snapshot governs denials.
        app.confirm_release(payload, selected_keys=frozenset({(key, None)}))
        self.assertEqual(app.confirmed_denials, set())
        app.confirm_denials.assert_not_called()
        app.root.destroy.assert_called_once()


class CellInteractionTest(unittest.TestCase):
    """Real handlers and Tcl variables. Replace device drawing and network only."""

    def setUp(self):
        app = self.app = object.__new__(CellReview)
        app.root, app.store = mock.Mock(), SelectionStore()
        app.store.reset(SID, ["S"])
        app.current = SheetInfo("S", 300, 4)
        app.sheets = [app.current]
        app._batch_token, app._batch_job = 0, None
        app._selection_job = None
        app._undo_stack, app._redo_stack = [], []
        app.saves, app.saved_keys = [], frozenset()
        app.detail_key = app.loading_box = app.failed_box = None
        app.view_timer = app.submit_timer = None
        app.target_label, app.share, app.release = "共有対象", True, None
        app.project, app.book_title = Path("projects/demo"), "合成表"
        app.suggestion = Suggestion(SID, project=app.project)
        tcl = tk.Tcl()
        app.id_text, app.group = tk.StringVar(tcl, SID), tk.StringVar(tcl, "受講者")
        app.status, app.detail_text, app.range_text = (tk.StringVar(tcl) for _ in range(3))
        app.refresh_selection = mock.Mock()
        grid = app.grid = object.__new__(GridView)
        grid.sheet, grid.n_rows, grid.n_cols = app.current, 300, 4
        grid.on_focus, grid.get_cell, grid.on_target = app.on_focus_cell, app.store.get, app.range_text.set
        grid.default_cell_w, grid.cell_h, grid.head_h = 120, 20, 20
        grid._widths, grid._shift_anchor, grid.focus_pos = {}, None, (1, 1)
        grid._resize = grid._header_anchor = None
        grid.cols, grid.rows, grid.body = mock.Mock(), mock.Mock(), mock.Mock()
        grid.body.canvasx = grid.cols.canvasx = grid.body.canvasy = grid.rows.canvasy = float
        grid._view = lambda: (0, 0, 400, 300)
        grid._schedule = grid.refresh = mock.Mock()
        grid._layout_columns()
        app.range_text.trace_add("write", app._target_changed)

    def test_deselect_cancels_pending_range_selection_before_late_cells_arrive(self):
        app, store = self.app, self.app.store
        initial, later = CellRange("S", 1, 1, 20, 4), CellRange("S", 21, 1, 40, 4)
        app.grid.winfo_exists = lambda: True
        app.grid.visible_range = lambda: None
        app.retry_button, app.retry_id = mock.Mock(), None
        for action, expected in (("range", []), ("sheet", []), ("all", []),
                                 ("cancel", ["A1"]), ("complete", [f"A{i}" for i in range(1, 41)])):
            with self.subTest(action=action):
                store.reset(SID, ["S"], epoch="epoch", sheet_ids={"S": 8})
                store.update(initial, [number("S", "A1", 1)])
                store.mark_loaded(initial)
                store.set_selected([("S", 1, 1)], True)
                app.read_epoch = app.loading_epoch = "epoch"
                app.fetching, app.loading_box = True, later
                app.range_text.set("A1:A40")
                app.select_range_input()
                self.assertIsNotNone(app._batch_job)
                if action == "range":
                    app.select_range_input(select=False)
                elif action == "sheet":
                    app.clear_current_sheet()
                elif action == "all":
                    app.clear_all()
                elif action == "cancel":
                    app.cancel_batch_load()
                if action != "complete":
                    self.assertIsNone(app._batch_job)
                app._box_loaded(SID, later, [number("S", "A21", 2)], None, epoch="epoch")
                self.assertEqual([c.cell for c in store.selected_candidates()], expected)
                self.assertTrue(store.is_loaded("S", 21, 1))

    def test_switch_during_large_confirm_never_starts_old_batch(self):
        app = self.app
        app.current = SheetInfo("S", 1000, 30)
        app.sheets = [app.current]
        app.fetching = True

        def switch(*_args, **_kwargs):
            app.store.spreadsheet_id = "Y" * 30
            return True

        app.range_text.set("A1:AD1000")
        with mock.patch.object(messagebox, "askokcancel", side_effect=switch) as ask:
            app.select_range_input()
        ask.assert_called_once()
        self.assertIsNone(app._batch_job)
        self.assertFalse(app.store.count)

    def select_sample(self, address="A1"):
        app = self.app
        box = CellRange("S", 1, 1, 20, 4)
        app.store.update(box, [string("S", "A1", "sample"), number("S", "A2", 20)])
        app.store.mark_loaded(box)
        app.range_text.set(address)
        app.select_range_input()

    def test_reprompt_without_reconfirmation_and_track_unsaved_mask(self):
        app = self.app
        app.share, app.project = False, None
        self.select_sample()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old, saved = folder / "used.json", folder / "new.json"
        old.write_bytes(b"retained")
        with (mock.patch.object(app, "confirm_values", return_value=True) as confirm,
              mock.patch.object(app, "choose_destination", side_effect=[old, saved]),
              mock.patch.object(messagebox, "askokcancel", return_value=True),
              mock.patch.object(review_cells, "CommandDialog") as dialog):
            app.save()
        confirm.assert_called_once()
        self.assertEqual(old.read_bytes(), b"retained")
        self.assertEqual(json.loads(saved.read_bytes()), app.store.payload())
        self.assertIn("structure-new.json", dialog.call_args.args[-1])
        key, added = ("S", 1, 1), ("S", 2, 1)
        self.assertEqual(app.saves, [(SID, frozenset({key}))])
        app.store.set_selected([added], True)
        self.assertEqual(app.store.selected_keys() - app.saved_keys, {(added, None)})
        app.store.set_selected([key, added], False)
        app.store.set_selected([key], True)
        app.store.apply_groups({key: "生徒"})
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app.on_close()
        self.assertEqual(app.unsaved_at_close, 1)

    def test_file_and_share_stop_when_selection_changes_during_confirm(self):
        app = self.app
        project = app.project
        saved = Path(self.enterContext(tempfile.TemporaryDirectory())) / "r.json"

        def confirm(candidates):
            app.store.set_selected([("S", 2, 1)], False)
            self.assertEqual([c.cell for c in candidates], ["A1", "A2"])
            return "share" if app.share else True

        for share in (False, True):
            app.share, app.project = share, project if share else None
            self.select_sample("A1:A2")
            with (self.subTest(share=share), mock.patch.object(app, "confirm_values", confirm),
                  mock.patch.object(app, "choose_destination", return_value=saved),
                  mock.patch.object(review_cells, "CommandDialog")):
                app.save()
                self.assertIsNone(app.release)
                self.assertFalse(saved.exists())
                self.assertEqual(app.store.count, 1)
                self.assertEqual(app.saves, [])
                self.assertIn("変わりました", app.status.get())

    def test_blank_only_selection_can_reach_share_confirmation(self):
        self.select_sample("C1")
        with mock.patch.object(self.app, "confirm_values", return_value="share"):
            self.app.save()
        self.assertEqual(self.app.release[0]["cells"][0]["value_type"], "blank")
        self.assertIsNone(self.app.release[0]["cells"][0]["value"])
        self.assertEqual(self.app.release[0]["cells"][0]["display_value"], "")

    def test_exclude_blanks_only_in_target_and_undo(self):
        self.select_sample("A1:C2")
        self.assertEqual(self.app.store.count, 6)
        self.app.range_text.set("A1:C1")
        self.app.select_range_input(select=False, blanks_only=True)
        self.assertEqual({c.cell for c in self.app.store.selected_candidates()}, {"A1", "A2", "B2", "C2"})
        self.app.undo()
        self.assertEqual(self.app.store.count, 6)

    def test_denial_cancel_and_subsequent_selection(self):
        app = self.app
        self.select_sample()
        app.pending_denials = {("S", 1, 1), ("S", 2, 1)}
        with mock.patch.object(app, "confirm_denials", side_effect=[False, True]) as confirm:
            app.confirm_release(app.store.payload())
            self.assertIsNone(app.release)
            app.confirm_release(app.store.payload())
            confirm.assert_called_with({("S", 2, 1)})
        self.assertEqual(app.confirmed_denials, {("S", 2, 1)})

    def test_decline_and_private_save_never_release_or_choose_a_project_path(self):
        app = self.app
        self.select_sample()
        private = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (mock.patch.object(app, "confirm_values", side_effect=[False, "private"]),
              mock.patch.object(cell_exports.access, "home", return_value=private),
              mock.patch.object(app, "choose_destination") as choose,
              mock.patch.object(messagebox, "showinfo")):
            app.share = False
            app.save()
            self.assertEqual(list(private.iterdir()), [])
            app.root.destroy.assert_not_called()
            app.share = True
            app.save()
        choose.assert_not_called()
        app.root.destroy.assert_called_once()
        self.assertIsNone(app.release)
        saved, = private.rglob("*.json")
        self.assertEqual(saved.parent, private / "private")
        self.assertEqual(json.loads(saved.read_bytes()), app.store.payload())

    def test_share_confirmation_is_explicit_and_locks_the_suggested_book(self):
        app = self.app
        self.select_sample()
        payload = app.store.payload()
        blank_payload = dict(payload, cells=[{"sheet": "名簿", "cell": "A2", "source": "blank",
                                              "value_type": "blank", "value": None, "display_value": ""}])
        for invalid in (dict(payload, cells=[]),
                        dict(payload, spreadsheet_id="Z" * 24)):
            app.confirm_release(invalid)
            self.assertIsNone(app.release)
            app.root.destroy.assert_not_called()
        app.confirm_release(payload)
        app.root.destroy.assert_called_once()
        self.assertEqual(app.release, (payload, None))

        app.root.destroy.reset_mock()
        app.release = None
        app.confirm_release(blank_payload)
        self.assertEqual(app.release, (blank_payload, None))

        existing = Path(self.enterContext(tempfile.TemporaryDirectory())) / "taken.json"
        existing.write_bytes(b"{}")
        app.release = None
        app.root.destroy.reset_mock()
        app.suggestion = Suggestion(SID, save_as=existing, project=app.project)
        with mock.patch.object(messagebox, "askyesno", side_effect=[False, True]) as confirm:
            app.confirm_release(payload)
            confirm.assert_called_once()
            app.root.destroy.assert_not_called()
            self.assertIsNone(app.release)
            app.confirm_release(payload)
        app.root.destroy.assert_called_once()
        self.assertEqual(app.release, (payload, None))

    def test_delta_undo_does_not_resurrect_changed_cells_and_stays_o_changed(self):
        store = SelectionStore()
        store.reset(SID, ["大表"])
        area = CellRange("大表", 1, 1, 100, 30)
        cands = [
            Candidate("大表", f"{column_label(c)}{r}", "literal", "number", r * 100 + c, str(r * 100 + c))
            for r in range(1, 101) for c in range(1, 31)
        ]
        store.update(area, cands)
        store.mark_loaded(area)
        # Select all 3,000 cells, then toggle a single cell inside a delta transaction.
        store.set_selected(store.selectable_keys_in(area), True)
        self.assertEqual(store.count, 3000)
        store.begin_change()
        store.set_selected([("大表", 1, 1)], False)
        delta = store.end_change()
        self.assertEqual(len(delta), 1)
        # Undo restores (1, 1), and a second toggle + background change must not resurrect a stale value.
        store.apply_delta(delta)
        self.assertTrue(store.is_selected(("大表", 1, 1)))
        store.begin_change()
        store.set_selected([("大表", 1, 1), ("大表", 1, 2)], False)
        delta2 = store.end_change()
        # Simulate background reload changing (1, 1) while (1, 2) stays identical.
        changed = Candidate("大表", "A1", "literal", "number", 999999, "999999")
        unchanged = Candidate("大表", "B1", "literal", "number", 102, "102")
        store.update(CellRange("大表", 1, 1, 1, 2), [changed, unchanged])
        store.apply_delta(delta2)
        self.assertFalse(store.is_selected(("大表", 1, 1)))
        self.assertTrue(store.is_selected(("大表", 1, 2)))
        # Verify MAX_UNDO_ENTRIES cap evicts older large deltas.
        stack = []
        for row in (1, 2):
            self.app._push_delta(stack, {("大表", row, i): (False, None, None) for i in range(1, 30_001)})
        self.assertEqual(len(stack), 1)
        self.assertIn(("大表", 2, 1), stack[0])

    def test_blank_exclusion_keeps_empty_string_and_formatted_blank(self):
        store = SelectionStore()
        store.reset(SID, ["名簿"])
        box = CellRange("名簿", 1, 1, 1, 4)
        cands = [
            Candidate("名簿", "A1", "literal", "string", "ok", "ok"),
            Candidate("名簿", "B1", "formula", "string", "", ""),
            Candidate("名簿", "C1", "empty", "blank", None, ""),
            Candidate("名簿", "D1", "empty", "blank", None, "—"),
        ]
        store.update(box, cands)
        store.mark_loaded(box)
        self.assertIsNotNone(store.get("名簿", 1, 1))
        self.assertIsNotNone(store.get("名簿", 1, 2))
        self.assertIsNone(store.get("名簿", 1, 3))
        self.assertIsNotNone(store.get("名簿", 1, 4))
        store.set_selected([("名簿", 1, 1), ("名簿", 1, 2), ("名簿", 1, 3), ("名簿", 1, 4)], True)
        exported = store.payload()["cells"]
        self.assertEqual([(c["cell"], c["value"]) for c in exported], [("A1", "ok"), ("B1", "")])

    def test_header_masking_preserves_a1_c269_even_with_more_rows(self):
        app = self.app
        for rows in (269, 300):
            with self.subTest(rows=rows):
                store, grid = app.store, app.grid
                store.reset(SID, ["S"])
                box = CellRange("S", 1, 1, 300, 4)
                store.update(box, [string("S", f"{c}{r}", f"{c}-private-{r}") for r in range(1, rows + 1)
                                   for c in "ABC"])
                store.mark_loaded(box)
                app.range_text.set("A1:C269")
                app.goto_range_input()
                self.assertEqual(store.count, 0)
                app.select_range_input()
                self.assertEqual(store.count, 807)
                grid._column_press(SimpleNamespace(x=20))
                self.assertEqual(grid.targets, (CellRange("S", 1, 1, 300, 1),))
                app.change_mask()
                self.assertEqual((store.count, store.masked_count), (807, 269))
                app.undo()
                self.assertEqual((store.count, store.masked_count), (807, 0))
                app.redo()
                before = store.selected_keys()
                grid._column_press(SimpleNamespace(x=260, state=1))
                self.assertEqual(app.range_text.get(), "A:C")
                grid._row_click(SimpleNamespace(y=45, state=1))
                self.assertEqual(app.range_text.get(), "3")
                grid._row_click(SimpleNamespace(y=85, state=1))
                self.assertEqual(app.range_text.get(), "3:5")
                self.assertEqual(store.selected_keys(), before)
                app.range_text.set("1:2")
                app.goto_range_input()
                grid._shift_move(1, 1)
                grid._press(SimpleNamespace(x=8, y=8))
                grid._motion(SimpleNamespace(x=245, y=55))
                grid._release(None)
                self.assertEqual(app.range_text.get(), "A1:C3")
                self.assertEqual(store.selected_keys(), before)
                with mock.patch.object(review_cells, "ConfirmDialog") as dialog:
                    def accept():
                        return "share"
                    dialog.return_value.show.side_effect = accept
                    app.save()
                shown = dialog.call_args.args[1]
                payload, _ = app.release
                self.assertEqual([c["value"] for c in payload["cells"]], [c.value for c in shown])
                self.assertEqual({c["cell"] for c in payload["cells"]},
                                 {f"{c}{r}" for c in "ABC" for r in range(1, 270)})
                self.assertNotIn("A-private-", json.dumps(payload))
                self.assertEqual(payload["cells"][1]["value"], "B-private-1")
                self.assertEqual(payload["cells"][-1]["value"], "C-private-269")
                app.release = None

    def test_overlapping_ranges_and_second_add_cannot_commit_an_old_batch(self):
        app = self.app
        box = CellRange("S", 1, 1, 20, 4)
        app.store.update(box, [number("S", "A1", 1), number("S", "B1", 2)])
        app.store.mark_loaded(box)
        app.fetching = True  # another request is already in flight
        app.range_text.set("A1:A90")
        app.select_range_input()
        self.assertIsNotNone(app._batch_job)
        with mock.patch.object(review_cells, "ConfirmDialog") as dialog:
            app.save()
            dialog.assert_not_called()
        app.range_text.set("B1, B1:B2")
        app.select_range_input()
        self.assertIsNone(app._batch_job)
        self.assertEqual(app.store.selected_keys(), frozenset({(("S", 1, 2), None), (("S", 2, 2), None)}))

    def test_column_width_drag_boundaries_scroll_and_reset(self):
        grid = self.app.grid
        event = SimpleNamespace(x=240)
        grid._column_press(event)
        grid._column_motion(SimpleNamespace(x=293))
        grid._column_release(event)
        grid._column_press(SimpleNamespace(x=413))
        grid._column_motion(SimpleNamespace(x=383))
        grid._column_release(event)
        self.assertEqual(grid.body.configure.call_args.kwargs["scrollregion"], (0, 0, 503, 6000))
        for x, col in ((0, 1), (119, 1), (120, 2), (292, 2), (293, 3), (382, 3), (383, 4)):
            self.assertEqual(grid._pos(SimpleNamespace(x=x, y=5)), (1, col))
        self.assertIsNone(grid._pos(SimpleNamespace(x=503, y=5)))
        grid._view = lambda: (125, 0, 168, 60)
        self.assertEqual(grid.window(), (1, 3, 2, 2))
        grid._see(1, 3)
        grid.body.xview_moveto.assert_called_with((383 - 168) / 503)
        grid.goto(1, 3)
        grid.body.xview_moveto.assert_called_with(293 / 503)
        grid._column_double_click(SimpleNamespace(x=293))
        self.assertEqual(grid.body.configure.call_args.kwargs["scrollregion"], (0, 0, 450, 6000))
        self.assertEqual(grid._pos(SimpleNamespace(x=330, y=5)), (1, 4))

    def test_direct_project_save_uses_project_labels_not_per_file_numbers(self):
        app, key = self.app, bytes(range(32))
        app.share, app.project, app.pseudonyms = False, None, None
        app.pseudonyms_factory = lambda: Pseudonyms(key)
        box = CellRange("S", 1, 1, 2, 1)
        app.store.update(box, [string("S", "A1", "乙"), string("S", "A2", "甲")])
        app.store.set_selected([("S", 1, 1), ("S", 2, 1)], True)
        app.store.apply_groups({("S", 1, 1): "生徒", ("S", 2, 1): "生徒"})
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "reviewed.json"
            with mock.patch.object(CellReview, "confirm_values", return_value=True), \
                 mock.patch.object(CellReview, "choose_destination", return_value=str(destination)), \
                 mock.patch.object(review_cells, "CommandDialog"):
                app.save()
            saved = [c["value"] for c in json.loads(destination.read_text(encoding="utf-8"))["cells"]]
        self.assertEqual(saved, [f"〈{Pseudonyms(key).cell_value('生徒', 'string', v)}〉" for v in ("乙", "甲")])

    def test_direct_launch_passes_project_pseudonyms_only_with_a_project(self):
        for project in (None, Path("projects/demo")):
            suggestion = Suggestion(project=project)
            with self.subTest(project=project), mock.patch.object(review_cells, "suggestion_from_args", return_value=suggestion), \
                    mock.patch.object(tk, "Tk"), mock.patch.object(review_cells, "CellReview") as review, \
                    mock.patch.object(cell_exports, "project_pseudonyms", return_value="names") as names:
                main([])
                factory = review.call_args.kwargs["pseudonyms_factory"]
                if project is None:
                    self.assertIsNone(factory)
                else:
                    self.assertEqual(factory(), "names")
                    names.assert_called_once_with(project)


class ScreenTest(unittest.TestCase):
    """Drives the real Tk screen with synthetic data; skipped where no display is available."""

    @classmethod
    def setUpClass(cls):
        # Starting Tk is slow, so one root is shared and each test builds a fresh screen on it.
        cls.shared_root = tk_root()
        cls.saved_delay = CellReview.fetch_delay
        CellReview.fetch_delay = 0

    @classmethod
    def tearDownClass(cls):
        CellReview.fetch_delay = cls.saved_delay
        cls.shared_root.destroy()

    def setUp(self):
        self.root = self.shared_root
        for child in self.root.winfo_children():
            child.destroy()
        self.root.update()
        self.log = []
        self.sheets = [SheetInfo("名簿", 100, 26), SheetInfo("評価", 30, 5)]
        self.app = CellReview(self.root, client_factory=lambda: fake_client(self.sheets, self.log), worker=ImmediateWorker())
        self.settle()

    def settle(self):
        """Let idle redraws and the (zero-delay) read of the cells in view run."""
        pump(self.root, rounds=3)

    def load(self):
        self.app.id_text.set(f"https://docs.google.com/spreadsheets/d/{SID}/edit")
        self.app.on_id_submit()
        self.settle()

    def at(self, row, col):
        """Mouse event on a cell, for a view scrolled to the top left."""
        grid = self.app.grid
        return SimpleNamespace(x=grid._edges[col - 1] + 5, y=(row - 1) * grid.cell_h + 5)

    def add_cell(self, row, col):
        grid = self.app.grid
        grid._press(self.at(row, col))
        grid._release(self.at(row, col))
        self.app.add_button.invoke()

    def requested(self):
        return [params["ranges"] for _id, params in self.log if "ranges" in params]

    def test_shift_arrows_and_move_only_change_the_target(self):
        self.load()
        grid = self.app.grid
        grid._shift_move(0, 1)
        grid._shift_move(1, 0)
        self.assertEqual(grid.targets, (CellRange("名簿", 1, 1, 2, 2),))
        grid._shift_move(-1, 0)
        self.assertEqual(self.app.range_text.get(), "A1:B1")
        self.assertEqual(self.app.store.count, 0)
        self.app.add_button.invoke()
        self.app.range_text.set("D4")
        self.app.goto_range_input()
        self.assertEqual(grid.focus_pos, (4, 4))
        self.assertIn("D4", self.app.detail_text.get())
        grid._shift_move(0, 1)
        self.assertEqual(self.app.range_text.get(), "D4:E4")
        self.assertEqual(self.app.store.count, 2)

    def test_pasting_a_url_lists_sheets_and_reads_what_fits_in_the_window_without_further_input(self):
        self.load()
        self.assertEqual(self.app.id_text.get(), SID)
        self.assertEqual(self.app.sheet_list.size(), 2)
        self.assertEqual(self.app.current.title, "名簿")
        grid, store = self.app.grid, self.app.store
        first_row, last_row, first_col, last_col = grid.window()
        self.assertEqual((first_row, first_col), (1, 1))
        for row, col in ((first_row, first_col), (last_row, last_col)):
            self.assertTrue(store.is_loaded("名簿", row, col))
        self.assertEqual(len(self.requested()), 1)                    # one request covers the whole window
        self.assertTrue(self.requested()[0].startswith("'名簿'!A1:"))
        self.assertEqual(self.app.viewport_text.get(), f"表示 {grid.visible_range().cells_a1}")

    def test_range_draft_is_independent_of_viewport_scrolling(self):
        self.load()
        self.app.range_text.set("'名簿'!A1:B2, broken")
        self.app.on_view(CellRange("名簿", 20, 1, 40, 8))
        self.assertEqual(self.app.range_text.get(), "'名簿'!A1:B2, broken")
        self.assertEqual(self.app.viewport_text.get(), "表示 A20:H40")

    def test_canvas_distinguishes_failed_unread_blank_and_value(self):
        self.load()
        grid = self.app.grid
        self.app.failed_box = CellRange("名簿", 1, 3, 1, 3)
        with mock.patch.object(grid, "get_cell", side_effect=lambda s, r, c:
                          self.app.store.get(s, r, c) if c == 1 else None), \
                mock.patch.object(grid, "is_loaded", side_effect=lambda s, r, c: c <= 2):
            grid.refresh()
            texts = {grid.body.itemcget(i, "text") for i in grid.body.find_withtag("cell")
                     if grid.body.type(i) == "text"}
            self.assertTrue({"空欄", "取得失敗", "未取得"}.issubset(texts))
            self.assertIn(self.app.store.get("名簿", 1, 1).display_value, texts)
            if __name__ == "__main__" and os.name == "nt":
                from tk_screenshot import capture_tk_window
                self.root.title("spsheet-test-cell-states")
                capture_tk_window(self.root, "cell-states.png")

    def test_hover_does_not_move_the_focused_cell_used_by_space(self):
        self.load()
        grid = self.app.grid
        grid._set_focus((1, 1))
        grid._hover(self.at(1, 2))
        self.assertEqual(grid.focus_pos, (1, 1))
        self.assertEqual(grid.hover_pos, (1, 2))
        self.assertEqual(self.app.detail_key, ("名簿", 1, 1))
        grid._move(0, 0)
        self.assertEqual(self.app.store.count, 0)
        self.app.add_button.invoke()
        self.assertTrue(self.app.store.is_selected(("名簿", 1, 1)))
        self.assertFalse(self.app.store.is_selected(("名簿", 1, 2)))
        grid._leave()
        self.assertIsNone(grid.hover_pos)

    def test_scrolling_reads_the_cells_that_come_into_view_and_only_those(self):
        self.load()
        grid, store = self.app.grid, self.app.store
        before = len(self.requested())
        grid.goto(60, 1)
        self.settle()
        first_row, last_row, first_col, last_col = grid.window()
        self.assertLessEqual(abs(first_row - 60), 1)
        self.assertTrue(store.is_loaded("名簿", first_row, 1) and store.is_loaded("名簿", last_row, last_col))
        self.assertEqual(store.get("名簿", first_row, 1).value, f"サンプル{first_row}")
        self.assertEqual(len(self.requested()) - before, 1)
        self.assertNotIn("A1:", self.requested()[-1])                  # the top of the sheet is not read again

    def test_wheel_and_keys_move_the_view_and_the_focus(self):
        self.load()
        grid = self.app.grid
        grid._wheel(SimpleNamespace(delta=-120), False)                 # one notch down
        self.settle()
        self.assertEqual(grid.window()[0], 4)
        grid._wheel(SimpleNamespace(delta=120), False)
        self.settle()
        self.assertEqual(grid.window()[0], 1)
        grid.focus_pos = (grid.window()[1], 1)
        grid._move(1, 0)                                                # arrow down at the last visible row
        self.settle()
        # The next row may be partially visible. The focused row must fit in full.
        _, visible_top, _, height = grid._view()
        self.assertLessEqual(grid.focus_pos[0] * grid.cell_h, visible_top + height)
        self.assertGreater((grid.focus_pos[0] - 1) * grid.cell_h, visible_top)
        self.assertGreater(grid.window()[0], 1)
        top = grid.window()[0]
        grid._page(1, 0)
        self.settle()
        self.assertGreater(grid.window()[0], top)
        self.assertTrue(self.app.store.is_loaded("名簿", *grid.focus_pos[:1], 1))

    def test_typing_a_cell_moves_the_view_there(self):
        self.load()
        self.app.range_text.set("D25")
        self.app.goto_range_input()
        self.settle()
        first_row, _last_row, first_col, _last_col = self.app.grid.window()
        self.assertEqual((first_row, first_col), (25, 4))
        self.app.range_text.set("zz")
        self.app.goto_range_input()
        self.assertIn("超えています", self.app.status.get())
        self.app.range_text.set("1A??")
        self.app.goto_range_input()
        self.assertIn("A1形式", self.app.status.get())

    def test_a1_range_input_selects_deselects_and_loads_unread_ranges(self):
        self.load()
        # Multi-range input including unread rows (row 60..62) and another sheet
        self.app.range_text.set("A1:B2, A60:B61, '評価'!A1:B2")
        self.app.goto_range_input()
        self.assertEqual(self.app.store.count, 0)
        self.app.add_button.invoke()
        self.settle()
        # A1:B2 (4 cells) + A60:B61 (4 cells) + 評価!A1:B2 (4 cells) = 12 selectable cells
        self.assertEqual(self.app.store.count, 12)
        self.assertTrue(self.app.store.is_selected(("名簿", 61, 2)))
        self.assertTrue(self.app.store.is_selected(("評価", 2, 1)))
        # Deselect one range via input
        self.app.range_text.set("A60:B61")
        self.app.select_range_input(select=False)
        self.assertEqual(self.app.store.count, 8)
        self.assertFalse(self.app.store.is_selected(("名簿", 61, 2)))

    def test_large_range_includes_blanks_across_reads_and_undoes_as_one(self):
        self.sheets[0] = SheetInfo("名簿", 200, 26)
        self.load()
        self.app.range_text.set("A1:Z200")
        self.app.select_range_input()
        wait_until(self.root, lambda: self.app._selection_job is None)
        reads = [parse_range(p["ranges"], max_cells=None) for _, p in self.log if "ranges" in p]
        self.assertGreater(len(reads), 1)
        self.assertTrue(all(r.size <= MAX_FETCH_CELLS for r in reads))
        self.assertEqual(self.app.store.count, 5200)
        self.assertTrue(self.app.store.is_selected(("名簿", 200, 26)))
        self.app.undo()
        self.assertEqual(self.app.store.count, 0)

    def test_cancel_during_large_add_rolls_back_every_selection_chunk(self):
        self.load()
        sheet = SheetInfo("名簿", 200, 26)
        self.app.sheets[0] = self.app.current = sheet
        self.app.grid.n_rows = 200
        area = CellRange("名簿", 1, 1, 200, 26)
        self.app.store.mark_loaded(area)
        self.app._add_ranges([area])
        self.assertEqual(self.app.store.count, 4992)
        self.assertIsNotNone(self.app._selection_job)
        self.app.cancel_batch_load()
        self.settle()
        self.assertEqual(self.app.store.count, 0)
        self.assertIsNone(self.app._selection_job)
        self.assertIsNone(self.app.store._pending_undo)
        self.assertEqual(self.app._undo_stack, [])

    def test_conditional_mask_applies_with_approve_and_keeps_nonmatching_cells_plain(self):
        area = parse_range("'名簿'!A2:A3")
        self.make_suggested(Suggestion(SID, (area,), mask_rules=((area, "氏名", "正規表現", "^サンプル2$"),)))
        self.app.approve_suggestion()
        wait_until(self.root, lambda: self.app._selection_job is None)
        self.assertEqual([c.value for c in self.app.store.selected_candidates()], ["〈仮名1〉", "サンプル3"])
        self.app.undo()
        self.assertEqual(self.app.store.count, 0)
        self.assertFalse(self.app.store.is_masked(("名簿", 2, 1)))

    def test_regex_mask_failure_rolls_back_pending_addition_and_masks(self):
        area = parse_range("'名簿'!A1:A2")
        self.make_suggested(Suggestion(SID, (area,), mask_rules=((area, "受講者", "正規表現", "^N"),)))
        pending = []
        self.app.worker = SimpleNamespace(submit=lambda work, done: pending.append((work, done)))
        self.app.approve_suggestion()
        self.assertEqual(self.app.store.count, 2)
        self.assertEqual(self.app.store.masked_count, 0)
        self.assertEqual(len(pending), 1)
        _work, done = pending.pop()
        done(None, ValueError("正規表現の照合を中止しました．検索する範囲または条件を絞ってください．"))
        self.assertEqual(self.app.store.count, 0)
        self.assertEqual(self.app.store.masked_count, 0)
        self.assertIn("元に戻しました", self.app.status.get())

    def test_select_whole_sheet_columns_rows_and_undo_redo(self):
        self.load()
        # All 150 cells are selected, including 87 blanks.
        self.app.select_sheet(1)
        self.settle()
        self.app.grid._corner_click()
        self.assertEqual(self.app.store.count, 0)
        self.app.add_button.invoke()
        self.settle()
        self.assertEqual(self.app.store.count, 150)
        self.app.select_range_input(select=False, blanks_only=True)
        self.assertEqual(self.app.store.count, 63)
        self.app.remove_button.invoke()
        self.assertEqual(self.app.store.count, 0)
        # Undo restores all 63 selected cells
        self.app.undo()
        self.assertEqual(self.app.store.count, 63)
        # Redo clears them again
        self.app.redo()
        self.assertEqual(self.app.store.count, 0)
        # Full column selection (col A across all 30 rows)
        self.app.grid._column_click(self.at(1, 1))
        self.app.add_button.invoke()
        self.assertEqual(self.app.store.count, 30)
        # Full row selection (row 1 across all 5 cols -> adds 4 more cells)
        self.app.grid._row_click(self.at(1, 1))
        self.app.add_button.invoke()
        self.assertEqual(self.app.store.count, 34)
        # Clear only current sheet while keeping another sheet's selections
        self.app.select_sheet(0)
        self.settle()
        self.add_cell(1, 1)
        self.assertEqual(self.app.store.count, 35)
        self.app.clear_current_sheet()
        self.assertEqual(self.app.store.count, 34)

    def test_approve_suggestion_applies_selection_and_masks_across_sheets_and_can_ignore(self):
        areas = (parse_range("'名簿'!A2:B4"), parse_range("'評価'!A2:B4"))
        groups = tuple((parse_range(f"'{a.sheet}'!A2:A4"), "生徒") for a in areas)
        self.make_suggested(Suggestion(SID, areas, groups=groups))
        # On launch, nothing is auto-selected.
        self.assertEqual(self.app.store.count, 0)
        self.app.approve_suggestion()
        self.settle()
        self.assertEqual(self.app.store.count, 12)
        self.assertEqual(self.app.store.masked_count, 6)
        self.assertEqual(len(self.app.store.counts_by_sheet()), 2)
        self.assertTrue(self.app.store.is_masked(("評価", 3, 1)))
        # Ignoring proposed masks clears only AI-proposed group masks and syncs with Undo/Redo.
        self.app.store.apply_groups({("名簿", 2, 1): "手動"})
        self.app.toggle_ignore_proposed_masks()
        self.assertTrue(self.app.ignore_proposed_masks)
        self.assertEqual(self.app.store.count, 12)
        self.assertEqual(self.app.store.masked_count, 1)
        self.assertEqual(self.app.store.group_for(("名簿", 2, 1)), "手動")
        self.app.undo()
        self.assertFalse(self.app.ignore_proposed_masks)
        self.assertEqual(self.app.store.masked_count, 6)
        self.app.redo()
        self.assertTrue(self.app.ignore_proposed_masks)
        self.assertEqual(self.app.store.masked_count, 1)
        self.app.undo()
        # Reversible with Undo
        self.app.undo()
        self.assertEqual(self.app.store.count, 0)
        self.assertEqual(self.app.store.masked_count, 0)
        # Adding while ignoring proposed masks keeps cells unmasked.
        self.app.toggle_ignore_proposed_masks()
        self.app.approve_suggestion()
        self.settle()
        self.assertEqual(self.app.store.count, 12)
        self.assertEqual(self.app.store.masked_count, 0)

    def test_ignore_only_removes_masks_applied_by_the_proposal(self):
        area = parse_range("'名簿'!A2:A4")
        for options in (dict(groups=((area, "生徒"),)),
                        dict(mask_rules=((area, "生徒", "部分一致", "サンプル"),)),
                        dict(mask_rules=((area, "生徒", "正規表現", "^サンプル"),))):
            with self.subTest(options=options):
                self.make_suggested(Suggestion(SID, (area,), **options))
                app = self.app
                first, second, third = [("名簿", row, 1) for row in range(2, 5)]
                app.store.apply_groups({first: "生徒"})
                app.approve_suggestion()
                wait_until(self.root, lambda: app._selection_job is None)
                self.assertEqual(app.store.masked_count, 3)
                before = app.store.payload()
                app._apply_mask({second: "生徒"}, False, [], False)
                self.assertEqual(app.store.payload(), before)
                app.undo()
                self.assertTrue(app.store.is_proposed_mask(second))
                app.redo()
                app.toggle_ignore_proposed_masks()
                self.assertEqual(app.store.count, 3)
                self.assertEqual(app.store.masked_metadata(),
                                 {first: ("生徒", "string"), second: ("生徒", "string")})
                self.assertFalse(app.store.is_masked(third))
                after = app.store.payload()
                self.assertEqual([c.get("masked", False) for c in after["cells"]], [True, True, False])
                app.undo()
                self.assertTrue(app.store.is_proposed_mask(third))
                app.redo()
                self.assertEqual(app.store.payload(), after)

    def test_approve_suggestion_prompts_when_existing_mask_conflicts(self):
        area = parse_range("'名簿'!A2:B3")
        self.make_suggested(Suggestion(SID, (area,), groups=((parse_range("'名簿'!A2:A3"), "生徒"),)))
        self.app.store.apply_groups({("名簿", 2, 1): "手動"})
        # Cancel leaves selection and masks unchanged.
        with mock.patch.object(messagebox, "askyesnocancel", return_value=None) as prompt:
            self.app.approve_suggestion()
        prompt.assert_called_once()
        self.assertEqual(self.app.store.count, 0)
        self.assertEqual(self.app.store.group_for(("名簿", 2, 1)), "手動")
        # No keeps existing manual mask while applying AI mask to unmasked cells.
        with mock.patch.object(messagebox, "askyesnocancel", return_value=False) as prompt:
            self.app.approve_suggestion()
        self.settle()
        prompt.assert_called_once()
        self.assertEqual(self.app.store.count, 4)
        self.assertEqual(self.app.store.group_for(("名簿", 2, 1)), "手動")
        self.assertEqual(self.app.store.group_for(("名簿", 3, 1)), "生徒")
        # Yes overwrites existing manual mask with AI-proposed group.
        with mock.patch.object(messagebox, "askyesnocancel", return_value=True) as prompt:
            self.app.approve_suggestion()
        self.settle()
        prompt.assert_called_once()
        self.assertEqual(self.app.store.group_for(("名簿", 2, 1)), "生徒")
        self.assertEqual(self.app.store.group_for(("名簿", 3, 1)), "生徒")

    def test_confirm_dialog_search_and_filter(self):
        self.load()
        self.app.store.pseudonyms = Pseudonyms(b"synthetic screenshot-only key")
        self.app.store.set_selected([("名簿", 1, 1), ("名簿", 2, 1), ("名簿", 2, 2)], True)
        self.app.store.apply_groups({("名簿", 2, 1): "生徒"})
        candidates = self.app.store.selected_candidates()
        originals = [self.app.store.get(*self.app.store.key(c)) for c in candidates]
        groups = dict(self.app.store.selected_keys())
        dialog = ConfirmDialog(self.root, candidates, 1, originals=originals, groups=groups, share=True)
        self.settle()
        self.assertEqual(dialog.table.cget("columns"), ("sheet", "cell", "value"))
        self.assertEqual(len(dialog.table.get_children()), 3)
        dialog.filter_mode.set("仮名化のみ")
        dialog._populate()
        self.assertEqual(len(dialog.table.get_children()), 1)
        dialog.filter_mode.set("元の値のみ")
        dialog._populate()
        self.assertEqual(len(dialog.table.get_children()), 2)
        dialog.filter_mode.set("元の文字列（重複なし）")
        dialog._populate()
        self.assertEqual(len(dialog.table.get_children()), 1)
        self.assertEqual(tree_row(dialog.table, dialog.table.get_children()[0])["value"], '"見出し1"')
        dialog.filter_mode.set("元の数値（重複なし）")
        dialog._populate()
        self.assertEqual(len(dialog.table.get_children()), 1)
        self.assertEqual(tree_row(dialog.table, dialog.table.get_children()[0])["value"], "20")
        dialog.filter_mode.set("すべて")
        dialog.filter_text.set("見出し1")
        self.assertEqual(len(dialog.table.get_children()), 1)
        if os.environ.get("SPSHEET_CAPTURE_TK") == "1" and os.name == "nt":
            from tk_screenshot import capture_tk_window
            dialog.filter_text.set("")
            dialog._populate()
            dialog.title("spsheet-test-cells-review")
            capture_tk_window(dialog, "cells-review.png")
        dialog._cancel()

    def test_bad_id_and_failures_are_reported_without_loading(self):
        self.app.id_text.set("not an id")
        self.app.on_id_submit()
        self.assertIn("形式", self.app.status.get())
        self.assertEqual(self.log, [])

    def test_ctrl_drag_and_toggle_change_only_operation_targets(self):
        self.load()
        grid = self.app.grid
        grid._press(self.at(1, 1))
        event = self.at(2, 2)
        event.state = 4
        grid._press(event)
        grid._motion(self.at(4, 4))
        grid._release(event)
        self.assertEqual(self.app.range_text.get(), "A1, B2:D4")
        middle = self.at(3, 3)
        middle.state = 4
        grid._press(middle)
        grid._release(middle)
        keys = proposal_keys(grid.targets)
        self.assertEqual(len(keys), 9)
        self.assertNotIn(("名簿", 3, 3), keys)
        grid._column_click(event)
        grid._row_click(middle)
        self.assertTrue(any(a.contains(("名簿", 90, 2)) for a in grid.targets))
        self.assertTrue(any(a.contains(("名簿", 3, 20)) for a in grid.targets))
        self.app.range_text.set("E5")
        shift = self.at(4, 4)
        shift.state = 1
        grid._press(shift)
        self.assertEqual(self.app.range_text.get(), "C3:D4")
        grid._release(shift)
        grid._clear_target(None)
        self.assertFalse(grid.targets)
        self.assertEqual(self.app.store.count, 0)

    def test_grid_and_header_gestures_do_not_decide_what_is_shared(self):
        self.load()
        grid = self.app.grid
        self.add_cell(2, 2)
        grid._press(self.at(2, 1))
        grid._motion(self.at(4, 2))
        self.assertEqual(self.app.range_text.get(), "A2:B4")
        grid._motion(self.at(3, 1))
        grid._release(self.at(3, 1))
        self.assertEqual(self.app.range_text.get(), "A2:A3")
        event = self.at(4, 2)
        event.state = 1
        grid._press(event)
        grid._release(event)
        self.assertEqual(self.app.range_text.get(), "A2:B4")
        grid._column_press(self.at(1, 1))
        self.assertEqual(self.app.range_text.get(), "A")
        self.assertEqual(self.app.store.selected_keys(), frozenset({(("名簿", 2, 2), None)}))
        self.app.select_sheet(1)
        self.settle()
        self.assertEqual(self.app.sheet_list.curselection(), (1,))
        self.assertEqual(self.app.range_text.get(), "A1")
        self.add_cell(1, 1)
        self.assertEqual(len(self.app.store.counts_by_sheet()), 2)
        self.assertIn("✓1", self.app.sheet_list.get(0))

    def test_mask_count_only_includes_selected_cells(self):
        self.load()
        app = self.app
        app.store.set_selected([("名簿", 2, 1), ("名簿", 2, 2), ("名簿", 3, 1)], True)
        app.group.set("受講者")
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            app.range_text.set("A")
            app.change_mask()
            self.assertEqual(app.store.masked_count, 2)
            app.range_text.set("2")
            app.change_mask(clear=True)
            self.assertEqual(app.store.masked_count, 1)
            self.assertEqual(app.store.group_for(("名簿", 3, 1)), "受講者")
            app.range_text.set("B2:B50")
            app.change_mask()
            self.assertEqual(app.store.masked_count, 2)
            app.change_mask(all_sheets=True, clear=True)
        self.assertEqual((app.store.count, app.store.masked_count), (3, 0))

    def test_duplicate_proposals_keep_the_selected_feedback_number(self):
        other = parse_range("'評価'!A2")
        area = parse_range("'名簿'!A2")
        self.make_suggested(Suggestion(SID, (other, area, area)))
        app = self.app
        app.range_choices.current(2)
        app.show_suggested(area)
        self.assertEqual(app.range_choices.current(), 2)
        app.select_suggested_range(area)
        self.settle()
        self.assertEqual(app.range_choices.current(), 2)
        self.assertEqual(app.store.count, 1)
        self.assertEqual(len(set(app.range_choices.cget("values"))), 3)

    def test_select_suggested_range_masks_only_that_range_and_respects_ignore(self):
        areas = (parse_range("'名簿'!A2:B4"), parse_range("'評価'!A2:B4"))
        groups = tuple((parse_range(f"'{a.sheet}'!A2:A4"), "生徒") for a in areas)
        self.make_suggested(Suggestion(SID, areas, groups=groups))
        app = self.app
        app.select_suggested_range(areas[0])
        self.settle()
        self.assertEqual(app.store.count, 6)
        self.assertEqual(app.store.masked_count, 3)
        self.assertFalse(app.store.is_masked(("評価", 2, 1)))
        self.assertIn("6/6", app.range_choices.get())
        self.assertEqual(app.grid.proposals, areas)
        app.toggle_ignore_proposed_masks()
        app.select_suggested_range(areas[1])
        self.settle()
        self.assertEqual(app.store.count, 12)
        self.assertEqual(app.store.masked_count, 0)

    def test_mask_before_selection_exclusion_and_undo(self):
        self.load()
        app = self.app
        key = ("名簿", 95, 1)
        app.range_text.set("A95:A96")
        app.group.set("氏名")
        self.assertEqual(app.mask_scope.get(), "added")
        app.change_mask()
        self.settle()
        self.assertFalse(app.store.is_masked(key))  # default added-only leaves unadded cells untouched
        app.mask_scope.set("whole")
        app.change_mask()
        self.settle()
        self.assertEqual(app.store.group_for(key), "氏名")
        self.assertEqual(app.store.selected_candidates(), [])
        app.undo()
        self.assertFalse(app.store.is_masked(key))
        app.redo()
        app.range_text.set("A95")
        app.select_range_input()
        self.assertEqual([c.value for c in app.store.selected_candidates()], ["〈仮名1〉"])
        app.clear_all()
        self.assertTrue(app.store.is_masked(key))
        self.assertEqual(app.store.aliases(), {})
        app.select_range_input()
        self.assertEqual([c["cell"] for c in app.store.payload()["cells"]], ["A95"])
        app.change_mask(clear=True)
        self.assertEqual([c.value for c in app.store.selected_candidates()], ["サンプル95"])

    def test_mask_existing_strings_then_add_header(self):
        self.load()
        self.add_cell(2, 1)
        self.add_cell(2, 2)
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            self.app.range_text.set("A2:A100")
            self.app.change_mask()
        self.add_cell(1, 1)
        self.assertEqual(self.app.store.masked_count, 1)
        self.assertIn("仮名化 1", self.app.count_text.get())
        with tempfile.TemporaryDirectory() as directory:
            destination = str(Path(directory) / "reviewed.json")
            with mock.patch.object(CellReview, "confirm_values", return_value=True) as confirm, \
                 mock.patch.object(CellReview, "choose_destination", return_value=destination), \
                 mock.patch.object(review_cells, "CommandDialog") as command_dialog:
                self.app.save()
            shown = confirm.call_args.args[0]
            self.assertEqual([c.value for c in shown], ["見出し1", "〈仮名1〉", 20])
            saved = json.loads(Path(destination).read_text(encoding="utf-8"))
            self.assertEqual(saved["spreadsheet_id"], SID)
            self.assertEqual([c["value"] for c in saved["cells"]], ["見出し1", "〈仮名1〉", 20])
            self.assertNotIn("サンプル2", json.dumps(saved, ensure_ascii=False))
            command_dialog.assert_called_once()

    def test_loading_another_spreadsheet_asks_before_discarding_choices(self):
        self.load()
        self.add_cell(1, 1)
        self.app.id_text.set("z" * 30)
        with mock.patch.object(messagebox, "askokcancel", return_value=False) as ask:
            self.app.on_id_submit()
        ask.assert_called_once()
        self.assertEqual(self.app.store.count, 1)
        self.assertEqual(self.app.store.spreadsheet_id, SID)

    def make_suggested(self, suggestion):
        for child in self.root.winfo_children():
            child.destroy()
        self.log.clear()
        self.app = CellReview(self.root, client_factory=lambda: fake_client(self.sheets, self.log),
                              worker=ImmediateWorker(), suggestion=suggestion)
        self.settle()

    def test_a_suggested_id_loads_by_itself_and_shows_the_first_range_but_selects_nothing(self):
        suggested = parse_range("'評価'!B2:C3")
        self.make_suggested(Suggestion(SID, (suggested, parse_range("'名簿'!A1:B2")), "点数を確認する"))
        app = self.app
        self.assertEqual(app.id_text.get(), SID)
        self.assertEqual(len(app.sheets), 2)                         # no button press needed
        self.assertEqual(app.current.title, "評価")                  # the first suggested range, not the first sheet
        first_row, _last_row, first_col, _last_col = app.grid.window()
        self.assertEqual(first_row, 2)                               # scrolled to it (a 5-column sheet cannot scroll sideways)
        self.assertLessEqual(first_col, 2)
        self.assertEqual(app.grid.highlight, suggested)              # and outlined
        self.assertEqual(app.store.count, 0)                         # no auto-selection
        self.assertEqual(app.sheet_list.curselection(), (1,))
        app.show_suggested(parse_range("'名簿'!A1:B2"))              # a suggestion button for another sheet
        self.settle()
        self.assertEqual((app.current.title, app.sheet_list.curselection()), ("名簿", (0,)))
        self.assertEqual(app.store.count, 0)
        app.show_suggested(parse_range("'無い'!A1:B2"))
        self.assertIn("ありません", app.status.get())
        self.assertEqual(app.current.title, "名簿")

    def test_a_suggestion_without_an_id_waits_for_the_person_to_paste_one(self):
        self.make_suggested(Suggestion(None, (parse_range("'名簿'!A1:B2"),), "確認する"))
        self.assertEqual(self.log, [])
        self.app.show_suggested(parse_range("'名簿'!A1:B2"))
        self.assertIn("先に", self.app.status.get())
        self.assertEqual(self.log, [])

    def test_project_save_retries_and_keeps_project_when_switching(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            name = "売上・返品（12月）"
            folder = projects.project(name, create=True).absolute() / "reviewed"
            parser = build_parser()
            args = parser.parse_args(["--project", name, "--id", SID, "--save-as", "選択 (1).json",
                                      "--suggest", "'名簿'!A1:B2"])
            self.make_suggested(suggestion_from_args(parser, args))
            self.assertIn(name, self.root.title())
            initial = []

            def pick(**kwargs):
                self.assertEqual(Path(kwargs["initialdir"]), folder)
                initial.append(kwargs["initialfile"])
                if len(initial) == 1:
                    return str(Path.cwd() / "outside.json")
                if len(initial) == 2:
                    return str(folder / "invalid!.json")
                return str(folder / ".." / "reviewed" / initial[-1])

            with mock.patch.object(filedialog, "asksaveasfilename", side_effect=pick), \
                 mock.patch.object(messagebox, "askokcancel", return_value=True) as retry, \
                 mock.patch.object(self.app, "confirm_values", return_value=True), \
                 mock.patch.object(projects, "timestamp", return_value="same-time"), \
                 mock.patch.object(review_cells, "CommandDialog") as dialog:
                self.add_cell(1, 1)
                self.app.save()
                self.assertIn(f"--project '{name}' --reviewed-cells '選択 (1).json'", dialog.call_args.args[-1])
                self.assertEqual(retry.call_count, 2)
                self.assertFalse(Path("outside.json").exists())
                self.assertFalse((folder / "invalid!.json").exists())
                self.assertTrue((folder / "選択 (1).json").is_file())
                self.add_cell(2, 1)
                self.app.save()
                self.app.id_text.set("Z" * 24)
                self.app.on_id_submit()
                self.settle()
                self.assertFalse(self.app.active_suggestion().ranges)
                self.add_cell(1, 1)
                self.app.save()
            self.assertEqual(len(self.app.saves), 3)
            self.assertEqual(len(set(initial[-3:])), 3)
            self.assertEqual({p.name for p in folder.iterdir()}, set(initial[-3:]))
            from test_cli import run_cli
            from test_structure import FakeHTTP
            from spsheet_get import structure

            with mock.patch.object(structure.google, "reader") as auth:
                auth.return_value.http_client = FakeHTTP()
                code, _, err = run_cli("structure", SID, "--project", name, "--reviewed-cells", "選択 (1).json",
                                       "-o", "structure-選択 (1).json")
                self.assertEqual(code, 0, err)
            merged = folder.parent / "data/structure-選択 (1).json"
            self.assertEqual(len(json.loads(merged.read_text(encoding="utf-8"))["reviewed_cells"]), 1)
            self.assertFalse(Path("output").exists())

    def test_the_save_dialog_starts_where_the_suggestion_says_but_only_in_an_existing_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            self.make_suggested(Suggestion(save_as=Path(directory) / "mine.json"))
            with mock.patch.object(filedialog, "asksaveasfilename", return_value="") as ask:
                self.app.choose_destination()
            self.assertEqual((ask.call_args.kwargs["initialdir"], ask.call_args.kwargs["initialfile"]),
                             (directory, "mine.json"))
            self.make_suggested(Suggestion(save_as=Path(directory) / "missing" / "mine.json"))
            with mock.patch.object(filedialog, "asksaveasfilename", return_value="") as ask:
                self.app.choose_destination()
            self.assertNotEqual(ask.call_args.kwargs["initialdir"], str(Path(directory) / "missing"))

    def test_detail_does_not_keep_a_cell_scrolled_out_of_view(self):
        self.load()
        self.add_cell(1, 1)
        self.app.grid.goto(50, 1)
        self.settle()
        self.assertNotIn("名簿!A1", self.app.detail_text.get())
        self.assertEqual(self.app.store.count, 1)

    def test_loaded_source_requires_switch_and_escape_restores_it(self):
        self.load()
        self.assertTrue(self.app.id_entry.instate(["readonly"]))
        self.app.source_button.invoke()
        self.assertFalse(self.app.id_entry.instate(["readonly"]))
        self.app.id_text.set("x" * 30)
        before = len(self.log)
        self.app.cancel_source()
        self.assertEqual(self.app.id_text.get(), SID)
        self.assertTrue(self.app.id_entry.instate(["readonly"]))
        self.assertEqual(len(self.log), before)

    def test_confirmation_result_and_optional_commands(self):
        self.load()
        self.add_cell(2, 1)
        dialog = ConfirmDialog(self.root, self.app.store.selected_candidates())
        self.settle()
        self.assertEqual(len(dialog.table.get_children()), 1)
        dialog._cancel()
        self.assertFalse(dialog.result)
        self.assertEqual(self.app.store.count, 1)
        saved = Path("output/example.json")
        result = CommandDialog(self.root, saved, 1, follow_up_command(SID, saved))
        self.settle()
        self.assertFalse(result.commands.winfo_ismapped())
        result.more.invoke()
        self.settle()
        self.assertTrue(result.commands.winfo_ismapped())
        self.assertEqual(len(result.commands.winfo_children()), 3)
        result.more.invoke()
        self.settle()
        self.assertFalse(result.commands.winfo_ismapped())
        result.destroy()

    def test_cell_dialogs_take_keyboard_focus_and_escape_closes_them(self):
        def press_escape(dialog):
            # Tk drops key events while another window holds the OS foreground (as in a long
            # suite), so take the widget that gets keys once the dialog is active and run
            # its Escape bindings in Tk's dispatch order.
            target = dialog.focus_lastfor()
            self.assertEqual(target.winfo_toplevel(), dialog)
            fields = {"W": str(target), "K": "Escape", "T": "2", "A": "{}"}  # T: KeyPress
            for tag in target.bindtags():
                script = dialog.tk.call("bind", tag, "<Escape>")
                if script and dialog.winfo_exists():
                    dialog.tk.eval(re.sub(r"%(.)", lambda m: fields.get(m.group(1), "0"), script))

        self.load()
        self.add_cell(2, 1)
        self.app.grid.body.focus_set()
        self.settle()

        dialog = ConfirmDialog(self.root, self.app.store.selected_candidates(), share=True)
        self.settle()
        press_escape(dialog)
        self.assertFalse(dialog.winfo_exists())
        self.assertFalse(dialog.result)
        self.assertEqual(self.app.store.count, 1)

        self.app.show_shortcuts()
        self.settle()
        dialog, = [child for child in self.root.winfo_children() if isinstance(child, tk.Toplevel)]
        press_escape(dialog)
        self.assertFalse(dialog.winfo_exists())

    def test_sharing_requires_a_separate_action_and_returns_only_metadata(self):
        self.load()
        self.add_cell(1, 1)
        for label, action in [("この内容をAIに共有", "share"), ("保存のみ", "private"), ("戻って選び直す", False)]:
            dialog = ConfirmDialog(self.root, self.app.store.selected_candidates(), share=True)
            find_button(dialog, label).invoke()
            self.assertEqual(dialog.result, action)

    def test_confirm_dialog_sheet_name_choice_defaults_off_and_preview_matches(self):
        self.load()
        self.add_cell(1, 1)
        self.app.store.apply_groups({("名簿", 1, 1): "共通"})
        candidates = self.app.store.selected_candidates()
        dialog = ConfirmDialog(self.root, candidates, 1, groups={("名簿", 1, 1): "共通"}, share=True,
                                  mask_sheet_names=True, sheet_labels={"名簿": "シート_仮名"},
                                  sheet_name_choice=True)
        self.settle()
        # Initially off: the preview shows the pseudonym, never the real tab name.
        self.assertFalse(dialog.sheet_name_var.get())
        self.assertFalse(dialog.include_sheet_names)
        row = tree_row(dialog.table, dialog.table.get_children()[0])
        self.assertEqual(row["sheet"], "シート_仮名")
        self.assertIn("〈", row["value"])
        self.assertIn("〉", row["value"])
        from tkinter import ttk
        from spsheet_core import review_style as ui
        style = ttk.Style(dialog)
        table_style = dialog.table.cget("style")
        selected_bg = dict(style.map(table_style, "background")).get("selected")
        selected_fg = dict(style.map(table_style, "foreground")).get("selected")
        masked_bg = str(dialog.table.tag_configure("masked", "background"))
        masked_fg = str(dialog.table.tag_configure("masked", "foreground"))
        self.assertEqual((selected_bg, selected_fg), (ui.CELL_SELECTED_BG, ui.CELL_SELECTED_FG))
        self.assertEqual((masked_bg, masked_fg), (ui.OK_BG, ui.OK_FG))
        self.assertNotEqual(selected_bg, masked_bg)
        self.assertIn("シート_仮名", dialog.info_text.get("1.0", "end"))
        self.assertNotIn("名簿", dialog.info_text.get("1.0", "end"))
        self.assertIn("シート_仮名!A1", dialog.details.get("1.0", "end"))
        # Switching on relabels the whole preview; value masking is untouched.
        dialog.sheet_name_var.set(True)
        dialog._sheet_name_toggled()
        self.settle()
        self.assertTrue(dialog.include_sheet_names)
        row = tree_row(dialog.table, dialog.table.get_children()[0])
        self.assertEqual(row["sheet"], "名簿")
        self.assertIn("実際のタブ名", dialog.info_text.get("1.0", "end"))
        self.assertIn("名簿!A1", dialog.details.get("1.0", "end"))
        self.assertEqual(dialog.groups, {("名簿", 1, 1): "共通"})
        # Switching back off restores the pseudonym preview.
        dialog.sheet_name_var.set(False)
        dialog._sheet_name_toggled()
        self.settle()
        row = tree_row(dialog.table, dialog.table.get_children()[0])
        self.assertEqual(row["sheet"], "シート_仮名")
        # Declining shares nothing.
        dialog._cancel()
        self.assertFalse(dialog.result)

    def test_reason_without_ranges_stays_reachable_in_a_compact_window(self):
        reason = "理由を確認します．" * 12
        self.make_suggested(Suggestion(SID, reason=reason))
        app = self.app
        self.root.geometry("730x550")
        self.settle()
        button = app.reason_button
        self.assertIsNotNone(button)
        self.assertTrue(button.winfo_manager())
        self.assertTrue(button.winfo_viewable())
        with mock.patch.object(messagebox, "showinfo") as showinfo:
            button.invoke()
        showinfo.assert_called_once_with("提案の理由", reason, parent=self.root)

    def test_long_book_title_keeps_id_entry_and_switch_visible(self):
        self.load()
        self.app.book_title = "あ" * 42
        self.app.show_source()
        for width, height in ((1024, 650), (730, 550)):
            self.root.geometry(f"{width}x{height}")
            self.settle()
            self.assertTrue(self.app.id_entry.winfo_viewable())
            self.assertGreater(self.app.id_entry.winfo_width(), 80)
            button = self.app.source_button
            self.assertEqual(button.cget("text"), "切り替え")
            self.assertTrue(button.winfo_viewable())
            self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth() - 2)
            title_button = self.app.book_title_button                # full text stays reachable
            self.assertTrue(title_button.winfo_viewable())
            self.assertIn("全文", str(title_button.cget("text")))
            self.assertGreaterEqual(title_button.winfo_width(), title_button.winfo_reqwidth() - 2)
        self.assertEqual(self.app.book_title, "あ" * 42)              # only the label is shortened
        with mock.patch.object(messagebox, "showinfo") as showinfo:
            self.app.book_title_button.invoke()
        self.assertIn("あ" * 42, showinfo.call_args.args[1])

    def test_compact_count_stays_visible_and_grid_keeps_rows_with_long_status(self):
        self.make_suggested(Suggestion(SID, (CellRange("名簿", 2, 1, 2, 1),)))
        self.app.store.set_selected([("名簿", 2, 1), ("名簿", 3, 1)], True)
        self.app.store.apply_groups({("名簿", 2, 1): "受講者"})
        self.app.refresh_selection()
        self.root.geometry("730x550")
        self.settle()
        # Masked and proposal-outside counts stay visible even when compact.
        self.assertEqual(self.app.count_text.get(), "保存対象 2 件（仮名化 1，提案外 1）")
        self.assertTrue(self.app.count_label.winfo_viewable())
        self.assertGreaterEqual(self.app.count_label.winfo_width(), self.app.count_label.winfo_reqwidth() - 2)
        self.app.status.set("長い通知です．" * 10)
        self.settle()
        self.assertGreaterEqual(clipped_full_grid_rows(self.app), 2)
        self.assertGreater(self.app.grid.body.winfo_height(), 60)

    def test_project_stays_operable_at_730_and_visible_in_short_share(self):
        self.make_suggested(Suggestion(project=Path("projects/合成案件")))
        self.load()
        app = self.app
        app.book_title = "あ" * 42
        app.show_source()
        self.root.geometry("730x550")
        self.settle()
        self.assertTrue(app.project_label.winfo_viewable())
        self.assertIn("合成案件", str(app.project_label.cget("text")))
        self.assertTrue(app.source_button.winfo_viewable())          # 切り替え not squeezed out
        self.assertGreaterEqual(app.source_button.winfo_width(), app.source_button.winfo_reqwidth() - 2)
        self.assertGreater(app.id_entry.winfo_width(), 80)

        for child in self.root.winfo_children():
            child.destroy()
        self.log.clear()
        self.app = CellReview(self.root, client_factory=lambda: fake_client(self.sheets, self.log),
                              worker=ImmediateWorker(),
                              suggestion=Suggestion(SID, project=Path("projects/合成案件")), share=True)
        self.settle()
        app = self.app
        for width, height in ((1024, 650), (730, 550)):
            self.root.geometry(f"{width}x{height}")
            self.settle()
            self.assertIn("合成案件", app._compact_id_var.get())      # not lost below 700px high
            self.assertTrue(app._compact_id_label.winfo_viewable())
        app.book_title = "あ" * 42
        app.show_source()
        self.settle()
        with mock.patch.object(messagebox, "showinfo") as showinfo:
            app._show_book_title()
        self.assertIn("あ" * 42, showinfo.call_args.args[1])

    def test_short_share_window_keeps_mask_scope_choice_detail_and_two_grid_rows(self):
        # Worst case for height: a shared book with a search proposal, a
        # suggested range with a long AI message, the feedback expanded, and
        # a long notice. The mask target must stay explicit and changeable in
        # one mode row, and the focused cell must stay confirmable.
        search = SearchSuggestion(CellRange("名簿", 2, 1, 4, 1), "完全一致", "対象行", (2, 3))
        suggestion = Suggestion(SID, (CellRange("名簿", 2, 1, 5, 1),), "AIへのメッセージです．" * 10,
                                   project=Path("projects/合成案件"), search_suggestions=(search,))
        for child in self.root.winfo_children():
            child.destroy()
        self.log.clear()
        self.app = CellReview(self.root, client_factory=lambda: fake_client(self.sheets, self.log),
                              worker=ImmediateWorker(), suggestion=suggestion, share=True)
        self.settle()
        app = self.app
        self.assertEqual(app.store.spreadsheet_id, SID)
        app.review_feedback.set_visible(True)          # AIへのメッセージ expanded
        app.status.set("長い通知です．同一の文を繰り返します．" * 12)
        app.range_text.set("A2:A3")                    # add only A2:A3; A4:A5 stay unadded
        app.add_button.invoke()
        self.settle()
        self.assertEqual({key[1] for key, _group in app.store.selected_keys()}, {2, 3})
        app.range_text.set("A2:A5")

        def assert_operable(width, height, expected_scope="added"):
            self.root.geometry(f"{width}x{height}")
            self.settle()
            self.assertGreaterEqual(clipped_full_grid_rows(app), 2, f"{width}x{height}")
            self.assertTrue(app._short)
            self.assertEqual(app.mask_scope.get(), expected_scope)
            self.assertTrue(app.mask_scope_group.winfo_viewable())
            for btn in app.mask_scope_buttons.values():
                self.assertTrue(btn.winfo_viewable(), f"{width}x{height} {btn}")
                self.assertGreaterEqual(btn.winfo_width(), btn.winfo_reqwidth() - 2,
                                        f"{width}x{height} {btn}")
            for widget in (app.mask_button, app.clear_mask_button, app.others_button,
                           app.undo_button, app.redo_button, app.save_button,
                           app.add_button, app.remove_button, app.range_entry):
                self.assertTrue(widget.winfo_viewable(), f"{width}x{height} {widget}")
                self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth() - 2,
                                        f"{width}x{height} {widget}")
            app.on_focus_cell("名簿", 2, 1, app.store.get("名簿", 2, 1))
            if app._compact:
                self.assertTrue(app.detail_button.winfo_viewable())
                self.assertGreaterEqual(app.detail_button.winfo_width(),
                                        app.detail_button.winfo_reqwidth() - 2)
                with mock.patch.object(messagebox, "showinfo") as showinfo:
                    app.detail_button.invoke()
                showinfo.assert_called_once_with("選択中のセルの詳細", app.detail_text.get(), parent=self.root)
                self.assertIn("名簿!A2", showinfo.call_args.args[1])
            else:
                self.assertTrue(app.detail_label.winfo_viewable())
                self.assertIn("名簿!A2", app.detail_text.get())

        for width, height in ((730, 550), (820, 550), (1024, 650)):
            assert_operable(width, height)

        # Default added-only acts on A2:A3 only; switching to whole reaches A4:A5.
        self.root.geometry("730x550")
        self.settle()
        with mock.patch.object(messagebox, "askokcancel", return_value=True):
            self.assertEqual(app.mask_scope.get(), "added")
            app.mask_button.invoke()
            self.settle()
            masked = {row for row in range(2, 6) if app.store.is_masked(("名簿", row, 1))}
            self.assertEqual(masked, {2, 3})           # unadded A4:A5 unchanged
            app.undo_button.invoke()
            self.settle()
            self.assertEqual({row for row in range(2, 6) if app.store.is_masked(("名簿", row, 1))}, set())
            app.mask_scope_buttons["whole"].invoke()
            self.settle()
            self.assertEqual(app.mask_scope.get(), "whole")
            app.mask_button.invoke()
            self.settle()
            masked = {row for row in range(2, 6) if app.store.is_masked(("名簿", row, 1))}
            self.assertEqual(masked, {2, 3, 4, 5})     # whole range includes unadded cells
            app.undo_button.invoke()
            self.settle()

        # Enlarging restores the detail line with the same shared scope;
        # shrinking again restores the selector button state.
        self.root.geometry("1280x820")
        self.settle()
        self.assertFalse(app._short)
        self.assertTrue(app.mask_scope_group.winfo_viewable())
        self.assertEqual(app.mask_scope.get(), "whole")
        self.assertTrue(app.detail_label.winfo_viewable())
        assert_operable(730, 550, expected_scope="whole")
        self.assertEqual(app.mask_scope.get(), "whole")

    def test_footer_with_the_save_button_stays_visible_at_the_minimum_window_size(self):
        self.load()
        width, height = self.root.minsize()
        self.root.geometry(f"{width}x{height}")
        self.root.update()
        self.add_cell(1, 1)
        self.root.update()
        button = self.app.save_button
        bottom = button.winfo_rooty() - self.root.winfo_rooty() + button.winfo_height()
        self.assertTrue(button.winfo_viewable())
        self.assertGreater(button.winfo_height(), 10)
        self.assertLessEqual(bottom, self.root.winfo_height())
        self.assertGreater(self.app.grid.body.winfo_height(), 100)

if __name__ == "__main__":
    unittest.main()
