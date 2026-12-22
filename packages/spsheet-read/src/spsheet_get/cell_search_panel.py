"""Tk-independent state for AI-proposed cell searches on the review screen.

A search suggestion only names a one-column area, a query and mode, and the
result columns to offer afterwards. Nothing here is selected: matches stay a
highlight until the person asks for the result columns, which the screen then
adds through its normal loading/selection path.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from spsheet_core import column as column_label

from .cell_args import MAX_SEARCH_ROWS, SearchSuggestion, validate_search_suggestion
from .cell_selection import Candidate, CellRange, resolve_range


@dataclass(frozen=True)
class SearchSuggestionView:
    """One proposed search, resolved against the loaded sheets when possible."""

    suggestion: SearchSuggestion
    error: str | None = None

    @property
    def area(self) -> CellRange:
        return self.suggestion.area

    @property
    def query(self) -> str:
        return self.suggestion.query

    @property
    def mode(self) -> str:
        return self.suggestion.mode

    @property
    def result_columns(self) -> tuple[int, ...]:
        return self.suggestion.result_columns

    @property
    def valid(self) -> bool:
        return self.error is None

    def summary(self) -> str:
        if self.result_columns:
            columns = "・".join(column_label(col) for col in self.result_columns)
            tail = f"一致行の {columns} 列を追加できます"
        else:
            tail = "一致の表示だけです"
        query = self.query if len(self.query) <= 60 else self.query[:59] + "…"
        return f"検索提案　{self.area.a1}　{self.mode}「{query}」　{tail}"

    def result_keys(self, matches) -> list[tuple[str, int, int]]:
        return result_keys_for(matches, self.result_columns)


def normalize_search_suggestions(items, sheets=()) -> tuple[SearchSuggestionView, ...]:
    """Validate GUI-side copies of the proposed searches against the CLI rules."""
    views = []
    for suggestion in items or ():
        area = suggestion.area
        kind = validate_search_suggestion(area, suggestion.mode, suggestion.query, suggestion.result_columns)
        error = None
        if kind == "area":
            error = (
                f"検索範囲は{MAX_SEARCH_ROWS:,}行以内で指定してください．"
                if isinstance(area, CellRange) and area.first_col == area.last_col
                else "検索範囲は1列で指定してください．"
            )
        elif kind == "mode":
            error = "検索条件の種別を確認してください．"
        elif kind == "query":
            error = "検索語を確認してください．"
        elif kind == "regex":
            error = "検索語の正規表現を確認してください．"
        elif kind == "columns":
            error = "追加する列を確認してください．"
        columns = suggestion.result_columns
        if error is None:
            columns = tuple(dict.fromkeys(columns))
        resolved = suggestion
        if error is None:
            found = resolve_range(area, sheets) if sheets else None
            if found is not None:
                resolved = replace(suggestion, area=found, result_columns=columns)
                # resolve_range only resolves the tab; known dimensions still bound the inputs.
                sheet = next(
                    (
                        s
                        for s in sheets
                        if found.sheet_id is not None and s.id == found.sheet_id or s.title == found.sheet
                    ),
                    None,
                )
                if sheet is not None and sheet.rows and sheet.cols:
                    if found.last_row > sheet.rows or found.last_col > sheet.cols:
                        error = f"検索範囲がタブの範囲外です（{sheet.rows}行×{sheet.cols}列）．範囲を修正してください．"
                    elif any(col > sheet.cols for col in columns):
                        error = "追加する列がタブの範囲外です．列を修正してください．"
            else:
                error = (
                    "対象のタブは，シート一覧の読み込み後に確認します．"
                    if not sheets
                    else "対象のタブがこのスプレッドシートにありません．"
                )
        views.append(SearchSuggestionView(resolved, error))
    return tuple(views)


def result_keys_for(matches, result_columns) -> list[tuple[str, int, int]]:
    """Cells in the result columns on every matched row, in row-major order."""
    keys = []
    seen = set()
    for sheet, row, _col in sorted(matches, key=lambda key: (key[0], key[1], key[2])):
        for col in result_columns:
            key = (sheet, row, col)
            if key not in seen:
                seen.add(key)
                keys.append(key)
    return keys


def result_ranges(keys) -> list[CellRange]:
    """Group result keys into contiguous one-row ranges for the normal selection path."""
    ranges: list[CellRange] = []
    for sheet, row, col in sorted(set(keys)):
        if ranges and ranges[-1].sheet == sheet and ranges[-1].first_row == row and ranges[-1].last_col == col - 1:
            last = ranges[-1]
            ranges[-1] = CellRange(sheet, row, last.first_col, row, col)
        else:
            ranges.append(CellRange(sheet, row, col, row, col))
    return ranges


MAX_DISPLAY_MATCHES = 1000


class SearchRun:
    """One person's confirmed search: batches in, matched cells out, selection untouched."""

    def __init__(self, batches, *, query: str = "", mode: str = ""):
        self.batches = tuple(batches)
        self.query = query
        self.mode = mode
        self.state = "idle"
        self.generation = 0
        self.done_batches = 0
        self.matches: dict[tuple[str, int, int], Candidate] = {}
        self.last_added: tuple[tuple[str, int, int], ...] = ()
        self.revision = 0
        self.error: str | None = None
        self._inflight: CellRange | None = None

    @property
    def total_batches(self) -> int:
        return len(self.batches)

    @property
    def is_running(self) -> bool:
        return self.state == "running"

    @property
    def is_complete(self) -> bool:
        return self.state == "complete"

    @property
    def outcome(self) -> str:
        return self.state

    @property
    def progress(self) -> tuple[int, int, int]:
        return self.done_batches, self.total_batches, len(self.matches)

    def start(self) -> int:
        self.generation += 1
        self.done_batches = 0
        self.matches = {}
        self.last_added = ()
        self.revision += 1
        self.error = None
        self._inflight = None
        self.state = "complete" if not self.batches else "running"
        return self.generation

    def next_batch(self) -> CellRange | None:
        if not self.is_running or self._inflight is not None or self.done_batches >= self.total_batches:
            return None
        self._inflight = self.batches[self.done_batches]
        return self._inflight

    def accept(self, generation: int, batch: CellRange, matched) -> bool:
        """Merge one batch; a stale generation or unexpected batch is ignored."""
        if generation != self.generation or not self.is_running or batch != self._inflight:
            return False
        self._inflight = None
        self.done_batches += 1
        if matched:
            added = tuple(key for key in matched if key not in self.matches)
            self.matches.update(matched)
            self.last_added = added
        else:
            self.last_added = ()
        self.revision += 1
        if self.done_batches >= self.total_batches:
            self.state = "complete"
        return True

    def fail(self, generation: int, message: str) -> bool:
        if generation != self.generation or not self.is_running:
            return False
        self._inflight = None
        self.state = "incomplete"
        self.error = message or "検索を完了できませんでした．"
        return True

    def cancel(self) -> bool:
        if not self.is_running:
            return False
        self.generation += 1
        self._inflight = None
        self.state = "incomplete"
        self.error = "中止"
        return True
