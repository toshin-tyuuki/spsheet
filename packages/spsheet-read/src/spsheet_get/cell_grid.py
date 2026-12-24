"""Scrollable spreadsheet canvas with Google Sheets / Excel-like pointer and keyboard interaction."""

from __future__ import annotations

import re
import tkinter as tk
import tkinter.font as tkfont
from bisect import bisect_left, bisect_right
from itertools import accumulate
from tkinter import ttk

from spsheet_core import cell
from spsheet_core import column as column_label
from spsheet_core import review_style as ui

from .cell_selection import DEFAULT_COLS, DEFAULT_ROWS, CellRange, SheetInfo

HEAD_BG, BORDER = ui.SUBTLE, ui.LINE
SELECTED_BG, SELECTED_FG = ui.CELL_SELECTED_BG, ui.CELL_SELECTED_FG
DISABLED_BG, DISABLED_FG = ui.CELL_DISABLED_BG, ui.MUTED
ERROR_BG, ERROR_FG = ui.DANGER_BG, ui.DANGER_FG
MASKED_BG, MASKED_FG = ui.OK_BG, ui.OK_FG
FOCUS = ui.FOCUS
HOVER = ui.CELL_HOVER
LOADING_BG = ui.CELL_LOADING_BG
SUGGESTED = ui.BLUE
TARGET = ui.TARGET_BORDER
MATCH_BG, MATCH_BORDER = ui.MATCH_BG, ui.MATCH_BORDER
MIN_COL_W = 56
MAX_COL_W = 420


