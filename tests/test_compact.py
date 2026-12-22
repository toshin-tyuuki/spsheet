import copy
import json
import unittest

from spsheet_get import compact
from test_review_output import raw_structure_output


class FormatTest(unittest.TestCase):
    def setUp(self):
        self.raw = raw_structure_output()
        self.v2 = compact.to_v2(copy.deepcopy(self.raw))
        self.sheet = self.v2["spreadsheets"][0]["sheets"][0]

    def test_version_marker_comes_first_and_conversion_is_idempotent(self):
        self.assertEqual(next(iter(self.v2)), "format_version")
        self.assertEqual(self.v2["format_version"], 2)
        self.assertEqual(compact.to_v2(self.v2), self.v2)

    def test_normalized_is_dropped_and_the_rest_of_each_formula_is_kept(self):
        raw_formulas = self.raw["spreadsheets"][0]["sheets"][0]["formulas"]
        self.assertTrue(all("normalized" not in item for item in self.sheet["formulas"]))
        self.assertEqual(
            self.sheet["formulas"],
            [{key: value for key, value in item.items() if key != "normalized"} for item in raw_formulas],
        )

    def test_sheet_properties_are_flattened_and_empty_sections_are_left_out(self):
        self.assertEqual((self.sheet["name"], self.sheet["rows"], self.sheet["cols"]), ("名簿", 3, 3))
        for gone in ("properties", "errors", "dynamic_references", "formula_analysis_issues", "setting_dependencies"):
            self.assertNotIn(gone, self.sheet)
        self.assertNotIn("unfollowed_import_ids", compact.to_v2({"spreadsheets": [], "unfollowed_import_ids": []}))

    def test_validation_and_conditional_format_lose_the_api_nesting(self):
        self.assertEqual(
            self.sheet["data_validations"], [{"type": "ONE_OF_LIST", "values": ["合格", "不合格"], "ranges": ["B1"]}]
        )
        rule = self.sheet["conditional_formats"][0]
        self.assertEqual((rule["type"], rule["values"], rule["ranges"]), ("TEXT_EQ", ["サンプル花子"], ["'名簿'"]))
        self.assertEqual(rule["format"], {"textFormat": {"bold": True}})

    def test_named_range_becomes_a1_and_unknown_fields_are_copied(self):
        self.assertEqual(self.v2["spreadsheets"][0]["named_ranges"], [{"name": "対象者リスト", "range": "'名簿'"}])
        raw = copy.deepcopy(self.raw)
        raw["new_top"] = {"x": 1}
        raw["spreadsheets"][0]["sheets"][0]["comments"] = ["c"]
        raw["spreadsheets"][0]["sheets"][0]["properties"]["tabColor"] = "red"
        converted = compact.to_v2(raw)
        self.assertEqual(converted["new_top"], {"x": 1})
        self.assertEqual(converted["spreadsheets"][0]["sheets"][0]["comments"], ["c"])
        self.assertEqual(converted["spreadsheets"][0]["sheets"][0]["extra_properties"], {"tabColor": "red"})

    def test_no_user_entered_text_is_lost(self):
        def entered(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "userEnteredValue" and isinstance(value, str):
                        yield value
                    else:
                        yield from entered(value)
            elif isinstance(node, list):
                for value in node:
                    yield from entered(value)

        text = json.dumps(self.v2, ensure_ascii=False)
        for value in entered(self.raw):
            self.assertIn(json.dumps(value, ensure_ascii=False)[1:-1], text)


class GridRangeTest(unittest.TestCase):
    titles = {0: "表", 7: "it's"}

    def a1(self, **grid):
        return compact.grid_range_a1(grid, self.titles)

    def test_shapes(self):
        self.assertEqual(self.a1(sheetId=0), "'表'")
        self.assertEqual(self.a1(startRowIndex=0), "'表'")
        self.assertEqual(self.a1(startRowIndex=0, endRowIndex=3, startColumnIndex=1, endColumnIndex=3), "'表'!B1:C3")
        self.assertEqual(self.a1(startRowIndex=4, endRowIndex=5, startColumnIndex=2, endColumnIndex=3), "'表'!C5")
        self.assertEqual(self.a1(startColumnIndex=1, endColumnIndex=2), "'表'!B:B")
        self.assertEqual(self.a1(startRowIndex=2, endRowIndex=4), "'表'!3:4")
        self.assertEqual(
            self.a1(sheetId=7, startRowIndex=0, endRowIndex=1, startColumnIndex=0, endColumnIndex=1), "'it''s'!A1"
        )

    def test_unresolvable_ranges_are_none(self):
        self.assertIsNone(self.a1(sheetId=99))
        self.assertIsNone(self.a1(startRowIndex=-1, endRowIndex=2, startColumnIndex=0, endColumnIndex=1))
        self.assertIsNone(compact.grid_range_a1("A1", self.titles))

    def test_empty_ranges_are_not_widened_to_a_whole_column_or_row(self):
        self.assertIsNone(self.a1(startRowIndex=0, endRowIndex=0, startColumnIndex=0, endColumnIndex=1))
        self.assertIsNone(self.a1(startRowIndex=2, endRowIndex=2, startColumnIndex=0, endColumnIndex=1))
        self.assertIsNone(self.a1(startRowIndex=0, endRowIndex=1, startColumnIndex=3, endColumnIndex=3))
        self.assertIsNone(self.a1(startColumnIndex=0, endColumnIndex=0))

    def test_coordinates_keep_sheet_and_range_separate_and_distinguish_shapes(self):
        # The ledger records the tab and the coordinates in different fields,
        # so the coordinate text alone must distinguish these shapes and a
        # whole sheet must not collapse to the single cell A1.
        self.assertIsNone(compact.grid_range_coordinates({"sheetId": 0}))
        self.assertEqual(compact.grid_range_coords({"sheetId": 0}), (0, None, 0, None))
        self.assertEqual(
            compact.grid_range_coordinates(
                {"startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 1}
            ),
            "A1",
        )
        self.assertEqual(compact.grid_range_coordinates({"startColumnIndex": 1, "endColumnIndex": 3}), "B:C")
        self.assertEqual(compact.grid_range_coordinates({"startRowIndex": 2, "endRowIndex": 4}), "3:4")
        self.assertIsNone(compact.grid_range_coordinates({"startRowIndex": 1, "startColumnIndex": 1}))
        self.assertIsNone(
            compact.grid_range_coordinates(
                {"startRowIndex": 1, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 1}
            )
        )
        self.assertIsNone(
            compact.grid_range_coords(
                {"startRowIndex": 1, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 1}
            )
        )

    def test_open_ends_that_a1_notation_cannot_write_are_left_as_they_are(self):
        self.assertIsNone(self.a1(startRowIndex=1))
        self.assertIsNone(self.a1(startColumnIndex=1))
        self.assertIsNone(self.a1(startRowIndex=1, startColumnIndex=1))
        self.assertIsNone(self.a1(startRowIndex=1, endRowIndex=5, startColumnIndex=1))
        self.assertEqual(self.a1(startRowIndex=1, startColumnIndex=1, endColumnIndex=3), "'表'!B2:C")


class ErrorRangesTest(unittest.TestCase):
    def test_scattered_ranges_keep_the_widest_and_summarise_the_rest(self):
        ranges = [f"G{row}" for row in range(1, 60, 2)] + ["C100:C5000", "D7"]
        item = {"type": "N_A", "count": len(ranges) - 1 + 4901, "ranges": ranges}
        out = compact._error(item)
        self.assertEqual(len(out["ranges"]), compact.ERROR_RANGE_LIMIT)
        self.assertIn("C100:C5000", out["ranges"])
        self.assertEqual(out["ranges_omitted"], len(ranges) - compact.ERROR_RANGE_LIMIT)
        self.assertEqual(out["by_column"], {"C": 4901, "D": 1, "G": 30})
        self.assertEqual(out["count"], item["count"])

    def test_short_lists_and_unrecognised_shapes_are_unchanged(self):
        short = {"type": "REF", "count": 2, "ranges": ["A1", "B2"]}
        self.assertEqual(compact._error(short), short)
        odd = {"type": "REF", "count": 30, "ranges": ["A1:B2"] * 30}
        self.assertEqual(compact._error(odd), odd)


class DumpsTest(unittest.TestCase):
    def test_output_is_valid_json_with_one_line_per_formula(self):
        document = compact.to_v2(raw_structure_output())
        text = compact.dumps(document)
        self.assertEqual(json.loads(text), document)
        self.assertTrue(text.endswith("\n"))
        formula_lines = [line for line in text.splitlines() if line.lstrip().startswith('{"formula"')]
        self.assertEqual(len(formula_lines), 4)

    def test_long_items_stay_on_one_line_at_item_depth(self):
        formula = "=" + "A1+" * 100 + "A1"
        document = {"spreadsheets": [{"sheets": [{"formulas": [{"formula": formula, "count": 1, "ranges": ["A1"]}]}]}]}
        lines = compact.dumps(document).splitlines()
        self.assertEqual(sum(formula in line for line in lines), 1)


class ChartsAndBandingTest(unittest.TestCase):
    def raw(self):
        def source(column):
            return {
                "sheetId": 0,
                "startRowIndex": 0,
                "endRowIndex": 11,
                "startColumnIndex": column,
                "endColumnIndex": column + 1,
            }

        def data(column):
            return {"sourceRange": {"sources": [source(column)]}}

        return {
            "spreadsheets": [
                {
                    "spreadsheet_id": "x" * 30,
                    "sheets": [
                        {
                            "properties": {
                                "title": "名簿",
                                "sheetId": 0,
                                "sheetType": "GRID",
                                "gridProperties": {"rowCount": 100, "columnCount": 7},
                            },
                            "charts": [
                                {
                                    "chartId": 7,
                                    "spec": {
                                        "title": "売上推移",
                                        "subtitle": "月次",
                                        "basicChart": {
                                            "chartType": "COLUMN",
                                            "headerCount": 1,
                                            "domains": [{"domain": data(0), "axisTitle": "月"}],
                                            "series": [{"series": data(1)}],
                                        },
                                    },
                                    "position": {
                                        "overlayPosition": {
                                            "anchorCell": {"sheetId": 0, "rowIndex": 0, "columnIndex": 3}
                                        }
                                    },
                                }
                            ],
                            "banded_ranges": [
                                {
                                    "bandedRangeId": 42,
                                    "range": {
                                        "sheetId": 0,
                                        "startRowIndex": 0,
                                        "endRowIndex": 20,
                                        "startColumnIndex": 0,
                                        "endColumnIndex": 6,
                                    },
                                    "rowProperties": {
                                        "firstBandColorStyle": {"rgbColor": {"red": 1}},
                                        "secondBandColorStyle": {"themeColor": "ACCENT1"},
                                    },
                                }
                            ],
                        }
                    ],
                }
            ]
        }

    def test_charts_and_banded_ranges_are_compacted(self):
        converted = compact.to_v2(copy.deepcopy(self.raw()))
        sheet = converted["spreadsheets"][0]["sheets"][0]
        self.assertEqual(
            sheet["charts"],
            [
                {
                    "chart_id": 7,
                    "title": "売上推移",
                    "subtitle": "月次",
                    "kind": "COLUMN",
                    "domain_axis_titles": ["月"],
                    "sources": ["'名簿'!A1:A11", "'名簿'!B1:B11"],
                    "anchor": "'名簿'!D1",
                }
            ],
        )
        self.assertEqual(sheet["banded_ranges"][0]["banded_range_id"], 42)
        self.assertEqual(sheet["banded_ranges"][0]["range"], "'名簿'!A1:F20")
        self.assertEqual(sheet["banded_ranges"][0]["row_properties"]["secondBandColorStyle"], {"themeColor": "ACCENT1"})
        # Conversion stays idempotent once the compact shape is in place.
        self.assertEqual(compact.to_v2(copy.deepcopy(converted)), converted)

    def test_pie_histogram_and_scatter_kinds_read_legend_and_sources(self):
        def source(column):
            return {
                "sheetId": 0,
                "startRowIndex": 0,
                "endRowIndex": 11,
                "startColumnIndex": column,
                "endColumnIndex": column + 1,
            }

        def data(column):
            return {"sourceRange": {"sources": [source(column)]}}

        charts = [
            {
                "chartId": 1,
                "spec": {
                    "title": "円",
                    "pieChart": {"legendPosition": "RIGHT_LEGEND", "domain": data(0), "series": data(1)},
                },
            },
            {
                "chartId": 2,
                "spec": {
                    "title": "分布",
                    "histogramChart": {
                        "legendPosition": "BOTTOM_LEGEND",
                        "series": [{"data": data(0)}, {"data": data(1)}],
                    },
                },
            },
            {
                "chartId": 3,
                "spec": {
                    "title": "散布",
                    "basicChart": {
                        "chartType": "SCATTER",
                        "legendPosition": "TOP_LEGEND",
                        "domains": [{"domain": data(0)}],
                        "series": [{"series": data(1)}],
                    },
                },
            },
        ]
        compacted = [compact._chart(chart, {0: "名簿"}) for chart in charts]
        self.assertEqual(
            [(chart["kind"], chart["legend_position"], chart["sources"]) for chart in compacted],
            [
                ("PIE", "RIGHT_LEGEND", ["'名簿'!A1:A11", "'名簿'!B1:B11"]),
                ("HISTOGRAM", "BOTTOM_LEGEND", ["'名簿'!A1:A11", "'名簿'!B1:B11"]),
                ("SCATTER", "TOP_LEGEND", ["'名簿'!A1:A11", "'名簿'!B1:B11"]),
            ],
        )

    def test_sections_are_left_out_when_empty(self):
        document = {
            "spreadsheets": [
                {
                    "sheets": [
                        {
                            "properties": {
                                "title": "名簿",
                                "sheetId": 0,
                                "sheetType": "GRID",
                                "gridProperties": {"rowCount": 1, "columnCount": 1},
                            },
                            "charts": [],
                            "banded_ranges": [],
                        }
                    ]
                }
            ]
        }
        sheet = compact.to_v2(document)["spreadsheets"][0]["sheets"][0]
        self.assertNotIn("charts", sheet)
        self.assertNotIn("banded_ranges", sheet)


if __name__ == "__main__":
    unittest.main()
