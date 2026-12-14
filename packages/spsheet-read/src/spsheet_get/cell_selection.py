"""Sheet coordinates, selection state and per-export pseudonyms. No GUI or network."""
from __future__ import annotations

from dataclasses import dataclass, replace
import re

MAX_CELLS = 200  # the largest range the AI may suggest
TILE_ROWS, TILE_COLS = 20, 10  # cells are read in blocks of this size
MAX_FETCH_CELLS = 4000  # one request never asks for more
DEFAULT_ROWS, DEFAULT_COLS = 1000, 26  # when the sheet size is unknown
MAX_COLUMN = 18_278
CELL = re.compile(r"^\$?([A-Z]{1,3})\$?([1-9][0-9]*)$")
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
        return self.value_type in ("string", "number", "boolean")


@dataclass(frozen=True)
class SheetInfo:
    title: str
    rows: int = 0
    cols: int = 0
    hidden: bool = False
    has_grid: bool = True
    id: int = -1


def column_number(label: str) -> int:
    value = 0
    for char in label:
        value = value * 26 + ord(char) - ord("A") + 1
    return value


def column_label(value: int) -> str:
    label = ""
    while value > 0:  # never loop on zero or negative input
        value, remainder = divmod(value - 1, 26)
        label = chr(65 + remainder) + label
    return label


def cell(row: int, col: int) -> str:
    return f"{column_label(col)}{row}"


def split_cell(a1: str) -> tuple[int, int]:
    match = CELL.fullmatch(a1)
    if match is None:
        raise ValueError("A1形式のセルではありません")
    return int(match.group(2)), column_number(match.group(1))


def parse_range(value: str) -> CellRange:
    """Parse one explicit sheet-qualified A1 cell or rectangular range."""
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


