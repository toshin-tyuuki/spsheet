"""Headless acceptance for fetch priority, hover updates and mask snapshots (no Tk root)."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

from spsheet_get.cell_args import Suggestion
from spsheet_get.cell_grid import GridView
from spsheet_get.cell_selection import Candidate, CellRange, SelectionStore, SheetInfo, cell, proposal_group_targets
from spsheet_get.review_cells import CellReview

SID = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"


class FakeBody:
    def __init__(self):
        self.calls = []
        self.items = []

    def canvasx(self, value):
        return value

    def canvasy(self, value):
        return value

    def delete(self, tag):
        self.calls.append(("delete", tag))
        if tag == "hover":
            self.items = [item for item in self.items if item != "hover"]

    def create_rectangle(self, _x0, _y0, _x1, _y1, **kwargs):
        self.calls.append(("create_rectangle", kwargs.get("tags")))
        self.items.append(kwargs.get("tags"))


class VisibleFetchPriorityTest(unittest.TestCase):
    def make_app(self, store, holder):
        app = object.__new__(CellReview)
        app.view_timer = None
        app.fetching = False
        app._batch_job = None
        app.failed_box = None
        app._prefetch_queue = []
        app.store = store
        app.grid = SimpleNamespace(
            winfo_exists=lambda: True,
            n_rows=100,
            n_cols=26,
            visible_range=lambda: holder["window"],
        )
        app._read_box = mock.Mock()
        app._search_pending = lambda: False
        app._advance_search = mock.Mock(return_value=False)
        app._sheet_by_title = lambda _title: None
        return app

    def test_initial_and_scrolled_views_plan_only_the_visible_tiles_first(self):
        store = SelectionStore()
        store.reset(SID, ["S"], epoch="e1", sheet_ids={"S": 0})
        holder = {"window": CellRange("S", 1, 1, 15, 8)}
        app = self.make_app(store, holder)

        app._fetch_view()
        first = app._read_box.call_args.args
        self.assertEqual(first, (SID, CellRange("S", 1, 1, 20, 10)))  # not the next 20 rows of prefetch

        store.update(first[1], [])
        store.mark_loaded(first[1])
        app._read_box.reset_mock()
        holder["window"] = CellRange("S", 60, 1, 76, 8)
        app._fetch_view()
        second = app._read_box.call_args.args
        box = second[1]
        self.assertEqual(second[0], SID)
        self.assertLessEqual(box.first_row, 60)
        self.assertGreaterEqual(box.last_row, 76)
        self.assertLessEqual(box.first_col, 1)
        self.assertGreaterEqual(box.last_col, 8)
        # The old row-prefetch window started at the unread tile above the viewport.
        self.assertNotEqual(box.first_row, 21)

    def test_visible_tiles_precede_search_and_background_prefetch(self):
        store = SelectionStore()
        store.reset(SID, ["S"], epoch="e1", sheet_ids={"S": 0})
        holder = {"window": CellRange("S", 1, 1, 15, 8)}
        app = self.make_app(store, holder)
        app._search_pending = lambda: True
        app._advance_search = mock.Mock(return_value=True)
        app._prefetch_queue = [CellRange("S", 80, 1, 85, 2)]

        app._fetch_view()
        self.assertTrue(app._read_box.called)
        app._advance_search.assert_not_called()

        box = app._read_box.call_args.args[1]
        store.update(box, [])
        store.mark_loaded(box)
        app._read_box.reset_mock()
        app._fetch_view()
        app._read_box.assert_not_called()
        app._advance_search.assert_called_once()
        self.assertEqual(app._prefetch_queue, [CellRange("S", 80, 1, 85, 2)])


class HoverPartialUpdateTest(unittest.TestCase):
    def make_grid(self):
        grid = object.__new__(GridView)
        grid.sheet = SheetInfo("S", rows=100, cols=4)
        grid.n_rows, grid.n_cols = 100, 4
        grid.cell_h, grid.head_h = 20, 20
        grid._edges = [0, 120, 240, 360, 480]
        grid.focus_pos = (1, 1)
        grid.hover_pos = None
        grid.anchor = None
        grid.body = FakeBody()
        grid.refresh = mock.Mock()
        return grid

    def test_hover_and_leave_update_only_the_hover_tag(self):
        grid = self.make_grid()
        grid._hover(SimpleNamespace(x=130, y=5))
        self.assertEqual(grid.hover_pos, (1, 2))
        grid.refresh.assert_not_called()
        self.assertIn(("create_rectangle", "hover"), grid.body.calls)
        self.assertEqual(grid.body.items.count("hover"), 1)

        before = len(grid.body.calls)
        grid._hover(SimpleNamespace(x=135, y=6))  # same cell: nothing redrawn
        self.assertEqual(len(grid.body.calls), before)

        grid._hover(SimpleNamespace(x=250, y=5))
        self.assertEqual(grid.hover_pos, (1, 3))
        self.assertEqual(grid.body.calls[-1], ("create_rectangle", "hover"))
        grid.refresh.assert_not_called()

        grid._leave()
        self.assertIsNone(grid.hover_pos)
        self.assertEqual(grid.body.calls[-1], ("delete", "hover"))
        self.assertEqual(grid.body.items.count("hover"), 0)
        grid.refresh.assert_not_called()
        self.assertEqual(grid.focus_pos, (1, 1))


class ChunkMaskSnapshotTest(unittest.TestCase):
    class ImmediateRoot:
        def __init__(self):
            self.after_calls = []

        def after(self, delay, callback):
            self.after_calls.append((delay, callback))
            callback()
            return len(self.after_calls)

    def test_explicit_group_targets_include_every_proposed_coordinate_without_value_checks(self):
        area = CellRange("S", 2, 1, 2, 2)
        self.assertEqual(proposal_group_targets(((area, "生徒"),)),
                         {("S", 2, 1): "生徒", ("S", 2, 2): "生徒"})

    def test_multi_chunk_add_computes_mask_targets_once(self):
        store = SelectionStore()
        store.reset(SID, ["S"], epoch="e1", sheet_ids={"S": 0})
        area = CellRange("S", 1, 1, 200, 26)
        candidates = []
        for row in range(1, 201):
            for col in range(1, 27):
                if (row + col) % 2:
                    candidates.append(Candidate("S", cell(row, col), "input", "number", row * 100 + col,
                                                str(row * 100 + col)))
                else:
                    candidates.append(Candidate("S", cell(row, col), "input", "string", f"v{row}-{col}",
                                                f"v{row}-{col}"))
        store.update(area, candidates)
        store.mark_loaded(area)

        app = object.__new__(CellReview)
        app.store = store
        app._undo_stack, app._redo_stack = [], []
        app._selection_job = None
        app.status = SimpleNamespace(set=mock.Mock())
        app.target_label = "保存対象"
        app._show_cancel_load = mock.Mock()
        app.refresh_selection = mock.Mock()
        app.cancel_load_button = None
        app.root = self.ImmediateRoot()
        app._screen_closing = False
        app._load_ranges_then = lambda areas, on_complete, **kwargs: on_complete()

        suggestion = Suggestion(SID, (area,), groups=((area, "生徒"),))
        with mock.patch.object(store, "mask_targets", wraps=store.mask_targets) as mask_targets:
            app._add_ranges([area], mask_proposal=suggestion)
        self.assertEqual(mask_targets.call_count, 1)
        self.assertGreater(len(app.root.after_calls), 0)  # second chunk ran after scheduling
        self.assertEqual(store.count, area.size)
        self.assertEqual(store.masked_count, area.size)
        self.assertIsNone(app._selection_job)

    def test_between_chunk_value_change_uses_explicit_coordinates_and_apply_groups_check(self):
        class DeferredRoot:
            def __init__(self):
                self.callbacks = []

            def after(self, delay, callback):
                self.callbacks.append((delay, callback))
                return len(self.callbacks)

        store = SelectionStore()
        store.reset(SID, ["S"], epoch="e1", sheet_ids={"S": 0})
        area = CellRange("S", 1, 1, 5001, 1)
        candidates = [Candidate("S", cell(row, 1), "input", "number", row, str(row))
                      for row in range(1, 5001) if row != 100]
        store.update(area, candidates)
        store.mark_loaded(area)

        app = object.__new__(CellReview)
        app.store = store
        app._undo_stack, app._redo_stack = [], []
        app._selection_job = None
        app.status = SimpleNamespace(set=mock.Mock())
        app.target_label = "保存対象"
        app._show_cancel_load = mock.Mock()
        app.refresh_selection = mock.Mock()
        app.cancel_load_button = None
        app.root = DeferredRoot()
        app._screen_closing = False
        app._load_ranges_then = lambda areas, on_complete, **kwargs: on_complete()

        suggestion = Suggestion(SID, (area,), groups=((area, "生徒"),))
        with mock.patch.object(store, "mask_targets", wraps=store.mask_targets) as mask_targets:
            app._add_ranges([area], mask_proposal=suggestion)
        self.assertEqual(mask_targets.call_count, 1)
        self.assertEqual(len(app.root.callbacks), 1)
        self.assertIsNotNone(app._selection_job)

        # A viewport fetch lands between chunk 1 and chunk 2, changing the still
        # unprocessed blank cell into a string.
        store.update(CellRange("S", 5001, 1, 5001, 1),
                     [Candidate("S", "A5001", "input", "string", "now", "now")])
        _delay, callback = app.root.callbacks.pop()
        callback()

        self.assertIsNone(app._selection_job)
        self.assertEqual(store.count, 5001)
        self.assertEqual(store.masked_count, 5000)
        self.assertTrue(store.is_masked(("S", 5001, 1)))
        self.assertEqual(store.group_for(("S", 5001, 1)), "生徒")
        self.assertTrue(store.is_selected(("S", 100, 1)))
        self.assertFalse(store.is_masked(("S", 100, 1)))  # still blank: apply_groups rejects it


class HeadlessModuleTest(unittest.TestCase):
    def test_fetch_and_disclosure_modules_import_without_tk_or_review_screen(self):
        script = """
