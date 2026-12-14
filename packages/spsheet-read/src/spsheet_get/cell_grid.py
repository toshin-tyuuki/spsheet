"""Scrollable sheet canvas and pointer/keyboard interaction."""
from __future__ import annotations

import re
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

from spsheet_core import review_style as ui
from .cell_selection import CellRange, SheetInfo, DEFAULT_COLS, DEFAULT_ROWS, TILE_COLS, TILE_ROWS, column_label

HEAD_BG, BORDER = ui.SUBTLE, ui.LINE
SELECTED_BG, SELECTED_FG = "#e2efff", "#15467a"
DISABLED_BG, DISABLED_FG = "#fafbfc", ui.MUTED
ERROR_BG, ERROR_FG = "#fdecec", "#a4262c"
MASKED_BG, MASKED_FG = "#e6f3ee", "#155845"
FOCUS = "#243a58"
LOADING_BG = "#f0f3f6"
SUGGESTED = ui.BLUE


class GridView(ttk.Frame):
    """A spreadsheet-like grid over a whole sheet.

    Only the cells inside the window are drawn. The window moves with the scroll
    bars, wheel and keys, and `on_view` tells the screen which cells to load, so
    the person never has to ask for the next rows or columns.
    """

    def __init__(self, master, get_cell, is_loaded, is_selected, group_for, on_toggle, on_restore, on_focus,
                 on_view=None, on_notice=None):
        super().__init__(master)
        self.get_cell, self.is_loaded, self.is_selected, self.group_for = get_cell, is_loaded, is_selected, group_for
        self.on_toggle, self.on_restore, self.on_focus = on_toggle, on_restore, on_focus
        self.on_view, self.on_notice = on_view, on_notice
        self._fitted: dict[tuple[str, int], str] = {}
        self.font = tkfont.nametofont("TkDefaultFont")
        self.cell_w = max(112, self.font.measure("〈仮名12〉 サンプル1") + 16)
        self.cell_h = self.font.metrics("linespace") + 12
        self.head_h = self.cell_h
        self.head_w = max(self.font.measure("表示分") + 12, self.font.measure("0") * 4 + 20)
        self.sheet: SheetInfo | None = None
        self.n_rows = self.n_cols = 0
        self.highlight: CellRange | None = None
        self.proposals = ()
        self.aliases = {}
        self.on_header = None
        self.on_restore_batch = None
        self._last_view: tuple[str, int, int, int, int] | None = None
        self.last_range = None
        self.focus_pos: tuple[int, int] | None = None
        self.anchor: tuple[int, int] | None = None
        self.paint_state: bool | None = None
        self.drag_prev: dict[tuple[str, int, int], tuple[bool, str | None]] = {}
        self._refresh_pending = None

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
        if self._refresh_pending is None:
            self._refresh_pending = self.after_idle(self.refresh)

    def _cancel_refresh(self):
        if self._refresh_pending is not None:
            self.after_cancel(self._refresh_pending)
            self._refresh_pending = None

    def destroy(self):
        self._cancel_refresh()
        super().destroy()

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
        self.anchor = None
        self.paint_state = None
        self.drag_prev = {}
        self._last_view = None
        for canvas in (self.corner, self.cols, self.rows, self.body):
            canvas.delete("all")
        self.corner.configure(width=self.head_w)
        self.body.configure(scrollregion=(0, 0, 1, 1))
        self.body.create_text(24, 24, text=text, anchor="nw", fill="#666666", font=self.font, tags="message")

    def set_sheet(self, sheet: SheetInfo, start: tuple[int, int] = (1, 1), highlight: CellRange | None = None) -> None:
        self.sheet = sheet
        self.anchor = None
        self.paint_state = None
        self.drag_prev = {}
        self._last_view = None
        self.n_rows, self.n_cols = max(1, sheet.rows or DEFAULT_ROWS), max(1, sheet.cols or DEFAULT_COLS)
        self.highlight = highlight
        self.last_range = None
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
                    masked = self.group_for((title, row, col))
                    fill, fg = (MASKED_BG, MASKED_FG) if masked else (SELECTED_BG, SELECTED_FG)
                    alias = self.aliases.get((title, row, col))
                    text = f"{alias} {text}" if alias else "✓ " + text
                    anchor, tx = "w", x + pad
                self.body.create_rectangle(x, y, x + self.cell_w, y + self.cell_h, fill=fill, outline=BORDER, tags="cell")
                if text:
                    self.body.create_text(tx, y + self.cell_h / 2, text=self._fit(text, self.cell_w - 2 * pad),
                                          anchor=anchor, fill=fg, font=self.font, tags="cell")
        for marked in self.proposals:
            if marked.sheet != title:
                continue
            self.body.create_rectangle((marked.first_col - 1) * self.cell_w + 1, (marked.first_row - 1) * self.cell_h + 1,
                                       marked.last_col * self.cell_w - 1, marked.last_row * self.cell_h - 1,
                                       outline=SUGGESTED, width=2 if marked == self.highlight else 1, tags="cell")
        if self.focus_pos is not None:
            frow, fcol = self.focus_pos
            x, y = (fcol - 1) * self.cell_w, (frow - 1) * self.cell_h
            self.body.create_rectangle(x + 1, y + 1, x + self.cell_w - 1, y + self.cell_h - 1,
                                       outline=FOCUS, width=2, tags="cell")
        self._draw_headers(first_row, last_row, first_col, last_col)
        view_key = (title, first_row, first_col, last_row, last_col)
        if self.on_view is not None and view_key != self._last_view:
            self._last_view = view_key
            self.on_view(CellRange(*view_key))

    def _draw_headers(self, first_row: int, last_row: int, first_col: int, last_col: int) -> None:
        self.cols.delete("all")
        self.rows.delete("all")
        for col in range(max(1, first_col - 1), min(self.n_cols, last_col + 1) + 1):
            x = (col - 1) * self.cell_w
            marked = any(a.sheet == self.sheet.title and a.first_col <= col <= a.last_col for a in self.proposals)
            self.cols.create_rectangle(x, 0, x + self.cell_w, self.head_h, fill=ui.TINT if marked else HEAD_BG, outline=BORDER)
            self.cols.create_text(x + self.cell_w / 2, self.head_h / 2, text=column_label(col), fill=ui.MUTED, font=self.font)
        for row in range(max(1, first_row - 1), min(self.n_rows, last_row + 1) + 1):
            y = (row - 1) * self.cell_h
            marked = any(a.sheet == self.sheet.title and a.first_row <= row <= a.last_row for a in self.proposals)
            self.rows.create_rectangle(0, y, self.head_w, y + self.cell_h, fill=ui.TINT if marked else HEAD_BG, outline=BORDER)
            self.rows.create_text(self.head_w / 2, y + self.cell_h / 2, text=str(row), fill=ui.MUTED, font=self.font)

    # --- keys of cells that can be chosen ---------------------------------
    def _selectable(self, row: int, col: int):
        candidate = self.get_cell(self.sheet.title, row, col)
        return (self.sheet.title, row, col) if candidate is not None and candidate.selectable else None

    def _keys(self, rows, cols):
        title = self.sheet.title
        keys = []
        if isinstance(rows, range) and isinstance(cols, range) and len(rows) * len(cols) > TILE_ROWS * TILE_COLS:
            first_row, last_row = rows.start, rows.stop - 1
            first_col, last_col = cols.start, cols.stop - 1
            for rt in range((first_row - 1) // TILE_ROWS, (last_row - 1) // TILE_ROWS + 1):
                r_start = max(first_row, rt * TILE_ROWS + 1)
                r_end = min(last_row, (rt + 1) * TILE_ROWS)
                for ct in range((first_col - 1) // TILE_COLS, (last_col - 1) // TILE_COLS + 1):
                    c_start = max(first_col, ct * TILE_COLS + 1)
                    if not self.is_loaded(title, r_start, c_start):
                        continue
                    c_end = min(last_col, (ct + 1) * TILE_COLS)
                    for row in range(r_start, r_end + 1):
                        for col in range(c_start, c_end + 1):
                            key = self._selectable(row, col)
                            if key is not None:
                                keys.append(key)
            return keys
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
        if self.sheet and 1 <= col <= self.n_cols:
            if self.on_header:
                self.on_header(column_label(col))
            return self._toggle_all(self._column_keys(col))
        return "break"

    def _row_click(self, event) -> str:
        row = 1 + int(self.rows.canvasy(event.y) // self.cell_h)
        if self.sheet and 1 <= row <= self.n_rows:
            if self.on_header:
                self.on_header(str(row))
            return self._toggle_all(self._row_keys(row))
        return "break"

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
        self.last_range = CellRange(self.sheet.title, *pos, *pos)
        if getattr(event, "state", 0) & 0x1 and self.focus_pos is not None:
            # Shift+click: take the rectangle from the previously clicked cell, so a long range needs no dragging
            self.anchor, self.paint_state = self.focus_pos, True
            self._paint(self.anchor, pos)
            self._set_focus(pos)
            first_row, last_row = min(self.anchor[0], pos[0]), max(self.anchor[0], pos[0])
            first_col, last_col = min(self.anchor[1], pos[1]), max(self.anchor[1], pos[1])
            has_unloaded = any(
                not self.is_loaded(self.sheet.title, rt * TILE_ROWS + 1, ct * TILE_COLS + 1)
                for rt in range((first_row - 1) // TILE_ROWS, (last_row - 1) // TILE_ROWS + 1)
                for ct in range((first_col - 1) // TILE_COLS, (last_col - 1) // TILE_COLS + 1)
            )
            if has_unloaded and self.on_notice is not None:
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
        self.last_range = CellRange(self.sheet.title, min(first[0], last[0]), min(first[1], last[1]),
                                    max(first[0], last[0]), max(first[1], last[1]))
        rows = range(min(first[0], last[0]), max(first[0], last[0]) + 1)
        cols = range(min(first[1], last[1]), max(first[1], last[1]) + 1)
        keys = self._keys(rows, cols)
        inside = set(keys)
        restored = []
        for key, (was_selected, was_masked) in list(self.drag_prev.items()):
            if key not in inside:
                restored.append((key, was_selected, was_masked))
                del self.drag_prev[key]
        if restored:
            if self.on_restore_batch is not None:
                self.on_restore_batch(restored)
            else:
                for key, was_selected, was_masked in restored:
                    self.on_restore(key, was_selected, was_masked)
        for key in keys:
            self.drag_prev.setdefault(key, (self.is_selected(key), self.group_for(key)))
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
            self.body.xview_moveto(max(0, col - max(1, width // self.cell_w)) * self.cell_w / total_w)
        if y0 < top:
            self.body.yview_moveto(y0 / total_h)
        elif y0 + self.cell_h > top + height:
            self.body.yview_moveto(max(0, row - max(1, height // self.cell_h)) * self.cell_h / total_h)
