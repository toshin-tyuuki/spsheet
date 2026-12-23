"""Sheet coordinates, selection state, user range parsing and per-export pseudonyms. No GUI or network."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from spsheet_core import MAX_COLUMN, cell, column_number, parse_cell, quote_sheet, unquote_sheet

MAX_CELLS = 200  # the largest range the AI may suggest
TILE_ROWS, TILE_COLS = 20, 10  # cells are read in blocks of this size
MAX_FETCH_CELLS = 4000  # one request never asks for more
DEFAULT_ROWS, DEFAULT_COLS = 1000, 26  # when the sheet size is unknown
COL_ONLY = re.compile(r"^\$?([A-Z]{1,3})$")
ROW_ONLY = re.compile(r"^\$?([1-9][0-9]*)$")
SHEET_ID_PREFIX = re.compile(r"^sheet_id:([0-9]+)$")
MASK_LABEL = "〈仮名{}〉"


@dataclass(frozen=True)
class CellRange:
    sheet: str
    first_row: int
    first_col: int
    last_row: int
    last_col: int
    sheet_id: int | None = None

    def contains(self, key) -> bool:
        sheet, row, col = key
        return self.sheet == sheet and self.first_row <= row <= self.last_row and self.first_col <= col <= self.last_col

    def same_target_sheet(self, other: CellRange) -> bool:
        if self.sheet_id is not None or other.sheet_id is not None:
            return self.sheet_id is not None and self.sheet_id == other.sheet_id
        return self.sheet == other.sheet

    def encloses(self, other: CellRange) -> bool:
        return (
            self.same_target_sheet(other)
            and self.first_row <= other.first_row
            and self.last_row >= other.last_row
            and self.first_col <= other.first_col
            and self.last_col >= other.last_col
        )

    @property
    def size(self) -> int:
        return (self.last_row - self.first_row + 1) * (self.last_col - self.first_col + 1)

    @property
    def a1(self) -> str:
        if self.sheet_id is not None and not self.sheet:
            return f"sheet_id:{self.sheet_id}!{self.cells_a1}"
        return f"{quote_sheet(self.sheet)}!{self.cells_a1}"

    @property
    def sheet_key(self) -> str:
        """The tab title, or a distinct stand-in while only the sheet_id is known."""
        return self.sheet or f"sheet_id:{self.sheet_id}"

    @property
    def cells_a1(self) -> str:
        return f"{cell(self.first_row, self.first_col)}:{cell(self.last_row, self.last_col)}"


def resolve_range(area: CellRange, sheets: Sequence[SheetInfo]) -> CellRange | None:
    """Resolve a sheet_id-only or title-based range against loaded grid sheets."""
    if area.sheet_id is not None:
        sheet = next((s for s in sheets if s.id == area.sheet_id and s.has_grid), None)
        if sheet is None:
            return None
        return replace(area, sheet=sheet.title, sheet_id=sheet.id)
    sheet = next((s for s in sheets if s.title == area.sheet and s.has_grid), None)
    if sheet is None:
        return None
    return replace(area, sheet=sheet.title, sheet_id=sheet.id if sheet.id >= 0 else None)


def ranges_union_size(areas: Sequence[CellRange]) -> int:
    """Exact number of unique cell positions covered by one or more ranges."""
    by_sheet: dict[str, list[CellRange]] = {}
    for area in areas:
        if area.first_row <= area.last_row and area.first_col <= area.last_col:
            by_sheet.setdefault(area.sheet_key, []).append(area)
    total = 0
    for rects in by_sheet.values():
        rows = sorted({edge for area in rects for edge in (area.first_row, area.last_row + 1)})
        cols = sorted({edge for area in rects for edge in (area.first_col, area.last_col + 1)})
        for r0, r1 in zip(rows, rows[1:]):
            height = r1 - r0
            for c0, c1 in zip(cols, cols[1:]):
                if any(
                    area.first_row <= r0 <= area.last_row and area.first_col <= c0 <= area.last_col for area in rects
                ):
                    total += height * (c1 - c0)
    return total


def proposal_keys(areas: tuple[CellRange, ...]) -> set[tuple[str, int, int]]:
    """Union of AI suggestions (at most 12 × 200 positions); not for human ranges."""
    return {
        (area.sheet_key, row, col)
        for area in areas
        for row in range(area.first_row, area.last_row + 1)
        for col in range(area.first_col, area.last_col + 1)
    }


def proposal_group_targets(groups) -> dict[tuple[str, int, int], str]:
    """Explicit AI mask-group coordinates, independent of loaded values and value types."""
    targets = {}
    for area, name in groups:
        for key in proposal_keys((area,)):
            targets[key] = name
    return targets


@dataclass(frozen=True)
class Candidate:
    sheet: str
    cell: str
    source: str
    value_type: str
    value: str | float | bool | None
    display_value: str
    error_type: str | None = None

    @property
    def selectable(self) -> bool:
        return self.value_type in ("string", "number", "boolean") or (
            self.value_type == "blank" and self.source == "blank" and self.value is None and not self.display_value
        )


@dataclass(frozen=True)
class SheetInfo:
    title: str
    rows: int = 0
    cols: int = 0
    hidden: bool = False
    has_grid: bool = True
    id: int = -1


def split_cell(a1: str) -> tuple[int, int]:
    coords = parse_cell(a1, any_case=False)
    if coords is None:
        raise ValueError("A1形式のセルではありません")
    return coords


def _quoted_sheet_name(sheet_part: str) -> str | None:
    """Title from a quoted sheet name; None when unquoted, ValueError when malformed."""
    if not (sheet_part.startswith("'") and sheet_part.endswith("'")):
        return None
    inner = sheet_part[1:-1]
    if not inner or "'" in inner.replace("''", ""):
        raise ValueError("シート名の引用符が正しくありません")
    return unquote_sheet(sheet_part)


def parse_range(value: str, *, max_cells: int | None = MAX_CELLS) -> CellRange:
    """Parse one explicit sheet-qualified A1 cell or rectangular range (strict, for AI args)."""
    if "!" not in value:
        raise ValueError("範囲にはシート名と ! を含めてください（例: 'シート名'!A1:D10，または sheet_id:0!A1:D10）")
    sheet_part, cells_part = value.rsplit("!", 1)
    gid = None
    id_match = SHEET_ID_PREFIX.fullmatch(sheet_part)
    if id_match is not None:
        gid = int(id_match.group(1))
        sheet = ""
    elif (sheet := _quoted_sheet_name(sheet_part)) is not None:
        pass
    elif re.fullmatch(r"[A-Za-z0-9_.]+", sheet_part):
        sheet = sheet_part
    else:
        raise ValueError("空白や記号を含むシート名は，一重引用符で囲んでください")

    parts = cells_part.split(":")
    if len(parts) not in (1, 2):
        raise ValueError("範囲は，単一のセルか矩形の範囲で指定してください")
    first, last = parse_cell(parts[0], any_case=False), parse_cell(parts[-1], any_case=False)
    if first is None or last is None:
        raise ValueError("開始セルと終了セルをA1形式で指定してください")
    first_row, first_col = first
    last_row, last_col = last
    if max(first_col, last_col) > MAX_COLUMN:
        raise ValueError("列番号がGoogle Sheetsの上限を超えています")
    if last_row < first_row or last_col < first_col:
        raise ValueError("終了セルは開始セル以降に指定してください")
    result = CellRange(sheet, first_row, first_col, last_row, last_col, sheet_id=gid)
    if max_cells is not None and result.size > max_cells:
        raise ValueError(f"範囲は{max_cells}セル以下にしてください")
    return result


def split_quoted_ranges(text: str, separators: str = ",") -> list[str]:
    """Split on separator characters outside quoted sheet names ('' escapes a quote).

    Pieces keep their spelling and empties are kept; callers strip or drop as needed."""
    tokens, buf, in_quote = [], [], False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            buf.append(ch)
            if in_quote and i + 1 < len(text) and text[i + 1] == "'":
                buf.append(text[i + 1])
                i += 2
                continue
            in_quote = not in_quote
        elif not in_quote and ch in separators:
            tokens.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    tokens.append("".join(buf))
    return tokens


def _split_user_range_tokens(text: str) -> list[str]:
    """Split comma/Japanese-comma separated ranges while ignoring commas inside quoted sheet names."""
    return [part for part in (piece.strip() for piece in split_quoted_ranges(text, ",、，")) if part]


def _parse_one_user_range(token: str, current_sheet: str, sheet_bounds: dict[str, tuple[int, int]]) -> CellRange:
    """Parse one human-typed A1 selector (cell, rect, columns, rows, open-ended, optional sheet)."""
    raw = token.strip()
    if not raw:
        raise ValueError("A1形式でセルまたは範囲を入力してください（例: A1:D20，B:D，1:5）")
    sheet = current_sheet
    coord = raw
    if "!" in raw:
        sheet_part, coord = raw.rsplit("!", 1)
        sheet_part = sheet_part.strip()
        quoted = _quoted_sheet_name(sheet_part) if len(sheet_part) >= 2 else None
        if quoted is not None:
            sheet = quoted
        elif sheet_part:
            sheet = sheet_part
        else:
            raise ValueError("シート名を指定してください")
    if sheet not in sheet_bounds:
        raise ValueError(f"シート「{sheet}」が見つかりません")
    max_rows, max_cols = sheet_bounds[sheet]
    max_rows = max(1, max_rows or DEFAULT_ROWS)
    max_cols = max(1, max_cols or DEFAULT_COLS)

    coord = coord.strip().upper().replace("：", ":")
    parts = [p.strip() for p in coord.split(":")]
    if len(parts) not in (1, 2) or any(not p for p in parts):
        raise ValueError("A1形式でセルまたは範囲を入力してください（例: D25，A1:D20，B:D，1:5）")

    p1, p2 = parts[0], parts[-1]
    cell1, cell2 = parse_cell(p1), parse_cell(p2)
    col1_match, col2_match = COL_ONLY.fullmatch(p1), COL_ONLY.fullmatch(p2)
    row1_match, row2_match = ROW_ONLY.fullmatch(p1), ROW_ONLY.fullmatch(p2)

    if cell1 and cell2:
        (r1, col1), (r2, col2) = cell1, cell2
    elif col1_match and col2_match:
        r1, r2 = 1, max_rows
        col1, col2 = column_number(col1_match.group(1)), column_number(col2_match.group(1))
    elif row1_match and row2_match:
        r1, r2 = int(row1_match.group(1)), int(row2_match.group(1))
        col1, col2 = 1, max_cols
    elif cell1 and col2_match:
        # Open-ended down: e.g. A2:D
        r1, col1 = cell1
        r2, col2 = max_rows, column_number(col2_match.group(1))
    elif cell1 and row2_match:
        # Open-ended right: e.g. B2:10
        r1, col1 = cell1
        r2, col2 = int(row2_match.group(1)), max_cols
    else:
        raise ValueError("A1形式でセルまたは範囲を入力してください（例: D25，A1:D20，B:D，1:5）")

    first_row, last_row = min(r1, r2), max(r1, r2)
    first_col, last_col = min(col1, col2), max(col1, col2)
    if max(first_col, last_col) > MAX_COLUMN:
        raise ValueError("列番号がGoogle Sheetsの上限を超えています")
    if last_row > max_rows or last_col > max_cols:
        raise ValueError(f"指定範囲がシート「{sheet}」の大きさ（{max_rows}行 × {max_cols}列）を超えています")
    return CellRange(sheet, first_row, first_col, last_row, last_col)


def parse_user_ranges(text: str, current_sheet: str, sheet_bounds: dict[str, tuple[int, int]]) -> list[CellRange]:
    """Parse one or more comma-separated human-typed A1 selectors."""
    tokens = _split_user_range_tokens(text)
    if not tokens:
        raise ValueError("A1形式でセルまたは範囲を入力してください（例: D25，A1:D20，B:D，1:5）")
    return [_parse_one_user_range(tok, current_sheet, sheet_bounds) for tok in tokens]


def approved_payload(
    spreadsheet_id: str,
    selected: Sequence[Candidate],
    *,
    sheet_ids: dict[str, int] | None = None,
    observed_from: str | None = None,
    observed_to: str | None = None,
    masked_info: dict[tuple[str, int, int], tuple[str, str]] | None = None,
    sheet_labels: dict[str, str] | None = None,
) -> dict:
    has_v2_meta = any(item is not None for item in (sheet_ids, observed_from, observed_to, masked_info, sheet_labels))
    cells = []
    any_masked = False
    for candidate in selected:
        if not candidate.selectable:
            continue
        sheet_label = sheet_labels.get(candidate.sheet, candidate.sheet) if sheet_labels else candidate.sheet
        entry: dict = {
            "sheet": sheet_label,
            "cell": candidate.cell,
            "source": candidate.source,
            "value_type": candidate.value_type,
            "value": candidate.value,
            "display_value": candidate.display_value,
        }
        if sheet_ids is not None and candidate.sheet in sheet_ids:
            gid = sheet_ids[candidate.sheet]
            if type(gid) is int and gid >= 0:
                entry["sheet_id"] = gid
        if masked_info:
            key = (candidate.sheet, *split_cell(candidate.cell))
            if key in masked_info:
                group, orig_type = masked_info[key]
                entry["masked"] = True
                entry["mask_group"] = group
                entry["original_value_type"] = orig_type
                any_masked = True
        cells.append(entry)
    if not has_v2_meta:
        return {"spreadsheet_id": spreadsheet_id, "cells": cells}
    payload: dict = {
        "format_version": 2,
        "spreadsheet_id": spreadsheet_id,
    }
    if observed_from and observed_to:
        payload["observed_period"] = {"start_utc": observed_from, "end_utc": observed_to}
    payload["pseudonymized"] = any_masked
    payload["cells"] = cells
    return payload


DEFAULT_GROUP = "共通"


@dataclass(frozen=True, slots=True)
class _Mask:
    group: str
    proposed: bool


_CellState = tuple[bool, _Mask | None, Candidate | None]


class SelectionStore:
    """What the person has seen (per cell) and what they have chosen to hand over.

    Chosen cells are kept as the snapshot the person saw, so the saved JSON is
    exactly what they approved. Selected strings and numbers can be
    replaced with pseudonyms such as 〈仮名1〉. Equal values of the same type and group
    get the same pseudonym within a save.
    Pseudonyms are one-way: no mapping is stored anywhere.
    """

    def __init__(self, pseudonyms=None) -> None:
        self.spreadsheet_id: str | None = None
        self.epoch = ""
        self.sheet_order: list[str] = []
        self._sheet_ids: dict[str, int] = {}
        self.observed_from: str | None = None
        self.observed_to: str | None = None
        self._cells: dict[tuple[str, int, int], Candidate] = {}
        self._selected: dict[tuple[str, int, int], Candidate] = {}
        self._masked: dict[tuple[str, int, int], _Mask] = {}
        self.pseudonyms = pseudonyms
        self._tiles: dict[tuple[str | None, int | str, str, int, int], list[CellRange]] = {}
        self._plan_cursor = None
        self._pending_undo: dict[tuple[str, int, int], _CellState] | None = None

    def reset(self, spreadsheet_id: str, sheet_titles: list[str], *, epoch: str = "", sheet_ids=None) -> None:
        self.spreadsheet_id = spreadsheet_id
        self.epoch = epoch
        self.sheet_order = list(sheet_titles)
        self._sheet_ids = dict(sheet_ids or {})
        self.observed_from = None
        self.observed_to = None
        self._cells.clear()
        self._selected.clear()
        self._masked.clear()
        self._tiles.clear()
        self._plan_cursor = None
        self._pending_undo = None

    def _cell_state(self, key: tuple[str, int, int]) -> _CellState:
        group = self._masked.get(key)
        selected = key in self._selected
        return selected, group, self._cells.get(key) if selected or group else None

    def _touch(self, key: tuple[str, int, int]) -> None:
        if self._pending_undo is not None and key not in self._pending_undo:
            self._pending_undo[key] = self._cell_state(key)

    def begin_change(self) -> None:
        """Start recording per-key before-states for O(changed) delta undo."""
        if self._pending_undo is None:
            self._pending_undo = {}

    def end_change(self) -> dict[tuple[str, int, int], _CellState] | None:
        """Finish recording and return only keys whose selection/mask state actually changed."""
        pending = self._pending_undo
        self._pending_undo = None
        if not pending:
            return None
        delta = {key: before for key, before in pending.items() if self._cell_state(key) != before}
        return delta or None

    def apply_delta(self, delta: dict[tuple[str, int, int], _CellState]):
        """Apply an undo/redo delta while verifying current cell values; return the inverse delta."""
        inverse: dict[tuple[str, int, int], _CellState] = {}
        for key, (want_selected, want_mask, want_sig) in delta.items():
            before = self._cell_state(key)
            if want_selected or want_mask:
                cand = self._cells.get(key)
                if (
                    cand is None
                    and want_sig is not None
                    and want_sig.value_type == "blank"
                    and want_sig.source == "blank"
                    and want_sig.selectable
                    and self.is_loaded(*key)
                    and want_sig == Candidate(key[0], cell(*key[1:]), "blank", "blank", None, "")
                ):
                    cand = want_sig
                    self._cells[key] = cand
                if cand is None or not cand.selectable or cand != want_sig:
                    continue
                if want_selected:
                    self._selected[key] = cand
                else:
                    self._selected.pop(key, None)
                if want_mask and cand.value_type in ("number", "string"):
                    self._masked[key] = want_mask
                else:
                    self._masked.pop(key, None)
            else:
                self._selected.pop(key, None)
                self._masked.pop(key, None)
            if self._cell_state(key) != before:
                inverse[key] = before
        return inverse or None

    @staticmethod
    def _clip_to_tile(requested: CellRange, block_row: int, block_col: int) -> CellRange:
        return CellRange(
            requested.sheet,
            max(requested.first_row, block_row * TILE_ROWS + 1),
            max(requested.first_col, block_col * TILE_COLS + 1),
            min(requested.last_row, (block_row + 1) * TILE_ROWS),
            min(requested.last_col, (block_col + 1) * TILE_COLS),
        )

    def is_loaded(self, sheet: str, row: int, col: int) -> bool:
        """Check actual coverage, including clipped or partial tiles."""
        boxes = self._tiles.get(self._tile_key(sheet, (row - 1) // TILE_ROWS, (col - 1) // TILE_COLS))
        return bool(boxes) and any(box.contains((sheet, row, col)) for box in boxes)

    def _tile_fully_loaded(self, sheet: str, block_row: int, block_col: int, rows: int, cols: int) -> bool:
        boxes = self._tiles.get(self._tile_key(sheet, block_row, block_col))
        if not boxes:
            return False
        r0 = block_row * TILE_ROWS + 1
        r1 = min((block_row + 1) * TILE_ROWS, rows)
        c0 = block_col * TILE_COLS + 1
        c1 = min((block_col + 1) * TILE_COLS, cols)
        if r0 > r1 or c0 > c1:
            return True
        if any(b.first_row <= r0 and b.last_row >= r1 and b.first_col <= c0 and b.last_col >= c1 for b in boxes):
            return True
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                if not any(b.first_row <= r <= b.last_row and b.first_col <= c <= b.last_col for b in boxes):
                    return False
        return True

    def _tile_key(self, sheet: str, block_row: int, block_col: int) -> tuple:
        return (self.spreadsheet_id, self._sheet_ids.get(sheet, sheet), self.epoch, block_row, block_col)

    def mark_loaded(self, requested: CellRange) -> None:
        for block_row in range((requested.first_row - 1) // TILE_ROWS, (requested.last_row - 1) // TILE_ROWS + 1):
            for block_col in range((requested.first_col - 1) // TILE_COLS, (requested.last_col - 1) // TILE_COLS + 1):
                clipped = self._clip_to_tile(requested, block_row, block_col)
                boxes = self._tiles.setdefault(self._tile_key(requested.sheet, block_row, block_col), [])
                if any(existing.encloses(clipped) for existing in boxes):
                    continue
                boxes[:] = [existing for existing in boxes if not clipped.encloses(existing)]
                boxes.append(clipped)
        if self._plan_cursor is not None:
            key, cursor, pending, exhausted = self._plan_cursor
            if (
                pending is not None
                and pending.sheet == requested.sheet
                and not (
                    pending.last_row < requested.first_row
                    or requested.last_row < pending.first_row
                    or pending.last_col < requested.first_col
                    or requested.last_col < pending.first_col
                )
            ):
                # An overlapping read need not have covered the first pending tile.
                if pending != requested:
                    cursor = max(0, cursor - 1)
                self._plan_cursor = key, cursor, None, exhausted

    def forget_row(self, sheet: str, row: int) -> None:
        """Have the blocks that hold a row read again. What was read stays on screen until then."""
        place = (*self._tile_key(sheet, (row - 1) // TILE_ROWS, 0)[:4],)
        for key in [key for key in self._tiles if key[:4] == place]:
            del self._tiles[key]
        self._plan_cursor = None

    @staticmethod
    def _tile_bounds(window, rows, cols):
        r1, c1 = min(window.last_row, rows), min(window.last_col, cols)
        if not (1 <= window.first_row <= r1 and 1 <= window.first_col <= c1):
            return None
        return (
            (window.first_row - 1) // TILE_ROWS,
            (r1 - 1) // TILE_ROWS,
            (window.first_col - 1) // TILE_COLS,
            (c1 - 1) // TILE_COLS,
            r1,
            c1,
        )

    def missing_tile_count(self, window: CellRange, rows: int, cols: int) -> int:
        bounds = self._tile_bounds(window, rows, cols)
        if bounds is None:
            return 0
        first_row, last_row, first_col, last_col, _, _ = bounds
        return sum(
            not self._tile_fully_loaded(window.sheet, row, col, rows, cols)
            for row in range(first_row, last_row + 1)
            for col in range(first_col, last_col + 1)
        )

    def plan(self, window: CellRange, rows: int, cols: int) -> CellRange | None:
        """Return one rectangle of unread tiles, capped at one request's cell budget."""
        bounds = self._tile_bounds(window, rows, cols)
        if bounds is None:
            return None
        first_tile_row, last_tile_row, first_tile_col, last_tile_col, last_row, last_col = bounds
        key = (
            self.spreadsheet_id,
            window.sheet,
            self.epoch,
            rows,
            cols,
            window.first_row,
            window.first_col,
            last_row,
            last_col,
        )
        state = self._plan_cursor
        if state is None or state[0] != key:
            state = key, 0, None, False
        _, cursor, pending, exhausted = state
        if pending is not None:
            return pending
        if exhausted:
            return None
        tile_cols = last_tile_col - first_tile_col + 1
        total_tiles = (last_tile_row - first_tile_row + 1) * tile_cols
        start = None
        while cursor < total_tiles:
            row_offset, col_offset = divmod(cursor, tile_cols)
            tile_row, tile_col = first_tile_row + row_offset, first_tile_col + col_offset
            cursor += 1
            if not self._tile_fully_loaded(window.sheet, tile_row, tile_col, rows, cols):
                start = tile_row, tile_col
                break
        if start is None:
            self._plan_cursor = key, cursor, None, True
            return None

        tile_row, tile_col = start
        first_row, first_col = tile_row * TILE_ROWS + 1, tile_col * TILE_COLS + 1
        end_col = tile_col
        while end_col < last_tile_col:
            next_col = end_col + 1
            if (
                self._tile_fully_loaded(window.sheet, tile_row, next_col, rows, cols)
                or (min((next_col + 1) * TILE_COLS, cols) - first_col + 1)
                * (min((tile_row + 1) * TILE_ROWS, rows) - first_row + 1)
                > MAX_FETCH_CELLS
            ):
                break
            end_col += 1
        end_row = tile_row
        while end_row < last_tile_row:
            next_row = end_row + 1
            next_last_row = min((next_row + 1) * TILE_ROWS, rows)
            next_last_col = min((end_col + 1) * TILE_COLS, cols)
            if (next_last_row - first_row + 1) * (next_last_col - first_col + 1) > MAX_FETCH_CELLS or any(
                self._tile_fully_loaded(window.sheet, next_row, c, rows, cols) for c in range(tile_col, end_col + 1)
            ):
                break
            end_row = next_row

        box_last_row = min((end_row + 1) * TILE_ROWS, rows)
        box_last_col = min((end_col + 1) * TILE_COLS, cols)
        box = CellRange(window.sheet, first_row, first_col, box_last_row, box_last_col)
        assert box.size <= MAX_FETCH_CELLS
        self._plan_cursor = key, cursor, box, False
        return box

    @staticmethod
    def key(candidate: Candidate) -> tuple[str, int, int]:
        row, col = split_cell(candidate.cell)
        return candidate.sheet, row, col

    def update(self, requested: CellRange, candidates: list[Candidate]) -> int:
        """Replace what is known about a range; return how many chosen cells no longer match."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if self.observed_from is None:
            self.observed_from = now
        self.observed_to = now
        selected_inside = [k for k in self._selected if requested.contains(k)]
        selected_blanks = {
            k: self._selected[k]
            for k in selected_inside
            if self._selected[k].value_type == "blank" and self._selected[k].source == "blank"
        }
        if requested.size < len(self._cells):
            sheet = requested.sheet
            inside = [
                (sheet, row, col)
                for row in range(requested.first_row, requested.last_row + 1)
                for col in range(requested.first_col, requested.last_col + 1)
                if (sheet, row, col) in self._cells
            ]
        else:
            inside = [
                key
                for key in self._cells
                if key[0] == requested.sheet
                and requested.first_row <= key[1] <= requested.last_row
                and requested.first_col <= key[2] <= requested.last_col
            ]
        masked_before = {k: self._cells[k] for k in inside if k in self._masked}
        for key in inside:
            del self._cells[key]
        loaded_keys = []
        for candidate in candidates:
            if (
                candidate.value_type == "blank"
                and not candidate.display_value
                and candidate.source in ("blank", "empty")
            ):
                continue
            k = self.key(candidate)
            self._cells[k] = candidate
            loaded_keys.append(k)
        # Preserve explicitly selected sparse blanks when a re-fetch confirms they remain blank.
        for key, blank_cand in selected_blanks.items():
            if key not in self._cells:
                self._cells[key] = blank_cand
        dropped = 0
        touched = set(inside) | set(loaded_keys) | set(selected_inside)
        # The display string and source are exported too, not just the typed value.
        for key in touched:
            if key in self._selected and self._selected[key] != self._cells.get(key):
                del self._selected[key]
                dropped += 1
            if key in masked_before and masked_before[key] != self._cells.get(key):
                self._masked.pop(key, None)
        return dropped

    def include_loaded_blanks(self, area: CellRange) -> None:
        # Sheets omits trailing empty cells. Materialize only explicitly requested, loaded coordinates.
        for row in range(area.first_row, area.last_row + 1):
            for col in range(area.first_col, area.last_col + 1):
                key = area.sheet, row, col
                if key not in self._cells and self.is_loaded(*key):
                    self._cells[key] = Candidate(area.sheet, cell(row, col), "blank", "blank", None, "")

    def selectable_keys_in(self, area: CellRange) -> list[tuple[str, int, int]]:
        """Return loaded selectable keys inside `area` in row-major order."""
        sheet = area.sheet
        if area.size <= len(self._cells):
            keys = []
            for row in range(area.first_row, area.last_row + 1):
                for col in range(area.first_col, area.last_col + 1):
                    cand = self._cells.get((sheet, row, col))
                    if cand is not None and cand.selectable:
                        keys.append((sheet, row, col))
            return keys
        return sorted(
            (
                key
                for key, cand in self._cells.items()
                if key[0] == sheet
                and area.first_row <= key[1] <= area.last_row
                and area.first_col <= key[2] <= area.last_col
                and cand.selectable
            ),
            key=lambda k: (k[1], k[2]),
        )

    def get(self, sheet: str, row: int, col: int) -> Candidate | None:
        return self._cells.get((sheet, row, col))

    def is_selected(self, key: tuple[str, int, int]) -> bool:
        return key in self._selected

    def is_masked(self, key: tuple[str, int, int]) -> bool:
        return key in self._masked

    def set_selected(self, keys, state: bool) -> int:
        """Add or remove cells. Adding an existing cell never changes its disclosure mode."""
        changed = 0
        for key in keys:
            if not state:
                if key in self._selected:
                    self._touch(key)
                    del self._selected[key]
                    changed += 1
                continue
            candidate = self._cells.get(key)
            if candidate is None or not candidate.selectable:
                continue
            if key not in self._selected:
                self._touch(key)
                self._selected[key] = candidate
                changed += 1
        return changed

    def deselect_sheet(self, sheet: str) -> int:
        keys = [k for k in self._selected if k[0] == sheet]
        for k in keys:
            self._touch(k)
            del self._selected[k]
        return len(keys)

    def group_for(self, key):
        mask = self._masked.get(key)
        return mask.group if mask else None

    def is_proposed_mask(self, key):
        mask = self._masked.get(key)
        return mask is not None and mask.proposed

    def proposed_mask_keys(self):
        return [key for key, mask in self._masked.items() if mask.proposed]

    def mask_targets(self, areas, *, selected_only=False):
        """Explicit ranges include unselected cells by default; selected_only keeps only added cells.

        Global removal still clears all groups. Pre-existing settings outside the
        selected cells are never touched when selected_only is requested.
        """
        targets = {}
        for area, name in areas:
            if selected_only:
                keys = self._selected if area is None else (k for k in self._selected if area.contains(k))
                if name is None:
                    keys = (k for k in keys if k in self._masked)
            elif name is None:
                keys = (k for k in self._masked if area is None or area.contains(k))
            else:
                keys = self._selected if area is None else self.selectable_keys_in(area)
            for key in keys:
                candidate = self._cells.get(key)
                if candidate is not None and candidate.value_type in ("number", "string"):
                    targets[key] = name
        return targets

    def apply_groups(self, targets, *, proposed=False):
        for key, name in targets.items():
            if name is None:
                if key in self._masked:
                    self._touch(key)
                    self._masked.pop(key, None)
            elif (
                key in self._cells
                and self._cells[key].selectable
                and self._cells[key].value_type in ("number", "string")
            ):
                if self.group_for(key) != name or (not proposed and self.is_proposed_mask(key)):
                    self._touch(key)
                    self._masked[key] = _Mask(name, proposed)

    def warnings(self, targets=None):
        groups = {key: mask.group for key, mask in self._masked.items()}
        groups.update(targets or {})
        kinds = {}
        for key, name in groups.items():
            if name and key in self._selected:
                kinds.setdefault(name, set()).add(self._selected[key].value_type)
        return [
            f"「{name}」には数値と文字列が混在します．同じ表示でも型が違うと別の仮名になります．"
            for name, types in kinds.items()
            if len(types) > 1
        ]

    def clear(self) -> None:
        for k in list(self._selected):
            self._touch(k)
        self._selected.clear()

    @property
    def count(self) -> int:
        return len(self._selected)

    @property
    def masked_count(self) -> int:
        return sum(key in self._selected for key in self._masked)

    def counts_by_sheet(self) -> dict[str, int]:
        return dict(Counter(key[0] for key in self._selected))

    def selected_keys(self) -> frozenset:
        return frozenset((key, self.group_for(key)) for key in self._selected)

    def _ordered(self, keys):
        ranks = {title: idx for idx, title in enumerate(self.sheet_order)}
        return sorted(keys, key=lambda k: (ranks.get(k[0], len(ranks)), k[1], k[2]))

    def selected_originals(self) -> list[Candidate]:
        return [self._selected[key] for key in self._ordered(self._selected)]

    def search_snapshot(self, *, sheet=None, areas=None) -> tuple[Candidate, ...]:
        """Copy eligible candidates in review order for matching away from live store edits."""
        cells = self._selected if areas is None else self._cells
        keys = []
        for key, item in cells.items():
            if (
                not item.selectable
                or item.value_type not in ("string", "number")
                or (sheet is not None and key[0] != sheet)
            ):
                continue
            if areas is not None and not any(area.contains(key) for area in areas):
                continue
            keys.append(key)
        return tuple(cells[key] for key in self._ordered(keys))

    def search_matches(self, query, mode, *, sheet=None, areas=None):
        """Keep the values actually matched so a later refresh cannot change the result."""
        if not query:
            return {}
        from .cell_search import match_candidates

        return match_candidates(self.search_snapshot(sheet=sheet, areas=areas), query, mode)

    def aliases(self) -> dict:
        """Use project-keyed labels so equal typed values match across releases and books."""
        if not self._masked:
            return {}
        if self.pseudonyms is not None:
            return {
                key: f"〈{self.pseudonyms.cell_value(self._masked[key].group, self._selected[key].value_type, self._selected[key].value)}〉"
                for key in self._masked
                if key in self._selected
            }
        aliases, pseudonyms = {}, {}
        reserved = {item.value for item in self._selected.values() if item.value_type == "string"}
        next_label = 1
        for key in self._ordered(self._masked.keys() & self._selected.keys()):
            candidate = self._selected[key]
            identity = (self._masked[key].group, candidate.value_type, candidate.value)
            if identity not in pseudonyms:
                while MASK_LABEL.format(next_label) in reserved:
                    next_label += 1
                pseudonyms[identity] = MASK_LABEL.format(next_label)
                next_label += 1
            aliases[key] = pseudonyms[identity]
        return aliases

    def selected_candidates(self) -> list[Candidate]:
        """Exactly what would be saved: sheet order, then row, then column, with masking applied."""
        if not self._masked:
            return self.selected_originals()
        aliases = self.aliases()
        return [
            replace(self._selected[key], value_type="string", value=aliases[key], display_value=aliases[key])
            if key in aliases
            else self._selected[key]
            for key in self._ordered(self._selected)
        ]

    def selected_keys_in(self, area: CellRange) -> list[tuple[str, int, int]]:
        """Return currently selected keys inside `area` in row-major order."""
        return sorted(
            (key for key in self._selected if area.contains(key)),
            key=lambda k: (k[1], k[2]),
        )

    def selected_keys_in_areas(self, areas: Sequence[CellRange]) -> list[tuple[str, int, int]]:
        """Return unique selected keys inside any area, in tab and row-major order."""
        keys = set()
        for area in areas:
            keys.update(self.selected_keys_in(area))
        return self._ordered(keys)

    def known_keys_in_areas(self, areas: Sequence[CellRange]) -> list[tuple[str, int, int]]:
        """Return loaded candidates inside any area, in tab and row-major order."""
        areas = tuple(areas)
        if not areas:
            return []
        return self._ordered(key for key in self._cells if any(area.contains(key) for area in areas))

    def masked_metadata(self) -> dict[tuple[str, int, int], tuple[str, str]]:
        """Non-reversible provenance of masked cells: (group_name, original_value_type)."""
        return {
            key: (mask.group, self._selected[key].value_type)
            for key, mask in self._masked.items()
            if key in self._selected
        }

    def payload(self, *, sheet_labels: dict[str, str] | None = None) -> dict:
        if self._sheet_ids or self.observed_from or self._masked or sheet_labels:
            return approved_payload(
                self.spreadsheet_id or "",
                self.selected_candidates(),
                sheet_ids=self._sheet_ids or None,
                observed_from=self.observed_from,
                observed_to=self.observed_to,
                masked_info=self.masked_metadata(),
                sheet_labels=sheet_labels,
            )
        return approved_payload(self.spreadsheet_id or "", self.selected_candidates())