import sys
sys.modules["tkinter"] = None
sys.modules["spsheet_get.review_cells"] = None
from spsheet_get import cell_fetch, execution, structure_disclosure
from spsheet_get.cell_args import Suggestion
from spsheet_get.cell_selection import parse_range

SID = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
class HTTP:
    def fetch_sheet_metadata(self, spreadsheet_id, params):
        assert params["fields"] == "spreadsheetId," + cell_fetch.SHEET_FIELDS
        return {"spreadsheetId": spreadsheet_id, "sheets": [{"properties": {
            "sheetId": 7, "title": "Tab", "sheetType": "GRID",
            "gridProperties": {"rowCount": 10, "columnCount": 5}}}]}
class Client:
    http_client = HTTP()
resolved, grid_sheets = execution._sheet_ids(Client(), Suggestion(SID, (parse_range("'Tab'!A1:B2"),)))
assert grid_sheets == [("Tab", 7)], grid_sheets
assert len(resolved) == 1 and resolved[0][0] == 7 and resolved[0][1].sheet_id == 7
assert execution._choose_structure_disclosure is structure_disclosure._choose_structure_disclosure
assert cell_fetch.fetch_book_sheets(Client(), SID)[1][0].id == 7
"""
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unsaved_items_helpers_for_cell_and_structure_reviews(self):
        from spsheet_get import review_cells_logic as rcl, structure_disclosure
        from spsheet_get.cell_args import SearchSuggestion
        from spsheet_get.cell_selection import column_label, parse_range
        from spsheet_get.cell_search_panel import SearchSuggestionView

        # Structure disclosure review
        self.assertEqual(
            structure_disclosure.structure_unsaved_items(choice="limited", auto_grant="once"),
            (),
        )
        self.assertEqual(
            structure_disclosure.structure_unsaved_items(choice="full", auto_grant="once"),
            ("選択の変更",),
        )
        self.assertEqual(
            structure_disclosure.structure_unsaved_items(
                choice="limited", allow_manage=False, auto_grant="allow",
            ),
            (),
        )
        self.assertEqual(
            structure_disclosure.structure_unsaved_items(
                choice="full", allow_manage=True, auto_grant="allow",
                feedback_texts=("メモ",), feedback_sent=False,
            ),
            ("選択の変更", "次回以降の設定", "AIへのメッセージ"),
        )
        self.assertEqual(
            structure_disclosure.structure_unsaved_items(
                choice="limited", allow_manage=True, auto_grant="allow",
                feedback_texts=("メモ",), feedback_sent=True,
            ),
            ("次回以降の設定",),
        )
        self.assertEqual(
            structure_disclosure.structure_unsaved_items(
                choice="limited", feedback_texts=("   ",), feedback_sent=False,
            ),
            (),
        )

        # Cell review
        self.assertEqual(rcl.cell_review_unsaved_items(), ())
        self.assertEqual(
            rcl.cell_review_unsaved_items(
                selection_changed=True,
                unadded_masks=True,
                ignore_proposed_masks=True,
                denials_changed=True,
                search_edited=True,
                feedback_texts=("連絡事項",),
                feedback_sent=False,
            ),
            ("選択の変更", "AIへのメッセージ", "未追加セルの仮名化",
             "AIの仮名化提案の無視設定", "却下候補の選択", "検索提案の入力"),
        )
        self.assertEqual(
            rcl.cell_review_unsaved_items(
                selection_changed=True,
                feedback_texts=("連絡事項",),
                feedback_sent=True,
            ),
            ("選択の変更",),
        )

        # Search-proposal editor drift check
        view = SearchSuggestionView(
            SearchSuggestion(parse_range("'名簿'!A2:A10"), "部分一致", "山田", (2, 3))
        )
        fmt = lambda cols: ",".join(column_label(col) for col in cols)
        base = {0: {"area": "'名簿'!A2:A10", "query": "山田", "mode": "部分一致", "columns": "B,C"}}
        self.assertFalse(rcl.search_editors_changed([view], base, fmt))
        self.assertTrue(rcl.search_editors_changed(
            [view], {0: {**base[0], "query": "佐藤"}}, fmt
        ))
        self.assertTrue(rcl.search_editors_changed(
            [view], {0: {**base[0], "mode": "正規表現"}}, fmt
        ))
        self.assertTrue(rcl.search_editors_changed(
            [view], {0: {**base[0], "columns": "B"}}, fmt
        ))


if __name__ == "__main__":
    unittest.main()
