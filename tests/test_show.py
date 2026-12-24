import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from spsheet_get import compact, show
from test_review_output import raw_structure_output, real_structure_output


def run_show(document, *argv, raw=None):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "x.json"
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = show.main([str(path), *argv])
    return code, out.getvalue(), err.getvalue()


class OverviewTest(unittest.TestCase):
    def test_overview_is_added_after_the_title_and_counts_what_the_sheet_holds(self):
        spreadsheet = compact.to_v2(real_structure_output())["spreadsheets"][0]
        keys = list(spreadsheet)
        self.assertEqual(keys[keys.index("title") + 1], "overview")
        first, second = spreadsheet["overview"]
        self.assertEqual((first["sheet"], first["rows"], first["cols"]), ("名簿", 3, 3))
        self.assertEqual((first["formula_groups"], first["formula_cells"], first["error_cells"]), (3, 4, 0))
        self.assertEqual(first["refers_to"], ["評価_山田"])
        self.assertEqual(first["imports"], 1)
        self.assertEqual(second["formula_cells"], 1)
        self.assertNotIn("refers_to", second)

    def test_flags_for_dynamic_and_unparsed_cells(self):
        item = compact.overview_item(
            {
                "name": "S",
                "dynamic_references": ["A1", "A2"],
                "formula_analysis_issues": [{"cell": "B1", "unparsed": False}, {"cell": "B2", "unparsed": True}],
            }
        )
        self.assertEqual((item["dynamic_cells"], item["unparsed_cells"]), (2, 1))


