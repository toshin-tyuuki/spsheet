"""Synthetic regression tests for merge-loss initial selection and for the
discard confirmation when rejecting the last remaining group(s) closes the
Sheets review screen. No real spreadsheet, network or history database."""

import unittest
from unittest.mock import Mock

from spsheet_write import cli
from spsheet_write.changes import (
    ChangePlan,
    approval_groups,
    default_choices,
    merge_loss_indices,
    observed_rows,
    selected_plan,
)
from test_changes import ADD, op, plan
from test_write import SID, metadata


def merge_proposal():
    return plan(op("merge", range="A1:C1", mode="MERGE_ROWS"))


def ranged(cells):
    return {
        "spreadsheetId": SID,
        "sheets": [
            {
                "properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                "data": [{"startRow": 0, "startColumn": 0, "rowData": [{"values": cells}]}],
            }
        ],
    }


class MergeLossDefaultChoicesTest(unittest.TestCase):
    def test_existing_merge_with_loss_starts_unselected_without_loss_stays_selected(self):
        proposal = merge_proposal()
        groups = approval_groups(proposal)
        self.assertEqual(default_choices(proposal, groups, {1: ["loss"]}), [False])
        self.assertEqual(default_choices(proposal, groups, {1: []}), [True])
        self.assertEqual(default_choices(proposal, groups, {}), [True])
        self.assertEqual(default_choices(proposal, groups), [True])

    def test_manual_merge_respects_delete_ban_only_when_lossy(self):
        from test_auto import AutoTest

        for cell, sends in (
            ({}, 1),
            ({"note": "残す"}, 0),
            ({"userEnteredValue": {"numberValue": 0}}, 0),
            ({"effectiveValue": {"stringValue": "計算結果"}}, 0),
            ({"effectiveValue": {"stringValue": ""}}, 1),
            ({"dataValidation": {"condition": {"type": "ONE_OF_LIST"}}}, 0),
            ({"userEnteredFormat": {"textFormat": {"bold": True}}}, 1),
        ):
            with self.subTest(cell=cell):
                trial = AutoTest()
                trial.setUp()
                try:
                    trial.store.update(SID, {"delete": ("禁止", 0)})
                    trial.http.fetch_sheet_metadata.side_effect = [metadata(), ranged([{}, cell, {}])] * 3
                    result = trial.accepting(merge_proposal())
                    self.assertEqual(trial.http.batch_update.call_count, sends)
                    self.assertEqual(result.status, "applied" if sends else "rejected")
                finally:
                    trial.doCleanups()

    def test_snapshot_merge_losses_drive_default_choices(self):
        proposal = merge_proposal()
        groups = approval_groups(proposal)
        lost = ranged(
            [{"userEnteredValue": {"stringValue": "見出し"}}, {"userEnteredValue": {"stringValue": "消失値"}}, {}]
        )
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata(), lost]
        reviewed = cli.target(http, proposal)
        self.assertTrue(reviewed.batch.merge_losses)
        self.assertEqual(default_choices(proposal, groups, reviewed.batch.merge_losses), [False])

        empty = ranged([{"userEnteredValue": {"stringValue": "見出し"}}, {}, {}])
        http = Mock()
        http.fetch_sheet_metadata.side_effect = [metadata(), empty]
        reviewed = cli.target(http, proposal)
        self.assertFalse(reviewed.batch.merge_losses)
        self.assertEqual(default_choices(proposal, groups, reviewed.batch.merge_losses), [True])

    def test_snapshot_merge_losses_include_effective_only_and_validation_only(self):
        proposal = merge_proposal()
        groups = approval_groups(proposal)

        def reviewed_with(second):
            data = ranged([{"userEnteredValue": {"stringValue": "見出し"}}, second, {}])
            http = Mock()
            http.fetch_sheet_metadata.side_effect = [metadata(), data]
            reviewed = cli.target(http, proposal)
            fields = http.fetch_sheet_metadata.call_args_list[-1].kwargs["params"]["fields"]
            return reviewed, fields

        for cell in (
            {"effectiveValue": {"numberValue": 3}},
            {"effectiveValue": {"stringValue": "計算結果"}},
            {"dataValidation": {"condition": {"type": "ONE_OF_LIST"}}},
        ):
            with self.subTest(cell=cell):
                reviewed, fields = reviewed_with(cell)
                self.assertTrue(reviewed.batch.merge_losses)
                self.assertEqual(default_choices(proposal, groups, reviewed.batch.merge_losses), [False])
                self.assertIn("dataValidation", fields)
        for cell in (
            {"effectiveValue": {"stringValue": ""}},
            {"userEnteredFormat": {"textFormat": {"bold": True}}},
            {},
        ):
            with self.subTest(cell=cell):
                reviewed, _ = reviewed_with(cell)
                self.assertFalse(reviewed.batch.merge_losses)
                self.assertEqual(default_choices(proposal, groups, reviewed.batch.merge_losses), [True])

    def test_snapshot_directional_merge_keeps_each_anchor_only_cell(self):
        # MERGE_ROWS keeps one anchor per row and MERGE_COLUMNS one per
        # column: an effective-value-only cell on a kept anchor is not a
        # loss, but the same cell on a discarded position is.
        effective = {"effectiveValue": {"stringValue": "保持"}, "pivotTable": {"source": {}}}
        for mode, kept, lost in (("MERGE_ROWS", (1, 0), (0, 1)), ("MERGE_COLUMNS", (0, 1), (1, 0))):
            proposal = plan(op("merge", range="A1:B2", mode=mode))
            for (row, col), expected in ((kept, False), (lost, True)):
                rows = [{"values": [{}, {}]} for _ in range(2)]
                rows[row]["values"][col] = effective
                data = ranged([{}, {}])
                data["sheets"][0]["data"][0]["rowData"] = rows
                http = Mock()
                http.fetch_sheet_metadata.side_effect = [metadata(), data]
                reviewed = cli.target(http, proposal)
                self.assertEqual(bool(reviewed.batch.merge_losses), expected)
                self.assertIn("pivotTable", http.fetch_sheet_metadata.call_args.kwargs["params"]["fields"])
                (shown,) = [
                    line for _, line in observed_rows(proposal, reviewed.batch, reviewed.previous) if "保持" in line
                ]
                self.assertIn("失われます" if expected else "残ります", shown)

    def test_merge_loss_on_a_tab_created_by_the_plan_is_ignored(self):
        proposal = plan(op("add", "入力", rows=10, cols=3), op("merge", "入力", range="A1:B1", mode="MERGE_ROWS"))
        groups = approval_groups(proposal)
        self.assertEqual(merge_loss_indices(proposal, {2: ["loss"]}), ())
        self.assertEqual(default_choices(proposal, groups, {2: ["loss"]}), [True])

    def test_static_destructive_still_starts_unselected(self):
        proposal = plan(op("delete"))
        groups = approval_groups(proposal)
        self.assertEqual(default_choices(proposal, groups), [False])
        self.assertEqual(default_choices(proposal, groups, {1: ["loss"]}), [False])

    def test_selected_plan_numbers_map_back_to_original_groups(self):
        proposal = ChangePlan(
            SID,
            "合成",
            {"明細": 0, "別表": 1},
            [
                op("write", range="A1", values=[[1]]),
                op("merge", "別表", range="A1:B1", mode="MERGE_ROWS"),
            ],
        )
        groups = approval_groups(proposal)
        self.assertEqual(groups, [[0], [1]])
        chosen = selected_plan(proposal, groups, [False, True])
        # Within the selected sub-plan the merge is operation 1; in the full
        # plan it is operation 2. Both must resolve to group 1.
        self.assertEqual(cli.merge_loss_groups(proposal, groups, {1: ["loss"]}, chosen._op_ids), (1,))
        self.assertEqual(cli.merge_loss_groups(proposal, groups, {2: ["loss"]}), (1,))
        self.assertEqual(cli.merge_loss_groups(proposal, groups, {}), ())
        self.assertEqual(cli.merge_loss_groups(proposal, groups, None), ())

    def test_subset_plan_maps_loss_to_its_on_screen_group(self):
        # After the first group is rejected/unselected the screen works from
        # the selected sub-plan: its only group is on-screen group 0, even
        # though the original change index is 1.
        proposal = plan(ADD, op("merge", range="A1:B1", mode="MERGE_ROWS"))
        groups = approval_groups(proposal)
        self.assertEqual(groups, [[0], [1]])
        subset = selected_plan(proposal, groups, [False, True])
        self.assertEqual(subset._op_ids, (1,))
        self.assertEqual(approval_groups(subset), [[0]])
        self.assertEqual(cli.merge_loss_groups(subset, approval_groups(subset), {1: ["loss"]}, subset._op_ids), (0,))
        self.assertEqual(cli.merge_loss_groups(subset, approval_groups(subset), {1: ["loss"]}), (0,))

    def test_subset_plan_loss_never_names_the_wrong_group(self):
        # Interpreting the original id (1 or 2) as a position in the subset
        # would turn off the second retained merge -- or nothing -- instead
        # of the merge that actually loses values.
        proposal = ChangePlan(
            SID,
            "合成",
            {"明細": 0, "別表": 1, "第三表": 2},
            [
                op("write", range="A1", values=[[1]]),
                op("merge", "別表", range="A1:B1", mode="MERGE_ROWS"),
                op("merge", "第三表", range="A1:B1", mode="MERGE_ROWS"),
            ],
        )
        groups = approval_groups(proposal)
        self.assertEqual(groups, [[0], [1], [2]])
        subset = selected_plan(proposal, groups, [False, True, True])
        self.assertEqual(subset._op_ids, (1, 2))
        self.assertEqual(approval_groups(subset), [[0], [1]])
        self.assertEqual(cli.merge_loss_groups(subset, approval_groups(subset), {1: ["loss"]}, subset._op_ids), (0,))
        self.assertEqual(cli.merge_loss_groups(subset, approval_groups(subset), {2: ["loss"]}, subset._op_ids), (1,))
        # The same compiled losses read against the original groups still
        # resolve to the original group indices.
        self.assertEqual(cli.merge_loss_groups(proposal, groups, {1: ["loss"]}, subset._op_ids), (1,))
        self.assertEqual(cli.merge_loss_groups(proposal, groups, {2: ["loss"]}, subset._op_ids), (2,))
        # A sub-subset keeps mapping through both levels of original ids.
        sub_subset = selected_plan(subset, approval_groups(subset), [False, True])
        self.assertEqual(sub_subset._op_ids, (2,))
        self.assertEqual(
            cli.merge_loss_groups(subset, approval_groups(subset), {1: ["loss"]}, sub_subset._op_ids), (1,)
        )
        self.assertEqual(
            cli.merge_loss_groups(sub_subset, approval_groups(sub_subset), {1: ["loss"]}, sub_subset._op_ids), (0,)
        )

    def test_gated_off_group_stays_off_when_loss_groups_are_applied(self):
        # A duplicate-append gate (or any group already off) has priority:
        # merge-loss handling only ever turns a selected group off.
        selected = (True, True)
        gated = cli.gated_picks(selected, (1,), False)
        self.assertEqual(gated, (True, False))
        proposal = ChangePlan(
            SID,
            "合成",
            {"明細": 0, "別表": 1},
            [
                op("write", range="A1", values=[[1]]),
                op("merge", "別表", range="A1:B1", mode="MERGE_ROWS"),
            ],
        )
        groups = approval_groups(proposal)
        defaults = default_choices(proposal, groups, {2: ["loss"]})
        self.assertEqual(defaults, [True, False])
        self.assertEqual(list(cli.gated_picks(defaults, (1,), False)), [True, False])


