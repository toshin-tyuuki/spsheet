import unittest
from datetime import datetime
from unittest.mock import Mock, patch

from spsheet_write import approval, changes, cli, sheet_review
from spsheet_write.changes import ChangePlan, ReviewError, ReviewRow, compile_changes, describe, review_rows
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

    def test_large_write_retains_minimal_fields_but_digest_binds_dropped_ones(self):
        def row(note="メモ", runs="旧", first="旧"):
            return [
                {"userEnteredValue": {"stringValue": first},
                 "effectiveValue": {"stringValue": first},
                 "textFormatRuns": [{"format": {"bold": True}, "text": runs}],
                 "chipRuns": [{"chip": {"richTextId": "x"}}],
                 "note": note,
                 "dataValidation": {"strict": True},
                 "userEnteredFormat": {"textFormat": {"bold": True}}},
                {"userEnteredValue": {"numberValue": 2},
                 "effectiveValue": {"numberValue": 3},
                 "textFormatRuns": [{"format": {"italic": True}, "text": "2"}]},
            ]

        current = [row()]

        def fetch(_book, *, params):
            if "ranges" not in params:
                return metadata()
            return {"spreadsheetId": SID, "sheets": [{
                "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                "data": [{"startRow": 0, "startColumn": 0,
                          "rowData": [{"values": current[0]}]}]}]}

        http = Mock()
        http.fetch_sheet_metadata.side_effect = fetch
        proposal = plan(op("write", range="A1:B1", values=[[None, 81]]))
        reviewed = cli.target(http, proposal)
        # The ticket pins the observation as a fixed-length digest, and the
        # retained cells hold only what diff/rich/pre-send decisions read:
        # equal effective values, notes, rules and formats are not kept,
        # and rich runs collapse to presence markers.
        self.assertEqual(len(reviewed.ticket.observed), 32)
        first = reviewed.previous[(0, 0, 0)]
        self.assertEqual(set(first), {"userEnteredValue", "textFormatRuns", "chipRuns"})
        self.assertIs(first["textFormatRuns"], True)
        self.assertIs(first["chipRuns"], True)
        second = reviewed.previous[(0, 0, 1)]
        self.assertEqual(second["effectiveValue"], {"numberValue": 3})
        self.assertEqual(len(reviewed.batch.rich), 2)
        self.assertTrue(any("旧" in r.text for r in reviewed.ticket.render_model))
        # A change confined to a dropped field still breaks the digest, so
        # nothing is sent; the same holds for a retained value change.
        for changed in (row(note="別メモ"), row(runs="別書式"), row(first="別")):
            with self.subTest(changed=changed[0].get("note", changed[0]["textFormatRuns"])):
                current[0] = changed
                with self.assertRaises(ReviewError) as stopped:
                    cli.apply_once(http, proposal, reviewed)
                self.assertEqual(stopped.exception.reason, "observation_changed")
                http.batch_update.assert_not_called()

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

    def test_pivot_metrics_are_formatted_without_raw_json(self):
        proposal = ChangePlan(SID, "集計", {"明細": 0}, [
            op("add", "部門別", rows=20, cols=10),
            op("pivot", "部門別", source="明細", area="A1:G10", groups=["B", "D"], metrics=[
                ["SUM", "B", "合計額"],
                ["AVERAGE", "C", "平均額"],
                ["COUNT", "D", "数値数"],
                ["COUNTA", "E", "件数"],
                ["MIN", "F", "最小額"],
                ["MAX", "G", "最大額"],
            ]),
        ])
        text = proposal.summary()
        self.assertNotIn('["', text)
        self.assertNotIn('[["', text)
        self.assertIn("分類列 B列，D列", text)
        for expected in (
            "合計額（B列の合計）",
            "平均額（C列の平均）",
            "数値数（D列の数値の個数）",
            "件数（E列の空白以外の個数）",
            "最小額（F列の最小値）",
            "最大額（G列の最大値）",
        ):
            self.assertIn(expected, text)
        self.assertEqual(changes.describe_options({"groups": []}), "分類列 []")
        self.assertEqual(changes.describe_options({"groups": ["bad"]}), '分類列 ["bad"]')
        self.assertEqual(changes.describe_options({"choices": ["未処理", "完了"]}),
                         '選択肢 "未処理"，"完了"')
        self.assertEqual(changes.describe_options({"choices": []}), "選択肢 []")
        self.assertEqual(
            changes.describe_options({"borders": {"scope": "range", "outer": {"style": "SOLID", "color": "#123456"},
                                                  "inner": None}}),
            "罫線 対象 範囲，外枠 実線 #123456，内枠 なし",
        )
        self.assertEqual(changes.describe_options({"borders": None}), "罫線 なし")
        self.assertEqual(changes.describe_options({"borders": {}}), "罫線 {}")
        self.assertEqual(changes.describe_options({"metrics": [["BAD", "B", "x"]]}),
                         '集計項目 [["BAD", "B", "x"]]')
        self.assertEqual(changes.describe_options({"metrics": []}), "集計項目 []")

    def test_write_confirmation_helpers_preserve_messages(self):
        proposal = plan(ADD)
        reviewed = cli.target(Mock(fetch_sheet_metadata=Mock(return_value=metadata())), proposal)
        batch = reviewed.batch
        ticket = reviewed.ticket
        self.assertEqual(cli.warning_banner(ticket, batch), (False, "注意　"))
        self.assertEqual(cli.execute_button_text(ticket), "適用する")
        offline = sheet_review.ReviewSelection(proposal, cli.approval_groups(proposal), [False])
        self.assertEqual(cli.backup_available(offline, True), False)
        self.assertEqual(cli.backup_available(offline, False), False)
        self.assertEqual(cli.review_notice(offline, None, None, None),
                         "プレビューのみ（変更前の値は未取得）．")
        offline_waiting = sheet_review.ReviewSelection(proposal, cli.approval_groups(proposal), [True])
        self.assertTrue(offline_waiting.waiting())
        self.assertEqual(cli.review_notice(offline_waiting, None, None, None),
                         "プレビューのみ（変更前の値は未取得）．")
        current = sheet_review.ReviewSelection(proposal, cli.approval_groups(proposal), [True])
        caption = cli.group_caption(proposal, current, [0], 0, True, set())
        self.assertIn("【削除・消去】", caption)
        self.assertIn("変更 1．入力", caption)
        pair = plan(ADD, op("write", "入力", range="A1", values=[["項目"]]))
        pair_groups = cli.approval_groups(pair)
        self.assertEqual(pair_groups, [[0, 1]])
        pair_current = sheet_review.ReviewSelection(pair, pair_groups, [True])
        self.assertIn("変更 1〜2（一緒に適用）．入力", cli.group_caption(pair, pair_current, [0, 1], 0, False, set()))

    def test_reject_targets_resolve_bottom_row_and_rejected(self):
        groups = [[0], [1], [2]]
        # Bottom reject applies to selected groups only.
        self.assertEqual(cli.reject_targets(groups, (True, False, True), set()), (0, 2))
        # A row reject names its one group even when it is unchecked.
        self.assertEqual(cli.reject_targets(groups, (True, False, True), set(), [1]), (1,))
        # Already rejected groups never recur through either path.
        self.assertEqual(cli.reject_targets(groups, (True, True, True), {2}), (0, 1))
        self.assertEqual(cli.reject_targets(groups, (True, True, True), {1}, [1]), ())
        # Nothing selected (or the single fixed group deselected) is invalid.
        self.assertEqual(cli.reject_targets(groups, (False, False, False), set()), ())
        self.assertEqual(cli.reject_targets([[0]], (True,), set()), (0,))
        self.assertEqual(cli.reject_targets([[0]], (False,), set()), ())
        self.assertEqual(cli.reject_targets(groups, (True,) * 3, set(), [3]), ())

    def test_reject_targets_keep_linked_changes_together(self):
        groups = [[0, 2], [1]]  # changes 1 and 3 are linked in one group
        self.assertEqual(cli.reject_targets(groups, (True, False), set()), (0,))
        self.assertEqual(cli.denied_op_numbers(groups, {0}, range(3)), [1, 3])
        self.assertEqual(cli.denied_op_numbers(groups, {0, 1}, range(3)), [1, 2, 3])

    def test_reject_confirmation_states_target_count_resend_and_release(self):
        text = cli.reject_confirmation_text(["変更 1．入力", "変更 3．入力"])
        self.assertIn("2 件", text)
        self.assertIn("変更 1", text)
        self.assertIn("変更 3", text)
        self.assertIn("再送しても適用されません", text)
        self.assertIn("管理画面", text)

    def test_apply_button_and_filtered_note_keep_selected_count(self):
        ticket = Mock(backups=[("backup1", 1), ("backup2", 2)])
        text = cli.execute_button_text(ticket, 3)
        self.assertIn("2", text)  # backup sheets are preserved
        self.assertIn("3", text)  # selected changes are shown

    def test_page_label_keeps_apply_count_at_zero_hits(self):
        zero = cli.page_label_text(filtering=True, total=0, selected_count=2,
                                   first=0, last=0, current_page=0, pages=1)
        self.assertIn("適用対象 2 件", zero)
        self.assertIn("0 行", zero)
        none = cli.page_label_text(filtering=True, total=0, selected_count=0,
                                    first=0, last=0, current_page=0, pages=1)
        self.assertIn("適用対象なし", none)
        plain = cli.page_label_text(filtering=False, total=500, selected_count=2,
                                     first=1, last=100, current_page=0, pages=5)
        self.assertIn("1–100 / 500 行", plain)
        self.assertNotIn("適用対象", plain)

    def test_permission_toggle_notice_is_not_stored_as_a_choice(self):
        notice = "（選択が変わったため今回のみに戻しました）"
        self.assertTrue(cli.permission_toggle_text(False, "", notice).startswith("＋"))
        self.assertIn(notice, cli.permission_toggle_text(False, "", notice))
        chosen = cli.permission_toggle_text(True, "詳細設定 1 件", notice)
        self.assertTrue(chosen.startswith("−"))
        self.assertIn("詳細設定 1 件", chosen)
        self.assertNotIn(notice, chosen)
        self.assertEqual(cli.permission_toggle_text(False, ""), "＋ 次回以降の設定")

    def test_unsaved_close_input_covers_permission_and_feedback(self):
        self.assertFalse(cli.has_unsaved_close_input(""))
        self.assertFalse(cli.has_unsaved_close_input("  ", ("", "  ")))
        self.assertFalse(cli.has_unsaved_close_input(None, (None, "")))
        self.assertTrue(cli.has_unsaved_close_input("詳細設定 1 件"))
        self.assertTrue(cli.has_unsaved_close_input("", ("申し送り",)))
        # The decline button sends the message, so it is not discarded there.
        self.assertFalse(cli.has_unsaved_close_input("", ("申し送り",), feedback_sent=True))
        self.assertTrue(cli.has_unsaved_close_input("保存しない設定", ("申し送り",), feedback_sent=True))

    def test_reject_closes_screen_only_on_last_remaining_groups(self):
        self.assertFalse(cli.reject_closes_screen(0, set(), ()))
        self.assertFalse(cli.reject_closes_screen(3, set(), (0,)))
        self.assertFalse(cli.reject_closes_screen(3, {0}, (1,)))
        # Bottom button completing the selection, and a row button
        # taking the last remaining group, both close the screen.
        self.assertTrue(cli.reject_closes_screen(3, {0}, (1, 2)))
        self.assertTrue(cli.reject_closes_screen(3, {0, 1}, (2,)))
        self.assertTrue(cli.reject_closes_screen(1, set(), (0,)))

    def test_reject_close_texts_state_veto_recorded_and_input_lost(self):
        plain = cli.reject_confirmation_text(["変更 1．入力"])
        self.assertNotIn("失われます", plain)
        closing = cli.reject_confirmation_text(["変更 1．入力"], discards_input=True)
        self.assertIn("却下", closing)
        self.assertIn("失われます", closing)
        self.assertIn("AIへのメッセージ", closing)
        self.assertIn("記録されます", closing)
        discard = cli.perm_discard_text()
        self.assertIn("保存されずに閉じます", discard)
        self.assertIn("キャンセルすると画面に戻ります", discard)
        veto = cli.perm_discard_text(veto_recorded=True)
        self.assertIn("却下は記録されます", veto)
        self.assertIn("保存されずに失われます", veto)
        self.assertIn("却下は記録されません", veto)

    def test_reject_close_judgement_discards_permission_but_sends_message(self):
        # The closing reject sends the AI message like the decline
        # button (feedback_sent), so only the permission choice counts.
        self.assertTrue(cli.has_unsaved_close_input("詳細設定 1 件", ("申し送り",), feedback_sent=True))
        self.assertFalse(cli.has_unsaved_close_input("", ("申し送り",), feedback_sent=True))
        self.assertFalse(cli.has_unsaved_close_input("", (), feedback_sent=True))

    def test_task_shell_escape_yields_to_modal_child(self):
        from spsheet_core.task_shell import TaskReviewShell

        class FakeWidget:
            def __init__(self, cls="Frame", children=(), exists=True, grab=None):
                self.cls, self.children, self.exists, self.grab = cls, list(children), exists, grab

            def winfo_class(self):
                return self.cls

            def winfo_exists(self):
                return self.exists

            def winfo_children(self):
                return list(self.children)

            def grab_current(self):
                return self.grab

        def shell_with(root):
            shell = object.__new__(TaskReviewShell)  # no Tk window for the hook contract
            calls = []
            shell.root = root
            shell._cancel = lambda: calls.append("cancel")
            shell.before_cancel = None
            return shell, calls

        # No child window: Escape reaches the cancel path as before.
        shell, calls = shell_with(FakeWidget("Tk", [FakeWidget()]))
        shell._request_escape()
        self.assertEqual(calls, ["cancel"])
        # A destroyed toplevel no longer owns the keyboard.
        shell, calls = shell_with(FakeWidget("Tk", [FakeWidget("Toplevel", exists=False)]))
        shell._request_escape()
        self.assertEqual(calls, ["cancel"])
        # An open child (even nested, like scope inside permissions) and
        # any foreign grab holder receive Esc instead of this screen.
        nested = FakeWidget("Tk", [FakeWidget("Toplevel", [FakeWidget("Toplevel")])])
        shell, calls = shell_with(nested)
        shell._request_escape()
        self.assertEqual(calls, [])
        # The window-manager close is not gated by the modal child.
        shell._request_cancel()
        self.assertEqual(calls, ["cancel"])
        holder = FakeWidget()
        shell, calls = shell_with(FakeWidget("Tk", [FakeWidget()], grab=holder))
        shell._request_escape()
        self.assertEqual(calls, [])
        # The hook contract still applies once Escape is allowed through.
        shell, calls = shell_with(FakeWidget("Tk", [FakeWidget()]))
        shell.before_cancel = lambda: False
        shell._request_escape()
        self.assertEqual(calls, [])

    def test_task_shell_before_cancel_hook_gates_cancel(self):
        from spsheet_core.task_shell import TaskReviewShell

        shell = object.__new__(TaskReviewShell)  # no Tk window for the hook contract
        calls = []
        shell._cancel = lambda: calls.append("cancel")
        shell.before_cancel = lambda: False
        shell._request_cancel()
        self.assertEqual(calls, [])
        shell.before_cancel = lambda: True
        shell._request_cancel()
        self.assertEqual(calls, ["cancel"])
        shell.before_cancel = None
        shell._request_cancel()
        self.assertEqual(calls, ["cancel", "cancel"])

    def test_detail_line_keeps_change_number_and_cell_at_head(self):
        row = ReviewRow("    B2　12 → 数式 =SUM(A1:A2)", "warn", "変更 1．入力　明細", 0, "detail")
        self.assertTrue(cli.detail_line(row).startswith("変更 1　B2　"))
        operation = ReviewRow("変更 1．入力　明細", "heading", "変更 1．入力　明細", 0, "operation")
        self.assertEqual(cli.detail_line(operation), operation.text)
        self.assertIn("B2", cli.detail_line(row))

    def test_bulk_picks_and_reset_notice(self):
        dangers = [False, True, False]
        self.assertEqual(cli.bulk_picks("all", dangers, {2}), (True, True, False))
        self.assertEqual(cli.bulk_picks("safe", dangers, set()), (True, False, True))
        self.assertEqual(cli.bulk_picks("none", dangers, set()), (False, False, False))
        self.assertEqual(cli.selection_reset_notice("詳細設定 1 件"),
                         "（選択が変わったため今回のみに戻しました）")
        self.assertEqual(cli.selection_reset_notice(""), "")

    def test_first_op_row(self):
        rows = [ReviewRow("a", op_id=2), ReviewRow("b", op_id=5), ReviewRow("c", op_id=2)]
        self.assertEqual(cli.first_op_row(rows, {5}), 1)
        self.assertEqual(cli.first_op_row(rows, {2, 5}), 0)
        self.assertEqual(cli.first_op_row(rows, {9}), 0)
        self.assertEqual(cli.first_op_row([], {1}), 0)

    def test_details_key_action(self):
        self.assertEqual(cli.details_key_action("f", ctrl=True), "search")
        self.assertEqual(cli.details_key_action("F", ctrl=True), "search")
        self.assertEqual(cli.details_key_action("Tab"), "next")
        self.assertEqual(cli.details_key_action("Tab", shift=True), "prev")
        self.assertEqual(cli.details_key_action("ISO_Left_Tab"), "prev")
        self.assertEqual(cli.details_key_action("Down"), "move:insert+1displayline")
        self.assertEqual(cli.details_key_action("Prior"), "page:-1")
        self.assertEqual(cli.details_key_action("Next"), "page:1")
        # Escape and Ctrl+C pass through: Escape reaches the window binding, copy still works.
        self.assertEqual(cli.details_key_action("Escape"), "pass")
        self.assertEqual(cli.details_key_action("c", ctrl=True), "pass")
        self.assertEqual(cli.details_key_action("x"), "break")

    def test_review_close_kind_problem_wins(self):
        self.assertEqual(cli.review_close_kind("読み取れません", True), "problem")
        self.assertEqual(cli.review_close_kind(None, True), "no_change")
        self.assertEqual(cli.review_close_kind(None, False), "decline")
        self.assertEqual(cli.review_close_kind("", False), "decline")

    def test_footer_state_labels_and_states(self):
        from types import SimpleNamespace

        ticket = SimpleNamespace(warnings=("formula",), backups=())
        batch = SimpleNamespace(requests=[{}], deletions=[], overwrites=0, rich=[])
        base = dict(choosable=True, selected_count=1, group_count=2, shown=True,
                    ticket=ticket, batch=batch, session_present=True,
                    groups=[[0], [1]], selected=(True, False), rejected_groups=set(),
                    has_execute=True, has_reject=True, backup_ok=True)
        state = cli.footer_state(**base)
        self.assertEqual(state["summary"], "選択 1 / 2 件")
        self.assertEqual(state["banner"], (False, "注意　数式の入力あり"))
        self.assertEqual(state["close_label"], "今回は見送る")
        self.assertEqual(state["execute_label"], "1 件を適用")
        self.assertEqual(state["execute_state"], "normal")
        self.assertEqual(state["execute_style"], "Primary.TButton")
        self.assertEqual(state["reject_label"], "選択を却下（1 件）")
        self.assertEqual(state["reject_state"], "normal")
        self.assertEqual(state["backup_state"], "normal")
        # An empty batch closes as 閉じる and cannot execute.
        empty_batch = SimpleNamespace(requests=[], deletions=[], overwrites=0, rich=[])
        empty = cli.footer_state(**{**base, "batch": empty_batch})
        self.assertEqual(empty["close_label"], "閉じる")
        self.assertEqual(empty["execute_state"], "disabled")
        # Nothing approvable on screen: no banner, disabled execute and backup.
        hidden = cli.footer_state(**{**base, "shown": False, "session_present": False,
                                     "backup_ok": False})
        self.assertEqual(hidden["close_label"], "閉じる")
        self.assertEqual(hidden["execute_state"], "disabled")
        self.assertEqual(hidden["backup_state"], "disabled")
        self.assertIsNone(hidden["banner"])

    def test_group_captions_kinds(self):
        from types import SimpleNamespace

        plan = SimpleNamespace(changes=[{"sheet": "明細", "group": "入力"},
                                        {"sheet": "別表", "group": "集計"}])
        current = SimpleNamespace(op_ids=[0, 1], tab_title=lambda name: name)
        captions = cli.group_captions(plan, current, [[0], [1]], [False, True], {0})
        self.assertEqual([kind for _text, kind in captions], ["rejected", "danger"])
        self.assertTrue(captions[0][0].startswith("【却下済み】変更 1．入力・明細"))
        self.assertTrue(captions[1][0].startswith("【削除・消去】変更 2．集計・別表"))

    def test_duplicate_append_gate_defaults_off_and_texts(self):
        import time as _time
        from datetime import datetime
        from types import SimpleNamespace

        proposal = SimpleNamespace(changes=[{"op": "append"}, {"op": "write"}])
        groups = [[0], [1]]
        append_groups = cli.duplicate_append_groups(proposal, groups)
        self.assertEqual(append_groups, (0,))
        selected = (True, True)
        # Default (not permitted): every append group is forced off, others stay.
        gated = cli.gated_picks(selected, append_groups, False)
        for index, group in enumerate(groups):
            if index in append_groups:
                self.assertFalse(gated[index])
            else:
                self.assertTrue(gated[index])
        # Permitted: the person's selection stands as chosen.
        self.assertEqual(cli.gated_picks(selected, append_groups, True), selected)
        created = 1767225600  # fixed epoch for the date rendering below
        date = datetime.fromtimestamp(created).strftime("%Y-%m-%d")
        self.assertEqual(cli.duplicate_append_text("applied", created),
                         f"前回（{date}）と同じ内容の追記です")
        self.assertEqual(cli.duplicate_append_text("applied"), "前回と同じ内容の追記です")
        self.assertEqual(cli.duplicate_append_text("unknown", created),
                         "前回と同じ内容の追記ですが，結果が不明です")
        self.assertEqual(cli.duplicate_append_text("none", created), "")
        self.assertIn(date, cli.duplicate_append_tooltip("applied", created))
        self.assertIn("管理画面", cli.duplicate_append_tooltip("unknown", created, "att-x"))
        self.assertEqual(cli.append_date_text(0), "")
        self.assertTrue(cli.append_date_text(_time.time()))

    def test_picker_sash_minimum(self):
        # 29px checkbox + 80px reject button + 160px heading + 6px scrollbar + 18px settling.
        self.assertEqual(cli.picker_sash_minimum(500, 200, 29, 80), 500 - 200 + 29 + 80 + 184)

    def test_group_reason_explains_grouping_causes(self):
        # Single op has no grouping reason.
        single = plan(op("write", "明細", range="A1", values=[[1]]))
        single_cur = sheet_review.ReviewSelection(single, cli.approval_groups(single), [True])
        self.assertEqual(cli.group_reason(single, single_cur, [0]), "")

        # New tab + write into it.
        new_tab = plan(ADD, op("write", "入力", range="A1", values=[["項目"]]))
        new_cur = sheet_review.ReviewSelection(new_tab, cli.approval_groups(new_tab), [True])
        self.assertIn("新しいタブ（入力）", cli.group_reason(new_tab, new_cur, [0, 1]))

        # Same existing tab without explicit group.
        same_tab = plan(op("write", "明細", range="A1", values=[[1]]),
                        op("write", "明細", range="A2", values=[[2]]))
        same_cur = sheet_review.ReviewSelection(same_tab, cli.approval_groups(same_tab), [True])
        self.assertIn("同じタブ（明細）", cli.group_reason(same_tab, same_cur, [0, 1]))

        # Explicit group label across tabs.
        labeled = ChangePlan(SID, "組", {"明細": 0, "別": 1}, [
            op("write", "明細", range="A1", values=[[1]], group="集計更新"),
            op("write", "別", range="A1", values=[[2]], group="集計更新"),
        ])
        lab_cur = sheet_review.ReviewSelection(labeled, cli.approval_groups(labeled), [True])
        self.assertIn("同じグループ（集計更新）", cli.group_reason(labeled, lab_cur, [0, 1]))

        # Same named range ID must not leak the raw ID.
        from types import SimpleNamespace
        ranged = SimpleNamespace(tabs={"明細": 0}, changes=[
            op("redefine", range="A1:B2", name="単価", id="internal-range-99", group="a"),
            op("unname", name="単価", id="internal-range-99", group="b"),
        ])
        rng_cur = SimpleNamespace(tab_title=lambda name: name)
        rng_reason = cli.group_reason(ranged, rng_cur, [0, 1])
        self.assertIn("同じ名前付き範囲", rng_reason)
        self.assertNotIn("internal-range-99", rng_reason)

        # Pivot + source tab should cite pivot relation without duplicating same-tab wording.
        piv = plan(op("add", "部門別", rows=10, cols=5),
                   op("pivot", "部門別", source="明細", area="A1:D10", groups=["A"], metrics=[["SUM", "D", "計"]]),
                   op("write", "明細", range="A1", values=[[1]]))
        piv_cur = sheet_review.ReviewSelection(piv, cli.approval_groups(piv), [True])
        piv_reason = cli.group_reason(piv, piv_cur, [0, 1, 2])
        self.assertIn("ピボットと元データ（明細）", piv_reason)
        self.assertNotIn("同じタブ（明細）", piv_reason)

        # Direct formula reference across explicit groups.
        ref = ChangePlan(SID, "参照", {"明細": 0, "集計": 1}, [
            op("add", "新明細", rows=5, cols=2, group="a"),
            op("write", "集計", range="A1", values=[[{"formula": "=新明細!A1"}]], group="b"),
        ])
        ref_cur = sheet_review.ReviewSelection(ref, cli.approval_groups(ref), [True])
        self.assertIn("数式が変更対象のタブ・名前付き範囲を参照", cli.group_reason(ref, ref_cur, [0, 1]))

        # Uncertain formula (INDIRECT) with a tab definition.
        dyn = ChangePlan(SID, "動的", {"明細": 0}, [
            op("add", "補助", rows=5, cols=2, group="a"),
            op("write", "明細", range="A1", values=[[{"formula": '=INDIRECT("補助!A1")'}]], group="b"),
        ])
        dyn_cur = sheet_review.ReviewSelection(dyn, cli.approval_groups(dyn), [True])
        self.assertIn("参照先を確定できない数式", cli.group_reason(dyn, dyn_cur, [0, 1]))

    def test_modal_child_open_module_function(self):
        from spsheet_core.task_shell import mark_modeless, modal_child_open

        class FakeWidget:
            def __init__(self, cls="Frame", children=(), exists=True, grab=None):
                self.cls, self.children, self.exists, self.grab = cls, list(children), exists, grab

            def winfo_class(self):
                return self.cls

            def winfo_exists(self):
                return self.exists

            def winfo_children(self):
                return list(self.children)

            def grab_current(self):
                return self.grab

        self.assertFalse(modal_child_open(None))
        self.assertFalse(modal_child_open(FakeWidget("Tk", [FakeWidget()])))
        self.assertTrue(modal_child_open(FakeWidget("Tk", [FakeWidget("Toplevel")])))
        self.assertFalse(modal_child_open(FakeWidget("Tk", [FakeWidget("Toplevel", exists=False)])))
        holder = FakeWidget()
        self.assertTrue(modal_child_open(FakeWidget("Tk", [FakeWidget()], grab=holder)))
        modeless = mark_modeless(FakeWidget("Toplevel"))
        self.assertFalse(modal_child_open(FakeWidget("Tk", [modeless])))
        self.assertTrue(modal_child_open(FakeWidget("Tk", [modeless], grab=modeless)))
        nested = mark_modeless(FakeWidget("Toplevel", [FakeWidget("Toplevel")]))
        self.assertTrue(modal_child_open(FakeWidget("Tk", [nested])))

    def test_shared_discard_helpers_and_committed_guard(self):
        from spsheet_core import task_shell

        # selection_differs handles both index sequences and sets, ignoring settled items.
        self.assertFalse(task_shell.selection_differs((True, False, True), (False, False, True), ignored={0}))
        self.assertTrue(task_shell.selection_differs((True, False, True), (True, True, True), ignored={0}))
        self.assertFalse(task_shell.selection_differs({1, 2}, {2}, ignored={1}))
        self.assertTrue(task_shell.selection_differs({1, 2}, {1}))

        # unsaved_items collects every at-risk item once, respecting feedback_sent.
        self.assertEqual(task_shell.unsaved_items(), ())
        self.assertEqual(
            task_shell.unsaved_items(
                selection_changed=True, future_permission=True,
                feedback_texts=("  ", "メモ"), input_text="コード", extras=("バックアップの選択",),
            ),
            ("選択の変更", "次回以降の設定", "AIへのメッセージ", "入力した内容", "バックアップの選択"),
        )
        self.assertEqual(
            task_shell.unsaved_items(selection_changed=True, feedback_texts=("メモ",), feedback_sent=True),
            ("選択の変更",),
        )

        # confirm_discard skips prompting when empty and defaults to Cancel otherwise.
        ask = Mock(return_value=False)
        self.assertTrue(task_shell.confirm_discard(None, (), ask=ask))
        ask.assert_not_called()
        self.assertFalse(task_shell.confirm_discard(None, ("選択の変更",), ask=ask))
        ask.assert_called_once()
        self.assertEqual(ask.call_args.kwargs["default"], "cancel")
        self.assertIn("選択の変更", ask.call_args.args[1])

        # has_unsaved_close_input delegates selection_changed and backup_changed too.
        self.assertTrue(cli.has_unsaved_close_input("", selection_changed=True))
        self.assertTrue(cli.has_unsaved_close_input("", backup_changed=True))
        self.assertFalse(cli.has_unsaved_close_input("", (), feedback_sent=True, selection_changed=False))

        # Committed shells skip before_cancel; re-entrant _request_cancel runs once.
        shell = object.__new__(task_shell.TaskReviewShell)
        calls = []
        shell._cancel = lambda: calls.append("cancel")
        shell.before_cancel = lambda: (calls.append("hook"), True)[1]
        shell.mark_committed()
        shell._request_cancel()
        self.assertEqual(calls, ["cancel"])

        shell2 = object.__new__(task_shell.TaskReviewShell)
        reentrant_calls = []

        def nested_hook():
            reentrant_calls.append("hook")
            shell2._request_cancel()
            return False

        shell2._cancel = lambda: reentrant_calls.append("cancel")
        shell2.before_cancel = nested_hook
        shell2._request_cancel()
        self.assertEqual(reentrant_calls, ["hook"])


