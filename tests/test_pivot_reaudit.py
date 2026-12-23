import copy
import unittest

from spsheet_write.changes import (
    ChangePlan,
    ReviewError,
    _merged_pivot_table,
    _pivot_definition_text,
    compile_changes,
    observed_rows,
    omit_unchanged,
)
from test_write import SID, metadata


def old_pivot(**overrides):
    pivot = {
        "source": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 50, "startColumnIndex": 0, "endColumnIndex": 4},
        "rows": [{"sourceColumnOffset": 0}],
        "values": [{"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "C合計"}],
        "valueLayout": "HORIZONTAL",
    }
    pivot.update(overrides)
    return pivot


def new_pivot(**overrides):
    pivot = {
        "source": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 50, "startColumnIndex": 0, "endColumnIndex": 4},
        "rows": [{"sourceColumnOffset": 0, "showTotals": True, "sortOrder": "ASCENDING"}],
        "values": [{"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "C合計"}],
        "valueLayout": "HORIZONTAL",
    }
    pivot.update(overrides)
    return pivot


def two_values():
    return [
        {
            "sourceColumnOffset": 2,
            "summarizeFunction": "SUM",
            "name": "C合計",
            "calculatedDisplayType": "PERCENT_OF_ROW_TOTAL",
        },
        {"sourceColumnOffset": 3, "summarizeFunction": "SUM", "name": "D合計"},
    ]


class MergedPivotReauditTest(unittest.TestCase):
    def assertManualReview(self, old, new):
        with self.assertRaises(ReviewError) as stopped:
            _merged_pivot_table(old, new)
        self.assertEqual(stopped.exception.reason, "manual_review_required")

    def test_value_bucket_follows_reordered_values(self):
        old = old_pivot(
            values=two_values(),
            rows=[{"sourceColumnOffset": 0, "sortOrder": "DESCENDING", "valueBucket": {"valuesIndex": 0}}],
            columns=[{"sourceColumnOffset": 1, "valueBucket": {"valuesIndex": 1}}],
        )
        untouched = copy.deepcopy(old)
        new = new_pivot(
            values=[
                {"sourceColumnOffset": 3, "summarizeFunction": "SUM", "name": "D合計"},
                {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "C合計"},
            ]
        )
        merged, _notes = _merged_pivot_table(old, new)
        # The row sorted by the C value and the column by the D value keep
        # pointing at those values after the proposal reorders them.
        self.assertEqual(merged["rows"][0]["valueBucket"], {"valuesIndex": 1})
        self.assertEqual(merged["columns"][0]["valueBucket"], {"valuesIndex": 0})
        self.assertEqual(merged["values"][1]["calculatedDisplayType"], "PERCENT_OF_ROW_TOTAL")
        self.assertNotIn("calculatedDisplayType", merged["values"][0])
        self.assertEqual(old, untouched)

    def test_value_bucket_name_disambiguates_same_column_and_function(self):
        old = old_pivot(
            values=[
                {
                    "sourceColumnOffset": 2,
                    "summarizeFunction": "SUM",
                    "name": "甲",
                    "calculatedDisplayType": "PERCENT_OF_ROW_TOTAL",
                },
                {
                    "sourceColumnOffset": 2,
                    "summarizeFunction": "SUM",
                    "name": "乙",
                    "calculatedDisplayType": "PERCENT_OF_GRAND_TOTAL",
                },
            ],
            rows=[{"sourceColumnOffset": 0, "valueBucket": {"valuesIndex": 0}}],
        )
        new = new_pivot(
            values=[
                {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "乙"},
                {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "甲"},
            ]
        )
        merged, _notes = _merged_pivot_table(old, new)
        self.assertEqual(merged["rows"][0]["valueBucket"], {"valuesIndex": 1})
        self.assertEqual(merged["values"][0]["calculatedDisplayType"], "PERCENT_OF_GRAND_TOTAL")
        self.assertEqual(merged["values"][1]["calculatedDisplayType"], "PERCENT_OF_ROW_TOTAL")

    def test_value_bucket_deleted_or_ambiguous_value_stops(self):
        deleted_new = new_pivot(values=[{"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "C合計"}])
        for location in ("rows", "columns"):
            with self.subTest(deleted=location):
                entry = {"sourceColumnOffset": 0 if location == "rows" else 1, "valueBucket": {"valuesIndex": 1}}
                old = old_pivot(
                    values=two_values(), **({"rows": [entry]} if location == "rows" else {"columns": [entry]})
                )
                self.assertManualReview(old, copy.deepcopy(deleted_new))

        # Two identical old values claim the single new one: either could be
        # the referenced value, so the index cannot be remapped.
        old = old_pivot(
            values=[
                {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "合計"},
                {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "合計"},
            ],
            rows=[{"sourceColumnOffset": 0, "valueBucket": {"valuesIndex": 1}}],
        )
        self.assertManualReview(
            old, new_pivot(values=[{"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "合計"}])
        )

        # Same column and function with no name to choose between candidates.
        old = old_pivot(
            values=[{"sourceColumnOffset": 2, "summarizeFunction": "SUM"}],
            rows=[{"sourceColumnOffset": 0, "valueBucket": {"valuesIndex": 0}}],
        )
        self.assertManualReview(
            old,
            new_pivot(
                values=[
                    {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "一つ目"},
                    {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "二つ目"},
                ]
            ),
        )

    def test_ambiguous_value_with_settings_stops_without_a_reference(self):
        old = old_pivot(
            values=[
                {
                    "sourceColumnOffset": 2,
                    "summarizeFunction": "SUM",
                    "name": "合計",
                    "calculatedDisplayType": "PERCENT_OF_ROW_TOTAL",
                },
                {
                    "sourceColumnOffset": 2,
                    "summarizeFunction": "SUM",
                    "name": "合計",
                    "calculatedDisplayType": "PERCENT_OF_GRAND_TOTAL",
                },
            ]
        )
        self.assertManualReview(
            old,
            new_pivot(
                values=[
                    {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "合計"},
                    {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "合計"},
                ]
            ),
        )
        # Without settings or a reference there is nothing to misassign.
        bare = old_pivot(
            values=[
                {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "合計"},
                {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "合計"},
            ]
        )
        merged, _notes = _merged_pivot_table(
            bare,
            new_pivot(
                values=[
                    {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "合計"},
                    {"sourceColumnOffset": 2, "summarizeFunction": "SUM", "name": "合計"},
                ]
            ),
        )
        self.assertEqual(len(merged["values"]), 2)

    def test_deleted_value_without_reference_is_noted_not_stopped(self):
        old = old_pivot(values=two_values())
        old["values"][1]["calculatedDisplayType"] = "PERCENT_OF_GRAND_TOTAL"
        merged, notes = _merged_pivot_table(old, new_pivot())
        self.assertEqual(merged["values"][0]["calculatedDisplayType"], "PERCENT_OF_ROW_TOTAL")
        self.assertIn("消える集計の設定は保持されません", notes)

    def test_missing_or_malformed_row_offset_with_settings_stops(self):
        for row in (
            {"sortOrder": "DESCENDING"},
            {"sourceColumnOffset": "0", "showTotals": False},
            {"sourceColumnOffset": True, "sortOrder": "DESCENDING"},
            {"sourceColumnOffset": -1, "sortOrder": "DESCENDING"},
            {"valueBucket": {"valuesIndex": 0}},
        ):
            with self.subTest(row=row):
                self.assertManualReview(old_pivot(rows=[row]), new_pivot())
        # Nothing beyond the proposal defaults is lost with a bare group.
        for row in ({}, {"showTotals": True}, {"sortOrder": "ASCENDING"}):
            with self.subTest(bare=row):
                merged, notes = _merged_pivot_table(old_pivot(rows=[row]), new_pivot())
                self.assertEqual(merged["rows"][0]["showTotals"], True)
                self.assertNotIn("消える分類の設定は保持されません", notes)

    def test_missing_value_offset_and_unpreserved_formula_values_stop(self):
        for value in (
            {"summarizeFunction": "SUM", "name": "合計", "calculatedDisplayType": "PERCENT_OF_ROW_TOTAL"},
            {"sourceColumnOffset": "2", "summarizeFunction": "SUM", "calculatedDisplayType": "PERCENT_OF_ROW_TOTAL"},
            {"sourceColumnOffset": 2.0, "summarizeFunction": "SUM", "calculatedDisplayType": "PERCENT_OF_ROW_TOTAL"},
        ):
            with self.subTest(value=value):
                self.assertManualReview(old_pivot(values=[value]), new_pivot())

        # A calculated (formula) value has no column to remap and the
        # proposal cannot express it: dropping it must stop for manual
        # review instead of vanishing silently (plain) or behind a note
        # about display settings (with calculatedDisplayType).
        for value in (
            {
                "summarizeFunction": "CUSTOM",
                "name": "計算",
                "formula": "=C2*2",
                "calculatedDisplayType": "PERCENT_OF_ROW_TOTAL",
            },
            {"summarizeFunction": "CUSTOM", "name": "計算", "formula": "=C2*2"},
        ):
            with self.subTest(formula_value=value):
                self.assertManualReview(old_pivot(values=[value]), new_pivot())
        # A formula value a new definition does carry over is preserved.
        kept_old = old_pivot(
            values=[{"sourceColumnOffset": 2, "summarizeFunction": "CUSTOM", "name": "計算", "formula": "=C2*2"}]
        )
        kept_new = new_pivot(
            values=[{"sourceColumnOffset": 2, "summarizeFunction": "CUSTOM", "name": "計算", "formula": "=C2*2"}]
        )
        merged, _notes = _merged_pivot_table(kept_old, kept_new)
        self.assertEqual(merged["values"][0]["formula"], "=C2*2")

    def test_criteria_type_abnormalities_are_rejected(self):
        for criteria in (
            ["x"],
            "x",
            1,
            True,
            {"0": ["not-a-dict"]},
            {"x": {"visibleByDefault": True}},
            {1.5: {"visibleByDefault": True}},
            {True: {"visibleByDefault": True}},
            {"-1": {"visibleByDefault": True}},
        ):
            with self.subTest(criteria=criteria):
                self.assertManualReview(old_pivot(criteria=criteria), new_pivot())

    def test_criteria_and_filter_specs_are_kept_once(self):
        old = old_pivot(
            filterSpecs=[{"columnOffsetIndex": 2, "filterCriteria": {"visibleByDefault": True}}],
            criteria={"2": {"visibleByDefault": False}},
        )
        merged, notes = _merged_pivot_table(old, new_pivot())
        self.assertEqual(merged["criteria"], {"2": {"visibleByDefault": False}})
        self.assertEqual(notes.count("フィルタを保持"), 1)
        # A shifted source rectangle remaps criteria keys by absolute column.
        shifted_old = old_pivot(criteria={"1": {"visibleByDefault": True}})
        shifted_new = new_pivot(
            source={"sheetId": 0, "startRowIndex": 0, "endRowIndex": 50, "startColumnIndex": 1, "endColumnIndex": 5},
            rows=[{"sourceColumnOffset": 0, "showTotals": True, "sortOrder": "ASCENDING"}],
            values=[{"sourceColumnOffset": 1, "summarizeFunction": "SUM", "name": "C合計"}],
        )
        merged, _notes = _merged_pivot_table(shifted_old, shifted_new)
        self.assertEqual(merged["criteria"], {"0": {"visibleByDefault": True}})

    def test_column_group_and_filter_missing_offset_still_stop(self):
        self.assertManualReview(old_pivot(columns=[{"showTotals": True}]), new_pivot())
        self.assertManualReview(old_pivot(filterSpecs=[{"filterCriteria": {"visibleByDefault": True}}]), new_pivot())

    def test_value_bucket_malformed_stops(self):
        for bucket in ("x", {"valuesIndex": "0"}, {"valuesIndex": True}, {"valuesIndex": 9}, {"buckets": ["x"]}):
            with self.subTest(bucket=bucket):
                old = old_pivot(rows=[{"sourceColumnOffset": 0, "valueBucket": bucket}])
                self.assertManualReview(old, new_pivot())


class PivotReauditDisplayTest(unittest.TestCase):
    def plan(self, *changes):
        return ChangePlan(SID, "ピボット更新", {"明細": 0, "集計": 1}, list(changes))

    def op(self, action, sheet="明細", **args):
        return dict(op=action, sheet=sheet, **args)

    def meta_with_pivot(self, pivot):
        meta = metadata()
        meta["sheets"].append(
            {
                "properties": {
                    "sheetId": 1,
                    "title": "集計",
                    "sheetType": "GRID",
                    "gridProperties": {"rowCount": 10, "columnCount": 5},
                },
                "data": [{"startRow": 1, "startColumn": 1, "rowData": [{"values": [{"pivotTable": pivot}]}]}],
            }
        )
        return meta

    def rich_pivot(self):
        return {
            "source": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 50, "startColumnIndex": 0, "endColumnIndex": 3},
            "rows": [
                {
                    "sourceColumnOffset": 0,
                    "showTotals": False,
                    "sortOrder": "DESCENDING",
                    "valueBucket": {"valuesIndex": 0},
                }
            ],
            "columns": [{"sourceColumnOffset": 1, "showTotals": True, "sortOrder": "ASCENDING"}],
            "filterSpecs": [{"columnOffsetIndex": 2, "filterCriteria": {"visibleByDefault": True}}],
            "values": [
                {
                    "sourceColumnOffset": 2,
                    "summarizeFunction": "SUM",
                    "name": "合計",
                    "calculatedDisplayType": "PERCENT_OF_GRAND_TOTAL",
                }
            ],
            "valueLayout": "VERTICAL",
        }

    def test_column_group_text_and_after_side_from_preserved_definition(self):
        names = {0: "明細", 1: "集計"}
        text = _pivot_definition_text(self.rich_pivot(), names)
        self.assertIn("列分類 B列", text)
        self.assertNotIn("B列件", text)
        broken = self.rich_pivot()
        broken["columns"] = [{"showTotals": True}]
        self.assertIn("列分類 1件", _pivot_definition_text(broken, names))

        old = self.rich_pivot()
        proposal = self.plan(
            self.op(
                "pivotUpdate",
                "集計",
                range="B2",
                source="明細",
                area="A1:C50",
                groups=["A"],
                metrics=[["SUM", "C", "合計"]],
            )
        )
        batch = compile_changes(proposal, self.meta_with_pivot(old))
        previous = {(1, 1, 1): {"pivotTable": copy.deepcopy(old)}}
        shown = "\n".join(row for _number, row in observed_rows(proposal, batch, previous))
        after = shown.split("→ ", 1)[1]
        # The after side describes the preserved definition actually sent,
        # including settings the proposal text alone would omit.
        for kept in ("列分類 B列", "値のレイアウト VERTICAL", "PERCENT_OF_GRAND_TOTAL"):
            self.assertIn(kept, after)
        self.assertNotIn("B列件", shown)

        # Re-running the snapshot merge must not repeat the kept notes.
        omit_unchanged(proposal, batch, previous)
        for note in ("列分類を保持", "フィルタを保持", "並びを保持"):
            self.assertEqual(batch.lines[0].count(note), 1, note)

        # Even before the snapshot merge has run, the after side is built
        # from the observed pivot merged into the bare compiled proposal.
        bare = compile_changes(proposal, titles={0: "明細", 1: "集計"})
        shown = "\n".join(row for _number, row in observed_rows(proposal, bare, previous))
        self.assertIn("値のレイアウト VERTICAL", shown.split("→ ", 1)[1])
        # Without a compiled request, the definition is built from the proposal: same text.
        bare.compiled.clear()
        self.assertEqual("\n".join(row for _number, row in observed_rows(proposal, bare, previous)), shown)

    def test_a_pivot_beside_its_source_can_be_updated(self):
        change = dict(source="明細", area="A2:C50", groups=["A"], metrics=[["SUM", "C", "合計"]])
        for anchor, row, column in (("D2", 1, 3), ("A1", 0, 0), ("A51", 50, 0)):
            batch = compile_changes(self.plan(self.op("pivotUpdate", "明細", range=anchor, **change)))
            start = {"sheetId": 0, "rowIndex": row, "columnIndex": column}
            self.assertEqual(batch.requests[0]["updateCells"]["start"], start)
        for anchor in ("A2", "C50"):
            with self.subTest(anchor), self.assertRaises(ReviewError):
                compile_changes(self.plan(self.op("pivotUpdate", "明細", range=anchor, **change)))

    def test_compile_reorders_value_bucket_with_metrics(self):
        old = {
            "source": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 50, "startColumnIndex": 0, "endColumnIndex": 4},
            "rows": [{"sourceColumnOffset": 0, "sortOrder": "DESCENDING", "valueBucket": {"valuesIndex": 0}}],
            "values": [
                {
                    "sourceColumnOffset": 2,
                    "summarizeFunction": "SUM",
                    "name": "C合計",
                    "calculatedDisplayType": "PERCENT_OF_ROW_TOTAL",
                },
                {"sourceColumnOffset": 3, "summarizeFunction": "SUM", "name": "D合計"},
            ],
            "valueLayout": "HORIZONTAL",
        }
        proposal = self.plan(
            self.op(
                "pivotUpdate",
                "集計",
                range="B2",
                source="明細",
                area="A1:D50",
                groups=["A"],
                metrics=[["SUM", "D", "D合計"], ["SUM", "C", "C合計"]],
            )
        )
        batch = compile_changes(proposal, self.meta_with_pivot(old))
        pivot = batch.requests[0]["updateCells"]["rows"][0]["values"][0]["pivotTable"]
        self.assertEqual(pivot["rows"][0]["valueBucket"], {"valuesIndex": 1})
        self.assertEqual(pivot["values"][1]["calculatedDisplayType"], "PERCENT_OF_ROW_TOTAL")
        self.assertNotIn("calculatedDisplayType", pivot["values"][0])


if __name__ == "__main__":
    unittest.main()