class MergeLossReloadDeselectTest(unittest.TestCase):
    """A loss first shown by a reload must not stay selected by default."""

    def test_first_loss_on_reload_turns_off_default_selected_group(self):
        # The first read failed (or did not include the merge), so no loss
        # was known when the groups started on. Toggling another group
        # triggers the reload that first shows the loss; the merge group
        # was never explicitly selected and must go off, the other stays.
        picks, turned_off = cli.merge_loss_deselect((True, True), (1,), ())
        self.assertEqual(turned_off, (1,))
        self.assertEqual(picks, (True, False))

    def test_manual_selection_is_respected_on_reload(self):
        picks, turned_off = cli.merge_loss_deselect((True, True), (1,), (1,))
        self.assertEqual(turned_off, ())
        self.assertEqual(picks, (True, True))
        # Selecting the other group by hand does not make the merge manual.
        picks, turned_off = cli.merge_loss_deselect((True, True), (1,), (0,))
        self.assertEqual(turned_off, (1,))
        self.assertEqual(picks, (True, False))

    def test_reload_deselect_only_turns_off_never_on(self):
        picks, turned_off = cli.merge_loss_deselect((False, True), (0, 1), ())
        self.assertEqual(turned_off, (1,))
        self.assertEqual(picks, (False, False))
        picks, turned_off = cli.merge_loss_deselect((True, True), (), ())
        self.assertEqual(turned_off, ())
        self.assertEqual(picks, (True, True))

    def test_reload_after_partial_rejection_deselects_only_the_lossy_group(self):
        # Reproducing the screen after a partial rejection: the compiled
        # (subset) loss at position 1 is the first retained group, and the
        # reload rule must turn exactly that group off -- not the other
        # retained merge.
        proposal = ChangePlan(
            SID,
            "合成",
            {"明細": 0, "別表": 1, "第三表": 2},
            [
                op("write", range="A1", values=[[1]]),
                op("merge", "別表", range="A1:B1", mode="MERGE_ROWS"),
                op("merge", "第三表", range="A1:B1", mode="MERGE_ROWS"),
            ],
        )
        groups = approval_groups(proposal)
        subset = selected_plan(proposal, groups, [False, True, True])
        loss_groups = cli.merge_loss_groups(subset, approval_groups(subset), {1: ["loss"]}, subset._op_ids)
        picks, turned_off = cli.merge_loss_deselect((True, True), loss_groups, ())
        self.assertEqual(loss_groups, (0,))
        self.assertEqual(turned_off, (0,))
        self.assertEqual(picks, (False, True))
        # If the person had explicitly selected that first retained group,
        # the same reload respects it.
        picks, turned_off = cli.merge_loss_deselect((True, True), loss_groups, (0,))
        self.assertEqual(turned_off, ())
        self.assertEqual(picks, (True, True))