def approved_payload(spreadsheet_id: str, candidates: list[Candidate], selected: list[bool]) -> dict:
    cells = []
    for candidate, approved in zip(candidates, selected, strict=True):
        if approved and candidate.selectable:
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
    exactly what was on screen when they clicked. Selected strings and numbers can be
    replaced with pseudonyms such as 〈仮名1〉. Equal values of the same type and group
    get the same pseudonym within a save.
    Pseudonyms are one-way: no mapping is stored anywhere.
    """

    def __init__(self) -> None:
        self.spreadsheet_id: str | None = None
        self.sheet_order: list[str] = []
        self._cells: dict[tuple[str, int, int], Candidate] = {}
        self._selected: dict[tuple[str, int, int], Candidate] = {}
        self._masked: dict[tuple[str, int, int], str] = {}
        self._tiles: set[tuple[str, int, int]] = set()

    def reset(self, spreadsheet_id: str, sheet_titles: list[str]) -> None:
        self.spreadsheet_id = spreadsheet_id
        self.sheet_order = list(sheet_titles)
        self._cells.clear()
        self._selected.clear()
        self._masked.clear()
        self._tiles.clear()

    def is_loaded(self, sheet: str, row: int, col: int) -> bool:
        """Has the block holding this cell been read? (A read cell that is empty has no entry in `get`.)"""
        return (sheet, (row - 1) // TILE_ROWS, (col - 1) // TILE_COLS) in self._tiles

    def mark_loaded(self, requested: CellRange) -> None:
        for block_row in range((requested.first_row - 1) // TILE_ROWS, (requested.last_row - 1) // TILE_ROWS + 1):
            for block_col in range((requested.first_col - 1) // TILE_COLS, (requested.last_col - 1) // TILE_COLS + 1):
                self._tiles.add((requested.sheet, block_row, block_col))

    def plan(self, window: CellRange, rows: int, cols: int) -> CellRange | None:
        """One block-aligned range that covers the unread blocks under `window`, or None when all are read."""
        last_row, last_col = min(window.last_row, rows), min(window.last_col, cols)
        missing = [
            (block_row, block_col)
            for block_row in range((window.first_row - 1) // TILE_ROWS, (last_row - 1) // TILE_ROWS + 1)
            for block_col in range((window.first_col - 1) // TILE_COLS, (last_col - 1) // TILE_COLS + 1)
            if (window.sheet, block_row, block_col) not in self._tiles
        ]
        if not missing:
            return None
        first_row = min(r for r, _ in missing) * TILE_ROWS + 1
        first_col = min(c for _, c in missing) * TILE_COLS + 1
        box_last_col = min((max(c for _, c in missing) + 1) * TILE_COLS, cols)
        max_rows = max(TILE_ROWS, MAX_FETCH_CELLS // (box_last_col - first_col + 1) // TILE_ROWS * TILE_ROWS)
        box_last_row = min((max(r for r, _ in missing) + 1) * TILE_ROWS, rows, first_row + max_rows - 1)
        return CellRange(window.sheet, first_row, first_col, box_last_row, box_last_col)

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
        for candidate in candidates:
            self._cells[self.key(candidate)] = candidate
        dropped = 0
        touched = set(inside) | set(map(self.key, candidates))
        for key in [k for k in self._selected if k in touched]:
            old, new = self._selected[key], self._cells.get(key)
            if new is None or not new.selectable or (new.value_type, new.value) != (old.value_type, old.value):
                del self._selected[key]
                self._masked.pop(key, None)
                dropped += 1
        return dropped

    def get(self, sheet: str, row: int, col: int) -> Candidate | None:
        return self._cells.get((sheet, row, col))

    def is_selected(self, key: tuple[str, int, int]) -> bool:
        return key in self._selected

    def is_masked(self, key: tuple[str, int, int]) -> bool:
        return key in self._masked

    def set_selected(self, keys, state: bool, masked: bool = False) -> int:
        """Choose or release cells. `masked` applies to newly chosen string cells only."""
        changed = 0
        for key in keys:
            candidate = self._cells.get(key)
            if candidate is None or not candidate.selectable:
                continue
            if state and key not in self._selected:
                self._selected[key] = candidate
                if masked and candidate.value_type == "string":
                    self._masked[key] = DEFAULT_GROUP
                changed += 1
            elif not state and key in self._selected:
                del self._selected[key]
                self._masked.pop(key, None)
                changed += 1
        return changed

    def restore(self, key: tuple[str, int, int], selected: bool, masked: bool | str) -> None:
        """Put one cell back to an earlier (chosen, masked) state, e.g. when a drag shrinks."""
        self.set_selected([key], False)
        if selected:
            self.set_selected([key], True)
            if masked and key in self._selected and self._selected[key].value_type in ("number", "string"):
                self._masked[key] = masked if isinstance(masked, str) else DEFAULT_GROUP

    def restore_many(self, items) -> None:
        for key, selected, masked in items:
            self.restore(key, selected, masked)

    def group_for(self, key):
        return self._masked.get(key)

    def mask_targets(self, areas):
        """Return only selected cells. A None area means the entire selection."""
        return {key: name for area, name in areas for key, item in self._selected.items()
                if (area is None or area.contains(key)) and item.value_type in ("number", "string")}

    def apply_groups(self, targets):
        for key, name in targets.items():
            if name is None:
                self._masked.pop(key, None)
            elif key in self._selected and self._selected[key].value_type in ("number", "string"):
                self._masked[key] = name

    def warnings(self, targets=None):
        groups = {**self._masked, **(targets or {})}
        kinds = {}
        for key, name in groups.items():
            if name and key in self._selected:
                kinds.setdefault(name, set()).add(self._selected[key].value_type)
        return [f"「{name}」には数値と文字列が混在します．同じ表示でも型が違うと別の仮名になります．"
                for name, types in kinds.items() if len(types) > 1]

    def maskable_count(self, kind: str) -> int:
        return sum(item.value_type == kind and key not in self._masked for key, item in self._selected.items())

    def mask_selected(self, kind: str | None) -> None:
        """Apply to existing choices only. None restores all original values."""
        if kind is None:
            self._masked.clear()
        elif kind in ("number", "string"):
            self._masked.update({key: DEFAULT_GROUP for key, item in self._selected.items()
                                 if item.value_type == kind and key not in self._masked})

    def clear(self) -> None:
        self._selected.clear()
        self._masked.clear()

    @property
    def count(self) -> int:
        return len(self._selected)

    @property
    def masked_count(self) -> int:
        return len(self._masked)

    def count_for(self, sheet: str) -> int:
        return sum(1 for key in self._selected if key[0] == sheet)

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

    def selected_candidates(self) -> list[Candidate]:
        """Exactly what would be saved: sheet order, then row, then column, with masking applied."""
        sheet_rank = {title: idx for idx, title in enumerate(self.sheet_order)}
        fallback = len(self.sheet_order)

        def order(key):
            return sheet_rank.get(key[0], fallback), key[1], key[2]

        pseudonyms: dict[tuple, str] = {}
        reserved = {item.value for item in self._selected.values() if item.value_type == "string"}
        next_label = 1
        result = []
        for key in sorted(self._selected, key=order):
            candidate = self._selected[key]
            if key in self._masked:
                identity = (self._masked[key], candidate.value_type, candidate.value)
                if identity not in pseudonyms:
                    while MASK_LABEL.format(next_label) in reserved:
                        next_label += 1
                    pseudonyms[identity] = MASK_LABEL.format(next_label)
                    next_label += 1
                label = pseudonyms[identity]
                candidate = replace(candidate, value_type="string", value=label, display_value=label)
            result.append(candidate)
        return result

    def payload(self) -> dict:
        candidates = self.selected_candidates()
        return approved_payload(self.spreadsheet_id or "", candidates, [True] * len(candidates))
