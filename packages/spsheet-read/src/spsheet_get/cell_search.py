"""Split bounded cell ranges into fetch-sized batches and match fetched candidates. No GUI or network."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import replace

from .cell_selection import MAX_FETCH_CELLS, Candidate, CellRange, split_cell


def search_batches(area: CellRange) -> Iterator[CellRange]:
    """Yield rectangles covering `area` in row-major order, each within MAX_FETCH_CELLS."""
    if area.last_row < area.first_row or area.last_col < area.first_col:
        return
    width = area.last_col - area.first_col + 1
    if width <= MAX_FETCH_CELLS:
        rows_per_batch = MAX_FETCH_CELLS // width
        for row_start in range(area.first_row, area.last_row + 1, rows_per_batch):
            yield replace(
                area,
                first_row=row_start,
                last_row=min(area.last_row, row_start + rows_per_batch - 1),
            )
        return
    for row in range(area.first_row, area.last_row + 1):
        for col_start in range(area.first_col, area.last_col + 1, MAX_FETCH_CELLS):
            yield replace(
                area,
                first_row=row,
                last_row=row,
                first_col=col_start,
                last_col=min(area.last_col, col_start + MAX_FETCH_CELLS - 1),
            )


def value_matches(value, query: str, mode: str) -> bool:
    """Exact/partial match of one value, in the same terms as match_candidates.

    Regex proposals are matched in bulk by match_candidates (a timed
    subprocess), so this per-value predicate refuses them instead of running
    an unbounded pattern on the caller's thread.
    """
    if mode == "正規表現":
        raise ValueError("正規表現の照合には match_candidates を使ってください")
    text = str(value)
    return text == query if mode == "完全一致" else query in text


def match_candidates(candidates: Iterable[Candidate], query: str, mode: str) -> dict[tuple[str, int, int], Candidate]:
    """Match candidates in their given order using the same values and modes as the review search."""
    if not query:
        return {}
    eligible: dict[tuple[str, int, int], Candidate] = {}
    for item in candidates:
        if not item.selectable or item.value_type not in ("string", "number"):
            continue
        row, col = split_cell(item.cell)
        eligible[(item.sheet, row, col)] = item
    if mode == "正規表現":
        from .regex_search import match_indices

        keys = list(eligible)
        indices = match_indices(query, [str(item.value) for item in eligible.values()])
        found = [keys[index] for index in indices]
    else:
        found = [key for key, item in eligible.items() if value_matches(item.value, query, mode)]
    return {key: eligible[key] for key in found}