class RejectCloseDiscardTest(unittest.TestCase):
    def test_backup_choice_counts_on_a_closing_reject(self):
        # The closing reject sends the AI message, so the message itself is
        # not discarded; the backup choice (and permit/selection) still is.
        self.assertEqual(
            cli.close_unsaved_items("", ("申し送り",), feedback_sent=True, backup_changed=True), ("バックアップの選択",)
        )
        self.assertTrue(cli.close_unsaved_items("", ("申し送り",), feedback_sent=True, backup_changed=True))
        self.assertFalse(cli.close_unsaved_items("", ("申し送り",), feedback_sent=True, backup_changed=False))
        self.assertEqual(cli.close_unsaved_items("", feedback_sent=True), ())

    def test_selection_and_permit_choices_count_on_a_closing_reject(self):
        self.assertEqual(cli.close_unsaved_items("", feedback_sent=True, selection_changed=True), ("選択の変更",))
        self.assertEqual(
            cli.close_unsaved_items("", feedback_sent=True, permit_changed=True), ("同じ内容の追記の許可",)
        )
        self.assertTrue(cli.close_unsaved_items("詳細設定 1 件", feedback_sent=True))

    def test_closing_reject_text_states_loss_and_recorded_message(self):
        text = cli.reject_confirmation_text(["変更 1．結合"], 1, discards_input=True)
        self.assertIn("失われます", text)
        self.assertIn("AIへのメッセージは記録されます", text)


if __name__ == "__main__":
    unittest.main()
