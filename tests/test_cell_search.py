import unittest

from spsheet_core import cell
from spsheet_get.cell_search import match_candidates, search_batches, value_matches
from spsheet_get.cell_selection import MAX_FETCH_CELLS, Candidate, CellRange, SelectionStore


def candidate(sheet, row, col, value, value_type="string", source="input"):
    text = "" if value is None else str(value)
    return Candidate(sheet, cell(row, col), source, value_type, value, text)


class CellSearchBatchTest(unittest.TestCase):
    def test_empty_range_yields_no_batches(self):
        self.assertEqual(list(search_batches(CellRange("S", 5, 1, 4, 10))), [])
        self.assertEqual(list(search_batches(CellRange("S", 1, 5, 3, 4))), [])

    def test_single_cell_and_exact_budget_are_not_split(self):
        one = CellRange("S", 2, 3, 2, 3)
        self.assertEqual(list(search_batches(one)), [one])
        exact_rows = CellRange("S", 1, 1, MAX_FETCH_CELLS, 1)
        self.assertEqual(list(search_batches(exact_rows)), [exact_rows])
        exact_rect = CellRange("S", 5, 2, 44, 101)
        self.assertEqual(exact_rect.size, MAX_FETCH_CELLS)
        self.assertEqual(list(search_batches(exact_rect)), [exact_rect])

    def test_batches_cover_area_in_row_order_with_a_smaller_tail(self):
        area = CellRange("S", 3, 2, 1002, 27, sheet_id=42)
        batches = list(search_batches(area))
        self.assertGreater(len(batches), 1)
        self.assertEqual(batches[0].first_row, 3)
        self.assertEqual(batches[0].last_row, 155)
        self.assertEqual(batches[0].first_col, 2)
        self.assertEqual(batches[0].last_col, 27)
        self.assertEqual(batches[-1].last_row, 1002)
        self.assertLess(batches[-1].size, MAX_FETCH_CELLS)
        next_row = area.first_row
        for batch in batches:
            self.assertLessEqual(batch.size, MAX_FETCH_CELLS)
            self.assertEqual((batch.sheet, batch.sheet_id), ("S", 42))
            self.assertEqual((batch.first_col, batch.last_col), (area.first_col, area.last_col))
            self.assertEqual(batch.first_row, next_row)
            next_row = batch.last_row + 1
        self.assertEqual(next_row, area.last_row + 1)
        self.assertEqual(sum(batch.size for batch in batches), area.size)

    def test_wide_area_splits_columns_within_each_row_before_moving_down(self):
        area = CellRange("S", 4, 3, 5, 5002)
        batches = list(search_batches(area))
        self.assertEqual(
            batches,
            [
                CellRange("S", 4, 3, 4, 4002),
                CellRange("S", 4, 4003, 4, 5002),
                CellRange("S", 5, 3, 5, 4002),
                CellRange("S", 5, 4003, 5, 5002),
            ],
        )
        self.assertTrue(all(batch.size <= MAX_FETCH_CELLS for batch in batches))
        self.assertEqual(sum(batch.size for batch in batches), area.size)
        ordered = [
            (row, col)
            for batch in batches
            for row in range(batch.first_row, batch.last_row + 1)
            for col in range(batch.first_col, batch.last_col + 1)
        ]
        expected = [
            (row, col)
            for row in range(area.first_row, area.last_row + 1)
            for col in range(area.first_col, area.last_col + 1)
        ]
        self.assertEqual(ordered, expected)


class CellSearchMatchTest(unittest.TestCase):
    def test_value_matches_shares_the_exact_and_partial_terms(self):
        self.assertTrue(value_matches("N0123456", "N0123456", "完全一致"))
        self.assertFalse(value_matches("担当：N0123456", "N0123456", "完全一致"))
        self.assertTrue(value_matches("担当：N0123456", "N012", "部分一致"))
        self.assertTrue(value_matches(12.5, "2.5", "部分一致"))
        with self.assertRaises(ValueError):
            value_matches("N0123456", "^N[0-9]{7}$", "正規表現")

    def test_modes_and_eligibility_match_review_search(self):
        candidates = [
            candidate("S", 1, 1, "team123456"),
            candidate("S", 1, 2, 12.5, "number"),
            candidate("S", 2, 1, "N0123456"),
            candidate("S", 2, 2, "担当：N0123456"),
            candidate("S", 3, 1, True, "boolean"),
            Candidate("S", "A4", "blank", "blank", None, ""),
            Candidate("S", "A5", "formula", "error", None, "#N/A", "REF"),
            Candidate("S", "B4", "formula", "uncalculated", None, ""),
        ]
        partial = match_candidates(candidates, "N012", "部分一致")
        self.assertEqual(list(partial), [("S", 2, 1), ("S", 2, 2)])
        self.assertIs(partial[("S", 2, 1)], candidates[2])
        self.assertIs(partial[("S", 2, 2)], candidates[3])
        self.assertEqual(list(match_candidates(candidates, "N0123456", "完全一致")), [("S", 2, 1)])
        self.assertEqual(list(match_candidates(candidates, "^N[0-9]{7}$", "正規表現")), [("S", 2, 1)])
        self.assertEqual(list(match_candidates(candidates, "12.5", "完全一致")), [("S", 1, 2)])
        self.assertEqual(list(match_candidates(candidates, "2.5", "部分一致")), [("S", 1, 2)])
        self.assertEqual(match_candidates(candidates, "", "部分一致"), {})
        self.assertEqual(match_candidates(candidates, "", "正規表現"), {})
        self.assertEqual(match_candidates([], "N012", "部分一致"), {})

    def test_matches_are_collected_across_chunks_including_the_tail(self):
        area = CellRange("S", 1, 1, 3, 2000)
        batches = list(search_batches(area))
        self.assertEqual(
            batches,
            [
                CellRange("S", 1, 1, 2, 2000),
                CellRange("S", 3, 1, 3, 2000),
            ],
        )
        self.assertLess(batches[-1].size, MAX_FETCH_CELLS)
        special = {(1, 1): "一致", (2, 2000): "部分一致", (3, 2000): "一致"}
        chunks = [
            [
                candidate(batch.sheet, row, col, special.get((row, col), f"値{row}-{col}"))
                for row in range(batch.first_row, batch.last_row + 1)
                for col in range(batch.first_col, batch.last_col + 1)
            ]
            for batch in batches
        ]
        partial = {}
        exact = {}
        regex = {}
        for chunk in chunks:
            partial.update(match_candidates(chunk, "一致", "部分一致"))
            exact.update(match_candidates(chunk, "一致", "完全一致"))
            regex.update(match_candidates(chunk, "^一致$", "正規表現"))
        expected_all = [("S", 1, 1), ("S", 2, 2000), ("S", 3, 2000)]
        expected_exact = [("S", 1, 1), ("S", 3, 2000)]
        self.assertEqual(list(partial), expected_all)
        self.assertEqual(list(exact), expected_exact)
        self.assertEqual(list(regex), expected_exact)