class GridView(ttk.Frame):
    """Only the viewport is drawn. Gestures change the target, never the sharing set."""

    _gesture_text = None

    def __init__(
        self,
        master,
        get_cell,
        is_loaded,
        is_selected,
        group_for,
        on_focus,
        on_target,
        on_view=None,
        *,
        on_context_menu=None,
    ):
        super().__init__(master)
        self.get_cell, self.is_loaded, self.is_selected, self.group_for = get_cell, is_loaded, is_selected, group_for
        self.on_focus, self.on_target, self.on_view = on_focus, on_target, on_view
        self.on_context_menu = on_context_menu
        self.read_state = lambda key: "未取得"

        self._fitted: dict[tuple[str, int], str] = {}
        self.font = tkfont.nametofont("TkDefaultFont", root=self)
        self.default_cell_w = max(116, self.font.measure("〈仮名12〉 サンプル1") + 16)
        self._widths: dict[tuple[str, int], int] = {}
        self._edges: list[int] = [0]
        self.cell_h = self.font.metrics("linespace") + 12
        self.head_h = self.cell_h
        self.head_w = max(self.font.measure("全範囲") + 14, self.font.measure("0") * 4 + 20)
        self.sheet: SheetInfo | None = None
        self.n_rows = self.n_cols = 0
        self.highlight: CellRange | None = None
        self.proposals = ()
        self.aliases = {}
        self._last_view: tuple[str, int, int, int, int] | None = None
        self.targets: tuple[CellRange, ...] = ()
        self.matches = set()
        self.focus_pos: tuple[int, int] | None = None
        self.hover_pos: tuple[int, int] | None = None
        self.anchor: tuple[int, int] | None = None
        self._header_anchor: tuple[str, int] | None = None
        self._shift_anchor: tuple[int, int] | None = None
        self._resize: tuple[int, float, int] | None = None
        self._refresh_pending = None

        self.corner = tk.Canvas(self, height=self.head_h, highlightthickness=0, bg=HEAD_BG, cursor="hand2")
        self.cols = tk.Canvas(self, height=self.head_h, highlightthickness=0, bg=HEAD_BG)
        self.rows = tk.Canvas(self, width=self.head_w, highlightthickness=0, bg=HEAD_BG)
        self.body = tk.Canvas(
            self, highlightthickness=1, highlightbackground=BORDER, highlightcolor=FOCUS, bg=ui.PAPER, takefocus=True
        )
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.body.yview)
        self.hbar = ttk.Scrollbar(self, orient="horizontal", command=self.body.xview)
        self.body.configure(
            xscrollcommand=self._xscroll, yscrollcommand=self._yscroll, xscrollincrement=0, yscrollincrement=self.cell_h
        )
        self.corner.grid(row=0, column=0, sticky="nsew")
        self.cols.grid(row=0, column=1, sticky="ew", padx=1)
        self.rows.grid(row=1, column=0, sticky="ns", pady=1)
        self.body.grid(row=1, column=1, sticky="nsew")
        self.vbar.grid(row=1, column=2, sticky="ns")
        self.hbar.grid(row=2, column=1, sticky="ew")
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)

        self.corner.bind("<Button-1>", self._corner_click)
        for widget, press in ((self.cols, self._column_press), (self.rows, self._row_click), (self.body, self._press)):
            widget.bind("<Button-1>", press)
            ui.bind_shortcut(widget, "toggle", lambda event, press=press: press(event, toggle=True))
        self.cols.bind("<B1-Motion>", self._column_motion)
        self.cols.bind("<ButtonRelease-1>", self._column_release)
        self.cols.bind("<Motion>", self._column_hover)
        self.cols.bind("<Double-Button-1>", self._column_double_click)
        self.body.bind("<Escape>", self._clear_target)
        self.body.bind("<B1-Motion>", self._motion)
        self.body.bind("<ButtonRelease-1>", self._release)
        self.body.bind("<Motion>", self._hover)
        self.body.bind("<Leave>", self._leave)
        self.body.bind("<<ContextMenu>>", self._right_click)
        if ui.aqua(self):
            self.body.bind("<Control-Button-1>", self._right_click)
        for name, step in (("Left", (0, -1)), ("Right", (0, 1)), ("Up", (-1, 0)), ("Down", (1, 0))):
            self.body.bind(f"<{name}>", lambda _e, s=step: self._move(*s))
            self.body.bind(f"<Shift-{name}>", lambda _e, s=step: self._shift_move(*s))
        self.body.bind("<space>", lambda _e: self._move(0, 0))
        ui.bind_shortcut(self.body, "select_all", self._corner_click)
        ui.bind_wheel(self.body, lambda e: self._wheel(e, False), lambda e: self._wheel(e, True))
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
        if self._refresh_pending is None:
            self._refresh_pending = self.after_idle(self.refresh)

    def _cancel_refresh(self):
        self._refresh_pending = ui.cancel_after(self, self._refresh_pending)

    def destroy(self):
        self._cancel_refresh()
        super().destroy()

    def window(self) -> tuple[int, int, int, int] | None:
        if self.sheet is None:
            return None
        left, top, width, height = self._view()
        return (
            max(1, 1 + int(top // self.cell_h)),
            min(self.n_rows, 1 + int((top + height - 1) // self.cell_h)),
            max(1, self._col_at(left)),
            min(self.n_cols, self._col_at(left + width - 1)),
        )

    def _view(self) -> tuple[float, float, int, int]:
        inset = int(self.body.cget("highlightthickness")) + int(self.body.cget("borderwidth"))
        width, height = self.body.winfo_width() - 2 * inset, self.body.winfo_height() - 2 * inset
        if width <= 1 or height <= 1:
            width, height = 10 * self.default_cell_w, 20 * self.cell_h
        return self.body.canvasx(inset), self.body.canvasy(inset), width, height

    def visible_range(self) -> CellRange | None:
        window = self.window()
        return None if window is None else CellRange(self.sheet.title, window[0], window[2], window[1], window[3])

    def goto(self, row: int, col: int) -> None:
        if self.sheet is None:
            return
        row, col = min(max(row, 1), self.n_rows), min(max(col, 1), self.n_cols)
        self.body.xview_moveto(self._edges[col - 1] / self._edges[-1])
        self.body.yview_moveto((row - 1) * self.cell_h / (self.n_rows * self.cell_h))
        self._schedule()

    def move_to(self, row: int, col: int) -> None:
        if self.sheet is None:
            return
        pos = (min(max(row, 1), self.n_rows), min(max(col, 1), self.n_cols))
        self._header_anchor = self._shift_anchor = None
        self._set_focus(pos)
        self.goto(*pos)
        self.refresh()

    def _col_at(self, x: float) -> int:
        # Column c occupies [edges[c-1], edges[c]); 0 and n+1 are outside.
        return bisect_right(self._edges, x)

    def _layout_columns(self) -> None:
        widths = (self._widths.get((self.sheet.title, c), self.default_cell_w) for c in range(1, self.n_cols + 1))
        self._edges = list(accumulate(widths, initial=0))
        self.body.configure(scrollregion=(0, 0, self._edges[-1], self.n_rows * self.cell_h))
        self.cols.configure(scrollregion=(0, 0, self._edges[-1], self.head_h))

    def _apply_cell_width(self, col: int, width: int) -> None:
        width = max(MIN_COL_W, min(MAX_COL_W, int(width)))
        if width == self._edges[col] - self._edges[col - 1]:
            return
        key = self.sheet.title, col
        if width == self.default_cell_w:
            self._widths.pop(key, None)
        else:
            self._widths[key] = width
        self._layout_columns()
        self._schedule()

    # --- content ---------------------------------------------------------
    def show_message(self, text: str) -> None:
        self.sheet = None
        self._widths.clear()
        self._fitted.clear()
        self.focus_pos = None
        self.hover_pos = None
        self.anchor = None
        self._shift_anchor = None
        self._resize = None
        self.targets = ()
        self._last_view = None
        for canvas in (self.corner, self.cols, self.rows, self.body):
            canvas.delete("all")
        self.corner.configure(width=self.head_w)
        self.body.configure(scrollregion=(0, 0, 1, 1))
        self.body.create_text(24, 24, text=text, anchor="nw", fill=ui.MUTED, font=self.font, tags="message")

    def set_sheet(self, sheet: SheetInfo, start: tuple[int, int] = (1, 1), highlight: CellRange | None = None) -> None:
        self.sheet = sheet
        self.body.delete("message")
        self.hover_pos = None
        self.anchor = None
        self._shift_anchor = None
        self._resize = None
        self.targets = ()
        self._last_view = None
        self._header_anchor = None
        self.n_rows, self.n_cols = max(1, sheet.rows or DEFAULT_ROWS), max(1, sheet.cols or DEFAULT_COLS)
        self.highlight = highlight
        self.head_w = max(self.font.measure("全範囲") + 14, self.font.measure("0") * len(str(self.n_rows)) + 24)
        self.corner.configure(width=self.head_w)
        self.rows.configure(width=self.head_w)
        self._layout_columns()
        self.rows.configure(scrollregion=(0, 0, self.head_w, self.n_rows * self.cell_h))
        self.corner.delete("all")
        self.corner.create_rectangle(0, 0, self.head_w, self.head_h, fill=HEAD_BG, outline=BORDER)
        self.corner.create_text(self.head_w / 2, self.head_h / 2, text="全範囲", fill=ui.BLUE, font=self.font)
        self.focus_pos = (min(start[0], self.n_rows), min(start[1], self.n_cols))
        self.goto(*start)
        self.refresh()

    def _fit(self, text: str, width: int) -> str:
        key = (text, width)
        fitted = self._fitted.get(key)
        if fitted is None:
            if len(self._fitted) > 5000:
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
        self._cancel_refresh()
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
                x, right = self._edges[col - 1], self._edges[col]
                candidate = self.get_cell(title, row, col)
                selected = self.is_selected((title, row, col))
                fill, fg, text, anchor = ui.PAPER, ui.INK, "", "w"
                tx = x + pad
                if candidate is not None:
                    # The word only marks blanks that will be shared.
                    if candidate.value_type == "blank" and candidate.source == "blank":
                        text = "空欄" if selected else ""
                    else:
                        text = candidate.display_value
                    if candidate.value_type == "number":
                        anchor, tx = "e", right - pad
                    if candidate.value_type == "error":
                        fill, fg, text = ERROR_BG, ERROR_FG, candidate.display_value or "エラー"
                    elif not candidate.selectable:
                        fill, fg = DISABLED_BG, DISABLED_FG
                        if candidate.value_type == "uncalculated":
                            text = "未計算"
                        elif candidate.value_type == "unsupported":
                            text = "非対応"
                elif self.is_loaded(title, row, col):
                    fill, fg = DISABLED_BG, DISABLED_FG
                else:
                    text = self.read_state((title, row, col))
                    fill, fg = (ERROR_BG, ERROR_FG) if text == "取得失敗" else (LOADING_BG, DISABLED_FG)
                masked = self.group_for((title, row, col))
                if selected:
                    fill, fg = (MASKED_BG, MASKED_FG) if masked else (SELECTED_BG, SELECTED_FG)
                    alias = self.aliases.get((title, row, col))
                    text = f"✓ {alias} {text}" if alias else "✓ " + text
                    anchor, tx = "w", x + pad
                elif masked:
                    fg, text = MASKED_FG, f"〈{masked}〉 {text}"
                    anchor, tx = "w", x + pad
                self.body.create_rectangle(x, y, right, y + self.cell_h, fill=fill, outline=BORDER, tags="cell")
                if (title, row, col) in self.matches:
                    self.body.create_rectangle(
                        x + 4, y + 4, right - 4, y + self.cell_h - 4, fill=MATCH_BG, outline=MATCH_BORDER, tags="cell"
                    )
                if text:
                    self.body.create_text(
                        tx,
                        y + self.cell_h / 2,
                        text=self._fit(text, right - x - 2 * pad),
                        anchor=anchor,
                        fill=fg,
                        font=self.font,
                        tags="cell",
                    )
        for area in self.proposals:
            self._outline(area, SUGGESTED, 1, 2 if area == self.highlight else 1)
        for area in self.targets:
            self._outline(area, TARGET, 3, 2)
        self._draw_hover()
        if self.focus_pos is not None:
            self._outline(CellRange(title, *self.focus_pos, *self.focus_pos), FOCUS, 1, 1)
        self._draw_headers(first_row, last_row, first_col, last_col)
        view_key = (title, first_row, first_col, last_row, last_col)
        if self.on_view is not None and view_key != self._last_view:
            self._last_view = view_key
            self.on_view(CellRange(*view_key))

    def _draw_hover(self) -> None:
        """Update only the hover outline; cells and headers stay untouched."""
        self.body.delete("hover")
        if self.sheet is None or self.hover_pos is None:
            return
        row, col = self.hover_pos
        self._outline(CellRange(self.sheet.title, row, col, row, col), HOVER, 2, 1, tags="hover")

    def _outline(self, area: CellRange, color: str, gap: int, width: int, *, tags="cell") -> None:
        if area.sheet != self.sheet.title or area.first_col > self.n_cols or area.first_row > self.n_rows:
            return
        self.body.create_rectangle(
            self._edges[area.first_col - 1] + gap,
            (area.first_row - 1) * self.cell_h + gap,
            self._edges[min(area.last_col, self.n_cols)] - gap,
            min(area.last_row, self.n_rows) * self.cell_h - gap,
            outline=color,
            width=width,
            tags=tags,
        )

    def _draw_headers(self, first_row: int, last_row: int, first_col: int, last_col: int) -> None:
        self.cols.delete("all")
        self.rows.delete("all")
        for col in range(max(1, first_col - 1), min(self.n_cols, last_col + 1) + 1):
            x, right = self._edges[col - 1], self._edges[col]
            marked = any(a.sheet == self.sheet.title and a.first_col <= col <= a.last_col for a in self.proposals)
            focused = self.focus_pos is not None and self.focus_pos[1] == col
            fill = ui.TINT if (marked or focused) else HEAD_BG
            fg = ui.BLUE if focused else ui.MUTED
            self.cols.create_rectangle(x, 0, right, self.head_h, fill=fill, outline=BORDER)
            self.cols.create_text((x + right) / 2, self.head_h / 2, text=column_label(col), fill=fg, font=self.font)
        for row in range(max(1, first_row - 1), min(self.n_rows, last_row + 1) + 1):
            y = (row - 1) * self.cell_h
            marked = any(a.sheet == self.sheet.title and a.first_row <= row <= a.last_row for a in self.proposals)
            focused = self.focus_pos is not None and self.focus_pos[0] == row
            fill = ui.TINT if (marked or focused) else HEAD_BG
            fg = ui.BLUE if focused else ui.MUTED
            self.rows.create_rectangle(0, y, self.head_w, y + self.cell_h, fill=fill, outline=BORDER)
            self.rows.create_text(self.head_w / 2, y + self.cell_h / 2, text=str(row), fill=fg, font=self.font)

    # --- column resizing and target selection ----------------------------
    def _corner_click(self, _event=None) -> str:
        if self.sheet:
            self._shift_anchor = None
            self._target((1, 1), (self.n_rows, self.n_cols))
        return "break"

    def _col_border_hit(self, event) -> int | None:
        if not self.sheet:
            return None
        cx = self.cols.canvasx(event.x)
        col = bisect_left(self._edges, cx - 5, lo=1)
        return col if col <= self.n_cols and self._edges[col] <= cx + 5 else None

    def _column_hover(self, event):
        if self._resize is not None or self._col_border_hit(event) is not None:
            self.cols.configure(cursor="sb_h_double_arrow")
        else:
            self.cols.configure(cursor="hand2")

    def _column_double_click(self, event):
        col = self._col_border_hit(event)
        if col is not None:
            self._apply_cell_width(col, self.default_cell_w)
            return "break"
        return None

    def _column_press(self, event, *, toggle=False) -> str:
        if not self.sheet:
            return "break"
        border_col = self._col_border_hit(event)
        if border_col is not None:
            self._resize = border_col, event.x, self._edges[border_col] - self._edges[border_col - 1]
            return "break"
        return self._column_click(event, toggle=toggle)

    def _column_motion(self, event):
        if self._resize is not None:
            col, start_x, width = self._resize
            self._apply_cell_width(col, width + event.x - start_x)
            return "break"
        return None

    def _column_release(self, _event):
        self._resize = None

    def _header_click(self, event, axis, index, limit, label, toggle):
        if self.sheet and 1 <= index <= limit:
            self.body.focus_set()
            extend = getattr(event, "state", 0) & 1 and self._header_anchor and self._header_anchor[0] == axis
            if not extend:
                self._header_anchor = axis, index
                self._header_base = self.targets if toggle else ()
            self._shift_anchor = None
            start, end = sorted((self._header_anchor[1], index))
            text = label(start) if start == end else f"{label(start)}:{label(end)}"
            self._combine(self._header_base, text)
        return "break"

    def _column_click(self, event, *, toggle=False) -> str:
        return self._header_click(
            event, "column", self._col_at(self.cols.canvasx(event.x)), self.n_cols, column_label, toggle
        )

    def _row_click(self, event, *, toggle=False) -> str:
        row = 1 + int(self.rows.canvasy(event.y) // self.cell_h)
        return self._header_click(event, "row", row, self.n_rows, str, toggle)

    # --- mouse and keyboard ----------------------------------------------
    def _pos(self, event):
        if self.sheet is None:
            return None
        col = self._col_at(self.body.canvasx(event.x))
        row = 1 + int(self.body.canvasy(event.y) // self.cell_h)
        if not (1 <= row <= self.n_rows and 1 <= col <= self.n_cols):
            return None
        return row, col

    def _set_focus(self, pos) -> None:
        self.focus_pos = pos
        self.on_focus(self.sheet.title, *pos, self.get_cell(self.sheet.title, *pos))

    def _right_click(self, event):
        pos = self._pos(event)
        if pos is None or self.on_context_menu is None:
            return "break"
        self.body.focus_set()
        self._shift_anchor = None
        self._target(pos, pos)
        self._set_focus(pos)
        self.refresh()
        self.on_context_menu(event, pos[0], pos[1])
        return "break"

    def set_matches(self, keys) -> None:
        """Replace the search-match highlight. Highlights never change the selection."""
        self.matches = set(keys)
        self._schedule()

    def add_matches(self, keys) -> None:
        """Incrementally add search-match highlights without rebuilding the whole set."""
        if not keys:
            return
        before = len(self.matches)
        self.matches.update(keys)
        if len(self.matches) != before:
            self._schedule()

    def set_targets(self, text, areas):
        if text != self._gesture_text:
            self._shift_anchor = self._header_anchor = self.anchor = None
            self._gesture_text = None
        self.targets = tuple(areas)
        self._schedule()

    def _clear_target(self, _event):
        had_target = self.anchor is not None or bool(self.targets) or bool(self._gesture_text)
        self._shift_anchor = self._header_anchor = self.anchor = None
        self.on_target("")
        # With nothing selected, Esc goes on to the window (close as 見送り).
        return "break" if had_target else None

    def _combine(self, base, text, toggle=None):
        parts = []
        for area in base:
            if area.sheet != self.sheet.title:
                parts.append(area.a1)
            elif toggle and area.contains((area.sheet, *toggle)):
                # Remove one cell without enumerating a whole row or column.
                row, col = toggle
                a, b, c, d = area.first_row, area.first_col, area.last_row, area.last_col
                for top, left, bottom, right in (
                    (a, b, row - 1, d),
                    (row + 1, b, c, d),
                    (row, b, row, col - 1),
                    (row, col + 1, row, d),
                ):
                    if top <= bottom and left <= right:
                        parts.append(CellRange(area.sheet, top, left, bottom, right).cells_a1)
                text = ""
            else:
                parts.append(area.cells_a1 if area.size > 1 else cell(area.first_row, area.first_col))
        if text:
            parts.append(text)
        self._gesture_text = ", ".join(parts)
        self.on_target(self._gesture_text)

    def _target(self, first, last, base=(), toggle=False):
        self._header_anchor = None
        r1, r2 = sorted((first[0], last[0]))
        c1, c2 = sorted((first[1], last[1]))
        self._combine(
            base, cell(*first) if first == last else f"{cell(r1, c1)}:{cell(r2, c2)}", first if toggle else None
        )

    def _press(self, event, *, toggle=False) -> None:
        self.body.focus_set()
        pos = self._pos(event)
        if pos is None:
            return
        if getattr(event, "state", 0) & 1 and self.focus_pos:
            if not self._shift_anchor:
                self._drag_base = ()
            self.anchor = self._shift_anchor or self.focus_pos
        else:
            self.anchor = pos
            self._drag_base = self.targets if toggle else ()
        self._shift_anchor = self.anchor
        self._set_focus(pos)
        self._target(self.anchor, pos, self._drag_base, toggle and self.anchor == pos)

    def _motion(self, event) -> None:
        pos = self._pos(event)
        if pos is not None and self.anchor is not None and pos != self.focus_pos:
            self._set_focus(pos)
            self._target(self.anchor, pos, self._drag_base)

    def _release(self, _event) -> None:
        self.anchor = None

    def _hover(self, event) -> None:
        if self.anchor is None:
            pos = self._pos(event)
            if pos != self.hover_pos:
                self.hover_pos = pos
                self._draw_hover()

    def _leave(self, _event=None) -> None:
        if self.hover_pos is not None:
            self.hover_pos = None
            self._draw_hover()

    def _wheel(self, event, horizontal: bool) -> str:
        step = ui.wheel_step(event)
        if horizontal:
            if self.sheet:
                left = self._col_at(self._view()[0]) - 1
                self.body.xview_moveto(self._edges[max(0, min(left + 2 * step, self.n_cols))] / self._edges[-1])
        else:
            self.body.yview_scroll(3 * step, "units")
        return "break"

    def _move(self, d_row: int, d_col: int, *, extend=False) -> str:
        if self.sheet is None or self.focus_pos is None:
            return "break"
        row = min(max(self.focus_pos[0] + d_row, 1), self.n_rows)
        col = min(max(self.focus_pos[1] + d_col, 1), self.n_cols)
        if not extend or not self._shift_anchor:
            self._drag_base = ()
        self._shift_anchor = (self._shift_anchor or self.focus_pos) if extend else (row, col)
        self._set_focus((row, col))
        self._target(self._shift_anchor, (row, col), self._drag_base)
        self._see(row, col)
        return "break"

    def _shift_move(self, d_row: int, d_col: int) -> str:
        return self._move(d_row, d_col, extend=True)

    def _page(self, d_row: int, d_col: int) -> str:
        window = self.window()
        if window is None or self.focus_pos is None:
            return "break"
        step_rows, step_cols = max(1, window[1] - window[0]), max(1, window[3] - window[2])
        if d_row:
            self.body.yview_scroll(d_row * step_rows, "units")
        if d_col:
            edge = max(0, min(window[2] - 1 + d_col * step_cols, self.n_cols))
            self.body.xview_moveto(self._edges[edge] / self._edges[-1])
        return self._move(d_row * step_rows, d_col * step_cols)

    def _see(self, row: int, col: int) -> None:
        total_h = self.n_rows * self.cell_h
        x0, x1, y0 = self._edges[col - 1], self._edges[col], (row - 1) * self.cell_h
        left, top, width, height = self._view()
        if x0 < left:
            self.body.xview_moveto(x0 / self._edges[-1])
        elif x1 > left + width:
            self.body.xview_moveto(min(x0, x1 - width) / self._edges[-1])
        if y0 < top:
            self.body.yview_moveto(y0 / total_h)
        elif y0 + self.cell_h > top + height:
            self.body.yview_moveto(max(0, row - max(1, height // self.cell_h)) * self.cell_h / total_h)
