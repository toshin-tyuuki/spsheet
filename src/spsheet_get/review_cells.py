"""Human-reviewed selection of values from Google Sheets.

A desktop screen on which a person looks at sheet cells and chooses which
values may be handed to an AI. The person pastes a spreadsheet ID or URL, picks
a sheet from the list, and clicks or drags cells on a grid. Nothing is saved
until the person confirms the exact list of values on a final screen.
"""

from __future__ import annotations

import argparse
import json
import math
import queue
import re
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import gspread

from . import structure

MAX_CELLS = 200  # the largest range the AI may suggest
TILE_ROWS, TILE_COLS = 20, 10  # cells are read in blocks of this size
MAX_FETCH_CELLS = 4000  # one request never asks for more
PREFETCH_ROWS = 20  # rows read beyond the window, so scrolling rarely shows an unread cell
DEFAULT_ROWS, DEFAULT_COLS = 1000, 26  # when the sheet size is unknown
MAX_COLUMN = 18_278
FIELDS = (
    "sheets(properties(title),data(startRow,startColumn,rowData(values("
    "userEnteredValue(stringValue,numberValue,boolValue,formulaValue),"
    "effectiveValue(stringValue,numberValue,boolValue,errorValue(type)),formattedValue))))"
)
SHEET_FIELDS = "sheets(properties(title,hidden,sheetType,gridProperties(rowCount,columnCount)))"
CELL = re.compile(r"^\$?([A-Z]{1,3})\$?([1-9][0-9]*)$")
MASK_LABEL = "〈仮名{}〉"
TYPE_LABELS = {"string": "文字列", "number": "数値", "boolean": "真偽値"}
SOURCE_LABELS = {
    "formula": "数式の計算結果",
    "input": "直接入力",
    "calculated": "計算結果（配列等）",
    "blank": "空欄",
}


@dataclass(frozen=True)
class CellRange:
    sheet: str
    first_row: int
    first_col: int
    last_row: int
    last_col: int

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


def typed_value(value: dict) -> tuple[str, str | float | bool | None]:
    for key, type_name in (
        ("stringValue", "string"),
        ("numberValue", "number"),
        ("boolValue", "boolean"),
    ):
        if key in value:
            item = value[key]
            if type_name == "number" and not math.isfinite(item):
                return "unsupported", None
            return type_name, item
    return "blank", None


def candidates_from_response(response: dict, requested: CellRange) -> list[Candidate]:
    candidates = []
    for sheet in response.get("sheets", []):
        title = sheet.get("properties", {}).get("title")
        if title != requested.sheet:
            continue
        for block in sheet.get("data", []):
            row0, col0 = block.get("startRow", 0), block.get("startColumn", 0)
            for row_offset, row_data in enumerate(block.get("rowData", [])):
                row = row0 + row_offset + 1
                for col_offset, data in enumerate(row_data.get("values", [])):
                    col = col0 + col_offset + 1
                    if not (requested.first_row <= row <= requested.last_row and requested.first_col <= col <= requested.last_col):
                        continue
                    entered = data.get("userEnteredValue", {})
                    effective = data.get("effectiveValue", {})
                    error = effective.get("errorValue")
                    if "formulaValue" in entered:
                        source = "formula"
                    elif entered:
                        source = "input"
                    elif effective:
                        source = "calculated"
                    else:
                        source = "blank"
                    if error:
                        value_type, value, error_type = "error", None, error.get("type", "ERROR_TYPE_UNSPECIFIED")
                    else:
                        value_type, value = typed_value(effective)
                        error_type = None
                        if value_type == "blank" and entered and "formulaValue" not in entered:
                            value_type, value = typed_value(entered)
                    display = data.get("formattedValue", "")
                    if not isinstance(display, str):
                        display = str(display)
                    candidates.append(
                        Candidate(title, cell(row, col), source, value_type, value, display, error_type)
                    )
    return candidates


def fetch_candidates(client, spreadsheet_id: str, requested: CellRange) -> list[Candidate]:
    response = client.http_client.fetch_sheet_metadata(
        spreadsheet_id,
        params={"ranges": requested.a1, "includeGridData": True, "fields": FIELDS},
    )
    return candidates_from_response(response, requested)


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


def fetch_sheet_names(client, spreadsheet_id: str) -> list[str]:
    response = client.http_client.fetch_sheet_metadata(
        spreadsheet_id,
        params={"fields": "sheets(properties(title))"},
    )
    return [
        item["properties"]["title"]
        for item in response.get("sheets", [])
        if isinstance(item.get("properties", {}).get("title"), str)
    ]


def fetch_sheets(client, spreadsheet_id: str) -> list[SheetInfo]:
    """List sheets in tab order, with the grid size used to pick a first view."""
    response = client.http_client.fetch_sheet_metadata(spreadsheet_id, params={"fields": SHEET_FIELDS})
    sheets = []
    for item in response.get("sheets", []):
        props = item.get("properties", {})
        title = props.get("title")
        if not isinstance(title, str):
            continue
        grid = props.get("gridProperties") or {}
        sheets.append(SheetInfo(
            title=title,
            rows=int(grid.get("rowCount", 0)),
            cols=int(grid.get("columnCount", 0)),
            hidden=bool(props.get("hidden", False)),
            has_grid=props.get("sheetType", "GRID") == "GRID" and bool(grid),
        ))
    return sheets


def extract_spreadsheet_id(text: str) -> str | None:
    """Accept a bare spreadsheet ID or a spreadsheet URL."""
    text = text.strip()
    match = structure.URL_ID.search(text)
    if match:
        return match.group(0)
    return text if structure.ID.fullmatch(text) else None


MAX_SUGGESTIONS = 12
MAX_REASON = 200
# The saved path is shown in a command the person may paste into a shell: no quote, $, backtick or ; from the AI.
SAFE_SAVE_AS = re.compile(r"[\w .\-/\\:~]+")


@dataclass(frozen=True)
class Suggestion:
    """What the AI proposes on the command line. It only pre-fills the screen: the person loads,
    selects and saves."""

    spreadsheet_id: str | None = None
    ranges: tuple[CellRange, ...] = ()
    reason: str = ""
    save_as: Path | None = None


def build_parser(prog=None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="共有するセルを画面で選んで保存します．IDを指定すると起動時にシートを読み込みます．",
    )
    parser.add_argument("--id", dest="spreadsheet_id", metavar="ID_OR_URL",
                        help="スプレッドシートのIDまたはURL")
    parser.add_argument("--suggest", action="append", default=[], metavar="RANGE",
                        help="確認を提案する範囲　例 \"'Sheet1'!A1:D1\" （複数可）")
    parser.add_argument("--reason", default="", help=f"範囲を確認する理由（{MAX_REASON}文字まで）")
    parser.add_argument("--save-as", metavar="PATH",
                        help="保存先の候補（保存時に変更可能）")
    return parser


def suggestion_from_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> Suggestion:
    spreadsheet_id = None
    if args.spreadsheet_id is not None:
        spreadsheet_id = extract_spreadsheet_id(args.spreadsheet_id)
        if spreadsheet_id is None:
            parser.error("--id: IDまたはURLの形式が正しくありません")
    if len(args.suggest) > MAX_SUGGESTIONS:
        parser.error(f"--suggest は{MAX_SUGGESTIONS}個までです")
    ranges = []
    for text in args.suggest:
        try:
            ranges.append(parse_range(text))
        except ValueError as exc:
            parser.error(f"--suggest {text!r}: {exc}")
    reason = re.sub(r"\s+", " ", args.reason).strip()
    if len(reason) > MAX_REASON:
        parser.error(f"--reason は{MAX_REASON}文字までです")
    if args.save_as and not SAFE_SAVE_AS.fullmatch(args.save_as):
        parser.error("--save-as: 使える文字は，文字・数字・空白と . - _ / \\ : ~ です")
    return Suggestion(spreadsheet_id, tuple(ranges), reason, Path(args.save_as) if args.save_as else None)


describe_error = structure.describe_error


def one_line(text: str, limit: int) -> str:
    flat = re.sub(r"[\r\n\t]+", " ", str(text))
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def stored_text(candidate: Candidate) -> str:
    if not candidate.selectable:
        return "—"
    return json.dumps(candidate.value, ensure_ascii=False, allow_nan=False)