def _fake_reviewed(formula):
    from types import SimpleNamespace

    model = (
        ReviewRow("目的　合成の確認", "heading"),
        ReviewRow("画面に表示しない行", "heading"),
        ReviewRow(f"    B2　旧 → 新 {formula}", "warn", "変更 6．入力　明細", 5, "detail"),
        ReviewRow("    A1　1 → 2", None, "op", 0, "detail"),
    )
    ticket = SimpleNamespace(
        warnings=("deletion_or_clear", "existing_value_overwrite", "formula", "rich_text_loss"),
        backups=(("b1", 1), ("b2", 2), ("b3", 3), ("b4", 4)), render_model=model, impacts=())
    batch = SimpleNamespace(requests=[{}], deletions=[1], overwrites=12, rich=[1, 2, 3], names={})
    return SimpleNamespace(title="合成台帳", batch=batch, ticket=ticket)


def _review_plan():
    long_label = "連動した長い変更名これはテスト用の合成ラベルですabc"
    changes = [dict(op="write", sheet="明細", range=f"A{i + 1}", values=[[i]], group=long_label)
               for i in range(5)]
    changes += [dict(op="write", sheet=name, range="A1", values=[[1]])
                for name in ("別表一", "別表二", "別表三", "別表四", "別表五")]
    tabs = {"明細": 0, "別表一": 1, "別表二": 2, "別表三": 3, "別表四": 4, "別表五": 5}
    return ChangePlan(SID, "合成目的", tabs, changes)


