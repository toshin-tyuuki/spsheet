import unittest
from datetime import datetime
from unittest.mock import Mock, patch

from spsheet_write import approval, changes, cli, sheet_review
from spsheet_write.changes import ChangePlan, ReviewError, compile_changes, describe, review_rows
from test_changes import ADD, op, plan
from test_write import SID, metadata


def book(*sheets):
    return {
        "spreadsheetId": SID, "properties": {"title": "合成"},
        "commentsViewMode": "COMMENTS_VIEW_MODE_INCLUDED",
        "sheets": [{"properties": {
            "sheetId": gid, "title": title, "sheetType": "GRID",
            "gridProperties": {"rowCount": rows, "columnCount": cols},
        }} for gid, title, rows, cols in sheets],
    }


class SheetsWriteAuditTest(unittest.TestCase):
    def test_insert_checks_column_and_whole_book_limits_with_metadata(self):
        meta = book((0, "明細", 100, 7))
        proposal = plan(op("insert", axis="COLUMNS", start=8, count=18271))
        batch = compile_changes(proposal, meta)
        self.assertEqual(batch.requests[0]["appendDimension"],
                         {"sheetId": 0, "dimension": "COLUMNS", "length": 18271})
        with self.assertRaisesRegex(ReviewError, "18,278"):
            compile_changes(plan(op("insert", axis="COLUMNS", start=8, count=18272)), meta)
        # Without metadata the actual width is unknown, so only structural checks apply.
        ChangePlan(SID, "挿入", {"明細": 0}, [op("insert", axis="COLUMNS", start=8, count=18272)])

        full = book((0, "明細", 1000, 5000), (1, "別", 1000, 5000))  # 5,000,000 + 5,000,000 cells
        with self.assertRaisesRegex(ReviewError, "ブック全体"):
            compile_changes(plan(op("add", "追加", rows=1, cols=1)), full)
        with self.assertRaisesRegex(ReviewError, "ブック全体"):
            compile_changes(plan(op("insert", axis="ROWS", start=1001, count=1)), full)
        with self.assertRaisesRegex(ReviewError, "ブック全体"):
            compile_changes(plan(op("duplicate", "複製", source="明細")), full)

        remove = op("remove", axis="ROWS", start=1, count=1)
        add = op("add", "追加", rows=1, cols=1)
        self.assertIn("deleteDimension", compile_changes(plan(remove, add), full).requests[0])
        with self.assertRaisesRegex(ReviewError, "ブック全体"):
            compile_changes(plan(add, remove), full)

    def test_backup_names_avoid_truncation_existing_and_proposed_collisions(self):
        long_a, long_b = "X" * 76 + "A", "X" * 76 + "B"
        meta = book((0, long_a, 10, 2), (1, long_b, 10, 2))
        proposal = ChangePlan(SID, "色", {long_a: 0, long_b: 1}, [
            op("tabColor", long_a, color="#ff0000"),
            op("tabColor", long_b, color="#00ff00"),
        ])
        http = Mock()
        http.fetch_sheet_metadata.return_value = meta
        with patch("spsheet_write.approval.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 20, 12, 34, 56)
            reviewed = cli.target(http, proposal, backup=True)
        names = [name for name, _ in reviewed.ticket.backups]
        base = ("_BACKUP_20261220_123456_" + long_a)[:100].rstrip()
        self.assertEqual(names, [base, base[:98] + "_2"])
        self.assertTrue(all(len(name) <= 100 for name in names))
        self.assertEqual(len({name.casefold() for name in names}), 2)
        cli.apply_once(http, proposal, reviewed)
        sent = http.batch_update.call_args.args[1]["requests"]
        copies = [r["duplicateSheet"] for r in sent if "duplicateSheet" in r]
        self.assertEqual([r["newSheetName"] for r in copies], names)
        self.assertTrue(all(r["newSheetId"] not in (0, 1) for r in copies))

        existing = book((0, "明細", 10, 2), (1, "_BACKUP_20261220_123456_明細", 10, 2))
        http = Mock()
        http.fetch_sheet_metadata.return_value = existing
        with patch("spsheet_write.approval.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 20, 12, 34, 56)
            reviewed = cli.target(http, plan(op("tabColor", color="#ff0000")), backup=True)
        self.assertEqual(reviewed.ticket.backups[0][0], "_BACKUP_20261220_123456_明細_2")

        proposed = plan(dict(ADD, sheet="_BACKUP_20261220_123456_明細"),
                        op("tabColor", color="#ff0000"))
        http = Mock()
        http.fetch_sheet_metadata.return_value = metadata()
        with patch("spsheet_write.approval.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 20, 12, 34, 56)
            reviewed = cli.target(http, proposed, backup=True)
        self.assertEqual(reviewed.ticket.backups[0][0], "_BACKUP_20261220_123456_明細_2")

    def test_observed_rows_reuse_compiled_requests_and_summary_compiles_once(self):
        from spsheet_write import formatting

        proposal = plan(
            op("format", range="B2", style={"bold": True}),
            op("validation", range="B2", choices=["a"]),
            op("conditional", range="B2", formula="=B2>0", style={"bold": True}),
        )
        with patch.object(formatting, "compile_format", wraps=formatting.compile_format) as fmt, \
                patch.object(formatting, "compile_validation", wraps=formatting.compile_validation) as val, \
                patch.object(formatting, "compile_conditional", wraps=formatting.compile_conditional) as cond:
            batch = compile_changes(proposal, metadata())
            self.assertEqual((fmt.call_count, val.call_count, cond.call_count), (1, 1, 1))
            previous = {(0, 1, 1): {
                "userEnteredFormat": {"textFormat": {"bold": False}},
                "dataValidation": {"strict": True},
            }}
            text = describe(proposal, batch, previous)
            self.assertIn("直接書式の変更", text)
            self.assertIn("B2", text)
            self.assertEqual((fmt.call_count, val.call_count, cond.call_count), (1, 1, 1))

        with patch.object(changes, "compile_changes", wraps=changes.compile_changes) as compile_mock:
            proposal = plan(ADD, op("write", "入力", range="A1", values=[["見出し"]]))
            self.assertEqual(compile_mock.call_count, 1)
            compile_mock.reset_mock()
            self.assertIn("目的", proposal.summary())
            current = sheet_review.ReviewSelection(proposal, [], [])
            self.assertIn("目的", "\n".join(row.text for row in current.rows()))
            compile_mock.assert_not_called()

    def test_removal_rows_filter_then_sort_in_display_order(self):
        proposal = plan(op("remove", axis="ROWS", start=2, count=2))
        batch = compile_changes(proposal, metadata())
        entries = [
            ((0, 2, 3), {"userEnteredValue": {"numberValue": 24}}),
            ((0, 1, 1), {"userEnteredValue": {"numberValue": 12}}),
            ((0, 0, 0), {"userEnteredValue": {"numberValue": 1}}),
            ((1, 1, 0), {"userEnteredValue": {"numberValue": 99}}),
            ((0, 2, 0), {"userEnteredValue": {"numberValue": 21}}),
            ((0, 1, 2), {"userEnteredValue": {"numberValue": 13}}),
            ((0, 3, 0), {"userEnteredValue": {"numberValue": 31}}),
        ]
        previous = dict(entries)
        rows = list(review_rows(proposal, batch, previous, ((1, 4, "digest"),)))
        cells = [row.text.split()[0] for row in rows if row.role == "detail"]
        self.assertEqual(cells, ["B2", "C2", "A3", "D3"])

    def test_formula_extraction_is_shared_and_analysis_is_cached(self):
        from spsheet_get import formula
        from spsheet_write.changes import analyzed_expressions, formula_expressions

        write = op("write", range="A1:A2", values=[[{"formula": "=A1+1"}], [{"formula": "=A1+1"}]])
        self.assertEqual(formula_expressions(write), ["=A1+1", "=A1+1"])
        self.assertEqual(formula_expressions(
            op("conditional", range="A1", formula="=A1", style={"bold": True})), ["=A1"])
        self.assertEqual(formula_expressions(
            op("validation", range="A1", type="ONE_OF_RANGE", source="='明細'!A1:A2")), ["='明細'!A1:A2"])
        cache = {}
        with patch.object(formula, "analyze", wraps=formula.analyze) as analyze:
            list(analyzed_expressions(write, cache))
            list(analyzed_expressions(write, cache))
        analyze.assert_called_once_with("=A1+1", decimal_comma=None)

        redefine = op("redefine", range="A2:B4", name="単価", id="abc")
        meta = metadata()
        meta["namedRanges"] = [{"namedRangeId": "abc", "range": {"sheetId": 0}, "name": "単価"}]
        with patch.object(formula, "analyze", wraps=formula.analyze) as analyze:
            proposal = ChangePlan(SID, "参照", {"明細": 0}, [redefine, write])
        analyze.assert_called_once_with("=A1+1", decimal_comma=None)
        with self.assertRaisesRegex(ReviewError, "名前付き範囲"):
            compile_changes(plan(redefine, op("write", range="A1", values=[[{"formula": "=単価"}]])), meta)

    def test_combined_backup_and_main_respect_whole_book_cell_limit(self):
        meta = book((0, "明細", 1000, 2000), (1, "別", 1000, 2000))  # 4,000,000 cells
        proposal = plan(op("tabColor", color="#ff0000"),
                        op("add", "追加", rows=1000, cols=4500))  # main alone: 8,500,000 cells
        http = Mock()
        http.fetch_sheet_metadata.return_value = meta
        cli.target(http, proposal)  # main alone fits
        cli.target(http, plan(op("tabColor", color="#ff0000")), backup=True)  # backup alone: 6,000,000 cells
        with patch("spsheet_write.approval.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 20, 12, 34, 56)
            with self.assertRaisesRegex(ReviewError, "ブック全体"):
                cli.target(http, proposal, backup=True)  # combined: 10,500,000 cells
        http.batch_update.assert_not_called()

    def test_backup_name_avoids_unselected_proposal_new_tab_names(self):
        from spsheet_write.changes import selected_plan

        stamp = "20261220_123456"
        collision = f"_BACKUP_{stamp}_明細"
        meta = book((0, "明細", 10, 2), (1, "別", 10, 2))
        for unselected in (dict(op="add", sheet=collision, rows=10, cols=2),
                           dict(op="rename", sheet="別", title=collision)):
            with self.subTest(op=unselected["op"]):
                original = ChangePlan(SID, "選択", {"明細": 0, "別": 1}, [
                    op("tabColor", "明細", color="#ff0000"),
                    unselected,
                ])
                groups = cli.approval_groups(original)
                selected_index = next(i for i, group in enumerate(groups) if 0 in group)
                selected = selected_plan(original, groups,
                                         [i == selected_index for i in range(len(groups))])
                http = Mock()
                http.fetch_sheet_metadata.return_value = meta
                with patch("spsheet_write.approval.datetime") as clock:
                    clock.now.return_value = datetime(2026, 12, 20, 12, 34, 56)
                    reviewed = cli.target(http, selected, backup=True)
                self.assertEqual(reviewed.ticket.backups[0][0], collision + "_2")

    def test_write_confirmation_helpers_preserve_messages(self):
        proposal = plan(ADD)
        reviewed = cli.target(Mock(fetch_sheet_metadata=Mock(return_value=metadata())), proposal)
        batch = reviewed.batch
        ticket = reviewed.ticket
        self.assertEqual(cli.warning_banner(ticket, batch), (False, "確認が必要な内容　"))
        self.assertEqual(cli.execute_button_text(ticket), "適用する")
        offline = sheet_review.ReviewSelection(proposal, cli.approval_groups(proposal), [False])
        self.assertEqual(cli.backup_available(offline, True), False)
        self.assertEqual(cli.backup_available(offline, False), False)
        self.assertEqual(cli.review_notice(offline, None, None, None),
                         "提案のみを表示しています．変更前のセルは適用画面で確認できます．")
        current = sheet_review.ReviewSelection(proposal, cli.approval_groups(proposal), [True])
        caption = cli.group_caption(proposal, current, [0], 0, True, set())
        self.assertIn("【削除・消去】", caption)
        self.assertIn("変更 1．入力", caption)
        pair = plan(ADD, op("write", "入力", range="A1", values=[["項目"]]))
        pair_groups = cli.approval_groups(pair)
        self.assertEqual(pair_groups, [[0, 1]])
        pair_current = sheet_review.ReviewSelection(pair, pair_groups, [True])
        self.assertIn("変更 1〜2（一緒に適用）．入力", cli.group_caption(pair, pair_current, [0, 1], 0, False, set()))


if __name__ == "__main__":
    unittest.main()