def candidate_details(candidate: Candidate) -> str:
    lines = [
        f"セル: {candidate.sheet}!{candidate.cell}",
        f"種類: {SOURCE_LABELS[candidate.source]} / {TYPE_LABELS.get(candidate.value_type, "対象外")}",
        f"表示値: {candidate.display_value}",
        f"保存値: {stored_text(candidate)}",
    ]
    if candidate.error_type is not None:
        lines.append(f"エラー種別: {candidate.error_type}")
    return "\n".join(lines)


class SelectionStore:
    """What the person has seen (per cell) and what they have chosen to hand over.

    Chosen cells are kept as the snapshot the person saw, so the saved JSON is
    exactly what was on screen when they clicked. Selected strings and numbers can be
    replaced with pseudonyms such as 〈仮名1〉. Equal values of the same type
    get the same pseudonym within a save.
    Pseudonyms are one-way: no mapping is stored anywhere.
    """

    def __init__(self) -> None:
        self.spreadsheet_id: str | None = None
        self.sheet_order: list[str] = []
        self._cells: dict[tuple[str, int, int], Candidate] = {}
        self._selected: dict[tuple[str, int, int], Candidate] = {}
        self._masked: set[tuple[str, int, int]] = set()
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
                self._masked.discard(key)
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
                    self._masked.add(key)
                changed += 1
            elif not state and key in self._selected:
                del self._selected[key]
                self._masked.discard(key)
                changed += 1
        return changed

    def restore(self, key: tuple[str, int, int], selected: bool, masked: bool) -> None:
        """Put one cell back to an earlier (chosen, masked) state, e.g. when a drag shrinks."""
        self.set_selected([key], False)
        if selected:
            self.set_selected([key], True)
            if masked and key in self._selected:
                self._masked.add(key)

    def maskable_count(self, kind: str) -> int:
        return sum(item.value_type == kind and key not in self._masked for key, item in self._selected.items())

    def mask_selected(self, kind: str | None) -> None:
        """Apply to existing choices only. None restores all original values."""
        if kind is None:
            self._masked.clear()
        elif kind in ("number", "string"):
            self._masked.update(key for key, item in self._selected.items() if item.value_type == kind)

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

    @property
    def sheet_count(self) -> int:
        return len({key[0] for key in self._selected})

    def selected_keys(self) -> frozenset:
        return frozenset((key, key in self._masked) for key in self._selected)

    def selected_candidates(self) -> list[Candidate]:
        """Exactly what would be saved: sheet order, then row, then column, with masking applied."""
        def order(key):
            sheet = key[0]
            index = self.sheet_order.index(sheet) if sheet in self.sheet_order else len(self.sheet_order)
            return index, key[1], key[2]

        pseudonyms: dict[tuple, str] = {}
        result = []
        for key in sorted(self._selected, key=order):
            candidate = self._selected[key]
            if key in self._masked:
                label = pseudonyms.setdefault((candidate.value_type, candidate.value), MASK_LABEL.format(len(pseudonyms) + 1))
                candidate = replace(candidate, value_type="string", value=label, display_value=label)
            result.append(candidate)
        return result

    def payload(self) -> dict:
        candidates = self.selected_candidates()
        return approved_payload(self.spreadsheet_id or "", candidates, [True] * len(candidates))