class ShowCommandTest(unittest.TestCase):
    def setUp(self):
        self.document = real_structure_output()

    def test_chart_and_banding_sections_survive_compaction(self):
        raw = raw_structure_output()
        sheet = raw["spreadsheets"][0]["sheets"][0]
        sheet["charts"] = [{"chartId": 1, "spec": {"title": "合成グラフ"}}]
        sheet["banded_ranges"] = [{"bandedRangeId": 42}]
        document = compact.to_v2(raw)
        for section, expected in (("charts", "合成グラフ"), ("banded_ranges", "42")):
            code, out, err = run_show(document, "--sheet", "名簿", "--section", section)
            self.assertEqual(code, 0, err)
            self.assertIn(expected, out)
        document["spreadsheets"][0]["sheets"][0]["charts"][0]["unexpected"] = "unknown"
        self.assertEqual(run_show(document)[0], 1)

    def test_malformed_items_are_still_displayed(self):
        sheet = {
            "name": "S",
            "formulas": [{"formula": "=A1", "count": "多数", "ranges": ["B1"]}],
            "formula_analysis_issues": [{"cell": "B1", "warnings": None}],
            "data_validations": [{"type": "LIST", "values": 3, "ranges": ["C1"]}],
        }
        self.assertIn("=A1", show.render_sheet(sheet))

    def test_unlisted_text_inside_charts_and_banding_is_refused(self):
        for section, item in (
            ("charts", {"chart_id": 1, "series_axis_titles": [{"text": "合成の秘密"}]}),
            ("banded_ranges", {"banded_range_id": 1, "row_properties": {"memo": "合成の秘密"}}),
        ):
            with self.subTest(section=section):
                document = compact.to_v2(raw_structure_output())
                sheet = document["spreadsheets"][0]["sheets"][0]
                sheet[section] = [item]
                code, out, _ = run_show(document)
                self.assertEqual(code, 1)
                self.assertNotIn("合成の秘密", out)
        sheet["banded_ranges"] = [
            {
                "banded_range_id": 1,
                "row_properties": {"headerColorStyle": {"themeColor": "ACCENT1"}, "firstBandColor": {"red": 1}},
            }
        ]
        self.assertEqual(run_show(document)[0], 0)

    def test_without_a_sheet_it_prints_a_short_overview(self):
        code, out, err = run_show(self.document)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("シート 2 枚", out)
        self.assertIn("名簿", out)
        self.assertIn("--sheet", out)
        self.assertNotIn("サンプル太郎", out)  # no formula text in the overview

    def test_overview_distinguishes_unresolved_ambiguous_and_invalid_formulas(self):
        document = raw_structure_output()
        document["spreadsheets"][0]["sheets"][0]["formula_analysis_issues"] = [
            {"cell": "A1", "unparsed": False, "resolution": "Unresolved", "warnings": [], "classification": "parsed"},
            {"cell": "A2", "unparsed": False, "resolution": "Ambiguous", "warnings": [], "classification": "parsed"},
            {
                "cell": "A3",
                "unparsed": True,
                "resolution": "Unresolved",
                "warnings": ["invalid_formula"],
                "classification": "invalid",
            },
        ]
        _, out, _ = run_show(compact.to_v2(document))
        self.assertIn("参照未解決 1セル", out)
        self.assertIn("参照が曖昧 1セル", out)
        self.assertIn("解析不能 1セル", out)

    def test_overview_counts_only_parsed_reference_issues(self):
        overview = compact.overview_item(
            {
                "name": "S",
                "formula_analysis_issues": [
                    {"unparsed": False, "resolution": "Unresolved"},
                    {"unparsed": False, "resolution": "Ambiguous"},
                    {"unparsed": True, "resolution": "Unresolved"},
                ],
            }
        )
        self.assertEqual((overview["unresolved_cells"], overview["ambiguous_cells"]), (1, 1))
        self.assertEqual(overview["unparsed_cells"], 1)

    def test_a_sheet_is_printed_as_readable_text(self):
        code, out, err = run_show(self.document, "--sheet", "名簿")
        self.assertEqual((code, err), (0, ""))
        for expected in (
            "# 名簿（3行×3列）",
            "## 数式（3 種類，4 セル）",
            'A1:A2 ×2  =IF(A2="サンプル太郎","要面談","")',
            "## 参照先",
            "'評価_山田'  ← B2",
            "## 入力規則",
            "ONE_OF_LIST",
            '"合格" | "不合格"',
            "## 条件付き書式",
            "TEXT_EQ",
        ):
            self.assertIn(expected, out)
        self.assertNotIn("VLOOKUP", out)  # the other sheet is not included

    def test_grid_extraction_state_is_shown_without_echoing_unknown_text(self):
        document = copy.deepcopy(self.document)
        sheet = document["spreadsheets"][0]["sheets"][0]
        sheet["grid_extraction"] = "metadata_only_data_source"
        _, out, _ = run_show(document, "--sheet", "名簿")
        self.assertIn("metadata_only_data_source", out)
        sheet["grid_extraction"] = "private/path"
        _, out, _ = run_show(document, "--sheet", "名簿")
        self.assertNotIn("private/path", out)
        self.assertIn("unavailable_grid_state", out)
        _, out, _ = run_show(document, "--sheet", "名簿", "--json")
        self.assertNotIn("private/path", out)
        self.assertIn("unavailable_grid_state", out)

    def test_formula_count_excludes_booleans_and_direct_formats_start_after_a_blank_line(self):
        sheet = {
            "name": "S",
            "rows": 1,
            "cols": 1,
            "formulas": [
                {"formula": "=A1", "count": True, "ranges": ["A1"]},
                {"formula": "=A2", "count": 2, "ranges": ["A2"]},
                {"formula": "=A3", "count": False, "ranges": ["A3"]},
            ],
            "cell_formats": [{"ranges": ["A1"], "format": {"bold": True}}],
        }
        text = show.render_sheet(sheet)
        self.assertIn("## 数式（3 種類，2 セル）", text)
        self.assertIn("\n\n## 直接書式", text)

    def test_errors_show_the_omission_summary(self):
        document = raw_structure_output()
        ranges = [f"G{row}" for row in range(1, 120, 2)]
        document["spreadsheets"][0]["sheets"][1]["errors"] = [{"type": "N_A", "count": len(ranges), "ranges": ranges}]
        _, out, _ = run_show(compact.to_v2(document), "--sheet", "評価_山田")
        self.assertIn("N_A 60 セル", out)
        self.assertIn("省略", out)
        self.assertIn('"G": 60', out)

    def test_json_output_for_a_sheet_is_valid_json_per_sheet(self):
        code, out, _ = run_show(self.document, "--sheet", "評価_山田", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["name"], "評価_山田")

    def test_several_sheets_as_json_form_one_valid_array(self):
        code, out, _ = run_show(self.document, "--sheet", "名簿", "--sheet", "評価_山田", "--json")
        self.assertEqual(code, 0)
        self.assertEqual([sheet["name"] for sheet in json.loads(out)], ["名簿", "評価_山田"])

    def test_formula_groups_are_searched_paged_and_continued_with_a_fixed_version_cursor(self):
        document = copy.deepcopy(self.document)
        sheet = document["spreadsheets"][0]["sheets"][0]
        sheet["formulas"] = [{"formula": f"=A{row}", "count": 1, "ranges": [f"A{row}"]} for row in range(1, 231)]
        code, out, err = run_show(document, "--sheet", "名簿", "--offset", "100", "--limit", "100", "--json")
        self.assertEqual((code, err), (0, ""))
        first = json.loads(out)
        self.assertEqual(first["page"]["total"], 230)
        self.assertEqual(first["sheet"]["formulas"][0]["ranges"], ["A101"])
        self.assertEqual(len(first["sheet"]["formulas"]), 100)
        cursor = first["page"]["next_cursor"]
        self.assertTrue(cursor)

        code, out, err = run_show(document, "--sheet", "名簿", "--cursor", cursor, "--json")
        self.assertEqual((code, err), (0, ""))
        last = json.loads(out)
        self.assertEqual(last["sheet"]["formulas"][0]["ranges"], ["A201"])
        self.assertEqual(len(last["sheet"]["formulas"]), 30)
        self.assertIsNone(last["page"]["next_cursor"])

        changed = copy.deepcopy(document)
        changed["spreadsheets"][0]["sheets"][0]["formulas"][0]["formula"] = "=B1"
        code, out, err = run_show(changed, "--sheet", "名簿", "--cursor", cursor, "--json")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("文書・シート・検索条件が変わった", err)

    def test_whole_sheet_text_is_bounded_and_says_where_the_rest_is(self):
        sheet = self.document["spreadsheets"][0]["sheets"][0]
        sheet["formulas"] = [{"formula": f"=Z{row}", "count": 2, "ranges": [f"A{row}"]} for row in range(1, 71)]
        code, out, _ = run_show(self.document, "--sheet", "名簿")
        self.assertEqual(code, 0)
        self.assertIn("## 数式（70 種類，140 セル）", out)
        self.assertIn("=Z50\n", out)
        self.assertNotIn("=Z51", out)
        self.assertIn("数式 残り20件: --section formulas --offset 50", out)
        _, out, _ = run_show(self.document, "--sheet", "名簿", "--json")
        self.assertEqual(len(json.loads(out)["formulas"]), 70)

    def test_middle_page_hashes_document_once_for_cursor_validation_and_next_cursor(self):
        document = copy.deepcopy(self.document)
        sheet = document["spreadsheets"][0]["sheets"][0]
        sheet["formulas"] = [{"formula": f"=A{row}", "count": 1} for row in range(1, 5)]
        _, first = show._page_sheet(document, sheet, "名簿", 0, 1, None, None)
        with patch.object(show, "_document_digest", wraps=show._document_digest) as digest:
            _, middle = show._page_sheet(document, sheet, "名簿", 0, 1, None, first["next_cursor"])
        self.assertEqual(digest.call_count, 1)
        self.assertEqual(middle["offset"], 1)
        self.assertTrue(middle["next_cursor"])

    def test_section_page_is_bounded_and_cursor_cannot_switch_sections(self):
        sheet = self.document["spreadsheets"][0]["sheets"][0]
        sheet["errors"] = [{"type": "REF", "count": 1, "ranges": [f"A{i}"]} for i in range(1, 4)]
        args = ("--sheet", "名簿", "--json", "--section", "errors", "--search", "ref")
        code, out, err = run_show(self.document, *args, "--limit", "2")
        self.assertEqual((code, err), (0, ""))
        first = json.loads(out)
        self.assertNotIn("formulas", first["sheet"])
        self.assertEqual(len(first["sheet"]["errors"]), 2)
        cursor = first["page"]["next_cursor"]
        self.assertTrue(cursor)
        code, out, err = run_show(self.document, *args, "--cursor", cursor)
        self.assertEqual(json.loads(out)["sheet"]["errors"], sheet["errors"][2:])
        code, out, err = run_show(self.document, "--sheet", "名簿", "--search", "ref", "--cursor", cursor)
        self.assertEqual((code, out), (2, ""))

    def test_text_page_footer_names_the_section_and_marks_only_searches(self):
        code, out, _ = run_show(self.document, "--sheet", "名簿", "--limit", "2")
        self.assertEqual(code, 0)
        self.assertIn("\n数式 ", out)
        self.assertNotIn("検索に一致", out)
        _, out, _ = run_show(self.document, "--sheet", "名簿", "--search", "A2", "--limit", "2")
        self.assertIn("数式（検索に一致）", out)
        _, out, _ = run_show(self.document, "--sheet", "名簿", "--section", "errors", "--limit", "2")
        self.assertIn("\nエラー ", out)

    def test_formula_search_filters_before_paging(self):
        document = copy.deepcopy(self.document)
        document["spreadsheets"][0]["sheets"][0]["formulas"] = [
            {"formula": f"=A{row}", "count": 1, "ranges": [f"A{row}"]} for row in range(1, 231)
        ]
        code, out, err = run_show(document, "--sheet", "名簿", "--search", "A2", "--limit", "5", "--json")
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["page"]["total"], 42)
        self.assertEqual(result["page"]["shown"], 5)
        self.assertTrue(
            all(
                "a2" in item["formula"].casefold() or "a2" in str(item["ranges"]).casefold()
                for item in result["sheet"]["formulas"]
            )
        )

    def test_history_is_excluded_before_structure_display(self):
        document = dict(
            self.document, reviewed_cells=[{"value": "private-canary"}], reviewed_cells_meta={"historical": True}
        )
        for args in ((), ("--json",)):
            self.assertEqual(run_show(document, *args), run_show(self.document, *args))

    def test_unknown_sheet_and_non_default_files_are_refused(self):
        code, out, err = run_show(self.document, "--sheet", "山田の秘密")
        self.assertEqual((code, out), (2, ""))
        self.assertNotIn("山田の秘密", err)
        with_headers = copy.deepcopy(self.document)
        with_headers["spreadsheets"][0]["headers"] = [{"sheet": "名簿", "cell": "A1", "value": "氏名"}]
        code, out, err = run_show(with_headers)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("既定出力ではない", err)
        self.assertNotIn("氏名", err)

    def test_unknown_sheet_keys_are_not_dropped_from_the_text(self):
        document = copy.deepcopy(self.document)
        document["spreadsheets"][0]["sheets"][0]["comments"] = ["メモ"]
        code, _, _ = run_show(document)
        self.assertEqual(code, 1)  # an unknown field makes the file non-default, so it is not shown at all


if __name__ == "__main__":
    unittest.main()
