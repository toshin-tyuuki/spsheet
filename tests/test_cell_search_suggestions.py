"""Search suggestions on the cell review screen: confirmation, progress, cancel, no early selection."""
from pathlib import Path
import threading
import unittest
from unittest import mock

from spsheet_get import cell_search, review_cells, review_cells_logic as rcl
from spsheet_get.cell_args import SearchSuggestion, Suggestion
from spsheet_get.cell_search_panel import (
    MAX_DISPLAY_MATCHES, SearchRun, normalize_search_suggestions, result_keys_for, result_ranges,
)
from spsheet_get.cell_selection import CellRange, SheetInfo, parse_range, split_cell
from spsheet_get.review_cells import CellReview
from tk_support import pump, tk_root, widgets

SID = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
SHEETS = (SheetInfo("名簿", 100, 26, id=7), SheetInfo("評価", 30, 5, id=8))


def clipped_full_rows(app) -> int:
    """Fully visible grid rows: ancestor-clipped body height less its 2px
    frame, floored by cell height (grid.window() counts partial rows)."""
    body = app.grid.body
    top, bottom = body.winfo_rooty(), body.winfo_rooty() + body.winfo_height()
    ancestor = body.master
    while ancestor is not None:
        if ancestor.winfo_height() > 1:
            top = max(top, ancestor.winfo_rooty())
            bottom = min(bottom, ancestor.winfo_rooty() + ancestor.winfo_height())
        ancestor = getattr(ancestor, "master", None)
    return max(0, (max(0, bottom - top) - 2) // app.grid.cell_h)


def item(area, query="対象行", mode="完全一致", result_columns=(2, 3)):
    return SearchSuggestion(area, mode, query, result_columns)


class NormalizeTest(unittest.TestCase):
    def test_sheet_id_area_resolves_against_loaded_sheets(self):
        views = normalize_search_suggestions([item(CellRange("", 2, 1, 4, 1, sheet_id=7))], SHEETS)
        self.assertTrue(views[0].valid)
        self.assertEqual(views[0].area.sheet, "名簿")
        self.assertEqual(views[0].area.sheet_id, 7)
        pending = normalize_search_suggestions([item(CellRange("", 2, 1, 4, 1, sheet_id=7))])
        self.assertFalse(pending[0].valid)

    def test_bad_shape_mode_query_and_columns_are_refused_without_raising(self):
        bad = [
            item(CellRange("名簿", 2, 1, 4, 2)),                       # two columns
            item(CellRange("名簿", 2, 1, 4, 1), mode="あいまい"),
            item(CellRange("名簿", 2, 1, 4, 1), query=""),
            item(CellRange("名簿", 2, 1, 4, 1), query="x" * 201),
            item(CellRange("名簿", 2, 1, 4, 1), mode="正規表現", query="("),
            item(CellRange("名簿", 2, 1, 4, 1), result_columns=(0,)),
            item(CellRange("名簿", 2, 1, 4, 1), result_columns=(True,)),
            item(CellRange("名簿", 2, 1, 4, 1), result_columns=tuple(range(1, 28))),
            item(CellRange("無い", 2, 1, 4, 1)),
        ]
        views = normalize_search_suggestions(bad, SHEETS)
        self.assertEqual(len(views), len(bad))
        self.assertTrue(all(not view.valid and view.error for view in views))

    def test_out_of_tab_range_and_columns_prompt_correction_not_zero(self):
        views = normalize_search_suggestions([item(CellRange("名簿", 95, 1, 101, 1))], SHEETS)
        self.assertFalse(views[0].valid)                            # 名簿 has 100 rows
        views = normalize_search_suggestions(
            [item(CellRange("名簿", 2, 1, 4, 1), result_columns=(27,))], SHEETS)
        self.assertFalse(views[0].valid)                            # 名簿 has 26 columns
        self.assertIn("修正", views[0].error)

    def test_result_columns_dedupe_and_empty_means_highlight_only(self):
        views = normalize_search_suggestions(
            [item(CellRange("名簿", 2, 1, 4, 1), result_columns=(3, 2, 3))], SHEETS)
        self.assertEqual(views[0].result_columns, (3, 2))
        empty = normalize_search_suggestions(
            [item(CellRange("名簿", 2, 1, 4, 1), result_columns=())], SHEETS)
        self.assertTrue(empty[0].valid)

    def test_result_keys_and_ranges_cover_only_matched_rows(self):
        matches = {("名簿", 3, 1): None, ("名簿", 2, 1): None, ("評価", 1, 1): None}
        keys = result_keys_for(matches, (2, 3))
        self.assertEqual(keys, [("名簿", 2, 2), ("名簿", 2, 3), ("名簿", 3, 2), ("名簿", 3, 3),
                                ("評価", 1, 2), ("評価", 1, 3)])
        self.assertEqual(result_ranges(keys), [
            CellRange("名簿", 2, 2, 2, 3), CellRange("名簿", 3, 2, 3, 3), CellRange("評価", 1, 2, 1, 3)])


class SearchRunTest(unittest.TestCase):
    def test_complete_zero_is_distinct_from_incomplete(self):
        zero = SearchRun((CellRange("名簿", 2, 1, 2, 1),))
        zero.start()
        self.assertTrue(zero.accept(zero.generation, zero.next_batch(), {}))
        self.assertEqual(zero.outcome, "complete")
        self.assertEqual(zero.matches, {})

        stopped = SearchRun((CellRange("名簿", 2, 1, 2, 1), CellRange("名簿", 3, 1, 3, 1)))
        stopped.start()
        generation = stopped.generation
        stopped.accept(generation, stopped.next_batch(), {("名簿", 2, 1): None})
        self.assertTrue(stopped.cancel())
        self.assertEqual(stopped.outcome, "incomplete")
        self.assertEqual(stopped.progress, (1, 2, 1))
        self.assertFalse(stopped.accept(generation, CellRange("名簿", 3, 1, 3, 1), {("名簿", 3, 1): None}))
        self.assertEqual(set(stopped.matches), {("名簿", 2, 1)})

    def test_failure_and_restart_ignore_stale_generation(self):
        run = SearchRun((CellRange("名簿", 2, 1, 2, 1), CellRange("名簿", 3, 1, 3, 1)))
        run.start()
        first = run.generation
        batch = run.next_batch()
        self.assertTrue(run.fail(first, "読み込めませんでした"))
        self.assertEqual(run.outcome, "incomplete")
        run.start()
        self.assertNotEqual(first, run.generation)
        self.assertFalse(run.accept(first, batch, {("名簿", 2, 1): None}))
        self.assertEqual(run.matches, {})

    def test_resolve_suggestion_keeps_search_out_of_ranges(self):
        suggestion = Suggestion(
            ranges=(parse_range("'評価'!A1:B2"),),
            search_suggestions=(item(CellRange("", 2, 1, 4, 1, sheet_id=7)),))
        resolved = rcl.resolve_suggestion(suggestion, list(SHEETS))
        self.assertEqual([area.sheet for area in resolved.ranges], ["評価"])
        self.assertEqual(resolved.search_suggestions[0].area.sheet, "名簿")


def fake_client(sheets, log):
    def fetch(spreadsheet_id, params):
        log.append((spreadsheet_id, params))
        if "ranges" not in params:
            return {"spreadsheetId": spreadsheet_id,
                    "sheets": [{"properties": {"sheetId": s.id, "title": s.title, "sheetType": "GRID",
                                               "gridProperties": {"rowCount": s.rows, "columnCount": s.cols}}}
                               for s in sheets]}
        sheet_part, cells_part = params["ranges"].rsplit("!", 1)
        first, last = (split_cell(part.strip("$")) for part in cells_part.split(":"))
        requested = CellRange(sheet_part.strip("'").replace("''", "'"), first[0], first[1], last[0], last[1])
        rows = []
        for r in range(requested.first_row, requested.last_row + 1):
            values = []
            for c in range(requested.first_col, requested.last_col + 1):
                if c == 1:
                    value = "対象行" if r in (2, 3) else "対象行x" if r == 4 else f"サンプル{r}"
                    typed = {"stringValue": value}
                elif c == 2:
                    typed = {"numberValue": 10 * r}
                    value = 10 * r
                elif c == 3:
                    typed = {"stringValue": f"補足{r}"}
                    value = f"補足{r}"
                else:
                    values.append({})
                    continue
                values.append({"userEnteredValue": typed, "effectiveValue": dict(typed), "formattedValue": str(value)})
            rows.append({"values": values})
        return {"spreadsheetId": spreadsheet_id,
                "sheets": [{"properties": {"sheetId": next(s.id for s in sheets if s.title == requested.sheet),
                                           "title": requested.sheet, "sheetType": "GRID"},
                            "data": [{"startRow": requested.first_row - 1, "startColumn": requested.first_col - 1,
                                      "rowData": rows}]}]}

    return type("Client", (), {"http_client": type("Http", (), {"fetch_sheet_metadata": staticmethod(fetch)})()})()


class QueueWorker:
    """Defers worker jobs so tests can observe intermediate search states."""

    def __init__(self):
        self.jobs = []

    def submit(self, work, done):
        self.jobs.append((work, done))

    def pump_one(self):
        work, done = self.jobs.pop(0)
        try:
            result = work()
        except Exception as exc:
            done(None, exc)
        else:
            done(result, None)


class ThreadQueueWorker:
    """Runs work on a real thread and delivers callbacks only when pumped."""

    def __init__(self):
        self.jobs = []

    def submit(self, work, done):
        holder: dict = {}

        def run():
            try:
                holder["result"] = work()
            except Exception as exc:
                holder["exc"] = exc
            else:
                holder["exc"] = None

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.jobs.append((thread, holder, done))

    def pump_one(self):
        thread, holder, done = self.jobs.pop(0)
        thread.join(timeout=10)
        self_done = done(holder.get("result"), holder.get("exc"))
        return self_done


def row_batches():
    return lambda area: tuple(CellRange(area.sheet, row, area.first_col, row, area.last_col)
                               for row in range(area.first_row, area.last_row + 1))


class SearchSuggestionScreenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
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
        self.worker = QueueWorker()
        self.sheets = list(SHEETS)

    def make_app(self, items, suggestion=None, share=False):
        if suggestion is None:
            suggestion = Suggestion(search_suggestions=tuple(items))
        self.app = CellReview(self.root, client_factory=lambda: fake_client(self.sheets, self.log),
                              worker=self.worker, suggestion=suggestion, share=share)
        return self.app

    def drain(self):
        idle_rounds = 0
        for _ in range(300):
            pump(self.root, 1)
            if self.worker.jobs:
                self.worker.pump_one()
                idle_rounds = 0
            else:
                idle_rounds += 1
                if idle_rounds >= 3:
                    break

    def load_book(self):
        self.app.id_text.set(f"https://docs.google.com/spreadsheets/d/{SID}/edit")
        self.app.on_id_submit()
        self.drain()

    def search_item(self, **kw):
        return item(CellRange("", 2, 1, 4, 1, sheet_id=7), **kw)

    def selected_keys(self):
        return {key for key, _group in self.app.store.selected_keys()}

    def test_search_needs_confirmation_then_adds_only_chosen_rows(self):
        self.make_app([item(CellRange("", 80, 1, 82, 1, sheet_id=7), query="サンプル8",
                            mode="部分一致", result_columns=(2, 3))])
        self.load_book()
        app = self.app
        self.assertTrue(app._search_views[0].valid)
        self.assertEqual(app._search_views[0].area.sheet, "名簿")   # sheet_id resolved, still unstarted
        self.assertEqual(app._search_runs, {})
        self.assertEqual(app.store.count, 0)
        app.range_text.set("A1")
        app.select_range_input()
        self.drain()
        self.assertEqual(app.store.count, 1)                        # pre-existing selection

        with mock.patch.object(cell_search, "search_batches", row_batches()):
            app.start_search_suggestion(0)
            run = app._search_runs[0]
            self.assertTrue(run.is_running)
            self.worker.pump_one()
            pump(self.root, 2)
            self.assertEqual(run.progress, (1, 3, 1))               # intermediate result is visible
            self.assertEqual(app._search_result_keys, [("名簿", 80, 1)])
            self.assertIsNone(app.store.get("名簿", 80, 1))          # search fetch stays out of the store
            self.assertFalse(app.store.is_loaded("名簿", 80, 1))
            self.assertEqual(app.store.count, 1)                    # search does not select
            self.drain()
        self.assertTrue(run.is_complete)
        self.assertEqual(set(run.matches), {("名簿", 80, 1), ("名簿", 81, 1), ("名簿", 82, 1)})
        self.assertEqual(app._search_results.size(), 3)
        self.assertEqual(app.store.count, 1)

        app._search_results.selection_set(1)                        # row 81 only
        app._search_results.event_generate("<<ListboxSelect>>")
        pump(self.root, 2)
        self.assertEqual(app.grid.focus_pos, (81, 1))               # choosing a row moves the grid there
        app.add_selected_search_result_columns(0)
        self.drain()
        self.assertEqual(self.selected_keys(), {("名簿", 1, 1), ("名簿", 81, 2), ("名簿", 81, 3)})

    def test_matching_runs_in_worker_not_on_tk_thread(self):
        self.worker = ThreadQueueWorker()
        self.make_app([self.search_item(result_columns=(2,))])
        self.load_book()
        app = self.app
        seen = []
        real = cell_search.match_candidates

        def spy(candidates, query, mode):
            seen.append(threading.get_ident())
            return real(candidates, query, mode)

        main_ident = threading.get_ident()
        with mock.patch.object(cell_search, "match_candidates", spy):
            app.start_search_suggestion(0)
            self.drain()
        run = app._search_runs[0]
        self.assertTrue(run.is_complete)
        self.assertEqual(set(run.matches), {("名簿", 2, 1), ("名簿", 3, 1)})
        self.assertTrue(seen)
        self.assertTrue(all(ident != main_ident for ident in seen))

    def test_zero_matches_complete_and_cancelled_run_is_incomplete_with_stale_ignored(self):
        self.make_app([self.search_item(query="存在しない", mode="部分一致", result_columns=(2,))])
        self.load_book()
        app = self.app
        with mock.patch.object(cell_search, "search_batches",
                               lambda _area: (CellRange("名簿", 2, 1, 2, 1), CellRange("名簿", 3, 1, 3, 1))):
            app.start_search_suggestion(0)
            self.drain()
            run = app._search_runs[0]
            self.assertTrue(run.is_complete)
            self.assertEqual(run.matches, {})
            app.start_search_suggestion(0)
            run = app._search_runs[0]
            self.worker.pump_one()
            pump(self.root, 2)
            self.assertEqual(run.progress, (1, 2, 0))
            app.cancel_search_suggestion(0)
            self.assertEqual(run.outcome, "incomplete")
            self.drain()                                            # stale batch callback arrives here
            self.assertEqual(run.progress, (1, 2, 0))
            self.assertEqual(run.outcome, "incomplete")
        self.assertEqual(app.store.count, 0)

    def test_old_response_after_restart_does_not_count(self):
        self.make_app([self.search_item(result_columns=(2,))])
        self.load_book()
        app = self.app
        with mock.patch.object(cell_search, "search_batches", row_batches()):
            app.start_search_suggestion(0)
            self.worker.pump_one()
            pump(self.root, 2)
            app.cancel_search_suggestion(0)
            app.start_search_suggestion(0)
            new_run = app._search_runs[0]
            self.worker.pump_one()                                  # the cancelled run's next batch
            pump(self.root, 2)
            self.assertEqual(new_run.progress, (0, 3, 0))
            self.drain()
        self.assertTrue(new_run.is_complete)
        self.assertEqual(set(new_run.matches), {("名簿", 2, 1), ("名簿", 3, 1)})
        self.assertEqual(app.store.count, 0)

    def test_edited_conditions_are_used_and_bad_edits_are_refused(self):
        self.make_app([self.search_item(query="対象行x", result_columns=(2,))])
        self.load_book()
        app = self.app
        editors = app._search_editors[0]
        self.assertEqual(editors["columns"].get(), "B")             # letters, like the CLI
        editors["area"].set("'名簿'!A2:B4")                        # two columns: not a search area
        app.start_search_suggestion(0)
        self.assertNotIn(0, app._search_runs)
        editors["area"].set("'名簿'!A2:A4")
        editors["query"].set("対象行")
        editors["columns"].set("C")
        with mock.patch.object(cell_search, "search_batches", row_batches()):
            app.start_search_suggestion(0)
            self.drain()
        run = app._search_runs[0]
        self.assertTrue(run.is_complete)
        self.assertEqual(run.query, "対象行")
        self.assertEqual(set(run.matches), {("名簿", 2, 1), ("名簿", 3, 1)})
        editors["columns"].set("B")
        app.add_search_result_columns(0)
        self.drain()
        self.assertEqual(self.selected_keys(), set())
        editors["columns"].set("C")
        app.add_search_result_columns(0)
        self.drain()
        self.assertEqual(self.selected_keys(), {("名簿", 2, 3), ("名簿", 3, 3)})

    def test_out_of_tab_suggestion_cannot_start(self):
        self.make_app([item(CellRange("", 98, 1, 101, 1, sheet_id=7), result_columns=(2,))])
        self.load_book()
        app = self.app
        self.assertFalse(app._search_views[0].valid)
        app.start_search_suggestion(0)
        self.assertNotIn(0, app._search_runs)
        app._search_editors[0]["area"].set("sheet_id:7!A2:A4")
        self.assertFalse(app._search_buttons["start"].instate(["disabled"]))

    def test_failed_search_adds_nothing(self):
        self.make_app([self.search_item(result_columns=(2,))])
        self.load_book()
        app = self.app
        with mock.patch.object(review_cells, "fetch_candidates", side_effect=RuntimeError("合成失敗")):
            app.start_search_suggestion(0)
            self.drain()
        run = app._search_runs[0]
        self.assertEqual(run.outcome, "incomplete")
        self.assertEqual(app.store.count, 0)
        self.assertEqual(app.grid.matches, set())
        self.assertEqual(app._search_result_keys, [])

    def test_escape_clears_a_typed_target_before_closing(self):
        self.make_app([self.search_item()])
        self.load_book()
        app = self.app
        app.range_text.set("A1:B2")
        pump(self.root, 2)
        self.assertTrue(app.grid.targets)
        self.assertEqual(app.grid._clear_target(None), "break")
        self.assertEqual(app.range_text.get(), "")
        self.assertIsNone(app.grid._clear_target(None))

    def test_twelve_proposals_stay_compact_and_selectable(self):
        self.make_app([item(CellRange("", i + 2, 1, i + 2, 1, sheet_id=7), query=f"条件{i}",
                            mode="部分一致", result_columns=(2,)) for i in range(12)])
        self.load_book()
        app = self.app
        self.assertEqual(len(app._search_views), 12)
        self.assertLessEqual(int(app._search_list.cget("height")), 4)
        self.assertTrue(app.grid.winfo_manager())
        app.select_search_suggestion(11)
        self.assertEqual(app._search_editors[11]["query"].get(), "条件11")
        self.assertEqual(app._search_active, 11)

    def test_search_window_keeps_grid_visible_and_reopens_with_state(self):
        item = self.search_item(result_columns=(2,))
        self.make_app(None, suggestion=Suggestion(
            SID, (parse_range("'名簿'!A1:B2"),), search_suggestions=(item,)))
        self.load_book()
        app = self.app
        self.assertIsNotNone(app._search_window)
        self.assertLess(app.search_proposal.winfo_height(), 60)        # launcher only, not the old 280px panel
        for width, height, minimum_rows in ((1280, 820, 5), (1024, 650, 3), (730, 550, 3)):
            self.root.geometry(f"{width}x{height}")
            pump(self.root, 4)
            self.assertGreaterEqual(clipped_full_rows(app), minimum_rows,
                                    f"{width}x{height}")
            start = app._search_buttons["start"]
            self.assertTrue(start.winfo_viewable())
            self.assertGreaterEqual(start.winfo_width(), start.winfo_reqwidth() - 2)

        with mock.patch.object(cell_search, "search_batches", row_batches()):
            app.start_search_suggestion(0)
            self.drain()
        self.assertEqual(app._search_results.size(), 2)
        app._close_search_window()
        pump(self.root, 2)
        self.assertIsNone(app._search_window)
        self.assertTrue(app._search_launch_button.winfo_viewable())
        app.open_search_window()
        pump(self.root, 3)
        self.assertIsNotNone(app._search_window)
        self.assertEqual(app._search_results.size(), 2)                # results survive a re-open
        self.assertGreaterEqual(app._search_buttons["start"].winfo_width(),
                                app._search_buttons["start"].winfo_reqwidth() - 2)

        app._search_editors[0]["query"].set("対象行x")                  # editing invalidates the old results
        pump(self.root, 2)
        self.assertTrue(app._search_buttons["add_all"].instate(["disabled"]))
        app.add_search_result_columns(0)
        self.drain()
        self.assertEqual(self.selected_keys(), set())
        app._search_editors[0]["query"].set("対象行")
        pump(self.root, 2)
        self.assertFalse(app._search_buttons["add_all"].instate(["disabled"]))
        app.add_search_result_columns(0)
        self.drain()
        self.assertEqual(self.selected_keys(), {("名簿", 2, 2), ("名簿", 3, 2)})

    def test_search_proposal_does_not_follow_another_book_with_same_tab(self):
        sid_b = "B" * 40
        proposal = item(CellRange("", 2, 1, 4, 1, sheet_id=7), result_columns=(2,))
        self.make_app(None, suggestion=Suggestion(SID, search_suggestions=(proposal,)))
        self.load_book()
        app = self.app
        self.assertEqual(app.store.spreadsheet_id, SID)
        self.assertTrue(app._search_views[0].valid)
        self.assertIsNotNone(app._search_window)

        # Another book whose tab has the same name and sheet_id 7: the old
        # proposal must not resolve, launch, run or add columns there.
        app.id_text.set(sid_b)
        app.on_id_submit()
        self.drain()
        self.assertEqual(app.store.spreadsheet_id, sid_b)
        self.assertEqual(app._search_views, ())
        self.assertIsNone(app._search_window)
        self.assertIsNone(app._search_launch_button)
        self.assertEqual(app._search_runs, {})
        self.assertEqual(app._search_result_selection, {})
        self.assertEqual(app._search_editors, {})
        self.assertEqual(app.grid.matches, set())
        fetched = len(self.log)
        app.start_search_suggestion(0)                    # direct calls, too
        app.add_search_result_columns(0)
        app.add_selected_search_result_columns(0)
        self.drain()
        self.assertEqual(len(self.log), fetched)
        self.assertEqual(self.worker.jobs, [])
        self.assertEqual(app.store.count, 0)

        # Back in the suggested book the proposal re-displays and works.
        app.id_text.set(SID)
        app.on_id_submit()
        self.drain()
        self.assertTrue(app._search_views[0].valid)
        self.assertIsNotNone(app._search_launch_button)
        self.assertTrue(app._search_launch_button.winfo_viewable())
        with mock.patch.object(cell_search, "search_batches", row_batches()):
            app.start_search_suggestion(0)
            self.drain()
        self.assertTrue(app._search_runs[0].is_complete)
        app.add_search_result_columns(0)
        self.drain()
        self.assertEqual(self.selected_keys(), {("名簿", 2, 2), ("名簿", 3, 2)})
        app._close_search_window()                        # same-book re-display
        pump(self.root, 2)
        self.assertIsNone(app._search_window)
        app.open_search_window()
        pump(self.root, 3)
        self.assertIsNotNone(app._search_window)
        self.assertEqual(app._search_results.size(), 2)

    def test_share_window_keeps_two_full_grid_rows_and_search_window_fits_640(self):
        proposal = item(CellRange("", 2, 1, 4, 1, sheet_id=7), result_columns=(2, 3))
        suggestion = Suggestion(
            SID, (CellRange("名簿", 2, 1, 4, 1),), "理由を確認します．" * 8,
            project=Path("projects/合成案件"), search_suggestions=(proposal,))
        self.make_app(None, suggestion=suggestion, share=True)
        self.load_book()
        app = self.app
        app.review_feedback.set_visible(True)              # AI message expanded
        app.status.set("長い通知です．同一の文を繰り返します．" * 12)
        pump(self.root, 4)
        for width, height in ((730, 550), (820, 550), (1024, 650)):
            self.root.geometry(f"{width}x{height}")
            pump(self.root, 6)
            self.assertGreaterEqual(clipped_full_rows(app), 2, f"{width}x{height}")
            self.assertIn("合成案件", app._compact_id_var.get())
            self.assertTrue(app._compact_id_label.winfo_viewable())
        window = app._search_window
        self.assertIsNotNone(window)
        window.geometry("640x420")
        pump(self.root, 4)
        self.assertGreaterEqual(window.winfo_width(), 630)
        self.assertGreaterEqual(window.winfo_height(), 410)
        editors = [w for w in widgets(window) if w.__class__.__name__ in ("Entry", "Combobox", "Radiobutton")]
        self.assertGreaterEqual(len(editors), 6)
        for control in editors + list(app._search_buttons.values()):
            self.assertTrue(control.winfo_viewable())
            self.assertGreaterEqual(control.winfo_width(), control.winfo_reqwidth() - 2)
            self.assertGreaterEqual(control.winfo_rootx(), window.winfo_rootx())
            self.assertLessEqual(control.winfo_rootx() + control.winfo_width(),
                                 window.winfo_rootx() + window.winfo_width() + 2)
        self.assertEqual(app._search_editors[0]["columns"].get(), "B,C")

    def test_suggestion_attribute_is_passed_through_the_constructor(self):
        suggestion = Suggestion(SID, search_suggestions=(self.search_item(),))
        self.make_app(None, suggestion=suggestion)
        self.drain()
        self.assertEqual(self.app.store.spreadsheet_id, SID)
        self.assertTrue(self.app._search_views[0].valid)
        self.assertEqual(self.app.active_suggestion().ranges, ())
        self.assertNotIn("A2:A4", rcl.outcome_report(suggestion, [], 0))

    def test_incomplete_search_disables_add_all_and_refuses_direct_call(self):
        self.make_app([self.search_item(result_columns=(2,))])
        self.load_book()
        app = self.app
        with mock.patch.object(cell_search, "search_batches", row_batches()):
            app.start_search_suggestion(0)
            self.worker.pump_one()
            pump(self.root, 2)
            app.cancel_search_suggestion(0)
        run = app._search_runs[0]
        self.assertEqual(run.outcome, "incomplete")
        self.assertEqual(len(run.matches), 1)
        self.assertTrue(app._search_buttons["add_all"].instate(["disabled"]))
        app.add_search_result_columns(0)
        self.drain()
        self.assertEqual(self.selected_keys(), set())

    def test_large_matches_append_incrementally_and_cap_listbox_without_truncating_add_all(self):
        total = MAX_DISPLAY_MATCHES + 50
        self.sheets = [SheetInfo("名簿", total + 5, 26, id=7)]
        self.make_app([item(CellRange("", 1, 1, total, 1, sheet_id=7), query="サンプル",
                            mode="部分一致", result_columns=(2,))])
        self.load_book()
        app = self.app
        mid = MAX_DISPLAY_MATCHES // 2
        b1 = CellRange("名簿", 1, 1, mid, 1)
        b2 = CellRange("名簿", mid + 1, 1, total, 1)
        with mock.patch.object(cell_search, "search_batches", lambda _area: (b1, b2)):
            app.start_search_suggestion(0)
            with mock.patch.object(app.grid, "set_matches", wraps=app.grid.set_matches) as set_matches_spy:
                self.worker.pump_one()
                pump(self.root, 2)
                self.worker.pump_one()
                pump(self.root, 2)
                set_matches_spy.assert_not_called()
        run = app._search_runs[0]
        # Rows 2, 3, 4 are 対象行 / 対象行 / 対象行x; all remaining rows match サンプル.
        expected_total = total - 3
        self.assertTrue(run.is_complete)
        self.assertEqual(len(run.matches), expected_total)
        self.assertEqual(len(app.grid.matches), expected_total)
        self.assertEqual(len(app._search_result_keys), MAX_DISPLAY_MATCHES)
        self.assertEqual(app._search_results.size(), MAX_DISPLAY_MATCHES + 1)
        # Selecting the trailing overflow notice line must not raise or select a row.
        app._search_results.selection_clear(0, "end")
        app._search_results.selection_set(MAX_DISPLAY_MATCHES)
        app._search_results.event_generate("<<ListboxSelect>>")
        pump(self.root, 2)
        self.assertEqual(app._search_result_selection[0], set())
        # Adding all matched rows still covers every matched row, not only the displayed slice.
        with mock.patch.object(app, "_add_ranges") as add_ranges:
            app.add_search_result_columns(0)
        added_count = sum(area.size for area in add_ranges.call_args.args[0])
        self.assertEqual(added_count, expected_total)

    def test_denials_and_confirm_dialogs_keep_buttons_reachable(self):
        from tkinter import ttk
        from spsheet_core import review_style as ui
        from spsheet_get.cell_selection import Candidate
        from spsheet_get.review_cells import ConfirmDialog

        suggestion = Suggestion(SID, (CellRange("名簿", 1, 1, 10, 1),), project=Path("projects/demo"))
        self.make_app(None, suggestion=suggestion, share=True)
        self.load_book()
        app = self.app
        app.choose_denials()
        pump(self.root, 4)
        denials = next(w for w in self.root.winfo_children() if w.winfo_class() == "Toplevel")
        for width, height in ((560, 440), (440, 300)):
            denials.geometry(f"{width}x{height}")
            pump(self.root, 4)
            for button in (w for w in widgets(denials) if isinstance(w, ttk.Button)):
                self.assertEqual(ui.control_clip_issues(denials, button), (), f"denials {width}x{height}")
        denials.destroy()

        candidates = [Candidate("名簿", "A1", "input", "string", "氏名", "氏名")]
        confirm = ConfirmDialog(self.root, candidates, share=True, spreadsheet_id=SID,
                                destination_hint="shared/reviewed-cells-demo.json")
        for width, height in ((960, 720), (640, 480)):
            confirm.geometry(f"{width}x{height}")
            pump(self.root, 4)
            footer_buttons = [w for w in widgets(confirm) if isinstance(w, ttk.Button)
                              and w.cget("text") in ("戻って選び直す", "保存のみ", "この内容をAIに共有")]
            self.assertEqual(len(footer_buttons), 3)
            for button in footer_buttons:
                self.assertEqual(ui.control_clip_issues(confirm, button), (), f"confirm {width}x{height}")
        confirm.destroy()


if __name__ == "__main__":
    unittest.main()