def write_payload(destination: str | Path, payload: dict) -> None:
    """Write the approved JSON, refusing to overwrite an existing file."""
    with open(destination, "x", encoding="utf-8", newline="\n") as output:
        json.dump(payload, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")


def quoted(path: Path) -> str:
    """Single quotes keep $ and backticks literal in both PowerShell and sh; a path with a quote gets double quotes."""
    text = str(path)
    return f'"{text}"' if any(char in text for char in "'‘’‚‛") else f"'{text}'"


def merged_path(saved: Path) -> Path:
    return saved.with_name(f"structure-{saved.name}")


def follow_up_command(spreadsheet_id: str, saved: Path) -> str:
    result = merged_path(saved)
    return (
        f'uv run --locked --no-sync spsheet-get structure {spreadsheet_id} '
        f'--reviewed-cells {quoted(saved)} -o {quoted(result)}'
    )


class ImmediateWorker:
    """Runs work synchronously. Used by tests, where there is no event loop."""

    def submit(self, work, done) -> None:
        try:
            result = work()
        except Exception as exc:
            done(None, exc)
        else:
            done(result, None)


class ThreadWorker:
    """Runs blocking network calls off the UI thread and delivers results on it."""

    def __init__(self, root: tk.Misc) -> None:
        self.root = root
        self.results: queue.Queue = queue.Queue()
        self.lock = threading.Lock()
        self.root.after(40, self._poll)

    def submit(self, work, done) -> None:
        def run():
            try:
                with self.lock:
                    result = work()
            except Exception as exc:
                self.results.put((done, None, exc))
            else:
                self.results.put((done, result, None))

        threading.Thread(target=run, daemon=True).start()

    def _poll(self) -> None:
        try:
            while True:
                done, result, exc = self.results.get_nowait()
                done(result, exc)
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.root.after(40, self._poll)
        except tk.TclError:
            pass


HEAD_BG, BORDER = "#eceff3", "#c9ced6"
SELECTED_BG, SELECTED_FG = "#d6e8ff", "#0b3d91"
DISABLED_BG, DISABLED_FG = "#f4f4f4", "#8a8a8a"
ERROR_BG, ERROR_FG = "#fdecec", "#a4262c"
MASKED_BG, MASKED_FG = "#ffefc2", "#7a4b00"
FOCUS = "#1a73e8"
LOADING_BG = "#fbfbfb"
SUGGESTED = "#e8710a"


class GridView(ttk.Frame):
    """A spreadsheet-like grid over a whole sheet.

    Only the cells inside the window are drawn. The window moves with the scroll
    bars, wheel and keys, and `on_view` tells the screen which cells to load, so
    the person never has to ask for the next rows or columns.
    """

    def __init__(self, master, get_cell, is_loaded, is_selected, is_masked, on_toggle, on_restore, on_focus,
                 on_view=None, on_notice=None):
        super().__init__(master)
        self.get_cell, self.is_loaded, self.is_selected, self.is_masked = get_cell, is_loaded, is_selected, is_masked
        self.on_toggle, self.on_restore, self.on_focus = on_toggle, on_restore, on_focus
        self.on_view, self.on_notice = on_view, on_notice
        self._fitted: dict[tuple[str, int], str] = {}
        self.font = tkfont.nametofont("TkDefaultFont")
        self.cell_w = max(96, self.font.measure("0") * 14)
        self.cell_h = self.font.metrics("linespace") + 10
        self.head_h = self.cell_h
        self.head_w = max(self.font.measure("表示分") + 12, self.font.measure("0") * 4 + 20)
        self.sheet: SheetInfo | None = None
        self.n_rows = self.n_cols = 0
        self.highlight: CellRange | None = None
        self.focus_pos: tuple[int, int] | None = None
        self.anchor: tuple[int, int] | None = None
        self.paint_state: bool | None = None
        self.drag_prev: dict[tuple[str, int, int], tuple[bool, bool]] = {}
        self._refresh_pending = False

        self.corner = tk.Canvas(self, height=self.head_h, highlightthickness=0, bg=HEAD_BG)
        self.cols = tk.Canvas(self, height=self.head_h, highlightthickness=0, bg=HEAD_BG)
        self.rows = tk.Canvas(self, width=self.head_w, highlightthickness=0, bg=HEAD_BG)
        self.body = tk.Canvas(self, highlightthickness=1, highlightbackground=BORDER,
                              highlightcolor=FOCUS, bg="white", takefocus=True)
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.body.yview)
        self.hbar = ttk.Scrollbar(self, orient="horizontal", command=self.body.xview)
        self.body.configure(xscrollcommand=self._xscroll, yscrollcommand=self._yscroll,
                            xscrollincrement=self.cell_w, yscrollincrement=self.cell_h)
        self.corner.grid(row=0, column=0, sticky="nsew")
        self.cols.grid(row=0, column=1, sticky="ew")
        self.rows.grid(row=1, column=0, sticky="ns")
        self.body.grid(row=1, column=1, sticky="nsew")
        self.vbar.grid(row=1, column=2, sticky="ns")
        self.hbar.grid(row=2, column=1, sticky="ew")
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)

        self.corner.bind("<Button-1>", lambda _e: self._toggle_all(self._all_keys()))
        self.cols.bind("<Button-1>", self._column_click)
        self.rows.bind("<Button-1>", self._row_click)
        self.body.bind("<Button-1>", self._press)
        self.body.bind("<B1-Motion>", self._motion)
        self.body.bind("<ButtonRelease-1>", self._release)
        self.body.bind("<Motion>", self._hover)
        for name, step in (("Left", (0, -1)), ("Right", (0, 1)), ("Up", (-1, 0)), ("Down", (1, 0))):
            self.body.bind(f"<{name}>", lambda _e, s=step: self._move(*s))
        self.body.bind("<space>", lambda _e: self.toggle_focused() or "break")
        self.body.bind("<Control-a>", lambda _e: self._toggle_all(self._all_keys()) or "break")
        self.body.bind("<MouseWheel>", lambda e: self._wheel(e, False))
        self.body.bind("<Shift-MouseWheel>", lambda e: self._wheel(e, True))
        self.body.bind("<Next>", lambda _e: self._page(1, 0))
        self.body.bind("<Prior>", lambda _e: self._page(-1, 0))
        self.body.bind("<Shift-Next>", lambda _e: self._page(0, 1))
        self.body.bind("<Shift-Prior>", lambda _e: self._page(0, -1))
        self.body.bind("<Configure>", lambda _e: self._schedule())
        self.show_message("上の欄に，スプレッドシートのIDまたはURLを貼り付けてください")

    # --- scrolling -------------------------------------------------------
    def _xscroll(self, first, last):
        self.hbar.set(first, last)
        self.cols.xview_moveto(first)
        self._schedule()

    def _yscroll(self, first, last):
        self.vbar.set(first, last)
        self.rows.yview_moveto(first)
        self._schedule()

    def _schedule(self) -> None:
        """Redraw once when the event loop is idle, however many scroll events arrived."""
        if not self._refresh_pending:
            self._refresh_pending = True
            self.after_idle(self.refresh)

    def window(self) -> tuple[int, int, int, int] | None:
        """(first_row, last_row, first_col, last_col) of the cells in view, partly visible ones included."""
        if self.sheet is None:
            return None
        left, top, width, height = self._view()
        # a sheet smaller than the grid is drawn from the origin, but the view can start left of or above it
        return (max(1, 1 + int(top // self.cell_h)), min(self.n_rows, 1 + int((top + height - 1) // self.cell_h)),
                max(1, 1 + int(left // self.cell_w)), min(self.n_cols, 1 + int((left + width - 1) // self.cell_w)))

    def _view(self) -> tuple[float, float, int, int]:
        """Canvas coordinates of the drawing area's top left corner, and its size (the border is not drawing area)."""
        inset = int(self.body.cget("highlightthickness")) + int(self.body.cget("borderwidth"))
        width, height = self.body.winfo_width() - 2 * inset, self.body.winfo_height() - 2 * inset
        if width <= 1 or height <= 1:
            width, height = 10 * self.cell_w, 20 * self.cell_h  # not laid out yet
        return self.body.canvasx(inset), self.body.canvasy(inset), width, height

    def visible_range(self) -> CellRange | None:
        window = self.window()
        return None if window is None else CellRange(self.sheet.title, window[0], window[2], window[1], window[3])

    def goto(self, row: int, col: int) -> None:
        """Scroll so that this cell is at the top left."""
        if self.sheet is None:
            return
        row, col = min(max(row, 1), self.n_rows), min(max(col, 1), self.n_cols)
        self.body.xview_moveto((col - 1) * self.cell_w / (self.n_cols * self.cell_w))
        self.body.yview_moveto((row - 1) * self.cell_h / (self.n_rows * self.cell_h))
        self._schedule()

    # --- content ---------------------------------------------------------
    def show_message(self, text: str) -> None:
        self.sheet = None
        self.focus_pos = None
        for canvas in (self.corner, self.cols, self.rows, self.body):
            canvas.delete("all")
        self.corner.configure(width=self.head_w)
        self.body.configure(scrollregion=(0, 0, 1, 1))
        self.body.create_text(24, 24, text=text, anchor="nw", fill="#666666", font=self.font, tags="message")

    def set_sheet(self, sheet: SheetInfo, start: tuple[int, int] = (1, 1), highlight: CellRange | None = None) -> None:
        self.sheet = sheet
        self.n_rows, self.n_cols = max(1, sheet.rows or DEFAULT_ROWS), max(1, sheet.cols or DEFAULT_COLS)
        self.highlight = highlight
        self.head_w = max(self.font.measure("表示分") + 12, self.font.measure("0") * len(str(self.n_rows)) + 24)
        self.corner.configure(width=self.head_w)
        self.rows.configure(width=self.head_w)
        total_w, total_h = self.n_cols * self.cell_w, self.n_rows * self.cell_h
        self.body.configure(scrollregion=(0, 0, total_w, total_h))
        self.cols.configure(scrollregion=(0, 0, total_w, self.head_h))
        self.rows.configure(scrollregion=(0, 0, self.head_w, total_h))
        self.corner.delete("all")
        self.corner.create_rectangle(0, 0, self.head_w, self.head_h, fill=HEAD_BG, outline=BORDER)
        self.corner.create_text(self.head_w / 2, self.head_h / 2, text="表示分", fill="#555555", font=self.font)
        self.focus_pos = (min(start[0], self.n_rows), min(start[1], self.n_cols))
        self.goto(*start)
        self.refresh()

    def _fit(self, text: str, width: int) -> str:
        key = (text, width)
        fitted = self._fitted.get(key)
        if fitted is None:
            if len(self._fitted) > 5000:  # re-drawing a selection repeats the same cells; bound the memory
                self._fitted.clear()
            fitted = self._fitted[key] = self._fit_uncached(text, width)
        return fitted

    def _fit_uncached(self, text: str, width: int) -> str:
        text = re.sub(r"[\r\n\t]+", " ", text)
        if self.font.measure(text) <= width:
            return text
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            if self.font.measure(text[:mid] + "…") <= width:
                low = mid
            else:
                high = mid - 1
        return text[:low] + "…"

    def refresh(self) -> None:
        self._refresh_pending = False
        if not self.winfo_exists():
            return
        window = self.window()
        if window is None:
            return
        first_row, last_row, first_col, last_col = window
        title = self.sheet.title
        self.body.delete("cell")
        pad = 6
        for row in range(first_row, last_row + 1):
            y = (row - 1) * self.cell_h
            for col in range(first_col, last_col + 1):
                x = (col - 1) * self.cell_w
                candidate = self.get_cell(title, row, col)
                selected = self.is_selected((title, row, col))
                fill, fg, text, anchor = "white", "#222222", "", "w"
                tx = x + pad
                if candidate is not None:
                    text = candidate.display_value
                    if candidate.value_type == "number":
                        anchor, tx = "e", x + self.cell_w - pad
                    if candidate.value_type == "error":
                        fill, fg, text = ERROR_BG, ERROR_FG, candidate.display_value or "エラー"
                    elif not candidate.selectable:
                        fill, fg = DISABLED_BG, DISABLED_FG
                elif self.is_loaded(title, row, col):
                    fill = DISABLED_BG
                else:
                    fill = LOADING_BG  # not read yet: the screen is fetching it
                if selected:
                    masked = self.is_masked((title, row, col))
                    fill, fg = (MASKED_BG, MASKED_FG) if masked else (SELECTED_BG, SELECTED_FG)
                    text = ("◐ " if masked else "✓ ") + text
                    anchor, tx = "w", x + pad
                self.body.create_rectangle(x, y, x + self.cell_w, y + self.cell_h, fill=fill, outline=BORDER, tags="cell")
                if text:
                    self.body.create_text(tx, y + self.cell_h / 2, text=self._fit(text, self.cell_w - 2 * pad),
                                          anchor=anchor, fill=fg, font=self.font, tags="cell")
        marked = self.highlight
        if marked is not None and marked.sheet == title:
            self.body.create_rectangle((marked.first_col - 1) * self.cell_w + 1, (marked.first_row - 1) * self.cell_h + 1,
                                       marked.last_col * self.cell_w - 1, marked.last_row * self.cell_h - 1,
                                       outline=SUGGESTED, width=3, dash=(6, 3), tags="cell")
        if self.focus_pos is not None:
            frow, fcol = self.focus_pos
            x, y = (fcol - 1) * self.cell_w, (frow - 1) * self.cell_h
            self.body.create_rectangle(x + 1, y + 1, x + self.cell_w - 1, y + self.cell_h - 1,
                                       outline=FOCUS, width=2, tags="cell")
        self._draw_headers(first_row, last_row, first_col, last_col)
        if self.on_view is not None:
            self.on_view(CellRange(title, first_row, first_col, last_row, last_col))

    def _draw_headers(self, first_row: int, last_row: int, first_col: int, last_col: int) -> None:
        self.cols.delete("all")
        self.rows.delete("all")
        for col in range(max(1, first_col - 1), min(self.n_cols, last_col + 1) + 1):
            x = (col - 1) * self.cell_w
            self.cols.create_rectangle(x, 0, x + self.cell_w, self.head_h, fill=HEAD_BG, outline=BORDER)
            self.cols.create_text(x + self.cell_w / 2, self.head_h / 2, text=column_label(col), fill="#333333", font=self.font)
        for row in range(max(1, first_row - 1), min(self.n_rows, last_row + 1) + 1):
            y = (row - 1) * self.cell_h
            self.rows.create_rectangle(0, y, self.head_w, y + self.cell_h, fill=HEAD_BG, outline=BORDER)
            self.rows.create_text(self.head_w / 2, y + self.cell_h / 2, text=str(row), fill="#333333", font=self.font)

    # --- keys of cells that can be chosen ---------------------------------
    def _selectable(self, row: int, col: int):
        candidate = self.get_cell(self.sheet.title, row, col)
        return (self.sheet.title, row, col) if candidate is not None and candidate.selectable else None

    def _keys(self, rows, cols):
        keys = []
        for row in rows:
            for col in cols:
                key = self._selectable(row, col)
                if key is not None:
                    keys.append(key)
        return keys

    def _all_keys(self):
        window = self.window()
        return [] if window is None else self._keys(range(window[0], window[1] + 1), range(window[2], window[3] + 1))

    def _column_keys(self, col):
        window = self.window()
        return [] if window is None else self._keys(range(window[0], window[1] + 1), [col])

    def _row_keys(self, row):
        window = self.window()
        return [] if window is None else self._keys([row], range(window[2], window[3] + 1))

    def _toggle_all(self, keys) -> str:
        if keys:
            selecting = not all(self.is_selected(k) for k in keys)
            self.on_toggle(keys, selecting)
        if self.on_notice and self.sheet:
            area = self.visible_range()
            if area:
                count = sum(self.is_selected(key) for key in keys)
                self.on_notice(f"表示範囲 {area.cells_a1}　対象の {len(keys)} 件中 {count} 件を選択中．画面外の選択は変わりません")
        return "break"

    def _column_click(self, event) -> str:
        col = 1 + int(self.cols.canvasx(event.x) // self.cell_w)
        return self._toggle_all(self._column_keys(col)) if self.sheet and 1 <= col <= self.n_cols else "break"

    def _row_click(self, event) -> str:
        row = 1 + int(self.rows.canvasy(event.y) // self.cell_h)
        return self._toggle_all(self._row_keys(row)) if self.sheet and 1 <= row <= self.n_rows else "break"

    # --- mouse and keyboard ----------------------------------------------
    def _pos(self, event):
        if self.sheet is None:
            return None
        col = 1 + int(self.body.canvasx(event.x) // self.cell_w)
        row = 1 + int(self.body.canvasy(event.y) // self.cell_h)
        if not (1 <= row <= self.n_rows and 1 <= col <= self.n_cols):
            return None
        return row, col

    def _set_focus(self, pos) -> None:
        self.focus_pos = pos
        self.on_focus(self.sheet.title, *pos, self.get_cell(self.sheet.title, *pos))

    def _press(self, event) -> None:
        self.body.focus_set()
        pos = self._pos(event)
        if pos is None:
            return
        self.drag_prev = {}
        if getattr(event, "state", 0) & 0x1 and self.focus_pos is not None:
            # Shift+click: take the rectangle from the previously clicked cell, so a long range needs no dragging
            self.anchor, self.paint_state = self.focus_pos, True
            self._paint(self.anchor, pos)
            self._set_focus(pos)
            skipped = sum(1 for row in range(min(self.anchor[0], pos[0]), max(self.anchor[0], pos[0]) + 1)
                          for col in range(min(self.anchor[1], pos[1]), max(self.anchor[1], pos[1]) + 1)
                          if not self.is_loaded(self.sheet.title, row, col))
            if skipped and self.on_notice is not None:
                self.on_notice("まだ読み込んでいないセルは選択されません．範囲を表示して読み込んでから選んでください")
            return
        self.anchor = pos
        key = self._selectable(*pos)
        self.paint_state = None if key is None else not self.is_selected(key)
        self._set_focus(pos)
        if self.paint_state is None:
            self.refresh()
        else:
            self._paint(pos, pos)

    def _motion(self, event) -> None:
        pos = self._pos(event)
        if pos is None or self.anchor is None or pos == self.focus_pos:
            return  # still in the same cell: nothing to repaint
        if self.paint_state is not None:
            self._paint(self.anchor, pos)
        self._set_focus(pos)

    def _release(self, _event) -> None:
        self.anchor = None
        self.paint_state = None
        self.drag_prev = {}

    def _hover(self, event) -> None:
        if self.anchor is None:
            pos = self._pos(event)
            if pos is not None:
                self.on_focus(self.sheet.title, *pos, self.get_cell(self.sheet.title, *pos))

    def _paint(self, first, last) -> None:
        rows = range(min(first[0], last[0]), max(first[0], last[0]) + 1)
        cols = range(min(first[1], last[1]), max(first[1], last[1]) + 1)
        keys = self._keys(rows, cols)
        inside = set(keys)
        for key, (was_selected, was_masked) in list(self.drag_prev.items()):
            if key not in inside:
                self.on_restore(key, was_selected, was_masked)
                del self.drag_prev[key]
        for key in keys:
            self.drag_prev.setdefault(key, (self.is_selected(key), self.is_masked(key)))
        self.on_toggle(keys, bool(self.paint_state))

    def toggle_focused(self) -> bool:
        if self.sheet is None or self.focus_pos is None:
            return False
        key = self._selectable(*self.focus_pos)
        if key is not None:
            self.on_toggle([key], not self.is_selected(key))
        return True

    def _wheel(self, event, horizontal: bool) -> str:
        step = 1 if event.delta < 0 else -1
        if horizontal:
            self.body.xview_scroll(2 * step, "units")
        else:
            self.body.yview_scroll(3 * step, "units")
        return "break"

    def _move(self, d_row: int, d_col: int) -> str:
        if self.sheet is None or self.focus_pos is None:
            return "break"
        row = min(max(self.focus_pos[0] + d_row, 1), self.n_rows)
        col = min(max(self.focus_pos[1] + d_col, 1), self.n_cols)
        if (row, col) != self.focus_pos:
            self._set_focus((row, col))
            self._see(row, col)
            self.refresh()
        return "break"

    def _page(self, d_row: int, d_col: int) -> str:
        """PageUp/PageDown (Shift for columns): scroll by a window and take the focus along."""
        window = self.window()
        if window is None or self.focus_pos is None:
            return "break"
        step_rows, step_cols = max(1, window[1] - window[0]), max(1, window[3] - window[2])
        self.body.yview_scroll(d_row * step_rows, "units")
        self.body.xview_scroll(d_col * step_cols, "units")
        row = min(max(self.focus_pos[0] + d_row * step_rows, 1), self.n_rows)
        col = min(max(self.focus_pos[1] + d_col * step_cols, 1), self.n_cols)
        self._set_focus((row, col))
        self.refresh()
        return "break"

    def _see(self, row: int, col: int) -> None:
        total_w, total_h = self.n_cols * self.cell_w, self.n_rows * self.cell_h
        x0, y0 = (col - 1) * self.cell_w, (row - 1) * self.cell_h
        left, top, width, height = self._view()
        if x0 < left:
            self.body.xview_moveto(x0 / total_w)
        elif x0 + self.cell_w > left + width:
            self.body.xview_moveto((x0 + self.cell_w - width) / total_w)
        if y0 < top:
            self.body.yview_moveto(y0 / total_h)
        elif y0 + self.cell_h > top + height:
            self.body.yview_moveto((y0 + self.cell_h - height) / total_h)


class ConfirmDialog(tk.Toplevel):
    """Final check: the exact values that will be written to the JSON handed to the AI."""

    def __init__(self, parent, candidates: list[Candidate], masked_count: int = 0):
        super().__init__(parent)
        self.title("保存する値の最終確認")
        self.transient(parent)
        self.result = False
        self.candidates = candidates
        self.geometry(f"{min(860, self.winfo_screenwidth()-40)}x{min(560, self.winfo_screenheight()-80)}")
        self.minsize(640, 420)

        frame = ttk.Frame(self, padding=14)
        frame.pack(fill="both", expand=True)
        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x", pady=(10, 0))
        ttk.Button(buttons, text="保存先を選ぶ…", command=self._accept).pack(side="right")
        ttk.Button(buttons, text="戻って選び直す", command=self._cancel).pack(side="right", padx=8)
        summary = ttk.Label(
            frame, wraplength=580, justify="left",
            text=(f"保存予定 {len(candidates)} 件（仮名 {masked_count} 件，元の値 {len(candidates) - masked_count} 件）．"
                  "シート名・位置・スプレッドシートIDも保存します．行を選ぶと，画面に表示された値と保存する値を全文で確認できます．"),
        )
        summary.pack(side="top", anchor="w", pady=(0, 8))
        frame.bind("<Configure>", lambda e: summary.configure(wraplength=max(240, e.width - 32)))
        details = ttk.LabelFrame(frame, text="選んだセルの詳細", padding=6)
        details.pack(side="bottom", fill="x", pady=(8, 0))
        self.details = tk.Text(details, height=5, wrap="char", state="disabled")
        detail_scroll = ttk.Scrollbar(details, orient="vertical", command=self.details.yview)
        self.details.configure(yscrollcommand=detail_scroll.set)
        detail_scroll.pack(side="right", fill="y")
        self.details.pack(fill="x")
        table_frame = ttk.Frame(frame)
        table_frame.pack(side="top", fill="both", expand=True)
        columns = ("sheet", "cell", "type", "value")
        self.table = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")
        for key, label, width in (("sheet", "シート", 160), ("cell", "セル", 70), ("type", "型", 80), ("value", "保存される値", 480)):
            self.table.heading(key, text=label)
            self.table.column(key, width=width, minwidth=60, stretch=key == "value")
        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=self.table.xview)
        self.table.configure(xscrollcommand=horizontal.set)
        horizontal.pack(side="bottom", fill="x")
        self.table.pack(side="left", fill="both", expand=True)
        for index, candidate in enumerate(candidates):
            self.table.insert("", "end", iid=str(index), values=(
                candidate.sheet, candidate.cell, TYPE_LABELS.get(candidate.value_type, "対象外"), one_line(stored_text(candidate), 200)))
        self.table.bind("<<TreeviewSelect>>", self._show_details)
        if candidates:
            self.table.selection_set("0")
            self.table.focus("0")
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _e: self._cancel())
        self.grab_set()

    def _show_details(self, _event=None) -> None:
        selected = self.table.selection()
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        if selected:
            self.details.insert("1.0", candidate_details(self.candidates[int(selected[0])]))
        self.details.configure(state="disabled")

    def _accept(self) -> None:
        self.result = True
        self.destroy()

    def _cancel(self) -> None:
        self.result = False
        self.destroy()

    def show(self) -> bool:
        self.wait_window(self)
        return self.result


class CommandDialog(tk.Toplevel):
    """After saving: where the file is and the command that merges it into the structure output."""

    def __init__(self, parent, saved: Path, count: int, command: str):
        super().__init__(parent)
        self.title("保存しました")
        self.transient(parent)
        self.geometry(f"{min(780, self.winfo_screenwidth()-40)}x{min(460, self.winfo_screenheight()-80)}")
        self.minsize(560, 380)
        frame = ttk.Frame(self, padding=14)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=f"{count} 件をこのPCに保存しました．AIには自動送信されません．",
                  font=("", 10, "bold")).pack(anchor="w")
        ttk.Label(frame, text="AIに分析を頼んでいる場合は，保存先をコピーし，画面を閉じてチャットに貼り付けてください．",
                  wraplength=490).pack(anchor="w", pady=(8, 4))
        path = ttk.Entry(frame)
        path.insert(0, str(saved))
        path.configure(state="readonly")
        path.pack(fill="x")
        ttk.Button(frame, text="AIに伝える保存先をコピー", command=lambda: self._copy(str(saved))).pack(anchor="w", pady=6)
        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x")
        self.feedback = ttk.Label(buttons)
        self.feedback.pack(side="left")
        ttk.Button(buttons, text="閉じる", command=self.destroy).pack(side="right")
        ttk.Label(frame, text="自分で構造とセルの値をまとめる場合は，プロジェクトのフォルダで1を実行します．"
                              "成功したら2を実行し，共有する内容を確認してください．", wraplength=490).pack(anchor="w")
        result = merged_path(saved)
        review = f"uv run --locked --no-sync spsheet-get review-output {quoted(result)} --all"
        for label, line in (("1．統合コマンドをコピー", command), ("2．確認コマンドをコピー", review)):
            row = ttk.Frame(frame)
            row.pack(fill="x", pady=4)
            ttk.Button(row, text=label, command=lambda value=line: self._copy(value)).pack(side="left")
            entry = ttk.Entry(row)
            entry.insert(0, line)
            entry.configure(state="readonly")
            entry.pack(side="left", fill="x", expand=True)
        self.bind("<Escape>", lambda _e: self.destroy())

    def _copy(self, command: str) -> None:
        try:
            self.clipboard_clear()
            self.clipboard_append(command)
        except tk.TclError:
            self.feedback.configure(text="コピーできませんでした．文字を選択してコピーしてください")
            return
        self.feedback.configure(text="コピーしました")


class CellReview:
    fetch_delay = 120  # ms to wait after the last scroll before reading the cells now in view

    def __init__(self, root: tk.Tk, client_factory=None, worker=None, suggestion: Suggestion | None = None):
        self.root = root
        self.suggestion = suggestion or Suggestion()
        self.fetching = False
        self.view_timer = None
        self.client_factory = client_factory or (lambda: gspread.service_account(scopes=[structure.READONLY]))
        self.client = None
        self.worker = worker or ThreadWorker(root)
        self.store = SelectionStore()
        self.sheets: list[SheetInfo] = []
        self.current: SheetInfo | None = None
        self.request_id = 0
        self.saved_keys: frozenset = frozenset()
        self.saves: list[tuple[str, frozenset]] = []  # (spreadsheet ID, cells) of every file written
        self.unsaved_at_close = 0
        self._badges: tuple = ()
        self.id_text = tk.StringVar()
        self.range_text = tk.StringVar()
        self.status = tk.StringVar(value="スプレッドシートのIDまたはURLを貼り付けてください")
        self.count_text = tk.StringVar(value="選択中 0 件")
        self.detail_key = None
        self.failed_box = None
        self.loading_box = None
        self.retry_id = None
        self.detail_text = tk.StringVar(value="")
        self._build()

    # --- layout ----------------------------------------------------------
    def _build(self) -> None:
        root = self.root
        root.title("スプレッドシートのセル確認")
        width = min(1240, max(640, root.winfo_screenwidth() - 80))
        height = min(780, max(480, root.winfo_screenheight() - 120))
        root.geometry(f"{width}x{height}")
        root.minsize(640, 480)
        style = ttk.Style(root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Hint.TLabel", foreground="#555555")
        style.configure("Status.TLabel", foreground="#333333")
        style.configure("Treeview", rowheight=tkfont.nametofont("TkDefaultFont").metrics("linespace") + 10)

        outer = ttk.Frame(root, padding=(14, 10))
        outer.pack(fill="both", expand=True)

        top = ttk.Frame(outer)
        top.pack(side="top", fill="x")
        ttk.Label(top, text="スプレッドシートのIDまたはURL").pack(side="left", padx=(0, 10))
        self.id_entry = ttk.Entry(top, textvariable=self.id_text)
        self.id_entry.pack(side="left", fill="x", expand=True)
        self.hint = ttk.Label(
            outer, style="Hint.TLabel", justify="left",
            text="共有するセルを選び，必要に応じて仮名にしてから保存してください．AIには自動送信されません．",
        )
        self.hint.pack(side="top", fill="x", pady=(6, 8))
        outer.bind("<Configure>", lambda e: self.hint.configure(wraplength=max(300, e.width - 40)))

        # The footer is packed before the body so a short window can never squeeze it out.
        footer = ttk.Frame(outer)
        footer.pack(side="bottom", fill="x", pady=(8, 0))
        self.save_button = ttk.Button(footer, text="確認して保存…", command=self.save, state="disabled")
        self.save_button.pack(side="right")
        ttk.Button(footer, text="すべての選択を解除", command=self.clear_all).pack(side="right", padx=8)
        ttk.Label(footer, textvariable=self.count_text, font=("", 10, "bold")).pack(side="left")
        notices = ttk.Frame(outer)
        notices.pack(side="bottom", fill="x")
        self.retry_button = ttk.Button(notices, text="再試行", command=self.retry, state="disabled")
        self.retry_button.pack(side="right")
        status = ttk.Label(notices, textvariable=self.status, style="Status.TLabel", wraplength=500)
        status.pack(side="left", fill="x", expand=True)
        notices.bind("<Configure>", lambda e: status.configure(wraplength=max(180, e.width - 110)))
        self._build_suggestions(outer)

        body = ttk.PanedWindow(outer, orient="horizontal")
        body.pack(side="top", fill="both", expand=True)
        left = ttk.Frame(body)
        ttk.Label(left, text="シート").pack(anchor="w", pady=(0, 4))
        list_frame = ttk.Frame(left)
        list_frame.pack(fill="both", expand=True)
        self.sheet_list = tk.Listbox(list_frame, width=16, exportselection=False, activestyle="none",
                                     borderwidth=1, relief="solid", highlightthickness=0)
        list_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.sheet_list.yview)
        list_x = ttk.Scrollbar(list_frame, orient="horizontal", command=self.sheet_list.xview)
        self.sheet_list.configure(yscrollcommand=list_scroll.set, xscrollcommand=list_x.set)
        list_x.pack(side="bottom", fill="x")
        list_scroll.pack(side="right", fill="y")
        self.sheet_list.pack(side="left", fill="both", expand=True)
        self.sheet_list.bind("<<ListboxSelect>>", self.on_sheet_click)
        body.add(left, weight=0)

        right = ttk.Frame(body)
        bar = ttk.Frame(right)
        bar.pack(side="top", fill="x", pady=(0, 6))
        ttk.Label(bar, text="表示範囲").pack(side="left")
        self.range_entry = ttk.Entry(bar, textvariable=self.range_text, width=18)
        self.range_entry.pack(side="left", padx=(6, 4))
        self.range_entry.bind("<Return>", lambda _e: self.on_range_submit())
        ttk.Label(bar, text="セル位置（例 D25）を入力し，Enterで移動", style="Hint.TLabel").pack(side="left")
        mode = ttk.Frame(right)
        mode.pack(side="top", fill="x", pady=(0, 6))
        for label, kind in (("文字列を仮名化", "string"), ("数値を仮名化", "number"), ("仮名化を解除", None)):
            ttk.Button(mode, text=label, command=lambda k=kind: self.change_mask(k)).pack(side="left", padx=(0, 4))
        usage = ttk.Label(right, style="Hint.TLabel", justify="left", text=(
            "クリックやドラッグで選択．行・列・Ctrl+Aは表示範囲のみ．空欄とエラーは選べません．　✓ 元の値　◐ 仮名"
        ))
        usage.pack(side="bottom", fill="x", pady=(6, 0))
        detail = ttk.Label(right, textvariable=self.detail_text, style="Status.TLabel", justify="left")
        detail.pack(side="bottom", fill="x", pady=(6, 0))
        right.bind("<Configure>", lambda e: [w.configure(wraplength=max(240, e.width - 12)) for w in (usage, detail)])
        self.grid = GridView(right, self.store.get, self.store.is_loaded, self.store.is_selected, self.store.is_masked,
                             self.on_toggle, self.on_restore, self.on_focus_cell, self.on_view, self.status.set)
        self.grid.pack(side="top", fill="both", expand=True)
        body.add(right, weight=1)

        self.id_entry.bind("<Return>", lambda _e: self.on_id_submit())
        self.id_entry.bind("<<Paste>>", lambda _e: self.root.after(60, self.on_id_submit))
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        if self.suggestion.spreadsheet_id:
            # the AI's ID is read as soon as the window is up: the person only has to look and choose cells
            self.id_text.set(self.suggestion.spreadsheet_id)
            self.root.after_idle(self.on_id_submit)
        else:
            self.id_entry.focus_set()

    def active_suggestion(self) -> Suggestion:
        if self.suggestion.spreadsheet_id in (None, self.store.spreadsheet_id):
            return self.suggestion
        return Suggestion()

    def _build_suggestions(self, parent) -> None:
        self.proposal = ttk.Frame(parent)
        self.proposal.pack(fill="x")
        self.refresh_suggestions()

    def refresh_suggestions(self) -> None:
        for child in self.proposal.winfo_children():
            child.destroy()
        s = self.active_suggestion()
        if s != self.suggestion and self.store.spreadsheet_id:
            ttk.Label(self.proposal, text="このスプレッドシートには，AIが提案した範囲や保存先を適用しません．").pack(anchor="w")
        if s.ranges:
            row = ttk.Frame(self.proposal)
            row.pack(fill="x", pady=(0, 4))
            ttk.Label(row, text="AIの提案").pack(side="left", padx=(0, 8))
            choices = ttk.Combobox(row, state="readonly", values=[
                f"{i}．{r.cells_a1}　{r.sheet}" for i, r in enumerate(s.ranges, 1)
            ])
            self.range_choices = choices
            choices.current(0)
            def go(_event=None):
                if choices.current() >= 0:
                    self.show_suggested(s.ranges[choices.current()])
            ttk.Button(row, text="範囲へ移動", command=go).pack(side="right")
            choices.pack(side="left", fill="x", expand=True)
            choices.bind("<<ComboboxSelected>>", go)
        if s.reason:
            reason = ttk.Label(self.proposal, text=s.reason, style="Hint.TLabel", wraplength=560)
            reason.pack(anchor="w", fill="x")
            reason.bind("<Configure>", lambda e: reason.configure(wraplength=max(240, e.width - 8)))

    def show_suggested(self, requested: CellRange) -> None:
        if self.active_suggestion() != self.suggestion:
            self.status.set("AIが指定したスプレッドシートを開いてください")
            return
        if not self.sheets:
            self.status.set("先にスプレッドシートを読み込んでください")
            return
        sheet = next((s for s in self.sheets if s.title == requested.sheet and s.has_grid), None)
        if sheet is None:
            self.status.set(f"提案されたシート「{requested.sheet}」が，このスプレッドシートにありません")
            return
        if self.current is None or self.current.title != sheet.title:
            self._open_sheet(sheet, (requested.first_row, requested.first_col), requested)
        else:
            self.grid.highlight = requested
            self.grid.goto(requested.first_row, requested.first_col)
            self.grid.refresh()

    def _open_sheet(self, sheet: SheetInfo, start: tuple[int, int] = (1, 1), highlight: CellRange | None = None) -> None:
        self.current = sheet
        index = next(i for i, s in enumerate(self.sheets) if s.title == sheet.title)
        if self.sheet_list.curselection() != (index,):
            self.sheet_list.selection_clear(0, "end")
            self.sheet_list.selection_set(index)
            self.sheet_list.see(index)
        self.detail_key = None
        self.detail_text.set("")
        self.grid.set_sheet(sheet, start, highlight)

    # --- loading ---------------------------------------------------------
    def _client(self):
        if self.client is None:
            self.client = self.client_factory()
        return self.client

    def _next_request(self) -> int:
        self.request_id += 1
        return self.request_id

    def _busy(self, message: str) -> None:
        self.status.set(message)
        self.root.configure(cursor="watch")

    def _idle(self, message: str) -> None:
        self.status.set(message)
        self.root.configure(cursor="")

    def on_id_submit(self) -> None:
        # Every submission supersedes any pending sheet list, even a return
        # to the currently loaded spreadsheet or a cancelled switch.
        token = self._next_request()
        self.retry_id = None
        self.retry_button.configure(state="normal" if self.failed_box else "disabled", text="再試行")
        text = self.id_text.get()
        spreadsheet_id = extract_spreadsheet_id(text)
        if spreadsheet_id is None:
            self._idle("IDまたはURLの形式が正しくありません．URLは /spreadsheets/d/ を含むものを指定してください")
            return
        if spreadsheet_id == self.store.spreadsheet_id and self.sheets:
            self.id_text.set(spreadsheet_id)
            self._idle("読み込み済みのスプレッドシートを表示しています")
            return
        if self.store.count and not messagebox.askokcancel(
            "確認", f"別のスプレッドシートを読み込むと，選択中の {self.store.count} 件が破棄されます．続けますか？", parent=self.root,
        ):
            self.id_text.set(self.store.spreadsheet_id)
            self._idle("切り替えをキャンセルしました")
            return
        self.id_text.set(spreadsheet_id)
        self._busy("シート一覧を読み込み中…")
        self.worker.submit(
            lambda: fetch_sheets(self._client(), spreadsheet_id),
            lambda result, exc: self._sheets_loaded(token, spreadsheet_id, result, exc),
        )

    def _sheets_loaded(self, token: int, spreadsheet_id: str, sheets, exc) -> None:
        if token != self.request_id:
            return
        if extract_spreadsheet_id(self.id_text.get()) != spreadsheet_id:
            self._idle("入力が変更されたため，読み込みを中止しました")
            return
        if exc is not None:
            if self.store.spreadsheet_id:
                self.id_text.set(self.store.spreadsheet_id)
            self.retry_id = spreadsheet_id
            self.retry_button.configure(state="normal", text="一覧を再試行")
            self._idle(describe_error(exc))
            return
        self.store.reset(spreadsheet_id, [sheet.title for sheet in sheets])
        self.failed_box = None
        self.retry_button.configure(state="disabled", text="再試行")
        self.refresh_suggestions()
        self.sheets = sheets
        self.current = None
        self.saved_keys = frozenset()
        self.detail_key = None
        self.detail_text.set("")
        self.grid.show_message("シートを選ぶと，先頭の範囲が表示されます")
        self.refresh_sheet_list(force=True)
        self.refresh_selection()
        first = next((i for i, sheet in enumerate(sheets) if sheet.has_grid and not sheet.hidden),
                     next((i for i, sheet in enumerate(sheets) if sheet.has_grid), None))
        if first is None:
            self._idle("セルを持つシートがありません")
            return
        self._idle(f"シート {len(sheets)} 枚を読み込みました")
        suggested = next((r for r in self.active_suggestion().ranges
                          if any(s.title == r.sheet and s.has_grid for s in sheets)), None)
        if suggested is not None:
            self.range_choices.current(self.suggestion.ranges.index(suggested))
            self.show_suggested(suggested)
            return
        self.select_sheet(first)

    def on_sheet_click(self, _event=None) -> None:
        selection = self.sheet_list.curselection()
        if selection:
            self.select_sheet(selection[0])

    def select_sheet(self, index: int) -> None:
        sheet = self.sheets[index]
        if not sheet.has_grid:
            self.status.set("このシートにはセルがない（グラフなど）ため，表示できません")
            self.refresh_sheet_list(force=True)
            return
        if self.current is not None and sheet.title == self.current.title:
            return
        self._open_sheet(sheet)

    def on_range_submit(self) -> None:
        """Move the view to the cell typed in the position box (a range such as D25:F30 goes to its first cell)."""
        if self.current is None:
            self.status.set("先にシートを選んでください")
            return
        try:
            row, col = split_cell(self.range_text.get().strip().upper().replace("$", "").split(":")[0])
        except ValueError:
            self.status.set("セルの位置をA1形式で入力してください（例: D25）")
            return
        self.grid.goto(row, col)
        self.grid.body.focus_set()

    def on_view(self, window: CellRange) -> None:
        """The grid shows another window: note where it is, and read the cells in it once scrolling pauses."""
        try:
            typing = self.root.focus_get() is self.range_entry
        except (KeyError, tk.TclError):
            typing = False
        if not typing:
            self.range_text.set(window.cells_a1)
        if self.view_timer is not None:
            self.root.after_cancel(self.view_timer)
        self.view_timer = self.root.after(self.fetch_delay, self._fetch_view)

    def retry(self) -> None:
        if self.retry_id:
            if extract_spreadsheet_id(self.id_text.get()) not in (self.retry_id, self.store.spreadsheet_id):
                self.on_id_submit()
                return
            if self.store.spreadsheet_id and not messagebox.askokcancel(
                "一覧を再試行", f"次のスプレッドシートの読み込みを再試行しますか？\n{self.retry_id}", parent=self.root
            ):
                return
            self.id_text.set(self.retry_id)
            self.on_id_submit()
        elif self.failed_box and not self.fetching:
            box = self.failed_box
            self.failed_box = None
            self._read_box(self.store.spreadsheet_id, box)
        else:
            self.on_id_submit()

    def _fetch_view(self) -> None:
        self.view_timer = None
        if not self.grid.winfo_exists():
            return  # the screen was closed while a read was due
        window = self.grid.visible_range()
        spreadsheet_id = self.store.spreadsheet_id
        if self.fetching or window is None or spreadsheet_id is None:
            return  # a read in flight asks again when it ends
        wanted = replace(window, first_row=max(1, window.first_row - PREFETCH_ROWS),
                         last_row=min(self.grid.n_rows, window.last_row + PREFETCH_ROWS))
        box = self.store.plan(wanted, self.grid.n_rows, self.grid.n_cols)
        if box is None or box == self.failed_box:
            return
        self._read_box(spreadsheet_id, box)

    def _read_box(self, spreadsheet_id, box) -> None:
        self.fetching = True
        self.loading_box = box
        self.refresh_detail()
        self.retry_button.configure(state="disabled")
        self._busy(f"{box.sheet} の {box.cells_a1} を読み込み中…")
        self.worker.submit(
            lambda: fetch_candidates(self._client(), spreadsheet_id, box),
            lambda result, exc: self._box_loaded(spreadsheet_id, box, result, exc),
        )

    def _box_loaded(self, spreadsheet_id: str, box: CellRange, candidates, exc) -> None:
        self.fetching = False
        self.loading_box = None
        if spreadsheet_id != self.store.spreadsheet_id:
            self._fetch_view()  # another spreadsheet was opened meanwhile: read what is on screen now
            return
        if exc is not None:
            self.failed_box = box
            self.retry_button.configure(state="normal")
            self.refresh_detail()
            self._idle(f"{box.sheet} {box.cells_a1}：{describe_error(exc)}")
            window = self.grid.visible_range()
            if window and (window.sheet != box.sheet or window.first_row > box.last_row or window.last_row < box.first_row
                           or window.first_col > box.last_col or window.last_col < box.first_col):
                self._fetch_view()
            return
        dropped = self.store.update(box, candidates)
        self.store.mark_loaded(box)
        if (self.failed_box and self.failed_box.sheet == box.sheet
                and self.store.plan(self.failed_box, self.failed_box.last_row, self.failed_box.last_col) is None):
            self.failed_box = None
        self.retry_button.configure(state="normal" if self.failed_box or self.retry_id else "disabled")
        self.refresh_selection()
        message = f"{box.sheet} の {box.cells_a1} を読み込みました"
        if dropped:
            message += f"．シート側で値が変わったため，{dropped} 件の選択を解除しました"
        if self.failed_box:
            message += f"．未取得の範囲 {self.failed_box.a1} は「再試行」で読み込めます"
        self._idle(message)
        self._fetch_view()

    # --- selection -------------------------------------------------------
    def on_toggle(self, keys, state: bool) -> None:
        self.store.set_selected(keys, state)
        self.refresh_selection()

    def on_restore(self, key, selected: bool, masked: bool) -> None:
        self.store.restore(key, selected, masked)
        self.refresh_selection()

    def change_mask(self, kind: str | None) -> None:
        if not self.store.count:
            self.status.set("先に仮名にしたいセルを選んでください")
            return
        if kind is None:
            if not self.store.masked_count or not messagebox.askokcancel(
                "仮名化を解除", "すべてのシートで仮名化を解除し，元の値で保存する設定に戻しますか？", parent=self.root
            ):
                return
        elif not self.store.maskable_count(kind):
            self.status.set(f"選択中のセルに，まだ仮名にしていない{TYPE_LABELS[kind]}がありません")
            return
        elif not messagebox.askokcancel(
            "仮名化の対象", f"すべてのシートで，選択中の{TYPE_LABELS[kind]} {self.store.maskable_count(kind)} 件を仮名にしますか？"
            + ("点数や日付も数値なら対象です．" if kind == "number" else "見出しも文字列なら対象です．")
            + "後から選ぶセルは元の値で保存します．", parent=self.root
        ):
            return
        self.store.mask_selected(kind)
        self.refresh_selection()
        self.status.set(f"全シートの選択内容　仮名 {self.store.masked_count} 件，元の値 {self.store.count - self.store.masked_count} 件")

    def on_focus_cell(self, sheet: str, row: int, col: int, candidate: Candidate | None) -> None:
        self.detail_key = (sheet, row, col)
        name = f"{one_line(sheet, 24)}!{cell(row, col)}"
        if candidate is None and not self.store.is_loaded(sheet, row, col):
            for box, label in ((self.loading_box, "読み込み中"), (self.failed_box, "読み込み失敗．再試行してください")):
                if box and box.sheet == sheet and box.first_row <= row <= box.last_row and box.first_col <= col <= box.last_col:
                    self.detail_text.set(f"{name} ｜ {label}")
                    return
            self.detail_text.set(f"{name} ｜ 未取得")
        elif candidate is None or candidate.value_type == "blank":
            self.detail_text.set(f"{name} ｜ 空欄（選択できません）")
        elif candidate.value_type == "error":
            self.detail_text.set(f"{name} ｜ エラー: {candidate.error_type}（選択できません）")
        elif not candidate.selectable:
            self.detail_text.set(f"{name} ｜ 選択できない値")
        else:
            plan = "未選択"
            if self.store.is_selected(self.detail_key):
                plan = "仮名で保存" if self.store.is_masked(self.detail_key) else "元の値で保存"
            self.detail_text.set(f"{name} ｜ {plan} ｜ {SOURCE_LABELS[candidate.source]}・{TYPE_LABELS[candidate.value_type]}"
                                 f" ｜ 元の値 {one_line(stored_text(candidate), 60)}")

    def refresh_detail(self) -> None:
        if self.detail_key:
            self.on_focus_cell(*self.detail_key, self.store.get(*self.detail_key))

    def refresh_selection(self) -> None:
        self.refresh_detail()
        count = self.store.count
        detail = []
        if count:
            detail.append(f"{self.store.sheet_count} シート")
            if self.store.masked_count:
                detail.append(f"うち仮名化 {self.store.masked_count}")
        self.count_text.set(f"選択中 {count} 件" + (f"（{'，'.join(detail)}）" if detail else ""))
        self.save_button.configure(state="normal" if count else "disabled")
        self.refresh_sheet_list()
        self.grid.refresh()

    def refresh_sheet_list(self, force: bool = False) -> None:
        badges = tuple(self.store.count_for(sheet.title) for sheet in self.sheets)
        if not force and badges == self._badges:
            return
        self._badges = badges
        self.sheet_list.delete(0, "end")
        for index, sheet in enumerate(self.sheets):
            label = sheet.title + ("（非表示）" if sheet.hidden else "") + (f"   ✓{badges[index]}" if badges[index] else "")
            self.sheet_list.insert("end", label)
            if not sheet.has_grid:
                self.sheet_list.itemconfig(index, fg="#999999")
        if self.current is not None:
            for index, sheet in enumerate(self.sheets):
                if sheet.title == self.current.title:
                    self.sheet_list.selection_set(index)
                    self.sheet_list.see(index)

    def clear_all(self) -> None:
        if self.store.count and messagebox.askokcancel(
            "確認", f"選択中の {self.store.count} 件をすべて解除しますか？", parent=self.root,
        ):
            self.store.clear()
            self.refresh_selection()

    # --- saving ----------------------------------------------------------
    def confirm_values(self, candidates: list[Candidate]) -> bool:
        return ConfirmDialog(self.root, candidates, self.store.masked_count).show()

    def choose_destination(self) -> str:
        output = Path.cwd() / "output"
        try:
            output.mkdir(exist_ok=True)
        except OSError:
            output = Path.cwd()
        name = f"reviewed-cells-{datetime.now():%Y%m%d-%H%M%S}.json"
        suggested = self.active_suggestion().save_as
        if suggested is not None:
            # a suggestion only fills in the dialog: the folder must already exist, and the person can change both
            if suggested.parent.is_dir():
                output = suggested.parent
            name = suggested.name or name
        return filedialog.asksaveasfilename(
            parent=self.root,
            title="承認済みセルJSONの保存先",
            initialdir=str(output),
            initialfile=name,
            defaultextension=".json", confirmoverwrite=False,
            filetypes=[("JSON", "*.json")],
        )

    def save(self) -> None:
        if extract_spreadsheet_id(self.id_text.get()) != self.store.spreadsheet_id:
            self.status.set("入力したIDが表示中のシートと一致しません．保存するシートのURLかIDを入力してください")
            return
        if self.store.spreadsheet_id is None or not self.store.count:
            self.status.set("保存するセルを選択してください")
            return
        # The dialogs below keep the event loop running, so a background load can change the store meanwhile.
        # Everything saved and recorded comes from this snapshot: exactly what the person confirmed.
        spreadsheet_id = self.store.spreadsheet_id
        selected_keys = self.store.selected_keys()
        candidates = self.store.selected_candidates()
        if not self.confirm_values(candidates):
            return
        payload = approved_payload(spreadsheet_id, candidates, [True] * len(candidates))
        while True:
            destination = self.choose_destination()
            if not destination:
                self.status.set("保存を中止しました．選択は残っています")
                return
            try:
                write_payload(destination, payload)
                break
            except FileExistsError:
                message = "同名のファイルがあります．別の名前で保存しますか？"
            except OSError:
                message = "保存できませんでした．空き容量や書き込み権限を確認し，別の保存先を選びますか？"
            self.status.set("保存できませんでした．選択は残っています")
            if not messagebox.askokcancel("保存できませんでした", message, parent=self.root):
                return
        self.saved_keys = selected_keys
        self.saves.append((spreadsheet_id, frozenset(key for key, _masked in selected_keys)))
        saved = Path(destination)
        self.status.set(f"{len(candidates)} 件を保存しました　{saved.name}")
        CommandDialog(self.root, saved, len(payload["cells"]), follow_up_command(spreadsheet_id, saved))

    def on_close(self) -> None:
        if self.store.count and self.store.selected_keys() != self.saved_keys and not messagebox.askokcancel(
            "確認", f"選択内容に未保存の変更があります（現在 {self.store.count} 件）．保存せずに閉じますか？", parent=self.root,
        ):
            return
        self.unsaved_at_close = len(self.store.selected_keys() - self.saved_keys)  # a cell chosen again with another masking counts
        self.root.destroy()


def outcome_report(suggestion: Suggestion, saves: list, unsaved: int) -> str:
    """What became of the AI's suggestion, for the AI: whether anything was saved and how much of each
    suggested range. No cell values and no file path (the person names the file), only counts."""
    mine = [keys for sid, keys in saves if suggestion.spreadsheet_id in (None, sid)]
    union = set().union(*mine) if mine else set()
    lines = ["review-cells の結果（セルの値とファイルの場所は含まない）:"]
    lines.append(f"- 保存: {len(mine)} 回，計 {len(union)} セル" if mine else "- 保存: なし（保存せずに閉じた，または別のスプレッドシートだけを保存した）")
    inside: set = set()
    for requested in suggestion.ranges:
        cells = {key for key in union if key[0] == requested.sheet
                 and requested.first_row <= key[1] <= requested.last_row
                 and requested.first_col <= key[2] <= requested.last_col}
        inside |= cells
        lines.append(f"- 提案 {requested.a1}: " + (f"{len(cells)}/{requested.size} セルを保存" if cells else "保存なし"))
    if suggestion.ranges and union - inside:
        lines.append(f"- 提案範囲の外で保存: {len(union - inside)} セル")
    if unsaved:
        lines.append(f"- 保存されないまま閉じた選択: {unsaved} 件")
    if mine:
        lines.append("- 保存したファイルは，人にファイル名を示してもらってから `--reviewed-cells` で使う")
    return "\n".join(lines)


def main(argv=None, prog=None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = build_parser(prog)
    suggestion = suggestion_from_args(parser, parser.parse_args(argv))
    root = tk.Tk()
    app = CellReview(root, suggestion=suggestion)
    root.mainloop()
    if suggestion != Suggestion():  # launched with a proposal: tell the one who made it what came of it
        print(outcome_report(suggestion, app.saves, app.unsaved_at_close))


if __name__ == "__main__":
    main()