class SelectionStoreSearchSnapshotTest(unittest.TestCase):
    def make_store(self):
        store = SelectionStore()
        store.reset("book", ["評価", "名簿"])
        store.update(
            CellRange("名簿", 1, 1, 2, 2),
            [
                candidate("名簿", 1, 1, "一致"),
                candidate("名簿", 1, 2, "対象外"),
                candidate("名簿", 2, 1, 10, "number"),
                candidate("名簿", 2, 2, "部分一致"),
            ],
        )
        store.update(
            CellRange("評価", 1, 1, 1, 2),
            [
                candidate("評価", 1, 1, "一致"),
                Candidate("評価", "B1", "blank", "blank", None, ""),
            ],
        )
        store.set_selected([("評価", 1, 1), ("名簿", 2, 2), ("名簿", 1, 1), ("名簿", 2, 1)], True)
        return store

    def test_snapshot_and_public_search_keep_store_tab_order(self):
        store = self.make_store()
        snapshot = store.search_snapshot()
        self.assertIsInstance(snapshot, tuple)
        self.assertEqual(
            [(item.sheet, item.cell, item.value) for item in snapshot],
            [
                ("評価", "A1", "一致"),
                ("名簿", "A1", "一致"),
                ("名簿", "A2", 10),
                ("名簿", "B2", "部分一致"),
            ],
        )
        self.assertEqual(list(store.search_matches("一致", "完全一致")), [("評価", 1, 1), ("名簿", 1, 1)])
        self.assertEqual(
            list(store.search_matches("一致", "部分一致")), [("評価", 1, 1), ("名簿", 1, 1), ("名簿", 2, 2)]
        )
        self.assertEqual(list(store.search_matches("^一致$", "正規表現")), [("評価", 1, 1), ("名簿", 1, 1)])
        self.assertEqual(
            [(item.sheet, item.cell) for item in store.search_snapshot(sheet="名簿")],
            [("名簿", "A1"), ("名簿", "A2"), ("名簿", "B2")],
        )
        loaded = store.search_snapshot(areas=[CellRange("名簿", 1, 1, 2, 2)])
        self.assertEqual(
            [(item.sheet, item.cell) for item in loaded],
            [("名簿", "A1"), ("名簿", "B1"), ("名簿", "A2"), ("名簿", "B2")],
        )

    def test_snapshot_matching_is_unchanged_after_store_updates(self):
        store = self.make_store()
        snapshot = store.search_snapshot()
        before = [(key, item.value) for key, item in match_candidates(snapshot, "一致", "完全一致").items()]
        self.assertEqual(before, [(("評価", 1, 1), "一致"), (("名簿", 1, 1), "一致")])
        store.update(CellRange("評価", 1, 1, 1, 1), [candidate("評価", 1, 1, "変更後")])
        store.update(
            CellRange("名簿", 1, 1, 2, 2),
            [
                candidate("名簿", 1, 1, "変更後"),
                candidate("名簿", 1, 2, "一致"),
                candidate("名簿", 2, 1, 10, "number"),
                candidate("名簿", 2, 2, "変更後"),
            ],
        )
        store.reset("book", ["評価", "名簿"])
        self.assertEqual(
            [(item.sheet, item.cell, item.value) for item in snapshot],
            [
                ("評価", "A1", "一致"),
                ("名簿", "A1", "一致"),
                ("名簿", "A2", 10),
                ("名簿", "B2", "部分一致"),
            ],
        )
        after = [(key, item.value) for key, item in match_candidates(snapshot, "一致", "完全一致").items()]
        self.assertEqual(after, before)
        self.assertIsNone(store.get("評価", 1, 1))


if __name__ == "__main__":
    unittest.main()
