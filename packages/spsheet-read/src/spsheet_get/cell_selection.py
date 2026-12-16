"""Sheet coordinates, selection state, user range parsing and per-export pseudonyms. No GUI or network."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
import re

from spsheet_core import cell, column as column_label, column_number

MAX_CELLS = 200  # the largest range the AI may suggest
TILE_ROWS, TILE_COLS = 20, 10  # cells are read in blocks of this size
MAX_FETCH_CELLS = 4000  # one request never asks for more
DEFAULT_ROWS, DEFAULT_COLS = 1000, 26  # when the sheet size is unknown
MAX_COLUMN = 18_278
CELL = re.compile(r"^\$?([A-Z]{1,3})\$?([1-9][0-9]*)$")
COL_ONLY = re.compile(r"^\$?([A-Z]{1,3})$")
ROW_ONLY = re.compile(r"^\$?([1-9][0-9]*)$")
MASK_LABEL = "〈仮名{}〉"


@dataclass(frozen=True)
class CellRange:
    sheet: str
    first_row: int
    first_col: int
    last_row: int
    last_col: int

    def contains(self, key) -> bool:
        sheet, row, col = key
        return (self.sheet == sheet and self.first_row <= row <= self.last_row
                and self.first_col <= col <= self.last_col)

    @property
    def size(self) -> int:
        return (self.last_row - self.first_row + 1) * (self.last_col - self.first_col + 1)

    @property
    def a1(self) -> str:
        quoted_sheet = self.sheet.replace("'", "''")
        return f"'{quoted_sheet}'!{self.cells_a1}"

    @property
    def cells_a1(self) -> str:
        return f"{cell(self.first_row, self.first_col)}:{cell(self.last_row, self.last_col)}"


def proposal_keys(areas: tuple[CellRange, ...]) -> set[tuple[str, int, int]]:
    """Union of AI suggestions (at most 12 × 200 positions); not for human ranges."""
    return {(area.sheet, row, col) for area in areas
            for row in range(area.first_row, area.last_row + 1)
            for col in range(area.first_col, area.last_col + 1)}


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
    match = CELL.fullmatch(a1)
    if match is None:
        raise ValueError("A1形式のセルではありません")
    return int(match.group(2)), column_number(match.group(1))


def parse_range(value: str) -> CellRange:
    """Parse one explicit sheet-qualified A1 cell or rectangular range (strict, for AI args)."""
    if "!" not in value:
        raise ValueError("範囲にはシート名と ! を含めてください（例: 'シート名'!A1:D10）")
    sheet_part, cells_part = value.rsplit("!", 1)
    if sheet_part.startswith("'") and sheet_part.endswith("'"):
        inner = sheet_part[1:-1]
        if not inner or "'" in inner.replace("''", ""):
            raise ValueError("シート名の引用符が正しくありません")
        sheet = inner.replace("''", "'")
    elif re.fullmatch(r"[A-Za-z0-9_.]+", sheet_part):
        sheet = sheet_part
    else:
        raise ValueError("空白や記号を含むシート名は，一重引用符で囲んでください")

    parts = cells_part.split(":")
    if len(parts) not in (1, 2):
        raise ValueError("範囲は，単一のセルか矩形の範囲で指定してください")
    first = CELL.fullmatch(parts[0])
    last = CELL.fullmatch(parts[-1])
    if first is None or last is None:
        raise ValueError("開始セルと終了セルをA1形式で指定してください")
    first_col, first_row = column_number(first.group(1)), int(first.group(2))
    last_col, last_row = column_number(last.group(1)), int(last.group(2))
    if max(first_col, last_col) > MAX_COLUMN:
        raise ValueError("列番号がGoogle Sheetsの上限を超えています")
    if last_row < first_row or last_col < first_col:
        raise ValueError("終了セルは開始セル以降に指定してください")
    result = CellRange(sheet, first_row, first_col, last_row, last_col)
    if result.size > MAX_CELLS:
        raise ValueError(f"範囲は{MAX_CELLS}セル以下にしてください")
    return result


def _split_user_range_tokens(text: str) -> list[str]:
    """Split comma/Japanese-comma separated ranges while ignoring commas inside quoted sheet names."""
    tokens, buf, in_quote = [], [], False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            in_quote = not in_quote
            buf.append(ch)
        elif not in_quote and ch in ",、，":
            part = "".join(buf).strip()
            if part:
                tokens.append(part)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        tokens.append(tail)
    return tokens


def _parse_one_user_range(token: str, current_sheet: str,
                          sheet_bounds: dict[str, tuple[int, int]]) -> CellRange:
    """Parse one human-typed A1 selector (cell, rect, columns, rows, open-ended, optional sheet)."""
    raw = token.strip()
    if not raw:
        raise ValueError("A1形式でセルまたは範囲を入力してください（例: A1:D20，B:D，1:5）")
    sheet = current_sheet
    coord = raw
    if "!" in raw:
        sheet_part, coord = raw.rsplit("!", 1)
        sheet_part = sheet_part.strip()
        if sheet_part.startswith("'") and sheet_part.endswith("'") and len(sheet_part) >= 2:
            inner = sheet_part[1:-1]
            if not inner or "'" in inner.replace("''", ""):
                raise ValueError("シート名の引用符が正しくありません")
            sheet = inner.replace("''", "'")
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
    c1_cell, c2_cell = CELL.fullmatch(p1), CELL.fullmatch(p2)
    c1_col, c2_col = COL_ONLY.fullmatch(p1), COL_ONLY.fullmatch(p2)
    c1_row, c2_row = ROW_ONLY.fullmatch(p1), ROW_ONLY.fullmatch(p2)

    if c1_cell and c2_cell:
        r1, col1 = int(c1_cell.group(2)), column_number(c1_cell.group(1))
        r2, col2 = int(c2_cell.group(2)), column_number(c2_cell.group(1))
    elif c1_col and c2_col:
        r1, r2 = 1, max_rows
        col1, col2 = column_number(c1_col.group(1)), column_number(c2_col.group(1))
    elif c1_row and c2_row:
        r1, r2 = int(c1_row.group(1)), int(c2_row.group(1))
        col1, col2 = 1, max_cols
    elif c1_cell and c2_col:
        # Open-ended down: e.g. A2:D
        r1, col1 = int(c1_cell.group(2)), column_number(c1_cell.group(1))
        r2, col2 = max_rows, column_number(c2_col.group(1))
    elif c1_cell and c2_row:
        # Open-ended right: e.g. B2:10
        r1, col1 = int(c1_cell.group(2)), column_number(c1_cell.group(1))
        r2, col2 = int(c2_row.group(1)), max_cols
    else:
        raise ValueError("A1形式でセルまたは範囲を入力してください（例: D25，A1:D20，B:D，1:5）")

    first_row, last_row = min(r1, r2), max(r1, r2)
    first_col, last_col = min(col1, col2), max(col1, col2)
    if max(first_col, last_col) > MAX_COLUMN:
        raise ValueError("列番号がGoogle Sheetsの上限を超えています")
    if last_row > max_rows or last_col > max_cols:
        raise ValueError(
            f"指定範囲がシート「{sheet}」の大きさ（{max_rows}行 × {max_cols}列）を超えています"
        )
    return CellRange(sheet, first_row, first_col, last_row, last_col)


def parse_user_ranges(text: str, current_sheet: str,
                      sheet_bounds: dict[str, tuple[int, int]]) -> list[CellRange]:
    """Parse one or more comma-separated human-typed A1 selectors."""
    tokens = _split_user_range_tokens(text)
    if not tokens:
        raise ValueError("A1形式でセルまたは範囲を入力してください（例: D25，A1:D20，B:D，1:5）")
    return [_parse_one_user_range(tok, current_sheet, sheet_bounds) for tok in tokens]


def approved_payload(spreadsheet_id: str, selected: Sequence[Candidate]) -> dict:
    cells = []
    for candidate in selected:
        if candidate.selectable:
            cells.append({
                "sheet": candidate.sheet,
                "cell": candidate.cell,
                "source": candidate.source,
                "value_type": candidate.value_type,
                "value": candidate.value,
                "display_value": candidate.display_value,
            })
    return {"spreadsheet_id": spreadsheet_id, "cells": cells}


DEFAULT_GROUP = "共通"


class SelectionStore:
    """What the person has seen (per cell) and what they have chosen to hand over.

    Chosen cells are kept as the snapshot the person saw, so the saved JSON is
    exactly what they approved. Selected strings and numbers can be
    replaced with pseudonyms such as 〈仮名1〉. Equal values of the same type and group
    get the same pseudonym within a save.
    Pseudonyms are one-way: no mapping is stored anywhere.
    """

    def __init__(self) -> None:
        self.spreadsheet_id: str | None = None
        self.epoch = ""
        self.sheet_order: list[str] = []
        self._sheet_ids: dict[str, int] = {}
        self._cells: dict[tuple[str, int, int], Candidate] = {}
        self._selected: dict[tuple[str, int, int], Candidate] = {}
        self._masked: dict[tuple[str, int, int], str] = {}
        self._tiles: dict[tuple[str | None, int | str, str, int, int], CellRange] = {}
        self._plan_cursor = None
        self._pending_undo: dict[tuple[str, int, int], tuple[bool, str | None, Candidate | None]] | None = None

    def reset(self, spreadsheet_id: str, sheet_titles: list[str], *, epoch: str = "", sheet_ids=None) -> None:
        self.spreadsheet_id = spreadsheet_id
        self.epoch = epoch
        self.sheet_order = list(sheet_titles)
        self._sheet_ids = dict(sheet_ids or {})
        self._cells.clear()
        self._selected.clear()
        self._masked.clear()
        self._tiles.clear()
        self._plan_cursor = None
        self._pending_undo = None

    def _cell_state(self, key: tuple[str, int, int]) -> tuple[bool, str | None, Candidate | None]:
        cand = self._selected.get(key)
        if cand is None:
            return False, None, None
        return True, self._masked.get(key), cand

    def _touch(self, key: tuple[str, int, int]) -> None:
        if self._pending_undo is not None and key not in self._pending_undo:
            self._pending_undo[key] = self._cell_state(key)

    def begin_change(self) -> None:
        """Start recording per-key before-states for O(changed) delta undo."""
        if self._pending_undo is None:
            self._pending_undo = {}

    def end_change(self) -> dict[tuple[str, int, int], tuple[bool, str | None, Candidate | None]] | None:
        """Finish recording and return only keys whose selection/mask state actually changed."""
        pending = self._pending_undo
        self._pending_undo = None
        if not pending:
            return None
        delta = {key: before for key, before in pending.items() if self._cell_state(key) != before}
        return delta or None

    def apply_delta(self, delta: dict[tuple[str, int, int], tuple[bool, str | None, Candidate | None]]):
        """Apply an undo/redo delta while verifying current cell values; return the inverse delta."""
        inverse: dict[tuple[str, int, int], tuple[bool, str | None, Candidate | None]] = {}
        for key, (want_selected, want_group, want_sig) in delta.items():
            before = self._cell_state(key)
            if want_selected:
                cand = self._cells.get(key)
                if cand is None or not cand.selectable or cand != want_sig:
                    continue
                self._selected[key] = cand
                if want_group and cand.value_type in ("number", "string"):
                    self._masked[key] = want_group
                else:
                    self._masked.pop(key, None)
            else:
                self._selected.pop(key, None)
                self._masked.pop(key, None)
            if self._cell_state(key) != before:
                inverse[key] = before
        return inverse or None

    def is_loaded(self, sheet: str, row: int, col: int) -> bool:
        """Check actual coverage, including clipped tiles at the edge of the sheet."""
        box = self._tiles.get(self._tile_key(sheet, (row - 1) // TILE_ROWS, (col - 1) // TILE_COLS))
        return box is not None and box.contains((sheet, row, col))

    def _tile_key(self, sheet: str, block_row: int, block_col: int) -> tuple:
        return (self.spreadsheet_id, self._sheet_ids.get(sheet, sheet), self.epoch, block_row, block_col)

    def mark_loaded(self, requested: CellRange) -> None:
        for block_row in range((requested.first_row - 1) // TILE_ROWS, (requested.last_row - 1) // TILE_ROWS + 1):
            for block_col in range((requested.first_col - 1) // TILE_COLS, (requested.last_col - 1) // TILE_COLS + 1):
                self._tiles[self._tile_key(requested.sheet, block_row, block_col)] = requested
        if self._plan_cursor is not None:
            key, cursor, pending, exhausted = self._plan_cursor
            if pending is not None and pending.sheet == requested.sheet and not (
                pending.last_row < requested.first_row or requested.last_row < pending.first_row
                or pending.last_col < requested.first_col or requested.last_col < pending.first_col
            ):
                # An overlapping read need not have covered the first pending tile.
                if pending != requested:
                    cursor = max(0, cursor - 1)
                self._plan_cursor = key, cursor, None, exhausted

    @staticmethod
    def _tile_bounds(window, rows, cols):
        r1, c1 = min(window.last_row, rows), min(window.last_col, cols)
        if not (1 <= window.first_row <= r1 and 1 <= window.first_col <= c1):
            return None
        return ((window.first_row - 1) // TILE_ROWS, (r1 - 1) // TILE_ROWS,
                (window.first_col - 1) // TILE_COLS, (c1 - 1) // TILE_COLS, r1, c1)

    def missing_tile_count(self, window: CellRange, rows: int, cols: int) -> int:
        bounds = self._tile_bounds(window, rows, cols)
        if bounds is None:
            return 0
        first_row, last_row, first_col, last_col, _, _ = bounds
        return sum(self._tile_key(window.sheet, row, col) not in self._tiles
                   for row in range(first_row, last_row + 1) for col in range(first_col, last_col + 1))

    def plan(self, window: CellRange, rows: int, cols: int) -> CellRange | None:
        """Return one rectangle of unread tiles, capped at one request's cell budget."""
        bounds = self._tile_bounds(window, rows, cols)
        if bounds is None:
            return None
        first_tile_row, last_tile_row, first_tile_col, last_tile_col, last_row, last_col = bounds
        key = (self.spreadsheet_id, window.sheet, self.epoch, rows, cols,
               window.first_row, window.first_col, last_row, last_col)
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
            if self._tile_key(window.sheet, tile_row, tile_col) not in self._tiles:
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
            if (self._tile_key(window.sheet, tile_row, next_col) in self._tiles
                    or (min((next_col + 1) * TILE_COLS, cols) - first_col + 1)
                    * (min((tile_row + 1) * TILE_ROWS, rows) - first_row + 1) > MAX_FETCH_CELLS):
                break
            end_col += 1
        end_row = tile_row
        while end_row < last_tile_row:
            next_row = end_row + 1
            next_last_row = min((next_row + 1) * TILE_ROWS, rows)
            next_last_col = min((end_col + 1) * TILE_COLS, cols)
            if ((next_last_row - first_row + 1) * (next_last_col - first_col + 1) > MAX_FETCH_CELLS
                    or any(self._tile_key(window.sheet, next_row, c) in self._tiles
                           for c in range(tile_col, end_col + 1))):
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
                key for key in self._cells
                if key[0] == requested.sheet
                and requested.first_row <= key[1] <= requested.last_row
                and requested.first_col <= key[2] <= requested.last_col
            ]
        for key in inside:
            del self._cells[key]
        loaded_keys = []
        for candidate in candidates:
            if candidate.value_type == "blank" and not candidate.display_value and candidate.source in ("blank", "empty"):
                continue
            k = self.key(candidate)
            self._cells[k] = candidate
            loaded_keys.append(k)
        dropped = 0
        touched = set(inside) | set(loaded_keys)
        # The display string and source are exported too, not just the typed value.
        for key in touched:
            if key in self._selected and self._selected[key] != self._cells.get(key):
                del self._selected[key]
                self._masked.pop(key, None)
                dropped += 1
        return dropped

    def include_loaded_blanks(self, area: CellRange) -> None:
        # Sheets omits trailing empty cells. Materialize only explicitly requested, loaded coordinates.
        if area.size > MAX_FETCH_CELLS:
            raise ValueError("空欄を含める範囲が大きすぎます")
        for key in proposal_keys((area,)):
            if key not in self._cells and self.is_loaded(*key):
                self._cells[key] = Candidate(key[0], cell(*key[1:]), "blank", "blank", None, "")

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
                key for key, cand in self._cells.items()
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
            candidate = self._cells.get(key)
            if candidate is None or not candidate.selectable:
                continue
            if state and key not in self._selected:
                self._touch(key)
                self._selected[key] = candidate
                changed += 1
            elif not state and key in self._selected:
                self._touch(key)
                del self._selected[key]
                self._masked.pop(key, None)
                changed += 1
        return changed

    def deselect_sheet(self, sheet: str) -> int:
        keys = [k for k in self._selected if k[0] == sheet]
        for k in keys:
            self._touch(k)
            del self._selected[k]
            self._masked.pop(k, None)
        return len(keys)

    def group_for(self, key):
        return self._masked.get(key)

    def mask_targets(self, areas):
        """Return only selected cells. A None area means the entire selection."""
        targets = {}
        for area, name in areas:
            if area is not None and area.size < self.count:
                keys = self.selectable_keys_in(area)
            else:
                keys = (k for k in self._selected if area is None or area.contains(k))
            for key in keys:
                if key in self._selected and self._selected[key].value_type in ("number", "string"):
                    targets[key] = name
        return targets

    def apply_groups(self, targets):
        for key, name in targets.items():
            if name is None:
                if key in self._masked:
                    self._touch(key)
                    self._masked.pop(key, None)
            elif key in self._selected and self._selected[key].value_type in ("number", "string"):
                if self._masked.get(key) != name:
                    self._touch(key)
                    self._masked[key] = name

    def warnings(self, targets=None):
        groups = {**self._masked, **(targets or {})}
        kinds = {}
        for key, name in groups.items():
            if name and key in self._selected:
                kinds.setdefault(name, set()).add(self._selected[key].value_type)
        return [f"「{name}」には数値と文字列が混在します．同じ表示でも型が違うと別の仮名になります．"
                for name, types in kinds.items() if len(types) > 1]

    def clear(self) -> None:
        for k in list(self._selected):
            self._touch(k)
        self._selected.clear()
        self._masked.clear()

    @property
    def count(self) -> int:
        return len(self._selected)

    @property
    def masked_count(self) -> int:
        return len(self._masked)

    def counts_by_sheet(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for key in self._selected:
            sheet = key[0]
            counts[sheet] = counts.get(sheet, 0) + 1
        return counts

    @property
    def sheet_count(self) -> int:
        return len({key[0] for key in self._selected})

    def selected_keys(self) -> frozenset:
        return frozenset((key, self.group_for(key)) for key in self._selected)

    def _ordered(self, keys):
        ranks = {title: idx for idx, title in enumerate(self.sheet_order)}
        return sorted(keys, key=lambda k: (ranks.get(k[0], len(ranks)), k[1], k[2]))

    def selected_originals(self) -> list[Candidate]:
        return [self._selected[key] for key in self._ordered(self._selected)]

    def aliases(self) -> dict:
        """Assign once per type/value/group in sheet order. Never use a literal in the export."""
        if not self._masked:
            return {}
        aliases, pseudonyms = {}, {}
        reserved = {item.value for item in self._selected.values() if item.value_type == "string"}
        next_label = 1
        for key in self._ordered(self._masked):
            candidate = self._selected[key]
            identity = (self._masked[key], candidate.value_type, candidate.value)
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
        return [replace(self._selected[key], value_type="string", value=aliases[key], display_value=aliases[key])
                if key in aliases else self._selected[key] for key in self._ordered(self._selected)]

    def payload(self) -> dict:
        return approved_payload(self.spreadsheet_id or "", self.selected_candidates())