def _review_session():
    session = Mock()
    session.formula_analyses = {}
    session.reviewed = None
    session.reviewed_plan = None
    session.submitted = False
    session.error = None
    session.store.mode.return_value = "許可"
    return session


class SheetsReviewGuiTest(unittest.TestCase):
    """Real Tk paths for the Sheets review screen (synthetic data only)."""

    def _run_review(self, script, *, target, session=None, with_shell=False, plan=None):
        import tkinter as tk

        from spsheet_core.task_shell import TaskReviewShell
        from tk_support import pump, raise_first, tk_root

        tk_root().destroy()  # skip unless GUI tests are enabled, as elsewhere
        errors = []
        original_mainloop = tk.Tk.mainloop
        shell = TaskReviewShell()
        self.addCleanup(shell.destroy)

        def drive(root):
            root.report_callback_exception = lambda *args: errors.append(args[1] if len(args) > 1 else args)

            def run_script():
                try:
                    script(root, shell) if with_shell else script(root)
                except Exception as exc:  # surfaced by raise_first below
                    errors.append(exc)
                finally:
                    try:
                        root.quit()
                    except tk.TclError:
                        pass

            root.after(300, run_script)
            root.after(15000, lambda: (errors.append(TimeoutError("review screen still open")), root.quit()))
            original_mainloop(root)

        session = session if session is not None else _review_session()
        with patch.object(tk.Tk, "mainloop", drive), patch.object(cli, "target", target):
            code = cli.review_details(plan or _review_plan(), Mock(), shell=shell,
                                      session=session, project="合成案件")
        raise_first(errors)
        return shell, session, code

    def test_details_pane_is_read_only_but_copy_and_navigation_work(self):
        import tkinter as tk
        from tkinter import ttk

        from tk_support import find_named, pump, widgets

        formula = ("=" + "SUM(A1:A9)+" * 54)[:437]
        reviewed = _fake_reviewed(formula)
        self.assertEqual(len(formula), 437)

        def script(root):
            pump(root, 3)
            details = next(w for w in widgets(root) if isinstance(w, tk.Text))
            search = next(w for w in widgets(root)
                          if isinstance(w, ttk.Entry) and w.cget("textvariable"))
            self.assertEqual(str(details.cget("state")), "disabled")
            before = details.get("1.0", "end-1c")
            for sequence in ("<<Clear>>", "<<PasteSelection>>", "<<Cut>>", "<<Paste>>", "<<Undo>>",
                             "<KeyPress-x>", "<Delete>", "<BackSpace>"):
                details.event_generate(sequence, when="tail")
            pump(root, 3)
            self.assertEqual(details.get("1.0", "end-1c"), before)
            # Ctrl+F in the read-only pane moves focus to the search field.
            details.focus_force()
            pump(root, 2)
            details.event_generate("<Control-f>", when="tail")
            pump(root, 2)
            self.assertIs(root.focus_get(), search)
            self.assertEqual(details.get("1.0", "end-1c"), before)
            # Copy, arrows, PageDown and Tab still work on the disabled pane.
            details.focus_force()
            details.tag_add("sel", "1.0", "1.3")
            root.clipboard_clear()
            root.clipboard_append("sentinel")
            details.event_generate("<<Copy>>", when="tail")
            pump(root, 2)
            self.assertEqual(root.clipboard_get(), "接続先")
            details.focus_force()
            details.mark_set("insert", "1.0")
            pump(root, 2)
            yview = details.yview()
            details.event_generate("<Down>", when="tail")
            pump(root, 2)
            moved_down = details.index("insert") != "1.0" or details.yview() != yview
            self.assertTrue(moved_down, "Down arrow must move in the read-only pane")
            details.event_generate("<Next>", when="tail")
            pump(root, 2)
            self.assertTrue(details.index("insert") != "1.0" or details.yview()[0] > 0,
                            "PageDown must move in the read-only pane")
            details.focus_force()
            pump(root, 2)
            details.event_generate("<Tab>", when="tail")
            pump(root, 2)
            self.assertIsNot(root.focus_get(), details)
            find_named(root, "decline").invoke()

        _shell, _session, code = self._run_review(script, target=lambda *_a, **_k: reviewed)
        self.assertEqual(code, 1)

    def test_screen_end_releases_debounce_poll_and_find_binding(self):
        import time
        import tkinter as tk
        from tkinter import ttk

        from tk_support import find_named, pump, widgets

        formula = ("=" + "SUM(A1:A9)+" * 54)[:437]
        reviewed = _fake_reviewed(formula)
        calls = []

        def target(*_args, **_kwargs):
            calls.append(1)
            if len(calls) > 1:  # the re-read after a selection change is slow
                time.sleep(0.4)
            return reviewed

        errors = []

        def script(root):
            root.report_callback_exception = lambda *args: errors.append(args[1] if len(args) > 1 else args)
            pump(root, 3)
            search = next(w for w in widgets(root)
                          if isinstance(w, ttk.Entry) and w.cget("textvariable"))
            search.insert(0, "zzz")  # schedules the 180ms search debounce
            deny = next(w for w in widgets(root) if isinstance(w, ttk.Button)
                        and w.cget("text") == "却下")
            row = deny.master
            checkbox = next(w for w in row.winfo_children() if isinstance(w, ttk.Checkbutton))
            checkbox.invoke()  # starts the slow re-read and its 50ms poll
            with patch("tkinter.messagebox.askokcancel", return_value=True):
                find_named(root, "decline").invoke()  # close before either fires

        shell, _session, code = self._run_review(script, target=target)
        self.assertEqual(code, 1)
        # The same shell now builds the next screen; nothing from the closed
        # screen may fire into its destroyed widgets.
        root = shell.root
        layout = shell.screen("次の画面", 800, 600, min_width=400, min_height=300, heading="次の画面")
        self.assertEqual(root.bind("<Control-f>"), "")
        root.event_generate("<Control-f>", when="tail")
        for _ in range(60):
            pump(root, 1)
            time.sleep(0.01)
        self.assertEqual(errors, [])
        texts = [w.cget("text") for w in widgets(root) if isinstance(w, ttk.Label)]
        self.assertIn("次の画面", texts)
        self.assertTrue(layout.body.winfo_exists())

    def test_minimum_window_shows_one_full_row_and_formula_head(self):
        import tkinter as tk

        from tk_support import find_named, pump, widgets

        formula = ("=" + "SUM(A1:A9)+" * 54)[:437]
        reviewed = _fake_reviewed(formula)

        def script(root):
            root.geometry("720x480")
            pump(root, 5)
            self.assertEqual((root.winfo_width(), root.winfo_height()), (720, 480))
            cards = [w for w in widgets(root) if isinstance(w, tk.Canvas)
                     and len(w.winfo_children()) == 1]
            picker = next(canvas for canvas in cards
                          if len(root.nametowidget(canvas.itemcget(canvas.find_all()[0], "window")
                                                   ).winfo_children()) == 6)
            window = root.nametowidget(picker.itemcget(picker.find_all()[0], "window"))
            first_row = window.winfo_children()[0]
            self.assertLessEqual(first_row.winfo_y() + first_row.winfo_height(),
                                 picker.winfo_height(),
                                 "first picker row (incl. its reject button) must be fully visible")
            details = next(w for w in widgets(root) if isinstance(w, tk.Text))
            self.assertTrue(details.get("3.0", "3.0 lineend").startswith("変更 6　B2　"))
            bbox = details.bbox("3.0")
            self.assertIsNotNone(bbox, "formula head must be on screen")
            self.assertLessEqual(bbox[1] + bbox[3], details.winfo_height())
            find_named(root, "decline").invoke()

        _shell, _session, code = self._run_review(script, target=lambda *_a, **_k: reviewed)
        self.assertEqual(code, 1)

    def test_permission_reset_notice_cleared_when_panel_closed(self):
        import tkinter as tk
        from tkinter import ttk

        from tk_support import find_named, pump, widgets

        reviewed = _fake_reviewed("=SUM(A1:A9)")
        session = _review_session()

        def script(root):
            pump(root, 3)
            perm_toggle = next(w for w in widgets(root) if isinstance(w, ttk.Button)
                               and str(w.cget("text")).endswith("次回以降の設定"))
            perm_toggle.invoke()
            # The screen captured this session's on_choice when it showed the panel.
            on_choice = session.options.call_args.kwargs["on_choice"]
            on_choice("詳細設定 1 件")
            deny = next(w for w in widgets(root) if isinstance(w, ttk.Button)
                        and w.cget("text") == "却下")
            checkbox = next(w for w in deny.master.winfo_children() if isinstance(w, ttk.Checkbutton))
            checkbox.invoke()  # selection change resets the saved choice
            pump(root, 2)
            self.assertIn("選択が変わったため今回のみに戻しました", str(perm_toggle.cget("text")))
            perm_toggle.invoke()  # closing the panel acknowledges the notice
            pump(root, 3)
            self.assertNotIn("選択が変わったため今回のみに戻しました", str(perm_toggle.cget("text")))
            with patch("tkinter.messagebox.askokcancel", return_value=True):
                find_named(root, "decline").invoke()

        _shell, _session, code = self._run_review(
            script, target=lambda *_a, **_k: reviewed, session=session)
        self.assertEqual(code, 1)

    def test_feedback_dialogs_use_visible_parent_after_aux_withdrawn(self):
        import tkinter as tk

        from spsheet_core import feedback as feedback_module
        from tk_support import pump, tk_root

        root = tk_root()
        self.addCleanup(root.destroy)
        self.addCleanup(feedback_module.messages.reset, feedback_module.messages.set(None))
        aux = tk.Toplevel(root)
        notes = feedback_module.Feedback(aux)
        aux.withdraw()
        pump(root, 3)
        notes.entry.insert(0, "x" * 501)
        with patch("tkinter.messagebox.showerror") as showerror:
            self.assertFalse(notes.commit())
        self.assertIs(showerror.call_args.kwargs["parent"], root)
        with patch("tkinter.messagebox.askokcancel", return_value=True) as askokcancel:
            self.assertTrue(notes.discard())
        self.assertIs(askokcancel.call_args.kwargs["parent"], root)

    def test_feedback_pending_texts_tracks_live_entry_and_clear_skips_prompt(self):
        from tkinter import ttk
        from spsheet_core import feedback as feedback_module
        from tk_support import tk_root

        root = tk_root()
        self.addCleanup(root.destroy)
        self.addCleanup(feedback_module.messages.reset, feedback_module.messages.set(None))
        # Two targets (overall + one change) render segmented buttons; three keep a combobox.
        notes = feedback_module.Feedback(root, ["変更 1"])
        self.assertNotIsInstance(notes.selector, ttk.Combobox)
        notes.entry.insert(0, "下書き")
        notes.selector_buttons["1"].invoke()  # saves target 0, moves to target 1
        notes.entry.insert(0, "別の宛先")
        notes.selector_buttons["0"].invoke()  # saves target 1, returns to target 0
        notes.entry.delete(0, "end")  # erases target 0 live without switching again
        self.assertEqual(notes.pending_texts(), ("別の宛先",))
        notes.selector_buttons["1"].invoke()
        notes.entry.delete(0, "end")
        self.assertEqual(notes.pending_texts(), ())
        many = feedback_module.Feedback(root, ["変更 1", "変更 2"])
        self.assertIsInstance(many.selector, ttk.Combobox)
        feedback_module.messages.set([{"target": 0, "text": "旧"}])
        with patch("tkinter.messagebox.askokcancel") as ask:
            notes.clear()
        ask.assert_not_called()
        self.assertIsNone(feedback_module.messages.get())

    def test_sheets_review_close_confirms_once_and_preserves_state_on_cancel(self):
        from tkinter import ttk
        from spsheet_core import feedback as feedback_module
        from tk_support import find_named, pump, widgets

        reviewed = _fake_reviewed("=SUM(A1:A9)")
        session = _review_session()

        def script(root, shell):
            pump(root, 3)
            # Change selection and enter an AI message.
            deny = next(w for w in widgets(root) if isinstance(w, ttk.Button)
                        and w.cget("text") == "却下")
            checkbox = next(w for w in deny.master.winfo_children() if isinstance(w, ttk.Checkbutton))
            var_name = str(checkbox.cget("variable"))
            before_val = bool(root.tk.getboolean(root.getvar(var_name)))
            checkbox.invoke()
            after_val = bool(root.tk.getboolean(root.getvar(var_name)))
            self.assertNotEqual(before_val, after_val)
            msg_toggle = next(w for w in widgets(root) if isinstance(w, ttk.Button)
                              and "AIへのメッセージ" in str(w.cget("text")))
            msg_toggle.invoke()
            msg_entry = next(w for w in widgets(root) if type(w) is ttk.Entry
                             and not w.cget("textvariable"))
            msg_entry.insert(0, "理由メモ")
            self.assertEqual(msg_entry.get(), "理由メモ")
            pump(root, 2)

            # Esc cancels once, default=cancel, and preserves both selection and message.
            with patch("tkinter.messagebox.askokcancel", return_value=False) as ask:
                shell._request_escape()
            self.assertEqual(ask.call_count, 1)
            self.assertEqual(ask.call_args.kwargs["default"], "cancel")
            self.assertIn("選択の変更", ask.call_args.args[1])
            self.assertIn("AIへのメッセージ", ask.call_args.args[1])
            self.assertEqual(bool(root.tk.getboolean(root.getvar(var_name))), after_val)
            self.assertEqual(msg_entry.get(), "理由メモ")

            # Explicit decline excludes the sent message from discard items and asks once.
            with patch("tkinter.messagebox.askokcancel", return_value=False) as ask:
                find_named(root, "decline").invoke()
            self.assertEqual(ask.call_count, 1)
            lost_line = ask.call_args.args[1].splitlines()[0]
            self.assertIn("選択の変更", lost_line)
            self.assertNotIn("AIへのメッセージ", lost_line)
            self.assertIn("送信されます", ask.call_args.args[1])
            self.assertEqual(msg_entry.get(), "理由メモ")

            # Confirming Esc closes with a single dialog (no second Feedback.discard prompt).
            with patch("tkinter.messagebox.askokcancel", return_value=True) as ask:
                shell._request_escape()
            self.assertEqual(ask.call_count, 1)

        _shell, _session, code = self._run_review(
            script, target=lambda *_a, **_k: reviewed, session=session, with_shell=True)
        self.assertEqual(code, 1)
        self.assertIsNone(feedback_module.messages.get())

    def test_sheets_review_skips_confirm_after_committed(self):
        from tkinter import ttk
        from tk_support import pump, widgets

        reviewed = _fake_reviewed("=SUM(A1:A9)")
        session = _review_session()

        def script(root, shell):
            pump(root, 3)
            deny = next(w for w in widgets(root) if isinstance(w, ttk.Button)
                        and w.cget("text") == "却下")
            checkbox = next(w for w in deny.master.winfo_children() if isinstance(w, ttk.Checkbutton))
            checkbox.invoke()
            pump(root, 2)
            shell.mark_committed()
            with patch("tkinter.messagebox.askokcancel") as ask:
                shell._request_escape()
            ask.assert_not_called()

        _shell, _session, code = self._run_review(
            script, target=lambda *_a, **_k: reviewed, session=session, with_shell=True)
        self.assertEqual(code, 1)

    def test_sheets_review_merge_loss_starts_unselected_and_manual_selection_is_respected(self):
        import time
        import tkinter as tk
        from tkinter import ttk

        from tk_support import find_named, pump, widgets

        proposal = ChangePlan(SID, "結合の確認", {"明細": 0, "別表": 1}, [
            op("write", range="A1", values=[[1]]),
            op("merge", "別表", range="A1:B1", mode="MERGE_ROWS"),
        ])

        def target(*args, **_kwargs):
            chosen = args[1]
            ops = [item["op"] for item in chosen.changes]
            reviewed = _fake_reviewed("=SUM(A1:A9)")
            if "merge" in ops:
                reviewed.batch.merge_losses = {ops.index("merge") + 1: ["loss"]}
                reviewed.batch.deletions = ["loss"]
            else:
                reviewed.batch.merge_losses = {}
                reviewed.batch.deletions = []
            return reviewed

        def checked(root, index):
            deny = [w for w in widgets(root)
                    if isinstance(w, ttk.Button) and w.cget("text") == "却下"][index]
            box = next(w for w in deny.master.winfo_children()
                       if isinstance(w, ttk.Checkbutton))
            return bool(root.tk.getboolean(root.getvar(str(box.cget("variable"))))), box

        def summary_text(root):
            labels = [str(w.cget("text")) for w in widgets(root)
                      if isinstance(w, ttk.Label)]
            return next((text for text in labels if text.startswith("選択 ")), "")

        def script(root):
            pump(root, 3)
            # The first read showed a merge loss, so that group starts off
            # even though it is no static deletion; the write stays on.
            self.assertTrue(checked(root, 0)[0])
            self.assertFalse(checked(root, 1)[0])
            self.assertIn("1 / 2", summary_text(root))
            # Selecting it by hand is respected on the following read, which
            # still reports the same loss.
            checked(root, 1)[1].invoke()
            for _ in range(100):
                pump(root, 2)
                if checked(root, 1)[0] and "2 / 2" in summary_text(root):
                    break
                time.sleep(0.05)
            self.assertTrue(checked(root, 1)[0])
            self.assertIn("2 / 2", summary_text(root))
            with patch("tkinter.messagebox.askokcancel", return_value=True):
                find_named(root, "decline").invoke()

        _shell, _session, code = self._run_review(script, target=target, plan=proposal)
        self.assertEqual(code, 1)

    def test_sheets_review_last_reject_confirms_backup_discard_before_recording(self):
        import time
        import tkinter as tk
        from tkinter import ttk

        from tk_support import find_named, pump, widgets

        reviewed = _fake_reviewed("=SUM(A1:A9)")
        session = _review_session()

        def deny_buttons(root):
            return [w for w in widgets(root)
                    if isinstance(w, ttk.Button) and w.cget("text") == "却下"]

        def script(root):
            pump(root, 3)
            backup = next(w for w in widgets(root)
                          if isinstance(w, ttk.Checkbutton)
                          and w.cget("text") == "バックアップを追加")
            backup.invoke()
            for _ in range(100):
                pump(root, 2)
                if bool(root.tk.getboolean(root.getvar(str(backup.cget("variable"))))):
                    break
                time.sleep(0.05)
            self.assertTrue(bool(root.tk.getboolean(
                root.getvar(str(backup.cget("variable"))))))
            pump(root, 3)
            # Rejecting non-last groups records without a discard ask.
            # Rejection, selection and button state all change synchronously
            # inside invoke(), so do not pump between rejects: pumping here
            # drives the pending read's poll callback (and its show()) nested
            # inside update(), whose layout churn the same update() must then
            # drain before it can return.
            for _ in range(5):
                with patch("tkinter.messagebox.askyesno", return_value=True) as yes, \
                        patch("tkinter.messagebox.askokcancel",
                              return_value=False) as cancel:
                    deny_buttons(root)[0].invoke()
                    yes.assert_called_once()
                    cancel.assert_not_called()
            self.assertEqual(session.store.reject_groups.call_count, 5)
            # Rejecting the last group would close the screen and lose the
            # backup choice: cancelling that ask records no further veto.
            with patch("tkinter.messagebox.askyesno", return_value=True), \
                    patch("tkinter.messagebox.askokcancel",
                          return_value=False) as cancel:
                deny_buttons(root)[0].invoke()
                cancel.assert_called_once()
                self.assertIn("バックアップの選択", cancel.call_args.args[1])
                self.assertIn("却下は記録されません", cancel.call_args.args[1])
            self.assertEqual(session.store.reject_groups.call_count, 5)
            self.assertTrue(bool(root.tk.getboolean(
                root.getvar(str(backup.cget("variable"))))))
            self.assertTrue(root.winfo_exists())
            self.assertEqual(len(deny_buttons(root)), 1)
            with patch("tkinter.messagebox.askokcancel", return_value=True):
                find_named(root, "decline").invoke()

        _shell, _session, code = self._run_review(
            script, target=lambda *_a, **_k: reviewed, session=session)
        self.assertEqual(code, 1)

    def test_offline_preview_omits_future_permissions_and_uses_named_bold_font(self):
        import tkinter as tk
        from tkinter import font as tkfont, ttk
        from spsheet_core import review_style as ui, task_shell
        from tk_support import pump, tk_root, widgets

        proposal = ChangePlan(SID, "プレビュー", {"明細": 0}, [
            op("add", "部門別", rows=10, cols=5),
        ])
        tk_root().destroy()
        shell = task_shell.TaskReviewShell()
        seen = {}

        def script():
            root = shell.root
            pump(root, 3)
            seen["perm_buttons"] = [
                w for w in widgets(root)
                if isinstance(w, ttk.Button) and "次回以降の設定" in str(w.cget("text"))
            ]
            details = next(w for w in widgets(root) if isinstance(w, tk.Text))
            heading_font = str(details.tag_cget("heading", "font"))
            seen["heading_font"] = heading_font
            seen["heading_family"] = tkfont.nametofont(heading_font, root).actual("family")
            seen["default_family"] = ui.font_family(root)
            seen["status_texts"] = [
                str(w.cget("text")) for w in widgets(root) if isinstance(w, ttk.Label)
            ]
            next(
                w for w in widgets(root) if isinstance(w, ttk.Button) and w.cget("text") == "閉じる"
            ).invoke()

        shell.root.after(20, script)
        try:
            code = cli.review_details(proposal, None, shell=shell, session=None)
        finally:
            shell.destroy()
        self.assertEqual(code, 0)
        self.assertEqual(seen["perm_buttons"], [])
        self.assertEqual(seen["heading_font"], ui.BOLD_FONT)
        self.assertEqual(seen["heading_family"], seen["default_family"])
        self.assertIn("プレビューのみ（変更前の値は未取得）．", seen["status_texts"])
        self.assertNotIn("現在の値を取得中…", seen["status_texts"])

    def test_confirm_impacts_returns_exact_ticket_and_keeps_footer_reachable(self):
        import tkinter as tk
        from types import SimpleNamespace
        from spsheet_core import review_style as ui
        from tk_support import find_button, pump, tk_root, widgets

        root = tk_root()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        ui.configure(root)
        root.deiconify()
        ticket = SimpleNamespace(impacts=("グラフ \"明細\"!A1:C5", "結合範囲 \"明細\"!A1:B2"))

        def drive(action, result_holder):
            def step():
                dialog = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
                pump(dialog, 4)
                body = next(w for w in widgets(dialog) if isinstance(w, tk.Text))
                self.assertEqual(str(body.cget("relief")), "flat")
                self.assertEqual(str(body.cget("highlightbackground")), ui.LINE)
                for label in ("戻る", "影響を承認して適用"):
                    btn = find_button(dialog, label)
                    self.assertEqual(ui.control_clip_issues(dialog, btn), (), label)
                dialog.geometry("{}x{}".format(*dialog.minsize()))
                pump(dialog, 4)
                for label in ("戻る", "影響を承認して適用"):
                    btn = find_button(dialog, label)
                    self.assertEqual(ui.control_clip_issues(dialog, btn), (), label)
                find_button(dialog, action).invoke()

            root.after(20, step)
            result_holder.append(cli.confirm_impacts(root, ticket, SID, "合成データ"))

        cancelled, accepted = [], []
        drive("戻る", cancelled)
        drive("影響を承認して適用", accepted)
        self.assertIsNone(cancelled[0])
        self.assertIs(accepted[0], ticket)

    def test_permission_options_uses_single_custom_control(self):
        import tkinter as tk
        from tkinter import ttk
        from spsheet_core import review_style as ui
        from spsheet_write import gui
        from tk_support import tk_root, widgets

        root = tk_root()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        ui.configure(root)
        frame = ttk.Frame(root)
        frame.pack()
        proposal = plan(ADD)
        reviewed = cli.target(Mock(fetch_sheet_metadata=Mock(return_value=metadata())), proposal)
        store = Mock()
        store.required.return_value = ({"create"}, False)
        with patch.object(gui, "edit_permissions", return_value={"rules": {"create": ("許可", 0)}}) as edit:
            collect = gui.permission_options(frame, proposal, reviewed, store)
            all_widgets = list(widgets(frame))
            self.assertEqual([w for w in all_widgets if isinstance(w, ttk.Button)], [])
            custom = next(w for w in all_widgets if isinstance(w, ttk.Radiobutton) and str(w.cget("value")) == "custom")
            custom.invoke()
            edit.assert_called_once()
            self.assertEqual(collect(), {"rules": {"create": ("許可", 0)}})
        with patch.object(gui, "edit_permissions", return_value={}):
            frame2 = ttk.Frame(root)
            frame2.pack()
            collect2 = gui.permission_options(frame2, proposal, reviewed, store)
            custom2 = next(w for w in widgets(frame2) if isinstance(w, ttk.Radiobutton) and str(w.cget("value")) == "custom")
            custom2.invoke()
            self.assertEqual(collect2(), {})


if __name__ == "__main__":
    unittest.main()
